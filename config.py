"""路径与配置。所有模块统一从这里取路径,避免硬编码。

路径规则本身放在 runtime_paths.py(零依赖):instance_lock.py 必须在读取任何
运行态数据之前拿到数据目录,不能绕一圈 import config。

DOWNLOAD_DIR / MAX_CONCURRENT / RATELIMIT_MBPS 都是运行时可变的
(用户在界面可改)。不要用 `from config import XXX` 拿快照,
改用 `import config` + `config.XXX` 访问,这样能读到最新值。

可配项全部声明在 _FIELDS 字段表里:读(启动加载/兜底)、写(校验/夹紧/
回滚)、序列化都由表驱动——加新字段只需在表里加一行,不用再改五处。
"""
import ipaddress
import logging
import os
import re
import threading
from pathlib import Path
from typing import Optional

import storage
import runtime_paths

log = logging.getLogger("bd.config")

# 源码运行:项目内 data/(已在 .gitignore 里)。
# 打包运行:外置到系统用户数据目录——.app bundle 与 Program Files 都是
# 只读的,写进去会破坏代码签名;onefile 模式还会随临时目录一起销毁,
# 登录态与任务史每次启动归零(2026-11-22 审查)。
BASE_DIR = runtime_paths.base_dir()
DATA_DIR = runtime_paths.ensure_data_dir()

COOKIE_FILE = DATA_DIR / "cookies.txt"
SESSION_COOKIE_FILE = DATA_DIR / "sess.json"
TASKS_FILE = DATA_DIR / "tasks.json"
UP_LIST_FILE = DATA_DIR / "up_list.json"
CONFIG_FILE = DATA_DIR / "config.json"

