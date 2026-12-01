"""统一 JSON 持久化:原子写 + 损坏备份 + 失败可见 + 可选 fsync 强化。

data/*.json 是各模块唯一状态载体(tasks/config/up_list/sess/pagecache 缓存),
非原子写或并发写坏即丢数据。统一规则:
- 写:tmp + os.replace 原子替换,模块级写锁防同文件并发交错;失败记日志不抛并
  返回 False。关键事实由调用方拒绝提交，页面缓存等派生数据可继续按尽力写处理。
- 读:文件不存在返回 default(正常态);损坏时备份 .corrupt-<ts> 供手工找回,
  同样返回 default——绝不静默当作空数据覆盖掉。

TECH-08 追加的两件事:
- **fsync 强化**:原子替换只保证「不出现半截文件」,不保证「断电后内容还在」
  ——数据可能还在 page cache 里,机器掉电就丢。``write_json(fsync=True)``
  在 replace 之前把文件内容真正刷到盘,replace 之后把**父目录**也刷一遍
  (目录项本身也要落盘,否则 rename 可能丢失)。macOS 上额外走
  ``F_FULLFSYNC``:普通 fsync 只是把数据交给 APFS 写进日志,Apple 自己的
  文档说明 fsync 不保证缓存盘刷到盘,只有 F_FULLFSYNC 才做真正的屏障。
- **启动自检**:损坏备份、容量超限、schema 迁移这三类「用户看不见的状态变化」
  记进模块级的 ``startup_notices``,由 ``/api/health`` 暴露给前端。
"""
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("bd.storage")

_write_lock = threading.Lock()

# ---------------------------------------------------------------------------
# fsync 能力探测
# ---------------------------------------------------------------------------
# Windows 没有 fcntl;macOS 的 F_FULLFSYNC 只存在于 fcntl 且不是所有
# 内核/文件系统都支持。两个能力都在 import 期探测一次并降级,绝不因为
# 「某个常量不存在」让整个应用起不来。
try:  # pragma: no cover - 平台分支,按 os.name 决定实际生效的那一支
    import fcntl as _fcntl
except ImportError:  # Windows / 无 fcntl 的解释器
    _fcntl = None

_F_FULLFSYNC = getattr(_fcntl, "F_FULLFSYNC", None) if _fcntl else None


def _full_fsync(fd: int) -> bool:
    """macOS 走 F_FULLFSYNC(真屏障);不可用时降级为普通 fsync。

    返回 True 表示已用强屏障刷过,False 表示只做了普通 fsync。
    F_FULLFSYNC 在部分文件系统(外置盘/网络盘)会抛 OSError——那说明该卷
    不支持这个屏障,退回普通 fsync 即可,不能因此让整个写入失败。
    """
    if _fcntl is None or _F_FULLFSYNC is None:
        os.fsync(fd)
        return False
    try:
        _fcntl.fcntl(fd, _F_FULLFSYNC)
        return True
    except OSError:
        # 该卷不支持 F_FULLFSYNC:退回普通 fsync。
        os.fsync(fd)
        return False


def _fsync_file(path: Path) -> None:
    """把临时文件的内容真正刷到盘;失败只记日志,不让整个写入失败。

    为什么失败不让写入失败:fsync 失败意味着「断电保护这一层没了」,而不是
    「内容没写进去」——os.replace 之后文件内容已经在 page cache 里,读得到。
    此时若返回 False,调用方(taskstore)会以为写盘失败而抛
    TaskStoreWriteError,把一次成功的落盘报成失败,比丢掉断电保护更糟。
    所以:记 error 日志 + 记一条启动自检,写入本身仍算成功。
    """
    fd = None
    try:
        # POSIX 上优先 O_RDONLY(只读句柄也能 fsync,对网络盘更宽容);
        # Windows 上必须 O_RDWR:os.fsync 走 FlushFileBuffers,只读句柄会
        # 抛 EBADF,于是每次写敏感文件都报「fsync 失败」——断电保护形同
        # 虚设,还让日志每次落盘刷一条 ERROR(2026-12-01 CI 实测)。
        modes = ((os.O_RDWR, os.O_RDONLY) if os.name == "nt"
                 else (os.O_RDONLY, os.O_RDWR))
        for flags in modes:
            try:
                fd = os.open(str(path), flags)
                break
            except OSError:
                fd = None
        if fd is None:
            raise OSError("无法打开临时文件做 fsync")
        _full_fsync(fd)
    except OSError as exc:
        log.error("文件 fsync 失败(%s):%s(内容已写入,仅失去断电保护)",
                  path, exc)
        record_startup_notice(
            "fsync_failed",
            f"{path.name} 落盘后 fsync 失败:仅失去断电保护,内容已写入",
            file=str(path),
        )
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _fsync_directory(directory: Path) -> None:
    """把目录项本身刷盘(rename 的持久化前提);POSIX only。

    Windows 上没有「打开目录并 fsync」这回事,直接跳过。
    目录 fsync 是加固项,不是数据正确性的前提:某些文件系统
    (macOS APFS、部分网络盘)对目录 fsync 直接抛 EINVAL/ENOTSUP,
    这类失败只记日志,绝不让已经写好的文件被判定为「写失败」。
    """
    if os.name != "posix":
        return
    fd = None
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        os.fsync(fd)
    except OSError as exc:
        log.warning("目录 fsync 失败(%s):%s(仅削弱断电保护,数据已写入)",
                    directory, exc)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 哪些文件值得 fsync
