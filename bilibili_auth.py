"""B 站认证与显式登录上下文。

登录来源由持久化 auth-context.json 明确选择，不能再靠文件存在与否隐式抢占：
qr / cookie_file / browser / none。状态 schema v2 用随机 incarnation 区分每次
可恢复的认证状态生命期，generation 只在同一 incarnation 内单调；所有运行时
缓存绑定 (fingerprint, incarnation, generation)，旧请求只能完成，不能回写新身份。

yt-dlp 凭据副本（TECH-07）：yt-dlp 的 YoutubeDL.close() → save_cookies() 会在
退出时对 cookiefile 做非原子回写，因此任何被交给 yt-dlp 的文件都必须是
一次性临时副本——QR 导出文件与用户导入的 cookies.txt 原件绝不直接作为
cookiefile（否则并发实例互踩、登出后在途实例把旧 SESSDATA 写回磁盘）。
副本由模块级登记表跟踪，按三种时机回收（见 _prune_cookie_copies）。
"""
import hashlib
import logging
import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import requests

import browser_cookies
import storage
from config import SESSION_COOKIE_FILE, COOKIE_FILE, BROWSER_COOKIE_SOURCE
from request_governor import UpstreamRateLimitError, governed_get, governor

QR_GENERATE = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
NAV_API = "https://api.bilibili.com/x/web-interface/nav"

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

POLL_CODES = {"86101": "waiting", "86090": "scanned", "86038": "expired", "0": "success"}
POLL_MESSAGES = {"86101": "未扫码", "86090": "已扫码,请在手机上确认", "86038": "二维码已失效", "0": "登录成功"}
AUTH_SOURCES = frozenset(("qr", "cookie_file", "browser", "none"))
AUTH_STATE_VERSION = 2

log = logging.getLogger("bd.bilibili_auth")
_http_get = requests.get

# 会话域锁同时保护认证快照、cookiejar 与 bilibili_api 的 WBI signer。
# 慢 cookie 提取仍整体持锁，使 clear/logout 与提取严格排序；切换后再在锁外清
# API 数据缓存，避免持 session lock 回调 bilibili_api 形成死锁。
_session_lock = threading.Lock()
_switch_lock = threading.Lock()
_auth_state_cache = {"path": None, "context": None}
_cj_cache = {"cj": None, "ts": 0.0, "context": None}

# ---- yt-dlp 凭据副本登记表（TECH-07）----
# yt-dlp 拥有副本的使用期（解析几秒、下载可长达数小时，且 YoutubeDL 实例
# 没有 __del__ 兜底 close——bilibili_api 的 WBI signer 持有的实例甚至永不
# close），无法在「yt-dlp 退出」时刻同步删除，所以改为有界回收：
# {str(path): creation_monotonic}；登记只增，靠三个回收时机收敛。
# 命名前缀 _COOKIE_COPY_PREFIX 是副本的磁盘侧标识：logout/save_session/
# clear_session/启动清理按前缀 glob 兜底，上次进程崩溃留下的未登记副本
# 也逃不掉。回收阈值 6 小时：下载中的实例可能持句柄数小时，副本在途被删
# 也无害——yt-dlp close 时 cookiejar.save() 走 open('w') 会重建文件
# （最坏多一个 0644 残留，下次按前缀清掉），不会让下载失败。
_COOKIE_COPY_PREFIX = "ytdlp-cookie-"
_COOKIE_COPY_MAX_AGE = 6 * 3600
_cookie_copies: dict = {}
_cookie_copies_lock = threading.Lock()


def _register_cookie_copy(path: Path) -> None:
    with _cookie_copies_lock:
        _cookie_copies[str(path)] = time.monotonic()


def _make_cookie_copy(source: Path, payload: Optional[bytes] = None) -> Optional[Path]:
    """把凭据内容复制成独立临时副本并登记；失败返回 None（调用方匿名降级）。

    副本放数据目录（同目录原子写 + 随机后缀 + pid），0600；原件永不交给
    yt-dlp。payload=None 时从 source 读取。"""
    if payload is None:
        try:
            payload = source.read_bytes()
        except OSError:
            return None
    target = SESSION_COOKIE_FILE.with_name(
        f"{_COOKIE_COPY_PREFIX}{uuid.uuid4().hex}.tmp-{os.getpid()}")
    if not _atomic_write_bytes(target, payload, mode=0o600):
        return None
    _register_cookie_copy(target)
    return target