def _default_download_dir() -> Path:
    """下载目录默认值;BD_DOWNLOAD_DIR 可覆盖(Docker/NAS 把它指到挂载卷)。"""
    override = str(os.environ.get("BD_DOWNLOAD_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "Downloads" / "bilibili"


_DEFAULT_DOWNLOAD_DIR = _default_download_dir()
_DEFAULT_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

_DEFAULT_MAX_CONCURRENT = 2
_DEFAULT_RATELIMIT_MBPS = 0
_DEFAULT_THEME = "auto"
_DEFAULT_SAVE_DANMAKU = False
_DEFAULT_SAVE_SUBTITLE = False
_DEFAULT_SAVE_COVER = False
_DEFAULT_SORT_BY_UP = False
_DEFAULT_NOTIFY = True
_DEFAULT_AUTO_REFRESH_MINUTES = 30
MIN_CONCURRENT = 1
MAX_CONCURRENT_LIMIT = 4
AUTO_REFRESH_MIN = 10
AUTO_REFRESH_MAX = 360

_FIELDS = {
    "download_dir":        {"kind": "dir", "default": _DEFAULT_DOWNLOAD_DIR,
                            "err": "无法创建目录"},
    "max_concurrent":      {"kind": "int", "lo": MIN_CONCURRENT, "hi": MAX_CONCURRENT_LIMIT,
                            "default": _DEFAULT_MAX_CONCURRENT, "err": "并发数无效"},
    "ratelimit_mbps":      {"kind": "int", "lo": 0, "hi": 10 ** 9,
                            "default": _DEFAULT_RATELIMIT_MBPS, "err": "限速值无效"},
    "theme":               {"kind": "choice", "choices": ("light", "dark", "auto"),
                            "default": _DEFAULT_THEME,
                            "err": "主题无效(light/dark/auto)"},
    "save_danmaku":        {"kind": "bool", "default": _DEFAULT_SAVE_DANMAKU},
    "save_subtitle":       {"kind": "bool", "default": _DEFAULT_SAVE_SUBTITLE},
    "save_cover":          {"kind": "bool", "default": _DEFAULT_SAVE_COVER},
    "sort_by_up":          {"kind": "bool", "default": _DEFAULT_SORT_BY_UP},
    "notify":              {"kind": "bool", "default": _DEFAULT_NOTIFY},
    "auto_refresh_minutes": {"kind": "int", "lo": AUTO_REFRESH_MIN, "hi": AUTO_REFRESH_MAX,
                             "default": _DEFAULT_AUTO_REFRESH_MINUTES,
                             "err": "追更间隔无效"},
}


def _parse_bool(raw) -> bool:
    """兼容旧真假规整，同时正确识别常见文本布尔值。"""
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in ("", "false", "0", "no", "off"):
            return False
        if value in ("true", "1", "yes", "on"):
            return True
        # 未知非空文本沿用旧 bool(raw) 语义，避免破坏存量配置。
        return True
    return bool(raw)


def _parse_value(spec: dict, raw):
    """按字段类型解析/校验 raw。非法抛 ValueError(文案由调用方组)。"""
    kind = spec["kind"]
    if kind == "dir":
        text = str(raw).strip()
        if not text:
            # Path("") 会静默解析成当前目录,下载会全部落进应用源码树。
            raise ValueError("目录不能为空")
        p = Path(text).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p
    if kind == "int":
        return max(spec["lo"], min(spec["hi"], int(raw)))
    if kind == "choice":
        if raw not in spec["choices"]:
            raise ValueError(f"非法取值 {raw!r}")
        return raw
    if kind == "bool":
        return _parse_bool(raw)
    raise ValueError(f"未知字段类型 {kind}")


def _display_without_home(text) -> str:
    """自检文案里的路径折叠家目录为 ``~``:它会进 /api/health 与诊断导出。"""
    home = str(Path.home())
    if home and home not in ("/", "\\"):
        return str(text).replace(home, "~")
    return str(text)


def _note_download_dir_fallback(configured: str, exc: BaseException) -> None:
    """下载目录建不出来、已回退默认目录:日志 + 启动自检都留痕。

    典型情形是外接盘/NAS 没挂上、或目录被改了权限。静默回退的后果是
    新下载悄悄落进 ~/Downloads/bilibili,用户以为「下到 NAS 上了」
    (2026-12-07 审查)。
    """
    fallback = _DEFAULT_DOWNLOAD_DIR
    try:
        log.warning("配置的下载目录 %r 不可用(%s: %s),已回退默认目录 %s",
                    configured, type(exc).__name__, exc, fallback)
        storage.record_startup_notice(
            "download_dir_fallback",
            f"下载目录 {_display_without_home(configured)} 不可用，"
            f"本次已回退到默认目录 {_display_without_home(str(fallback))}"
            "（新下载会落在默认目录）",
            configured=configured, fallback=str(fallback),
            reason=f"{type(exc).__name__}: {exc}"[:200],
        )
    except Exception:  # noqa: BLE001 - 自检记录失败不能影响启动
        log.exception("记录「下载目录回退」自检失败")


def _clamp_value(spec: dict, raw):
    """启动加载用的宽松版:非法/缺失一律回默认值,绝不抛。"""
    kind = spec["kind"]
    try:
        if kind == "dir":
            if isinstance(raw, str) and raw.strip():
                try:
                    return _parse_value(spec, raw)
                except Exception as exc:
                    # 目录建不出来:回退可以,但必须留痕(见上)。
                    _note_download_dir_fallback(raw.strip(), exc)
            return spec["default"]
        if kind == "int":
            value = int(raw)
            return max(spec["lo"], min(spec["hi"], value))
        if kind == "choice":
            return raw if raw in spec["choices"] else spec["default"]
        if kind == "bool":
            return _parse_bool(raw)
    except Exception:
        return spec["default"]
    return spec["default"]


def _read() -> dict:
    """读取配置对象；合法 JSON 但根不是对象时安全回退。"""
    value = storage.read_json(CONFIG_FILE, default={})
    if isinstance(value, dict):
        return value
    log.warning("配置文件根节点必须是对象，已忽略类型 %s", type(value).__name__)
    return {}


def _write(d: dict) -> bool:
    return storage.write_json(CONFIG_FILE, d, indent=1)


def _serialize(key: str, value):
    """写盘/接口输出的 JSON 形态:目录转字符串,其余原样。"""
    return str(value) if _FIELDS[key]["kind"] == "dir" else value


_cfg = _read()
for _key, _spec in _FIELDS.items():
    globals()[_key.upper()] = _clamp_value(_spec, _cfg.get(_key))

_config_lock = threading.Lock()


def get_config() -> dict:
    """返回当前所有用户可配项。"""
    return {k: _serialize(k, globals()[k.upper()]) for k in _FIELDS}


def set_config(patch: dict) -> dict:
    """部分更新配置；全部成功才落盘并切换运行时值。

    落盘只写本次 patch 里通过校验的字段(2026-12-08 复盘 F1):以前把**全部**
    运行时值序列化写回,一旦启动时下载目录回退过(运行时值=默认目录、
    磁盘里还是用户配的原值),用户随后改任何设置都会把回退路径永久写进
    配置文件——自检文案写着「本次已回退」,实际上把临时状态漂成了永久配置。
    磁盘是用户设置的真相,运行时值可以随时被启动钳制修正。
    """
    if not isinstance(patch, dict):
        return {"ok": False, "error": "配置必须是 JSON 对象"}
    with _config_lock:
        cur = _read()
        accepted = {}
        for key, raw in patch.items():
            spec = _FIELDS.get(key)
            if not spec:
                continue
            try:
                value = _parse_value(spec, raw)
            except Exception as exc:
                err = spec.get("err", "值无效")
                if spec["kind"] == "choice":
                    return {"ok": False, "error": err}
                return {"ok": False, "error": f"{err}:{exc}"}
            accepted[key] = value
        if accepted:
            cur.update({k: _serialize(k, value) for k, value in accepted.items()})
        if not _write(cur):
            return {"ok": False, "error": "保存失败:配置未写入磁盘",
                    "persist_error": True}
        for key, value in accepted.items():
            globals()[key.upper()] = value
    # 追更间隔变更后立即唤醒调度线程(TECH-05):否则最长要等满旧周期
    # (≤6 小时)才生效。延迟导入避免 config ←→ auto_refresh 的导入环;
    # 唤醒是尽力而为,失败不影响「配置已保存」的语义。
    if "auto_refresh_minutes" in patch:
        try:
            import auto_refresh
            auto_refresh.notify_config_changed()
        except Exception:
            log.warning("唤醒追更调度失败(新间隔将在下一轮生效)", exc_info=True)
    return {"ok": True, **get_config()}


def get_ratelimit_bytes():
    """yt-dlp 的 ratelimit(字节/秒),None 表示不限速。"""
    # RATELIMIT_MBPS 不是漏写:模块在导入/更新期用 globals()[key.upper()] 按
    # _FIELDS 字段表动态注入配置项(见上方 _load 循环与 set_config),静态
    # 工具看不见这个接口。唯一入口仍是 _FIELDS 表(INV-CFG-01/02)。
    if RATELIMIT_MBPS <= 0:  # noqa: F821 动态注入的全局,静态工具不可见
        return None
    return RATELIMIT_MBPS * 1024 * 1024  # noqa: F821 同上


_DEFAULT_PORT = 5050


def _parse_port(raw, default: int = _DEFAULT_PORT) -> int:
    """解析监听端口；非法或越界值回退默认端口，避免导入阶段崩溃。"""
    try:
        port = int(raw)
        if not 1 <= port <= 65535:
            raise ValueError("端口范围应为 1..65535")
        return port
    except (TypeError, ValueError) as exc:
        log.warning("BD_PORT=%r 无效(%s)，使用默认端口 %d", raw, exc, default)
        return default


PORT = _parse_port(os.environ.get("BD_PORT", _DEFAULT_PORT))
BROWSER_COOKIE_SOURCE = "edge"


# ---------------------------------------------------------------------------
# 服务器模式(Docker/NAS):默认桌面行为不变,全部靠显式环境变量开启。
#   BD_HOST           监听地址(IP;默认 127.0.0.1 保持纯本机)
#   BD_TRUSTED_HOSTS  守卫放行的主机名/IP 白名单(逗号分隔;回环三名永远放行)
#   BD_ACCESS_TOKEN   远程访问口令;非空时所有请求须持 Authorization: Bearer
#                     头或 bd_access cookie(app.py 守卫执行)
#   BD_DOWNLOAD_DIR   下载目录默认值(配置文件里已存的 download_dir 优先)
#   BD_TRUST_PROXY    =1 时信任反向代理传来的 X-Forwarded-Proto / -Host
#                     (TLS 在代理层终止的部署必需;只允许与 BD_HOST 非回环
#                     监听同时出现,桌面默认关闭)
# 非回环监听时 validate_server_mode() 强制校验口令与白名单,缺一拒绝启动
# (app.py __main__ 调用;桌面壳与 pytest 不走该路径,行为不变)。
# ---------------------------------------------------------------------------
_DEFAULT_BIND_HOST = "127.0.0.1"


def _parse_bind_host(raw, default: str = _DEFAULT_BIND_HOST) -> str:
    """解析监听地址;与 PORT 同风格:非法回退默认并记录 warning。"""
    text = str(raw or "").strip()
    if not text or text.lower() == "localhost":
        return default
    try:
        return ipaddress.ip_address(text).compressed
    except ValueError:
        log.warning("BD_HOST=%r 不是合法 IP，回退默认监听 %s", raw, default)
        return default


_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,251}[a-z0-9])?$")