# ---------------------------------------------------------------------------
# 判据:「写丢了要么丢历史、要么丢凭据」的文件。
#   - 凭据类:会话 cookie、认证上下文——丢了要重新登录,更糟的是半截的
#     凭据文件可能让登录态判断错乱。
#   - 状态类:任务史、UP 清单、用户配置——丢了是「用户的下载历史凭空消失」。
# 派生数据(页面缓存 data/cache/**)不 fsync:它们可以从上游重新拉,慢一点
# 换来的 fsync 成本不值得。
#
# 名单按**文件名**匹配(不是完整路径):这样源码态 data/ 与打包态
# ~/Library/Application Support/BiliDownloader/ 都命中同一套规则,也天然
# 兼容测试里被 monkeypatch 到 tmp 目录的路径。
_DURABLE_FILE_NAMES = frozenset({
    "tasks.json",        # 任务史(下载历史)
    "up_list.json",      # UP 清单 + 追更游标
    "config.json",       # 用户设置
    "sess.json",         # 会话凭据(SESSDATA)
    "auth-context.json",  # 认证上下文 v2
})

# 启动期致命状态错误的标记。
# app.py 在「状态文件超出安全加载边界」时用它给 SystemExit 的消息打前缀;
# desktop.py 靠它把「状态文件起不来(要提示用户怎么处理)」与
# 「已有另一个实例在跑(该开第二个窗口)」这两种 SystemExit 区分开——
# 两者都是 SystemExit,类型上分不开,只能靠一个双方都能 import 的常量。
STARTUP_DATA_ERROR_MARKER = "【状态文件无法加载】"


def is_durable_path(path) -> bool:
    """该路径是否属于「值得 fsync」的敏感文件。

    按文件名匹配,不看目录——数据目录在源码态与打包态不同,但文件名不变。
    """
    try:
        return Path(path).name in _DURABLE_FILE_NAMES
    except TypeError:
        return False


# ---------------------------------------------------------------------------
# 启动自检记录
# ---------------------------------------------------------------------------
# 为什么放在 storage:损坏备份这一步发生在 ``read_json`` 内部,任务史之外的
# 状态文件(config/up_list/sess)也走同一条路径,而这些模块都不归本包管。
# 把「发生了什么」记在一个所有模块都能写、所有读取方都能读的容器里,
# 是唯一不需要改动上游模块就能拿到信息的位置。
#
# taskstore 层的「容量超限」与「schema 迁移」发生在 storage 之外
# (需要读懂 tasks.json 的语义),那里由 taskstore 自己调
# ``record_startup_notice`` 补录。
_notices_lock = threading.Lock()
_startup_notices: list[dict] = []
_MAX_NOTICES = 50


def record_startup_notice(kind: str, detail: str, **extra) -> dict:
    """记一条启动自检条目(损坏备份 / 容量超限 / schema 迁移)。

    只进内存,不落盘:这些是「上一次启动」的事实,重启后由新的自检重新
    产生,持久化一份反而会变成第二份真相源。
    """
    entry = {"kind": str(kind), "detail": str(detail), "at": int(time.time())}
    for key, value in extra.items():
        if value is not None:
            entry[key] = value
    with _notices_lock:
        _startup_notices.append(entry)
        if len(_startup_notices) > _MAX_NOTICES:
            del _startup_notices[:-_MAX_NOTICES]
    return entry