def _unlink_quietly(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        # PermissionError 等：留到下次回收，不报错。
        return False


def _prune_cookie_copies(max_age: float = _COOKIE_COPY_MAX_AGE) -> None:
    """删除登记表中创建超过 max_age 的副本（任何 yt-dlp 实例此时早已退出）。

    unlink 失败（PermissionError 等）不报错、登记条目保留，下次回收重试；
    磁盘上已被外部清掉的条目在此处自然出表。"""
    now = time.monotonic()
    with _cookie_copies_lock:
        expired = [str(p) for p, ts in _cookie_copies.items()
                   if now - ts >= max_age]
    for path_str in expired:
        if _unlink_quietly(Path(path_str)):
            with _cookie_copies_lock:
                _cookie_copies.pop(path_str, None)


def _purge_cookie_copies_now() -> None:
    """身份切换/登出时的整体清理：登记表清空 + 磁盘前缀兜底扫。

    本进程内副本创建即登记，登记表 ≈ 磁盘副本；前缀 glob 兜底两类漏网：
    unlink 失败后仍在登记的条目、上次进程的残留。在途 yt-dlp 实例的副本
    被删无害——close 时 cookiejar.save() 走 open('w') 重建文件。"""
    with _cookie_copies_lock:
        pending = [Path(p) for p in _cookie_copies]
        _cookie_copies.clear()
    for p in pending:
        _unlink_quietly(p)
    try:
        leftovers = list(SESSION_COOKIE_FILE.parent.glob(
            f"{_COOKIE_COPY_PREFIX}*"))
    except OSError:
        return
    for p in leftovers:
        _unlink_quietly(p)


def _prune_cookie_copies_at_startup() -> None:
    """启动清理：上次进程的登记表已随进程丢失，磁盘前缀是唯一凭证。

    import 期只做轻量 glob + unlink（项目规范允许）；同目录内也可能有
    yt-dlp close 重建出的 0644 残留副本，一并清掉。"""
    _purge_cookie_copies_now()


# 上次进程残留的 yt-dlp 凭据副本在 import 期兜底清理（轻量 glob+unlink）。
_prune_cookie_copies_at_startup()


class AuthContextChangedError(RuntimeError):
    """请求执行期间认证世代改变；调用方应丢弃旧结果。"""


def _auth_state_file() -> Path:
    # 动态派生，既兼容测试 monkeypatch SESSION_COOKIE_FILE，也不要求改 config.py。
    return SESSION_COOKIE_FILE.with_name("auth-context.json")


def _qr_cookie_file() -> Path:
    # QR 导出与用户导入 COOKIE_FILE 严格分离，绝不覆盖用户文件。
    return SESSION_COOKIE_FILE.with_name("qr-cookies.txt")


def _qr_export_files() -> list:
    # 全部 QR 导出:共享旧名 + 按上下文命名的历史文件。logout/save_session/
    # clear_session 据此整体清理;glob 只匹配 qr-cookies*,绝不碰用户导入
    # 的 COOKIE_FILE,也绝不碰 _COOKIE_COPY_PREFIX 副本(后者有自己的登记
    # 表与前缀清理)。TECH-07 后新导出文件不再产生,存量文件仍要清。
    exports = [SESSION_COOKIE_FILE.with_name("qr-cookies.txt")]
    try:
        exports.extend(sorted(SESSION_COOKIE_FILE.parent.glob("qr-cookies-*.txt")))
    except OSError:
        pass
    return exports


def _context_is_current_without_relock(context) -> bool:
    # get_ytdlp_cookie_arg 的当前性检查:get_cookiejar 持 _session_lock 调入
    # 本函数(不可再 acquire 同一把非重入锁),其余调用方无锁。缓存温热时只做
    # 内存比较(与 _is_auth_context_current_locked 同语义);冷缓存才走加锁
    # 正式路径——get_cookiejar 调用前必先经 _is_auth_context_current_locked
    # 预热缓存,加锁路径不会在持锁状态下触发(否则死锁)。
    path = _auth_state_file()
    if (_auth_state_cache["path"] == path
            and isinstance(_auth_state_cache["context"], dict)):
        return _same_context(_auth_state_cache["context"], context)
    return is_auth_context_current(context)


def _account_fingerprint(identifier) -> str:
    raw = str(identifier or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(("bilibili-account:" + raw).encode("utf-8")).hexdigest()


def _source_fingerprint(source: str) -> str:
    return hashlib.sha256(("bilibili-source:" + source).encode("utf-8")).hexdigest()


def _valid_hex(value, length: int) -> bool:
    text = str(value or "").lower()
    return (len(text) == length
            and all(ch in "0123456789abcdef" for ch in text))


def _new_incarnation() -> str:
    return secrets.token_hex(16)


def _make_context(source: str, generation: int, *, incarnation: str = "",
                  identifier="", fingerprint: str = "",
                  authenticated: bool = False) -> dict:
    source = source if source in AUTH_SOURCES else "none"
    account_fp = _account_fingerprint(identifier)
    stored_fp = str(fingerprint or "").lower()
    valid_stored_fp = _valid_hex(stored_fp, 64)
    verified = bool(account_fp or (authenticated and valid_stored_fp))
    fp = account_fp or (stored_fp if valid_stored_fp else _source_fingerprint(source))
    incarnation = str(incarnation or "").lower()
    if not _valid_hex(incarnation, 32):
        incarnation = _new_incarnation()
    return {
        "version": AUTH_STATE_VERSION,
        "source": source,
        "fingerprint": fp,
        "incarnation": incarnation,
        "generation": max(0, int(generation or 0)),
        "authenticated": verified,
    }


def _same_context(left, right) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    try:
        return (left.get("source") == right.get("source")
                and left.get("fingerprint") == right.get("fingerprint")
                and left.get("incarnation") == right.get("incarnation")
                and int(left.get("generation", -1)) == int(right.get("generation", -2)))
    except (TypeError, ValueError):
        return False


def _valid_session(session) -> bool:
    return isinstance(session, dict) and bool(str(session.get("SESSDATA") or ""))


def _cookie_value_from_text(text: str, name: str) -> str:
    for line in str(text or "").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[-2] == name:
            return parts[-1].strip()
    match = re.search(rf"(?:^|[;\s]){re.escape(name)}(?:=|\s+)\s*([^;\s]+)",
                      str(text or ""), re.M)
    return match.group(1).strip() if match else ""


def _read_cookie_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _valid_cookie_file(path: Path) -> bool:
    return bool(_cookie_value_from_text(_read_cookie_file(path), "SESSDATA"))


def _cookiejar_value(cookiejar, name: str) -> str:
    try:
        for cookie in cookiejar:
            if getattr(cookie, "name", "") == name:
                return str(getattr(cookie, "value", "") or "")
    except Exception:
        return ""
    return ""


def _normalize_stored_context(raw: dict) -> Optional[dict]:
    if not isinstance(raw, dict) or raw.get("source") not in AUTH_SOURCES:
        return None
    try:
        version = int(raw.get("version", 1))
        generation = int(raw.get("generation", 0))
    except (TypeError, ValueError):
        return None
    if version not in (1, AUTH_STATE_VERSION) or generation < 0:
        return None

    incarnation = str(raw.get("incarnation") or "").lower()
    if version == AUTH_STATE_VERSION:
        if not _valid_hex(incarnation, 32):
            return None
    else:
        # v1 没有 incarnation；分配新生命期并立即写回 v2，因此不会认领旧缓存。
        incarnation = _new_incarnation()

    source = raw["source"]
    if source == "qr" and not _valid_session(load_session()):
        return None
    if source == "cookie_file" and not _valid_cookie_file(COOKIE_FILE):
        return None
    authenticated = raw.get("authenticated") is True
    fingerprint = str(raw.get("fingerprint") or "").lower()
    if authenticated and not _valid_hex(fingerprint, 64):
        authenticated = False
    return _make_context(
        source, generation, incarnation=incarnation, fingerprint=fingerprint,
        authenticated=authenticated)


def _legacy_context(previous_generation: int = 0, *,
                    incarnation: str = "") -> dict:
    incarnation = (str(incarnation or "").lower()
                   if _valid_hex(incarnation, 32) else _new_incarnation())
    session = load_session()
    if _valid_session(session):
        return _make_context(
            "qr", previous_generation + 1, incarnation=incarnation,
            identifier=session.get("DedeUserID", ""))
    if _valid_cookie_file(COOKIE_FILE):
        text = _read_cookie_file(COOKIE_FILE)
        return _make_context(
            "cookie_file", previous_generation + 1, incarnation=incarnation,
            identifier=_cookie_value_from_text(text, "DedeUserID"))
    return _make_context(
        "browser", previous_generation + 1, incarnation=incarnation)


def _get_auth_context_locked() -> dict:
    path = _auth_state_file()
    if (_auth_state_cache["path"] == path
            and isinstance(_auth_state_cache["context"], dict)):
        return _auth_state_cache["context"]

    raw = storage.read_json(path, default=None)
    context = _normalize_stored_context(raw)
    try:
        raw_version = int(raw.get("version", 1)) if isinstance(raw, dict) else None
    except (TypeError, ValueError):
        raw_version = None
    needs_write = context is None or raw_version != AUTH_STATE_VERSION
    if context is None:
        # 缺失、损坏或不可恢复的状态开启全新 incarnation；旧 generation
        # 不再具有全局意义，不能据此重新认领历史缓存目录。
        context = _legacy_context()
    if needs_write and not storage.write_json(path, context, indent=1,
                                              mode=0o600):
        raise RuntimeError("认证上下文初始化失败:状态未写入磁盘")

    _auth_state_cache.update(path=path, context=context)
    return context


def context_identity_key(context) -> str:
    """认证上下文的**身份标记键**：来源 + 账号指纹 + 生命期 + 代际。

    与 bilibili_api._context_key 的区别（两个同名概念，别混）：

    - ``bilibili_api._context_key`` 是**缓存命名空间**：只认「已确认账号身份」
      的完整 incarnation context，未确认身份时返回 None，调用方据此**拒绝
      缓存**（那是缓存隔离的语义）。
    - 本函数是**身份标记**：任何上下文都要有键。匿名态也要能区分「登出后的
      第 2 代」与「第 5 代」——两者落进同一个不带身份的槽位，就是旧账号的
      结果被交给新账号（INV-AUTH-02）。

    键里只有哈希与计数，绝不包含 SESSDATA / bili_jct / Cookie 内容
    （INV-AUTH-04）；可以安全写进任务记录落盘。
    """
    if not isinstance(context, dict):
        return ""
    source = str(context.get("source") or "none")
    fingerprint = str(context.get("fingerprint") or "").lower()
    incarnation = str(context.get("incarnation") or "").lower()
    try:
        generation = int(context.get("generation"))
    except (TypeError, ValueError):
        generation = -1
    return f"{source}|{fingerprint}|{incarnation}|{generation}"


def context_account_key(context) -> str:
    """认证上下文的**账号绑定键**：来源 + 账号指纹 + 生命期（**不含代际**）。

    与 ``context_identity_key`` 的差别只有一条：**不含 generation**。

    为什么任务绑定要用这个：generation 在「同一账号重新登录」时也会推进
    （INV-AUTH-03：来源/账号变化沿用当前 incarnation、推进 generation；
    指纹升级同样推进）。拿含代际的键绑定下载任务，用户重新扫一次码，
    排队中的任务就会因为「代际变了」集体失败——但账号根本没变，下载用新
    拿到的同一账号凭据完全正常。代际对**缓存命名空间**有意义（要精确
    区分每一代），对**账号归属**没有增量信息：账号身份由
    (source, fingerprint) 决定，incarnation 只额外覆盖「认证状态丢失 →
    换新生命期」这种「已经认不出是哪个账号」的情形。

    键里只有哈希与计数，绝不包含 SESSDATA / bili_jct / Cookie 内容
    （INV-AUTH-04）；可以安全写进任务记录落盘。
    """
    if not isinstance(context, dict):
        return ""
    source = str(context.get("source") or "none")
    fingerprint = str(context.get("fingerprint") or "").lower()
    incarnation = str(context.get("incarnation") or "").lower()
    return f"{source}|{fingerprint}|{incarnation}"


def get_auth_context() -> dict:
    """返回不含 Cookie 的可序列化认证快照。"""
    with _session_lock:
        return dict(_get_auth_context_locked())


def _is_auth_context_current_locked(context) -> bool:
    """调用方已持 _session_lock 时使用的无重入比较。"""
    return _same_context(_get_auth_context_locked(), context)


def is_auth_context_current(context) -> bool:
    with _session_lock:
        return _is_auth_context_current_locked(context)


def commit_if_current(context: dict, commit):
    """仅当认证上下文仍完全一致时执行短提交回调。

    网络请求、JSON 序列化等慢工作必须在调用前完成；``commit`` 只做内存
    替换或原子 rename。这样账号切换与旧请求提交在同一把会话锁上排序，
    不存在“检查通过后再晚写”的 TOCTOU 窗口。
    """
    with _session_lock:
        if not _is_auth_context_current_locked(context):
            raise AuthContextChangedError("登录状态已变化，请重试")
        return commit()


def get_auth_snapshot() -> tuple[dict, object]:
    """返回彼此属于同一完整认证上下文的 ``(context, cookiejar)`` 快照。

    首次从 Cookie 识别出账号时会升级 fingerprint 并在当前 incarnation 内
    递增 generation，因此最多重取三次；外部持续切换登录态时明确失败，而
    不是拼出旧 Cookie + 新 context 的混合快照。
    """
    for _ in range(3):
        context = get_auth_context()
        cookiejar = get_cookiejar(context)
        if is_auth_context_current(context):
            return context, cookiejar
    raise AuthContextChangedError("登录状态正在切换，请稍后重试")


def _write_state_and_commit_locked(current: dict, source: str, *, identifier=""):
    """调用方持 _switch_lock；内部短持 _session_lock 完成持久化 + CAS。"""
    global _cj_cache
    with _session_lock:
        live = _get_auth_context_locked()
        if not _same_context(live, current):
            return None
        candidate = _make_context(
            source, int(live["generation"]) + 1,
            incarnation=live["incarnation"], identifier=identifier)
        if not storage.write_json(_auth_state_file(), candidate, indent=1,
                                  mode=0o600):
            return None
        _auth_state_cache.update(path=_auth_state_file(), context=candidate)
        _cj_cache = {"cj": None, "ts": 0.0, "context": None}
        return candidate


def _reset_identity_data_caches() -> None:
    import bilibili_api
    bilibili_api.reset_data_caches()


def _atomic_write_bytes(path: Path, payload: bytes, mode=None) -> bool:
    # 唯一临时名:固定 .tmp 名在并发写(解析线程写 qr-cookies.txt ×
    # cookiejar 刷新)时会被另一线程的 os.replace 搬走半截文件。
    # uuid candidate 模式与 pagecache.save 同款。
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(payload)
        # mode:凭据文件在 replace 前收紧临时文件权限(遗留项 23,POSIX only,
        # 存量文件不追溯)。
        if mode is not None and os.name == "posix":
            os.chmod(tmp, int(mode))
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        log.exception("原子写凭据文件 %s 失败", path)
        return False


def _atomic_write_text(path: Path, text: str, mode=None) -> bool:
    return _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _restore_file(path: Path, previous: Optional[bytes]) -> None:
    if previous is None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.exception("回滚删除 %s 失败", path)
    elif not _atomic_write_bytes(path, previous, mode=0o600):
        log.error("回滚凭据文件 %s 失败", path)


def _read_bytes_or_none(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes() if path.exists() else None
    except OSError:
        return None


def _safe_json(resp) -> dict:
    """上游响应防御:200+HTML/坏 JSON 时报 RuntimeError,不落裸 500。

    与 bilibili_api._safe_json 同一缺陷类(passport 端点异常时回 HTML);
    fetch_history 的同款问题已修过一次,扫码两端点此处补齐。"""
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError("登录服务返回了无法识别的数据") from exc
    return data if isinstance(data, dict) else {}


def qrcode_generate() -> dict:
    """生成二维码。返回 {'url','qrcode_key'}。"""
    resp = governed_get(_http_get, QR_GENERATE, kind="auth",
                        headers=BROWSER_HEADERS, timeout=10)
    data = _safe_json(resp)
    governor.note_api_code(data.get("code"), endpoint=QR_GENERATE)
    if data.get("code") != 0:
        raise RuntimeError(f"生成二维码失败: {data.get('message')}")
    d = data["data"]
    return {"url": d["url"], "qrcode_key": d["qrcode_key"]}


def qrcode_poll(qrcode_key: str) -> dict:
    """轮询扫码状态。内部结果含凭据，路由层必须白名单输出。"""
    resp = governed_get(_http_get, QR_POLL, kind="auth",
                        params={"qrcode_key": qrcode_key},
                        headers=BROWSER_HEADERS, timeout=10)
    data = _safe_json(resp)
    governor.note_api_code(data.get("code"), endpoint=QR_POLL)
    set_cookie = resp.headers.get("Set-Cookie", "")
    return parse_poll_response(data, set_cookie)


def parse_poll_response(data: dict, set_cookie_header: str) -> dict:
    """把 poll 响应解析成内部统一状态（凭据绝不可直接回显）。"""
    code = str(data.get("data", {}).get("code", -1))
    status = POLL_CODES.get(code, "unknown")
    sessdata = ""
    dede_userid = ""
    bili_jct = ""
    if status == "success":
        from urllib.parse import parse_qs, urlparse
        url = data.get("data", {}).get("url", "")
        qs = parse_qs(urlparse(url).query)
        if qs.get("SESSDATA"):
            sessdata = qs["SESSDATA"][0]
        dede_userid = (qs.get("DedeUserID") or [""])[0]
        bili_jct = (qs.get("bili_jct") or [""])[0]
        if not sessdata:
            match = re.search(r"SESSDATA=([^;]+)", set_cookie_header or "")
            sessdata = match.group(1) if match else ""
        if not bili_jct:
            match = re.search(r"bili_jct=([^;]+)", set_cookie_header or "")
            bili_jct = match.group(1) if match else ""
    return {"status": status, "sessdata": sessdata, "dede_userid": dede_userid,
            "bili_jct": bili_jct, "message": POLL_MESSAGES.get(code, "未知状态")}


def save_session(sessdata: str, dede_userid: str = "", bili_jct: str = "") -> bool:
    """原子保存 QR 会话并选择 qr；任一步失败都不提交新认证上下文。"""
    if not isinstance(sessdata, str) or not sessdata:
        return False
    with _switch_lock:
        previous = _read_bytes_or_none(SESSION_COOKIE_FILE)
        current = get_auth_context()
        if not storage.write_json(SESSION_COOKIE_FILE, {
                "SESSDATA": sessdata, "DedeUserID": str(dede_userid or ""),
                "bili_jct": str(bili_jct or "")}, indent=1, mode=0o600):
            return False
        candidate = _write_state_and_commit_locked(
            current, "qr", identifier=str(dede_userid or ""))
        if candidate is None:
            _restore_file(SESSION_COOKIE_FILE, previous)
            return False
        try:
            for export in _qr_export_files():
                export.unlink(missing_ok=True)
        except OSError:
            log.exception("清理旧 QR cookie 导出失败")
        # 旧身份名下的 yt-dlp 凭据副本一并回收（副本与导出文件同为凭据沉积）。
        _purge_cookie_copies_now()
    _reset_identity_data_caches()
    return True


def load_session() -> Optional[dict]:
    value = storage.read_json(SESSION_COOKIE_FILE, default=None)
    return value if isinstance(value, dict) else None


def clear_session() -> None:
    """清 QR 凭据并回退到导入 Cookie 或浏览器来源（兼容旧调用语义）。"""
    global _cj_cache
    with _switch_lock:
        current = get_auth_context()
        old_session = _read_bytes_or_none(SESSION_COOKIE_FILE)
        try:
            SESSION_COOKIE_FILE.unlink(missing_ok=True)
            for export in _qr_export_files():
                export.unlink(missing_ok=True)
            _purge_cookie_copies_now()
        except OSError as exc:
            _restore_file(SESSION_COOKIE_FILE, old_session)
            raise RuntimeError(f"清理扫码凭据失败:{exc}") from exc
        fallback = "cookie_file" if _valid_cookie_file(COOKIE_FILE) else "browser"
        identifier = (_cookie_value_from_text(_read_cookie_file(COOKIE_FILE), "DedeUserID")
                      if fallback == "cookie_file" else "")
        if _write_state_and_commit_locked(current, fallback,
                                          identifier=identifier) is None:
            _restore_file(SESSION_COOKIE_FILE, old_session)
            raise RuntimeError("切换认证来源失败:状态未写入磁盘")
    # 保留显式锁与 reset_data_caches 调用，锁外清 API 域，避免锁序反转。
    with _session_lock:
        _cj_cache = {"cj": None, "ts": 0.0, "context": None}
    import bilibili_api
    bilibili_api.reset_data_caches()


def import_cookies_txt(text: str) -> bool:
    """原子保存用户导入 Cookie 并显式选择 cookie_file。"""
    if not isinstance(text, str) or not _cookie_value_from_text(text, "SESSDATA"):
        return False
    with _switch_lock:
        current = get_auth_context()
        previous = _read_bytes_or_none(COOKIE_FILE)
        if not _atomic_write_text(COOKIE_FILE, text, mode=0o600):
            return False
        identifier = _cookie_value_from_text(text, "DedeUserID")
        if _write_state_and_commit_locked(current, "cookie_file",
                                          identifier=identifier) is None:
            _restore_file(COOKIE_FILE, previous)
            return False
    _reset_identity_data_caches()
    return True


def select_browser() -> bool:
    """显式选择浏览器 Cookie；即使 COOKIE_FILE 存在也不会被它抢占。"""
    with _switch_lock:
        current = get_auth_context()
        if _write_state_and_commit_locked(current, "browser") is None:
            return False
    _reset_identity_data_caches()
    return True


def logout() -> bool:
    """删除 QR/导入/QR 导出/yt-dlp 凭据副本并持久化选择 none。"""
    paths = (SESSION_COOKIE_FILE, COOKIE_FILE, *_qr_export_files())
    with _switch_lock:
        current = get_auth_context()
        previous = {path: _read_bytes_or_none(path) for path in paths}
        try:
            for path in paths:
                path.unlink(missing_ok=True)
            _purge_cookie_copies_now()
        except OSError:
            for path, payload in previous.items():
                _restore_file(path, payload)
            log.exception("删除登录凭据失败")
            return False
        if _write_state_and_commit_locked(current, "none") is None:
            for path, payload in previous.items():
                _restore_file(path, payload)
            return False
    _reset_identity_data_caches()
    return True


def write_cookies_txt(sessdata: str, dede_userid: str = "", bili_jct: str = "",
                      target: Optional[Path] = None,
                      return_bytes: bool = False):
    """把 QR 凭据导出成 Netscape 文本。

    target 给定时写入该文件（0600）；return_bytes=True 时不落盘、返回字节串
    （get_ytdlp_cookie_arg 用它把内容写进一次性副本），两者不同时使用。"""
    lines = [
        "# Netscape HTTP Cookie File",
        "# https://curl.se/docs/http-cookies.html",
        ".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\t" + sessdata,
    ]
    if dede_userid:
        lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t0\tDedeUserID\t{dede_userid}")
    if bili_jct:
        lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\t{bili_jct}")
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    if return_bytes:
        return payload
    if not _atomic_write_text(target or _qr_cookie_file(), payload.decode("utf-8"),
                              mode=0o600):
        raise RuntimeError("QR Cookie 导出失败")
    return None


def get_ytdlp_cookie_arg(context: Optional[dict] = None) -> dict:
    """按显式 source 返回 yt-dlp 选项；不会按文件存在顺序猜来源。

    TECH-07：返回的 cookiefile 永远是一次性 0600 临时副本，绝不把 QR 导出
    文件或用户导入的 cookies.txt 原件交给 yt-dlp——其 close() 会对
    cookiefile 做非原子回写（并发实例互踩、登出后旧 SESSDATA 写回磁盘）。
    每次调用返回独立副本，副本按 _COOKIE_COPY_PREFIX 登记，由
    save_session/logout/clear_session、调用时超龄回收与启动清理三方收敛。
    """
    # 顺带回收超龄副本：登记表有界，不随长时间运行无限增长。
    _prune_cookie_copies()
    context = dict(context) if isinstance(context, dict) else get_auth_context()
    source = context.get("source")
    if source == "qr":
        # 2026-11-23 审查(遗留项 20):按调用方上下文导出,不再无视 context。
        # 原实现把「当前」session 每次重写进共享固定路径:并发 yt-dlp 初始化
        # 跨身份互写;重登后旧任务的下一次初始化还会拿到新账号的 Cookie。
        # 上下文失效(登出/重登/换代)→ 匿名返回,与 get_cookiejar 对 stale
        # 上下文返回 None 同一语义;当前上下文 → 导出一次性副本(不再落到
        # qr-cookies-<inc>-<gen>.txt,那会被 yt-dlp 回写并与下次调用互踩)。
        if not _context_is_current_without_relock(context):
            return {}
        session = load_session()
        if not _valid_session(session):
            return {}
        target = _make_cookie_copy(
            SESSION_COOKIE_FILE,
            payload=write_cookies_txt(
                session["SESSDATA"], session.get("DedeUserID", ""),
                session.get("bili_jct", ""), return_bytes=True))
        if target is None:
            return {}
        if not _context_is_current_without_relock(context):
            # 导出与返回的间隙发生切换:宁可匿名,也不把旧上下文名下的
            # 新身份 Cookie 交出去。副本由登记表与身份切换清理收敛。
            return {}
        return {"cookiefile": str(target)}
    if source == "cookie_file":
        # 用户导入的 cookies.txt 原件只读:yt-dlp 退出时会把内存 cookie
        # (可能掺入响应里的新 Set-Cookie)非原子写回 cookiefile,原文件
        # 一旦被交出去就不再可信。这里返回独立副本,原文件保持只读。
        if not _valid_cookie_file(COOKIE_FILE):
            return {}
        target = _make_cookie_copy(COOKIE_FILE)
        return {"cookiefile": str(target)} if target is not None else {}
    if source == "browser":
        # 多 profile:把解析到的 profile 一起带上。
        # 不带 profile 时 yt-dlp 只读「Cookies 库 mtime 最新」的那个 profile,
        # 可能和界面显示登录态的那个不是同一个(本机 Edge 有 Default 与
        # Profile 2,B 站登录态只在 Profile 2)。带上之后,解析/下载用的是
        # 同一个 profile,不会出现「界面已登录、下载却是未登录 Cookie」。
        profile = browser_cookies.resolved_profile(BROWSER_COOKIE_SOURCE)
        if profile:
            return {"cookiesfrombrowser": (BROWSER_COOKIE_SOURCE, profile)}
        return {"cookiesfrombrowser": (BROWSER_COOKIE_SOURCE,)}
    return {}


def _upgrade_account_context(context: dict, identifier) -> bool:
    fingerprint = _account_fingerprint(identifier)
    if not fingerprint:
        return False
    if (context.get("authenticated") is True
            and context.get("fingerprint") == fingerprint
            and is_auth_context_current(context)):
        return True
    with _switch_lock:
        with _session_lock:
            live = _get_auth_context_locked()
            if not _same_context(live, context):
                return False
            candidate = _make_context(
                live["source"], int(live["generation"]) + 1,
                incarnation=live["incarnation"], identifier=identifier)
            if not storage.write_json(_auth_state_file(), candidate, indent=1,
                                      mode=0o600):
                log.error("认证账号 fingerprint 升级未能持久化")
                return False
            global _cj_cache
            _auth_state_cache.update(path=_auth_state_file(), context=candidate)
            _cj_cache = {"cj": None, "ts": 0.0, "context": None}
    _reset_identity_data_caches()
    return True


def get_cookiejar(context: Optional[dict] = None):
    """返回绑定当前 (fingerprint,incarnation,generation) 的 cookiejar。"""
    context = dict(context) if isinstance(context, dict) else get_auth_context()
    jar = None
    dede_userid = ""
    with _session_lock:
        if not _is_auth_context_current_locked(context):
            return None
        if (_cj_cache["cj"] is not None
                and _same_context(_cj_cache.get("context"), context)
                and time.time() - _cj_cache["ts"] < 300):
            return _cj_cache["cj"]
        source = context.get("source")
        if source == "browser":
            # 浏览器来源单独走:多 profile 感知在 browser_cookies 里。
            # 不能在这里调 get_ytdlp_cookie_arg——它会再触发一次 profile 探测。
            try:
                jar, _profile = browser_cookies.extract_cookies(BROWSER_COOKIE_SOURCE)
            except Exception:
                jar = None
        else:
            cookie_arg = get_ytdlp_cookie_arg(context)
            if "cookiefile" in cookie_arg:
                try:
                    import http.cookiejar
                    jar = http.cookiejar.MozillaCookieJar(cookie_arg["cookiefile"])
                    jar.load(ignore_discard=True, ignore_expires=True)
                except Exception:
                    jar = None
        if jar is not None and _is_auth_context_current_locked(context):
            _cj_cache.update(cj=jar, ts=time.time(), context=dict(context))
            dede_userid = _cookiejar_value(jar, "DedeUserID")
    if dede_userid:
        _upgrade_account_context(context, dede_userid)
    return jar


def _public_context_fields(context: dict) -> dict:
    authenticated = bool(context.get("authenticated"))
    return {
        "auth_source": context.get("source", "none"),
        "account_fingerprint": context.get("fingerprint", "") if authenticated else "",
        "auth_incarnation": str(context.get("incarnation") or ""),
        "auth_generation": int(context.get("generation", 0) or 0),
        "authenticated": authenticated,
    }


def get_login_status() -> dict:
    """调用 nav 获取登录信息；仅返回非敏感身份元数据。"""
    context, cookies = get_auth_snapshot()
    if cookies is None:
        return {"logged_in": False, **_public_context_fields(context)}
    try:
        resp = governed_get(
            requests.get, NAV_API, kind="auth", cookies=cookies,
            headers={"User-Agent": BROWSER_HEADERS["User-Agent"]}, timeout=10)
        payload = resp.json()
        governor.note_api_code(payload.get("code"), endpoint=NAV_API)
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        logged_in = bool(data.get("isLogin", False))
        mid = data.get("mid") if logged_in else None
        if mid:
            upgraded = _upgrade_account_context(context, mid)
            live = get_auth_context()
            if (not upgraded
                    or live.get("fingerprint") != _account_fingerprint(mid)):
                raise AuthContextChangedError("登录状态已变化，请重试")
            context = live
        elif not is_auth_context_current(context):
            raise AuthContextChangedError("登录状态已变化，请重试")
        return {
            "logged_in": logged_in,
            "uname": data.get("uname", ""),
            # 头像:nav 自带,给账号卡展示(2026-11-18 用户要求)
            "face": (data.get("face") or "").replace("http:", "https:"),
            "vip": data.get("vipStatus", 0) == 1,
            "vip_type": data.get("vipType", 0),
            **_public_context_fields(context),
        }
    except (UpstreamRateLimitError, AuthContextChangedError):
        raise
    except Exception as exc:
        live = get_auth_context()
        return {"logged_in": False, "error": str(exc),
                **_public_context_fields(live)}