def _parse_trusted_hosts(raw) -> tuple:
    """解析 BD_TRUSTED_HOSTS:逗号分隔;IP 归一化、主机名小写;非法项丢弃。

    白名单只收「主机」，不收端口/URL/通配符——端口跟随请求，通配符会把
    守卫变成摆设。解析期归一化，守卫侧只做字符串比对。
    """
    entries: list[str] = []
    for piece in str(raw or "").split(","):
        text = piece.strip()
        if not text:
            continue
        normalized = None
        try:
            normalized = ipaddress.ip_address(text).compressed
        except ValueError:
            hostname = text.lower()
            if _HOSTNAME_RE.fullmatch(hostname):
                normalized = hostname
        if normalized is None:
            log.warning("BD_TRUSTED_HOSTS 忽略非法项 %r(只收 IP 或主机名)", text)
        elif normalized not in entries:
            entries.append(normalized)
    return tuple(entries)


BIND_HOST = _parse_bind_host(os.environ.get("BD_HOST"))
TRUSTED_HOSTS = _parse_trusted_hosts(os.environ.get("BD_TRUSTED_HOSTS"))
ACCESS_TOKEN = str(os.environ.get("BD_ACCESS_TOKEN") or "").strip()
TRUST_PROXY = str(os.environ.get("BD_TRUST_PROXY") or "").strip().lower() in (
    "1", "true", "yes", "on")