def get_startup_notices() -> list[dict]:
    """返回启动自检条目副本(调用方拿到的是拷贝,改不到内部状态)。"""
    with _notices_lock:
        return [dict(item) for item in _startup_notices]


def clear_startup_notices() -> None:
    """清空自检条目(测试用)。"""
    with _notices_lock:
        _startup_notices.clear()


class JsonReadLimitError(RuntimeError):
    """JSON 文件超过调用方声明的安全读取上限；原文件保持不动。"""

    def __init__(self, path: Path, limit: int) -> None:
        super().__init__(f"{path.name} 超过安全读取上限 {limit} 字节")
        self.path = path
        self.limit = int(limit)


def write_json(path: Path, data: Any, *, indent: Optional[int] = None,
               mode=None, fsync: Optional[bool] = None) -> bool:
    """原子写 JSON。成功返回 True；失败记日志、清临时文件并返回 False。

    allow_nan=False:NaN/Inf 是非法 JSON——Python 自己的 json.loads 虽然容忍,
    但浏览器 JSON.parse 不容忍。一个 NaN 速度值混进 tasks.json,会让此后每次
    /api/tasks 与 SSE 快照的响应体都无法解析,前端任务列表持续挂。
    这里选择让 dumps 抛错走既有失败路径(内存态不丢),绝不落非法文件。

    ``fsync``:None(默认)=按文件名自动决定——敏感文件(tasks/up_list/config/
    sess/auth-context)开启,派生数据不开启;True=强制开启;False=强制关闭。
    调用点无需改动,敏感文件的落盘强度由 storage 自己按路径判定。
    """
    with _write_lock:
        tmp = path.with_name(path.name + ".tmp")
        try:
            payload = json.dumps(data, ensure_ascii=False, indent=indent,
                                 allow_nan=False)
            if fsync is None:
                durable = is_durable_path(path)
            else:
                durable = bool(fsync)
            tmp.write_text(payload, encoding="utf-8")
            # mode:凭据文件在 replace 前收紧临时文件权限(遗留项 23,POSIX only)。
            if mode is not None and os.name == "posix":
                os.chmod(tmp, int(mode))
            if durable:
                # 先把内容刷到盘,再 replace:否则 replace 成功只代表
                # 「目录项换了」,内容可能还留在 page cache 里。
                _fsync_file(tmp)
            os.replace(tmp, path)
            if durable:
                # 目录项也要落盘:rename 本身可能因为没刷目录而丢失。
                _fsync_directory(path.parent)
            return True
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                log.exception("清理临时文件 %s 失败", tmp)
            log.exception("写 %s 失败(数据未持久化)", path)
            return False


def read_json(path: Path, default: Any = None, *, max_bytes: Optional[int] = None) -> Any:
    """读 JSON。

    不存在返回 ``default``；语法/编码损坏会备份为 ``.corrupt-*``。传入
    ``max_bytes`` 时只读取上限再多 1 字节，超限抛 ``JsonReadLimitError``，
    不把合法但过大的状态文件改名、截断或覆盖。
    """
    if not path.exists():
        return default
    try:
        if max_bytes is None:
            text = path.read_text(encoding="utf-8")
        else:
            limit = max(0, int(max_bytes))
            with path.open("rb") as handle:
                payload = handle.read(limit + 1)
            if len(payload) > limit:
                raise JsonReadLimitError(path, limit)
            text = payload.decode("utf-8")
        return json.loads(text)
    except JsonReadLimitError:
        raise
    except (ValueError, UnicodeDecodeError):
        # 只有解析/编码损坏才备份改名。OSError(权限/磁盘 IO 暂时故障)绝不能
        # 走这条分支:把正常文件改名 .corrupt-* 后按 default 处理,下一次写盘
        # 会用空数据覆盖真实状态(2026-11-23 审查)。IO 故障上抛,由调用方的
        # 既有失败路径处理。
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            path.rename(backup)
            log.error("%s 解析失败,原文件已备份到 %s(按 default 处理)", path, backup)
            record_startup_notice(
                "corrupt_backup",
                f"{path.name} 内容损坏,已备份为 {backup.name}",
                file=str(path), backup=str(backup),
            )
        except OSError:
            log.exception("%s 损坏且备份失败", path)
            record_startup_notice(
                "corrupt_backup_failed",
                f"{path.name} 内容损坏且备份失败",
                file=str(path),
            )
        return default