def _token_problem(token: str) -> Optional[str]:
    """访问口令不合法时返回一句中文原因;合法返回 None。

    口令只能是可打印 ASCII(字母/数字/半角符号):HTTP 请求头按 latin-1 传输,
    含中文等非 ASCII 字符的口令走 `Authorization: Bearer` 通道永远对不上
    (服务端按 UTF-8 比对),Docker 健康检查拼这个头时还会直接抛
    UnicodeEncodeError——表现为「网页能登录、接口全 401、容器 90 秒后
    被判 unhealthy」(2026-12-07 审查)。与其事后排查,不如启动时说清。
    """
    bad = sorted({ch for ch in token if not 0x21 <= ord(ch) <= 0x7E})
    if not bad:
        return None
    shown = " ".join(repr(ch) for ch in bad[:3])
    return (f"BD_ACCESS_TOKEN 含非 ASCII 或空白字符 {shown}:口令只能用英文字母、"
            "数字与半角符号(请求头按 latin-1 传输,中文口令的 Bearer 通道永远"
            "对不上,容器健康检查也会崩溃)")


def _is_loopback_bind(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def validate_server_mode() -> None:
    """启动硬校验:口令格式始终要合法;非回环监听还要求口令与白名单齐全。"""
    problem = _token_problem(ACCESS_TOKEN) if ACCESS_TOKEN else None
    if problem:
        raise SystemExit(f"拒绝启动：{problem}。请换一个口令后再启动。")
    if TRUST_PROXY and _is_loopback_bind(BIND_HOST):
        raise SystemExit(
            "拒绝启动：BD_TRUST_PROXY 只用于服务器模式(BD_HOST 非回环监听)。"
            "桌面默认监听不信任任何 X-Forwarded-* 头;确需经反向代理访问,请同时"
            "设置 BD_HOST / BD_ACCESS_TOKEN / BD_TRUSTED_HOSTS。")
    if _is_loopback_bind(BIND_HOST):
        return
    missing = []
    if not ACCESS_TOKEN:
        missing.append("BD_ACCESS_TOKEN(远程访问口令)")
    if not TRUSTED_HOSTS:
        missing.append("BD_TRUSTED_HOSTS(允许访问的主机名/IP，逗号分隔)")
    if missing:
        raise SystemExit(
            f"拒绝以 {BIND_HOST} 监听：远程访问模式缺少 {'、'.join(missing)}。"
            "桌面默认(127.0.0.1)不受影响；确需远程访问请补齐环境变量后再启动。")
