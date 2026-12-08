"""Flask 路由层。薄,业务委托给 bilibili_auth / downloader。"""
import functools
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import platform
import re
import shutil
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Optional
from urllib.parse import urlsplit

# 必须早于任何会读取/迁移 data 状态的模块。否则第二实例即使最终因端口冲突
# 退出，也可能已经把第一实例的活跃任务改写为 interrupted。
from instance_lock import AlreadyRunningError, acquire_instance_lock

try:
    acquire_instance_lock()
except AlreadyRunningError as exc:
    raise SystemExit(f"启动失败：{exc}") from exc

from flask import (Flask, request, jsonify, redirect, render_template, Response,
                   make_response, send_file, stream_with_context)
from werkzeug.exceptions import HTTPException

import qrcode

# config 与日志要先于业务模块就位:业务模块在 import 期就会读/迁移运行时
# 状态(taskstore 的 _load_persisted 在 import 时执行),一旦那里抛出
# 「状态文件超出安全加载边界」,我们要能把错误写进 app.log 并给用户一条
# 能照做的提示,而不是裸崩在一条 traceback 上。
import config  # DOWNLOAD_DIR 运行时可变,用 config.DOWNLOAD_DIR 实时读
from config import PORT, BROWSER_COOKIE_SOURCE
import storage
from request_governor import UpstreamError, UpstreamRateLimitError, governor

# 日志:控制台 + 有界轮转文件，避免无人值守运行时 app.log 无限增长。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        RotatingFileHandler(
            config.DATA_DIR / "app.log", maxBytes=5 * 1024 * 1024,
            backupCount=3, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("bd.app")
_diag_log = logging.getLogger("bd.client")   # 播放器诊断埋点,独立 logger 便于过滤


def _startup_data_error_message(exc: Exception) -> str:
    """把「状态文件起不来」翻译成一条用户能照做的中文提示。

    事实:taskstore 在 import 期加载 tasks.json,超出安全上限时抛
    TaskStoreLoadError(原文件保持不动,绝不截断)。此前 app.py 与 desktop.py
    都不捕获,打包版直接崩在启动且没有任何提示——用户只看到「应用闪退」。
    """
    tasks_file = config.DATA_DIR / "tasks.json"
    return (
        f"{storage.STARTUP_DATA_ERROR_MARKER} {exc}\n"
        f"  文件位置:{tasks_file}\n"
        "  原文件未被修改,应用不会替你删它。\n"
        "  处理办法:先把该文件复制一份留底(改名也行,例如 tasks.json.bak),\n"
        "  再把超出容量的历史清理掉或整个移走,重新启动应用即可。\n"
        "  历史下载记录不会丢——备份就在上面那个路径里。"
    )


# 业务模块的 import 期会触碰运行时状态(taskstore._load_persisted 在
# import 时执行)。这里把「状态文件无法加载」这一种失败翻译成带标记的
# SystemExit:desktop.py 靠标记把它与「已有另一个实例在跑」区分开——
# 两者都是 SystemExit,类型上分不开。
try:
    import auto_refresh
    import pagecache
    import parsing
    import online
    import up_list
    import bilibili_auth as auth
    import bilibili_api as bapi
    import downloader
    import taskstore
    import cleanup
except Exception as exc:  # noqa: BLE001 - 只翻译一种已知失败,其余原样上抛
    if type(exc).__name__ != "TaskStoreLoadError":
        raise
    message = _startup_data_error_message(exc)
    log.critical("%s", message)
    print(message, file=sys.stderr)
    raise SystemExit(message) from exc

# 访问日志脱敏:扫码轮询 ?key= 与二维码图片 ?url=…qrcode_key= 会把「可换取
# 会话的密钥」原样写进 app.log(2026-11-23 审查);/online/stream/<token> 的
# 内存 token 也同理。werkzeug 访问日志统一在此过滤后,敏感值不再落盘。
# 查询串在日志里可能是原始或 URL 编码形态(?qrcode_key= / %3Fqrcode_key%3D),
# 两种都拦;值的边界是裸 &、%26、空白或引号。
_LOG_SECRET_QUERY = re.compile(
    r"((?:[?&]|%3[fF])(?:key|qrcode_key|sessdata|bili_jct|csrf|token)"
    r"(?:=|%3[dD]))([^&\s\"]*?)(?=&|%26|[\s\"]|$)",
    re.IGNORECASE)
_LOG_STREAM_TOKEN = re.compile(r"(online/stream/)[A-Za-z0-9_-]+")


def _redact_log_secrets(message: str) -> str:
    message = _LOG_SECRET_QUERY.sub(r"\g<1><redacted>", message)
    message = _LOG_STREAM_TOKEN.sub(r"\g<1><redacted>", message)
    return message


class _SecretRedactFilter(logging.Filter):
    def filter(self, record):
        try:
            formatted = record.getMessage()
        except Exception:
            return True
        redacted = _redact_log_secrets(formatted)
        if redacted != formatted:
            record.msg = redacted
            record.args = None
        return True


logging.getLogger("werkzeug").addFilter(_SecretRedactFilter())

# 打包后 templates/ 与 static/ 由 PyInstaller --add-data 注入 bundle。
# Flask 默认按 __file__ 推 root_path,冻结态下 __file__ 落在 bundle 根,
# 恰好能用——但 onefile(临时解压目录)与 onedir(bundle/_internal)的落点
# 不同,这里显式指死更稳(2026-11-22 打包地基)。
if getattr(sys, "frozen", False):
    _bundle_root = getattr(sys, "_MEIPASS",
                           os.path.dirname(os.path.abspath(__file__)))
    app = Flask(__name__,
                template_folder=os.path.join(_bundle_root, "templates"),
                static_folder=os.path.join(_bundle_root, "static"))
else:
    app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

# 服务器模式经反向代理(TLS 在代理层终止)访问时,后端看到的请求是 http,而
# 浏览器发出的 Origin/Referer 是 https → 守卫一律判 origin_mismatch:首页能
# 打开,第一个 API 请求就 403(2026-12-07 审查)。只在显式开启 BD_TRUST_PROXY
# 时信任 X-Forwarded-Proto / X-Forwarded-Host;桌面默认关闭,守卫语义不变
# (validate_server_mode() 保证它不会与回环监听同时出现)。
def trusted_proxy_wsgi(wsgi_app, enabled=None):
    """按需给 WSGI 应用套 ProxyFix;未开启时原样返回(桌面默认)。

    只信任 X-Forwarded-Proto / X-Forwarded-Host 各一跳,不信任
    X-Forwarded-For:应用不按来源 IP 做任何判定,多信一个头只会让日志里的
    客户端地址变成可伪造的值。``enabled`` 显式传值时以它为准——测试对
    同一个 wsgi_app 开/关各包一次即可对比守卫行为,不必重新 import app。
    """
    if enabled is None:
        enabled = config.TRUST_PROXY
    if not enabled:
        return wsgi_app
    from werkzeug.middleware.proxy_fix import ProxyFix

    # x_for 必须显式写 0:werkzeug 默认 x_for=1,不写就等于顺手信了
    # X-Forwarded-For(2026-12-07 测试实测)。
    return ProxyFix(wsgi_app, x_for=0, x_proto=1, x_host=1)


app.wsgi_app = trusted_proxy_wsgi(app.wsgi_app)

_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_URL_LENGTH = 8192
_MAX_TEXT_LENGTH = 256
_MAX_BATCH_ITEMS = parsing.MAX_PLAYLIST_ITEMS
_MAX_COOKIE_BYTES = 1024 * 1024
# 批量关注状态查询的 mids 串长度上限:200 个 UP × (20 位数字 + 逗号) ≈ 4200
_MAX_MIDS_TEXT = 4608
_MAX_SSE_CONNECTIONS = 16
_sse_slots = threading.BoundedSemaphore(_MAX_SSE_CONNECTIONS)
_manual_check_lock = threading.Lock()
_manual_check_thread: Optional[threading.Thread] = None


class ApiError(ValueError):
    """可安全回显的 API 输入/状态错误。"""

    def __init__(self, status: int, code: str, message: str, *, field: str = None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.field = field


def _json_error(message: str, status: int, code: str, *, field: str = None,
                **extra):
    body = {"ok": False, "error": str(message), "code": str(code), **extra}
    if field:
        body["field"] = field
    response = jsonify(body)
    response.status_code = int(status)
    return response


def _json_object() -> dict:
    """严格读取 JSON object；不再把空 body、坏 JSON、数组根混成 ``{}``。"""
    if not request.is_json:
        raise ApiError(400, "invalid_json", "请求体必须是 JSON 对象")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_json", "请求体必须是 JSON 对象")
    return body


def _string(value, field: str, *, required: bool = False,
            max_length: int = _MAX_TEXT_LENGTH, strip: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ApiError(400, "invalid_field", f"{field} 必须是字符串", field=field)
    result = value.strip() if strip else value
    if required and not result:
        raise ApiError(400, "missing_field", f"缺少 {field}", field=field)
    if len(result) > max_length:
        raise ApiError(400, "field_too_long",
                       f"{field} 长度不能超过 {max_length}", field=field)
    return result


def _integer(value, field: str, *, default=None, minimum=None, maximum=None) -> int:
    if value is None or value == "":
        if default is None:
            raise ApiError(400, "missing_field", f"缺少 {field}", field=field)
        value = default
    if isinstance(value, bool):
        raise ApiError(400, "invalid_field", f"{field} 必须是整数", field=field)
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        result = int(value.strip())
    else:
        raise ApiError(400, "invalid_field", f"{field} 必须是整数", field=field)
    if minimum is not None and result < minimum:
        raise ApiError(400, "invalid_field", f"{field} 不能小于 {minimum}", field=field)
    if maximum is not None and result > maximum:
        raise ApiError(400, "invalid_field", f"{field} 不能大于 {maximum}", field=field)
    return result


def _number(value, field: str, *, default=None, minimum=None, maximum=None):
    """读取有限数值；整数保持 int，小数保持 float。"""
    if value is None or value == "":
        if default is None:
            raise ApiError(400, "missing_field", f"缺少 {field}", field=field)
        value = default
    if isinstance(value, bool):
        raise ApiError(400, "invalid_field", f"{field} 必须是有限数值", field=field)
    if isinstance(value, int):
        result = value
    elif isinstance(value, float):
        result = value
    elif isinstance(value, str):
        token = value.strip()
        try:
            result = int(token) if re.fullmatch(r"[+-]?\d+", token) else float(token)
        except (TypeError, ValueError, OverflowError):
            # 校验型转换:解析失败即无效输入,无需保留原始异常链
            raise ApiError(
                400, "invalid_field", f"{field} 必须是有限数值",
                field=field) from None
    else:
        raise ApiError(400, "invalid_field", f"{field} 必须是有限数值", field=field)
    if isinstance(result, float) and not math.isfinite(result):
        raise ApiError(400, "invalid_field", f"{field} 必须是有限数值", field=field)
    if minimum is not None and result < minimum:
        raise ApiError(400, "invalid_field", f"{field} 不能小于 {minimum}", field=field)
    if maximum is not None and result > maximum:
        raise ApiError(400, "invalid_field", f"{field} 不能大于 {maximum}", field=field)
    return result


def _boolean(value, field: str, *, default=None) -> bool:
    if value is None:
        if default is None:
            raise ApiError(400, "missing_field", f"缺少 {field}", field=field)
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1"):
            return True
        if token in ("false", "0"):
            return False
    raise ApiError(400, "invalid_field",
                   f"{field} 必须是 true、false、1 或 0", field=field)


def _string_list(value, field: str, *, max_items: int = _MAX_BATCH_ITEMS,
                 item_max_length: int = _MAX_TEXT_LENGTH) -> list[str]:
    if not isinstance(value, list):
        raise ApiError(400, "invalid_field", f"{field} 必须是数组", field=field)
    if len(value) > max_items:
        raise ApiError(400, "too_many_items",
                       f"{field} 最多允许 {max_items} 项", field=field)
    return [_string(item, f"{field}[{index}]", required=True,
                    max_length=item_max_length)
            for index, item in enumerate(value)]


def _request_auth_context():
    """生产请求绑定账号快照；测试维持既有零参数 monkeypatch 契约。"""
    if app.testing:
        return None
    context, _cookiejar = auth.get_auth_snapshot()
    return context


def _account_call(func, *args, context=None, **kwargs):
    if context is None:
        return func(*args, **kwargs)
    return func(*args, context=context, **kwargs)


def _host_allowed(host: str) -> bool:
    """回环三名永远放行;之外只放行 BD_TRUSTED_HOSTS 显式白名单成员。

    白名单由 config 解析期归一化(IP 压缩、主机名小写),这里只做字符串
    比对;桌面默认白名单为空,行为与纯本机模式完全一致。
    """
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return host in config.TRUSTED_HOSTS


def _supplied_access_token():
    """从请求里取访问口令:Authorization: Bearer 头或 bd_access cookie。"""
    header = request.headers.get("Authorization", "")
    if header[:7].lower() == "bearer ":
        candidate = header[7:].strip()
        if candidate:
            return candidate
    return request.cookies.get("bd_access", "") or None


def _access_denied_response():
    """401:API 回 JSON;页面回极简 HTML,引导用 ?token= 换 cookie。"""
    if request.path.startswith("/api/"):
        return _json_error("需要访问口令", 401, "access_token_required")
    return Response(
        '<!doctype html><html lang="zh"><meta charset="utf-8">'
        "<title>需要访问口令</title>"
        "<p>本应用开启了访问口令。请在网址后加 <code>?token=你的口令</code> "
        "打开一次，浏览器会记住登录；或让客户端在请求头带 "
        "<code>Authorization: Bearer 口令</code>。</p>",
        status=401, content_type="text/html; charset=utf-8")


def _allowed_authority(authority: str):
    """严格解析 Host/URL authority，host 必须是回环三名或可信白名单成员。

    不用 ``startswith('localhost')``，避免 localhost.evil、userinfo、路径和
    非法端口绕过；IPv6 必须使用方括号形式。返回规范化 host 与可选端口。
    白名单来自 BD_TRUSTED_HOSTS(服务器模式，Docker/NAS 远程访问用);
    桌面默认白名单为空，判定结果与原来的纯回环一致。
    """
    raw = str(authority or "")
    if not raw or raw != raw.strip():
        return None
    if any(ch.isspace() for ch in raw) or any(ch in raw for ch in "/\\?#"):
        return None
    try:
        parsed = urlsplit("//" + raw, allow_fragments=False)
        if (not parsed.netloc or parsed.path or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None):
            return None
        host = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if not host:
        return None

    # urlsplit 会把少数不完整的 ``host:`` 当作“没有端口”，这里补上语法约束。
    if raw.startswith("["):
        close = raw.find("]")
        if close < 0:
            return None
        tail = raw[close + 1:]
        if tail and (not tail.startswith(":") or not tail[1:].isdigit()):
            return None
    else:
        if raw.count(":") > 1:  # 未加 [] 的 IPv6
            return None
        if ":" in raw and not raw.rsplit(":", 1)[1].isdigit():
            return None
    if port is not None and not 1 <= port <= 65535:
        return None

    host_lower = host.lower()
    if host_lower == "localhost":
        normalized = "localhost"
    else:
        try:
            address = ipaddress.ip_address(host_lower)
        except ValueError:
            normalized = host_lower  # 主机名:仅当命中白名单时放行
        else:
            normalized = address.compressed
    if not _host_allowed(normalized):
        return None
    return normalized, port


def _origin_key(value: str, *, allow_path: bool = False):
    """把 Origin/Referer 归一为 (scheme, host, effective_port)。"""
    original = str(value or "")
    raw = original.strip()
    if not raw or raw != original:
        return None
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not parsed.netloc:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if not allow_path and (parsed.path not in ("", "/")
                               or parsed.query or parsed.fragment):
            return None
        authority = _allowed_authority(parsed.netloc)
    except (TypeError, ValueError):
        return None
    if authority is None:
        return None
    host, port = authority
    return scheme, host, port or _DEFAULT_PORTS[scheme]


def _request_origin_key():
    scheme = str(request.scheme or "").lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    authority = _allowed_authority(request.headers.get("Host", ""))
    if authority is None:
        return None
    host, port = authority
    return scheme, host, port or _DEFAULT_PORTS[scheme]


@app.before_request
def local_request_guard():
    """阻断 DNS rebinding 与跨站页面调用，并执行访问口令校验。

    Host 必须是回环三名或 BD_TRUSTED_HOSTS 白名单成员(服务器模式);
    浏览器来源头存在时必须严格同源。三类来源头都缺失仍允许(兼容
    test_client、curl 和本机脚本)，但设置了 BD_ACCESS_TOKEN 后仍须持口令:
    Authorization: Bearer 头或 bd_access cookie，GET / 可用 ?token= 换取。
    """
    expected = _request_origin_key()
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if expected is None:
        return _json_error("仅允许本机访问", 403, "local_only")
    if fetch_site is not None and fetch_site.strip().lower() not in ("same-origin", "none"):
        return _json_error("拒绝跨站请求", 403, "cross_site_request")

    origin = request.headers.get("Origin")
    if origin is not None and _origin_key(origin) != expected:
        return _json_error("请求来源与本机服务不同源", 403, "origin_mismatch")
    referer = request.headers.get("Referer")
    if referer is not None and _origin_key(referer, allow_path=True) != expected:
        return _json_error("请求来源与本机服务不同源", 403, "origin_mismatch")

    if config.ACCESS_TOKEN:
        supplied = _supplied_access_token()
        valid = bool(supplied) and hmac.compare_digest(
            supplied.encode("utf-8"), config.ACCESS_TOKEN.encode("utf-8"))
        if not valid:
            # GET / 允许用 ?token= 一次性换取 HttpOnly cookie(书签可用);
            # 其余路径不收查询串口令，避免口令进日志与 Referer。
            query_token = request.args.get("token", "") if (
                request.method == "GET" and request.path == "/") else ""
            if query_token and hmac.compare_digest(
                    query_token.encode("utf-8"),
                    config.ACCESS_TOKEN.encode("utf-8")):
                resp = redirect("/")
                # 经 TLS 反向代理访问时补 Secure(只走 https 回传);
                # 纯 http 的局域网直连不带,否则 cookie 发不出去、永远 401。
                resp.set_cookie("bd_access", config.ACCESS_TOKEN,
                                max_age=365 * 86400, httponly=True,
                                samesite="Lax", path="/",
                                secure=request.is_secure)
                return resp
            return _access_denied_response()
    return None


def _capacity_error(exc, code: str):
    return _json_error(
        str(exc), 409, code,
        capacity=getattr(exc, "capacity", ""),
        limit=getattr(exc, "limit", 0),
        current=getattr(exc, "current", 0),
        requested=getattr(exc, "requested", 0),
    )


def api_errors(f):
    """统一异常出口：输入/认证竞态/上游风控均使用稳定 JSON code。"""
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        try:
            return f(*args, **kwargs)
        except ApiError as exc:
            return _json_error(exc.message, exc.status, exc.code, field=exc.field)
        except taskstore.TaskCapacityError as exc:
            return _capacity_error(exc, "task_capacity_exceeded")
        except up_list.UpListCapacityError as exc:
            return _capacity_error(exc, "up_list_capacity_exceeded")
        except auth.AuthContextChangedError as exc:
            return _json_error(str(exc), 409, "auth_context_changed")
        except bapi.PagedFetchTruncatedError as exc:
            # 翻页预算用尽而仍有下一页(PROD-03):不再是静默截断,也不再折叠成
            # 500「服务器处理失败」。合集/收藏详情页遇到超大列表时如实说明
            # 「读到哪、上限多少、没有返回不完整列表」。
            # `/api/collection/add` 会先捕获并换成更具体的 collection_page_limit。
            log.warning("路由 %s 分页超过预算:%s", f.__name__, exc)
            return _json_error(f"{exc}；本次未返回不完整的列表", 400,
                               "page_limit_exceeded")
        except bapi.NotLoggedInError as exc:
            # 未登录/凭据缺失是预期态:回 401 让前端提示「请先登录」,
            # 不能与真正的未知异常一起折叠成 500 + log.exception 噪音。
            return _json_error(str(exc), 401, "auth_required")
        except UpstreamRateLimitError as exc:
            seconds = float(exc.retry_after or 0.0)
            if not math.isfinite(seconds) or seconds <= 0:
                seconds = 1.0
            retry_after = max(1, math.ceil(seconds))
            log.warning("路由 %s 遇到 B 站风控 status=%s retry_after=%ss",
                        f.__name__, exc.status_code, retry_after)
            response = _json_error(str(exc), 429, "upstream_rate_limited",
                                   retry_after=retry_after)
            response.headers["Retry-After"] = str(retry_after)
            return response
        except online.VideoUnavailableError as exc:
            # 视频本身不可播(已删除/地区限制)是预期态:回 404 + 可回显文案,不与
            # 未知异常一起折叠成 500 + log.exception 噪音。
            return _json_error(str(exc), 404, "video_unavailable")
        except parsing.ParseBusyError as exc:
            # 解析闸门排队超时(TECH-06):什么都没开始做,只是没排上队。
            # 回 429 + 稳定 code,前端据此显示「解析请求过多,请稍后」。
            log.warning("路由 %s 解析排队超时", f.__name__)
            response = _json_error(str(exc), 429, "parse_busy")
            response.headers["Retry-After"] = "5"
            return response
        except UpstreamError as exc:
            # 上游业务错误(「对方把你拉黑了」)/ 网络不通 / 链接解析不出内容:
            # 都是预期内的失败,原文可以直接给用户看,不甩 500 + traceback。
            # 以前它们是裸 RuntimeError,落进下面的兜底分支,前端只能显示
            # 「服务器处理失败,请查看应用日志」,B 站的原话丢了(2026-12-07 审查)。
            log.warning("路由 %s 上游/解析失败:%s", f.__name__, str(exc)[:200])
            return _json_error(str(exc)[:300], 502, "upstream_error")
        except Exception:
            log.exception("路由 %s 异常", f.__name__)
            return _json_error("服务器处理失败，请查看应用日志", 500,
                               "internal_error")
    return wrapper


@app.errorhandler(ApiError)
def handle_api_error(exc):
    return _json_error(exc.message, exc.status, exc.code, field=exc.field)


@app.errorhandler(taskstore.TaskCapacityError)
def handle_task_capacity_error(exc):
    return _capacity_error(exc, "task_capacity_exceeded")


@app.errorhandler(up_list.UpListCapacityError)
def handle_up_list_capacity_error(exc):
    return _capacity_error(exc, "up_list_capacity_exceeded")


@app.errorhandler(auth.AuthContextChangedError)
def handle_auth_context_changed(exc):
    return _json_error(str(exc), 409, "auth_context_changed")


@app.errorhandler(HTTPException)
def handle_http_error(exc):
    if not request.path.startswith("/api/"):
        return exc
    codes = {400: "bad_request", 404: "not_found", 405: "method_not_allowed",
             413: "payload_too_large"}
    message = "请求体过大" if exc.code == 413 else (exc.description or exc.name)
    return _json_error(message, exc.code or 500,
                       codes.get(exc.code, "http_error"))


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if request.path.startswith("/api/"):
        log.exception("未捕获的 API 异常", exc_info=exc)
        return _json_error("服务器处理失败，请查看应用日志", 500,
                           "internal_error")
    log.exception("页面请求异常", exc_info=exc)
    return "Internal Server Error", 500


@app.after_request
def disable_api_caching(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


@app.route("/")
def index():
    # 首页必须每次重新渲染:模板改动(结构/类名/资源版本号)要立刻生效。
    # 原来没有任何缓存头,浏览器按启发式缓存直接复用旧文档,新模板与新的
    # ?v= 资源版本都对不上,表现为「改了没反应」。
    response = make_response(render_template("index.html"))
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------- 登录 ----------
@app.route("/api/login/status")
@api_errors
def login_status():
    return jsonify(auth.get_login_status())


@app.route("/api/login/qrcode")
@api_errors
def login_qrcode():
    return jsonify({"ok": True, **auth.qrcode_generate()})


@app.route("/api/governor/status")
def governor_status():
    """只暴露请求治理器的非敏感运行指标，便于判断是否仍在冷却。"""
    snapshot = governor.snapshot()
    response = jsonify({
        "ok": True,
        "cooldown_until": snapshot.cooldown_until,
        "cooldown_seconds": snapshot.cooldown_seconds,
        "in_flight": snapshot.in_flight,
        "total_requests": snapshot.total_requests,
        "rate_limit_events": snapshot.rate_limit_events,
        "last_status": snapshot.last_status,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/auto-refresh/status")
def auto_refresh_status():
    """只读生命周期状态；不会触发 B 站请求或排队新一轮检查。"""
    return jsonify({"ok": True, **auto_refresh.get_status()})


@app.route("/api/login/qrcode-image")
@api_errors
def login_qrcode_image():
    """使用 generate 返回的同一 URL 画码，并限制为 B 站自己的域名。

    白名单不能写死单个域名:上游 2026-11 把扫码地址换成了
    account.bilibili.com(此前是 passport.bilibili.com),写死旧域名会让
    图片接口直接 400,登录框里就是一张裂图(2026-11-22 用户报障)。
    规则放宽到「bilibili.com 及其子域」:既扛得住上游换域名,又仍然挡住
    evil.com 这类钓鱼域名——扫码二维码只该指向 B 站自己。
    """
    url = _string(request.args.get("url"), "url", required=True,
                  max_length=_MAX_URL_LENGTH)
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        valid = (parsed.scheme == "https"
                 and (host == "bilibili.com" or host.endswith(".bilibili.com"))
                 and parsed.username is None and parsed.password is None
                 and parsed.port in (None, 443))
    except ValueError:
        valid = False
    if not valid:
        raise ApiError(400, "invalid_url", "缺少/非法 url", field="url")
    try:
        img = qrcode.make(url)
    except Exception as exc:
        # 合法域名但超出二维码编码容量(qrcode 库抛 ValueError):是请求问题,
        # 必须回 400,不能落进兜底 500 还记一条异常日志。
        raise ApiError(400, "invalid_url",
                       "url 过长，无法编码为二维码", field="url") from exc
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return Response(buf.getvalue(), mimetype="image/png")


@app.route("/api/login/qrcode/poll")
@api_errors
def login_qrcode_poll():
    key = _string(request.args.get("key"), "key", required=True, max_length=512)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ApiError(400, "invalid_field", "二维码 key 格式无效", field="key")
    result = auth.qrcode_poll(key)
    status = str(result.get("status") or "unknown")
    message = str(result.get("message") or "未知状态")
    if status == "success":
        sessdata = result.get("sessdata")
        if not sessdata:
            raise ApiError(502, "invalid_upstream_response",
                           "扫码成功但上游未返回登录凭据")
        if not auth.save_session(sessdata, result.get("dede_userid", ""),
                                 result.get("bili_jct", "")):
            raise ApiError(500, "credential_persist_failed",
                           "登录凭据保存失败，请检查磁盘后重试")
    # 只白名单输出状态；SESSDATA / DedeUserID / bili_jct 永不进入 HTTP 响应。
    return jsonify({"status": status, "message": message})


@app.route("/api/login/use-browser", methods=["POST"])
@api_errors
def login_use_browser():
    if not auth.select_browser():
        raise ApiError(500, "auth_persist_failed", "切换浏览器登录态失败")
    return jsonify({"ok": True, "mode": BROWSER_COOKIE_SOURCE})


@app.route("/api/login/cookie-txt", methods=["POST"])
@api_errors
def login_cookie_txt():
    content_length = request.content_length
    if content_length is not None and content_length > _MAX_COOKIE_BYTES:
        raise ApiError(413, "payload_too_large", "cookies.txt 不能超过 1 MiB")
    text = request.get_data(as_text=True)
    if len(text.encode("utf-8")) > _MAX_COOKIE_BYTES:
        raise ApiError(413, "payload_too_large", "cookies.txt 不能超过 1 MiB")
    if "SESSDATA" not in text:
        raise ApiError(400, "missing_cookie", "未找到 SESSDATA", field="SESSDATA")
    if not auth.import_cookies_txt(text):
        raise ApiError(500, "credential_persist_failed", "Cookie 导入失败，凭据未写入")
    return jsonify({"ok": True})


@app.route("/api/login/logout", methods=["POST"])
@api_errors
def login_logout():
    if not auth.logout():
        raise ApiError(500, "credential_persist_failed", "退出失败，登录状态未完整清理")
    # 解析缓存按「认证上下文 + URL」分命名空间,登出后旧上下文的条目
    # 不会再被命中(键变了);这里显式清掉,不给过期结果留内存。
    parsing.cache_clear()
    return jsonify({"ok": True})


# ---------- 下载目录磁盘空间(PROD-12) ----------
#
# 展示(设置 / 下载页页头)与创建任务前的预检共用同一份探测。短缓存 8 秒
# 足够覆盖「打开抽屉 + 进下载页」这种连查,又不会让空间数字明显过期。
# 预检走 max_age=0 现场重读:拒绝任务必须基于当下的事实。
_MB = 1024 * 1024
_DISK_SPACE_CACHE_SECONDS = 8.0
_disk_space_lock = threading.Lock()
_disk_space_cache = {"key": "", "at": 0.0, "usage": None}


def _download_dir_probe() -> tuple[Optional[str], str]:
    """返回 (探测路径, 规范化键)。

    下载目录可能还没被创建(第一次下载前):向上找最近的已存在祖先,
    这样仍能说清「这块盘还剩多少」。键用原始目标路径,改目录后缓存失效。
    """
    target = os.path.expanduser(str(config.DOWNLOAD_DIR or ""))
    if not target:
        return None, ""
    key = os.path.abspath(target)
    probe = key
    while probe and not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return probe, key


def _read_disk_usage(probe: str) -> Optional[dict]:
    """``shutil.disk_usage`` 的安全包装:任何异常都返回 None。

    磁盘探测失败只能让提示/预检失效,不能把正常请求带崩(记 debug,
    不上报 500)。返回**不含路径**,防止家目录名进响应。
    """
    try:
        usage = shutil.disk_usage(probe)
    except Exception as exc:  # noqa: BLE001 - 探测失败一律降级为「拿不到」
        log.debug("读取下载目录剩余空间失败 path=%s: %s", probe, exc)
        return None
    return {"free_bytes": int(usage.free), "total_bytes": int(usage.total)}


def _download_disk_usage(*, max_age: float = _DISK_SPACE_CACHE_SECONDS) -> Optional[dict]:
    """下载目录所在磁盘的 (free_bytes, total_bytes),带短缓存。"""
    probe, key = _download_dir_probe()
    if not probe or not key:
        return None
    if max_age > 0:
        with _disk_space_lock:
            cached = dict(_disk_space_cache)
        if (cached["usage"] is not None and cached["key"] == key
                and time.monotonic() - float(cached["at"] or 0.0) < max_age):
            return dict(cached["usage"])
    usage = _read_disk_usage(probe)
    if usage is None:
        return None
    with _disk_space_lock:
        _disk_space_cache.update(key=key, at=time.monotonic(),
                                 usage=dict(usage))
    return usage


def _human_size_mb(mb: float) -> str:
    """MB → 「800 MB」/「12.3 GB」;只用于文案。"""
    value = float(mb)
    if value >= 1024:
        text = f"{value / 1024:.1f}".rstrip("0").rstrip(".")
        return f"{text} GB"
    return f"{value:.0f} MB"


def _disk_space_error(needed_mb: float):
    """预检:空间不足返回 409 响应,否则 None。拿不到空间信息一律放行。"""
    usage = _download_disk_usage(max_age=0.0)
    if usage is None:
        return None
    needed = round(float(needed_mb), 1)
    if needed * _MB <= usage["free_bytes"]:
        return None
    free_mb = round(usage["free_bytes"] / _MB, 1)
    message = (f"磁盘空间不足：需要约 {_human_size_mb(needed)}，"
               f"剩余 {_human_size_mb(free_mb)}；请清理空间或更换下载目录")
    return _json_error(message, 409, "insufficient_disk",
                       needed_mb=needed, free_mb=free_mb)


def _disk_space_warning(needed_mb: float) -> Optional[dict]:
    """前端估算值的提示性判断:只产警告,绝不据此拒绝任务。"""
    usage = _download_disk_usage(max_age=0.0)
    if usage is None:
        return None
    needed = round(float(needed_mb), 1)
    if needed * _MB <= usage["free_bytes"]:
        return None
    return {"needed_mb": needed,
            "free_mb": round(usage["free_bytes"] / _MB, 1)}


def _cached_download_estimate(url: str, label: str, page: int):
    """单条下载的服务端估算(只读解析缓存);拿不到/出错返回 None。

    **任何意外都返回 None**:预检是提示性保护,绝不能把正常下载变成 500。
    """
    try:
        return downloader.cached_estimated_size_mb(
            url, label, page, context=_request_auth_context())
    except Exception as exc:  # noqa: BLE001 - 预检失败不影响正常提交
        log.debug("单条磁盘预检跳过: %s", exc)
        return None


def _batch_disk_precheck(items: list[dict], label: str):
    """批量预检:每一项都能从缓存拿到估算才比较,否则跳过;意外一律跳过。"""
    try:
        needed_mb = downloader.cached_batch_estimated_size_mb(
            items, label, context=_request_auth_context())
        if needed_mb is None:
            return None
        return _disk_space_error(needed_mb)
    except Exception as exc:  # noqa: BLE001 - 预检失败不影响正常提交
        log.debug("批量磁盘预检跳过: %s", exc)
        return None


@app.route("/api/disk-space")
@api_errors
def disk_space():
    """下载目录剩余空间(展示用,零上游请求)。

    设置抽屉与下载页页头各查一次,``shutil.disk_usage`` 结果短缓存 8 秒。
    响应**不含路径**(家目录名属于身份信息,展示只需要数字);探测失败返回
    ``available=false`` 而不是报错——前端静默隐藏整行。
    """
    usage = _download_disk_usage()
    response = jsonify({"ok": True, "available": False} if usage is None else {
        "ok": True,
        "available": True,
        "free_bytes": usage["free_bytes"],
        "total_bytes": usage["total_bytes"],
    })
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------- 解析/下载 ----------
@app.route("/api/parse", methods=["POST"])
@api_errors
def parse():
    body = _json_object()
    url = _string(body.get("url"), "url", required=True,
                  max_length=_MAX_URL_LENGTH)
    ctx = _request_auth_context()
    info = downloader.parse_video(url, context=ctx)
    status = auth.get_login_status()
    return jsonify({"ok": True, "info": info,
                    "logged_in": status.get("logged_in", False)})


@app.route("/api/parse-part", methods=["POST"])
@api_errors
def parse_part():
    """多 P 视频选了具体分 P 后，拉该 P 的清晰度。"""
    body = _json_object()
    url = _string(body.get("url"), "url", required=True,
                  max_length=_MAX_URL_LENGTH)
    page = _integer(body.get("page"), "page", default=1,
                    minimum=1, maximum=1_000_000)
    return jsonify({"ok": True,
                    "info": downloader.parse_part(url, page,
                                                  context=_request_auth_context())})


@app.route("/api/download", methods=["POST"])
@api_errors
def download():
    body = _json_object()
    url = _string(body.get("url"), "url", required=True,
                  max_length=_MAX_URL_LENGTH)
    label = _string(body.get("label"), "label", max_length=_MAX_TEXT_LENGTH)
    page = _integer(body.get("page"), "page", default=1,
                    minimum=1, maximum=1_000_000)
    uploader_mid = _integer(body.get("uploader_mid"), "uploader_mid", default=0,
                            minimum=0, maximum=10 ** 20)
    # 前端手上有解析结果时可以带一份提示性估算(PROD-12)。它**不参与拒绝**
    # ——缓存没有服务端可核对的尺寸时,宁可放行也不拿前端数字当安全依据。
    estimated_mb = None
    if body.get("estimated_mb") is not None:
        estimated_mb = _number(body.get("estimated_mb"), "estimated_mb",
                               minimum=0, maximum=1_000_000)
    existing = downloader.find_active_by_url(url, label, page)
    if existing:
        return _json_error("该视频相同清晰度正在下载中", 409,
                           "duplicate_task", task_id=existing)
    # PROD-12 预检:只读 TECH-06 的解析缓存,**不为预检新增上游解析**。
    # 缓存未命中就跳过(正常提交),这点与「前端估算只给警告」是同一条
    # 原则的两面:预检缺失绝不拦正常下载。缓存命中时以服务端估算为准。
    cached_mb = _cached_download_estimate(url, label, page)
    if cached_mb is not None:
        disk_error = _disk_space_error(cached_mb)
        if disk_error is not None:
            return disk_error
    disk_warning = None
    if cached_mb is None and estimated_mb:
        disk_warning = _disk_space_warning(estimated_mb)
    try:
        task_id = downloader.start_download(
            url, label, page, uploader_mid=uploader_mid)
    except downloader.DuplicateActiveTask as exc:
        return _json_error(str(exc), 409, "duplicate_task", task_id=exc.task_id)
    payload = {"ok": True, "task_id": task_id}
    if disk_warning:
        payload["disk_warning"] = disk_warning
    return jsonify(payload)


@app.route("/api/cancel/<task_id>", methods=["POST"])
@api_errors
def cancel(task_id):
    task_id = _string(task_id, "task_id", required=True, max_length=_MAX_TEXT_LENGTH)
    ok = downloader.cancel_download(task_id)
    return jsonify({"ok": ok})


@app.route("/api/task/delete", methods=["POST"])
@api_errors
def task_delete():
    """删除任务。{ids:[...], delete_file:bool}"""
    body = _json_object()
    task_ids = _string_list(body.get("ids"), "ids", item_max_length=_MAX_TEXT_LENGTH)
    delete_file = _boolean(body.get("delete_file"), "delete_file", default=False)
    if not task_ids:
        raise ApiError(400, "missing_field", "未选择任务", field="ids")
    result = downloader.delete_tasks_detailed(task_ids, delete_file)
    return jsonify({"ok": True, **result})


@app.route("/api/client-log", methods=["POST"])
@api_errors
def client_log():
    """播放器诊断埋点:收缓冲事件写进 app.log(2026-11-24 卡顿排查)。

    CDN 节点的间歇停顿在服务端零日志,前端把 waiting/stalled/resume 连同
    时刻、缓冲余量、音画偏差报上来,才能和取流访问日志按时刻对上。
    只收有界事件数组(≤8 条、字段限长),越界 400;前端节流 + 失败静默。
    """
    body = _json_object()
    events = body.get("events")
    if not isinstance(events, list) or not events:
        raise ApiError(400, "invalid_field", "缺少 events", field="events")
    if len(events) > 8:
        raise ApiError(400, "invalid_field", "单次至多 8 条事件", field="events")
    for event in events:
        if not isinstance(event, dict):
            raise ApiError(400, "invalid_field", "events 元素必须是对象",
                           field="events")
        kind = _string(event.get("kind"), "kind", required=True, max_length=24)
        mode = _string(event.get("mode"), "mode", max_length=16)
        track = _string(event.get("track"), "track", max_length=8) or "video"
        quality = _string(event.get("quality"), "quality", max_length=32)

        def _num(field_name, ev):
            value = ev.get(field_name)
            if value is None:
                return None
            try:
                return round(float(value), 2)
            except (TypeError, ValueError):
                # 校验型转换:失败即无效输入,原始异常无诊断价值
                raise ApiError(400, "invalid_field",
                               f"{field_name} 必须是数字",
                               field=field_name) from None

        t = _num("t", event)
        ahead = _num("ahead", event)
        drift = _num("drift", event)
        stall_ms = event.get("stallMs")
        if stall_ms is not None:
            try:
                stall_ms = int(stall_ms)
            except (TypeError, ValueError):
                # 校验型转换:失败即无效输入,原始异常无诊断价值
                raise ApiError(400, "invalid_field", "stallMs 必须是整数",
                               field="stallMs") from None
        _diag_log.info(
            "播放诊断 kind=%s mode=%s track=%s t=%ss ahead=%ss drift=%ss "
            "quality=%s stallMs=%s",
            kind, mode or "-", track, t, ahead, drift, quality or "-",
            stall_ms)
    return jsonify({"ok": True, "received": len(events)})


@app.route("/api/tasks/clear", methods=["POST"])
@api_errors
def tasks_clear():
    """清除所有已完成/失败记录。{delete_file:bool}"""
    body = _json_object()
    delete_file = _boolean(body.get("delete_file"), "delete_file", default=False)
    count = downloader.clear_tasks(delete_file)
    return jsonify({"ok": True, "count": count})


@app.route("/api/tasks/clean-invalid", methods=["POST"])
@api_errors
def tasks_clean_invalid():
    """删除失败/失效记录:下载失败的任务 + 已完成但本地文件已不存在(被删/改名)的任务。
    只删记录,不碰文件(失效的本就没有文件)。"""
    return jsonify({"ok": True, **downloader.clean_invalid_records()})


# ---------- 残留文件清理(PROD-13) ----------
#
# 合并/下载被打断留下的 ``.part`` / ``.ytdl`` / ``.temp.<ext>`` 不进 manifest,
# 不被任何任务清单追踪,「删除记录 + 文件」那条路径也清不掉它们。
# 两个接口:scan 只读、apply 删。**都不接受绝对路径**——前端只传相对路径
# (relpath),服务端解析后再校验是否仍在下载根内。

@app.route("/api/cleanup/scan", methods=["GET"])
@api_errors
def cleanup_scan():
    """扫描下载目录里的残留文件(只读,不删任何东西)。

    响应里的 ``files`` 只含相对路径、文件名与大小——**不含绝对路径**
    (家目录名属于身份信息)。
    """
    result = cleanup.scan_residual_files()
    return jsonify({"ok": True, **result})


@app.route("/api/cleanup/apply", methods=["POST"])
@api_errors
def cleanup_apply():
    """永久删除指定的残留文件(用户已在原生 dialog 里确认)。

    服务端逐个重新校验:在下载根内、是普通文件、仍命中残留规则、仍不被
    活跃任务占用;不满足的计入 skipped,不算失败。**删除是永久的**——
    没有废纸篓可回退,确认框必须写明这一点。
    """
    body = _json_object()
    names = body.get("names")
    if not isinstance(names, list):
        raise ApiError(400, "invalid_field", "names 必须是数组", field="names")
    if len(names) > 500:
        raise ApiError(400, "invalid_field", "一次最多清理 500 个文件",
                       field="names")
    relpaths = [str(item) for item in names if isinstance(item, str)]
    result = cleanup.delete_residual_files(relpaths)
    return jsonify({"ok": True, **result})


# ---------- 批量 ----------
@app.route("/api/batch/parse", methods=["POST"])
@api_errors
def batch_parse():
    """批量解析：输入及累计输出都最多允许共享边界数量。

    输入条数在**解析之前**就判上限:多链接模式一次粘贴 100 个 URL 时,
    先解析再判意味着已经烧掉 100 次提取(约 4–5 分钟)才告诉用户「超了」。
    """
    body = _json_object()
    urls_value = body.get("urls")
    single_url = _string(body.get("url"), "url", max_length=_MAX_URL_LENGTH)
    urls = None
    if urls_value is not None:
        # 提前拒绝:条数在**解析之前**就知道,不必先烧 CPU 再报错。
        # (先判条数再逐项校验:超量本身就是先决问题,元素非法是次要的。)
        if isinstance(urls_value, list) and len(urls_value) > _MAX_BATCH_ITEMS:
            raise ApiError(400, "too_many_items",
                           f"urls 最多允许 {_MAX_BATCH_ITEMS} 项，请分批处理",
                           field="urls")
        urls = _string_list(urls_value, "urls", max_items=_MAX_BATCH_ITEMS,
                            item_max_length=_MAX_URL_LENGTH)

    ctx = _request_auth_context()
    items = []
    if urls:
        for url in urls:
            try:
                result = downloader.resolve_playlist(url, context=ctx)
                additions = result["items"]
            except UpstreamRateLimitError:
                raise
            except auth.AuthContextChangedError:
                # 解析途中切换了账号:整批如实失败(409)。不能把剩余链接按失效
                # 上下文匿名解析完还不告诉用户(INV-AUTH-02,2026-12-07 审查:
                # 轻路径曾把它吞成「回落 yt-dlp」)。
                raise
            except parsing.ParseBusyError:
                # 闸门排队超时是「现在做不了」,不是「这条链接坏了」:
                # 整批如实失败,别把它降级成一条「解析失败」条目继续跑。
                raise
            except Exception as exc:
                additions = [{"title": f"(解析失败: {str(exc)[:40]})",
                              "url": url, "duration": 0,
                              "error": str(exc)[:80]}]
            # 必须在宽泛 except 之外检查，避免本路由抛出的 ApiError 被当成
            # 某个 URL 的普通解析失败吞掉后继续扩张输出。
            if len(items) + len(additions) > _MAX_BATCH_ITEMS:
                raise ApiError(
                    400, "too_many_items",
                    f"累计解析结果超过 {_MAX_BATCH_ITEMS} 项，请分批处理")
            items.extend(additions)
    elif single_url:
        result = downloader.resolve_playlist(single_url, context=ctx)
        resolved = result.get("items") or []
        if len(resolved) > _MAX_BATCH_ITEMS:
            raise ApiError(400, "too_many_items",
                           f"解析结果超过 {_MAX_BATCH_ITEMS} 项，请分批处理")
        return jsonify({"ok": True, "items": resolved,
                        "title": result.get("title", "")})
    else:
        raise ApiError(400, "missing_field", "请提供 url 或 urls")
    return jsonify({"ok": True, "items": items})


@app.route("/api/batch/download", methods=["POST"])
@api_errors
def batch_download():
    """批量启动下载。{items:[{url,title,page}], label}"""
    body = _json_object()
    raw_items = body.get("items")
    if not isinstance(raw_items, list):
        raise ApiError(400, "invalid_field", "items 必须是数组", field="items")
    if not raw_items:
        raise ApiError(400, "missing_field", "没有待下载项", field="items")
    if len(raw_items) > _MAX_BATCH_ITEMS:
        raise ApiError(400, "too_many_items",
                       f"items 最多允许 {_MAX_BATCH_ITEMS} 项", field="items")
    label = _string(body.get("label"), "label", max_length=_MAX_TEXT_LENGTH)
    items = []
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise ApiError(400, "invalid_field",
                           f"items[{index}] 必须是对象", field=f"items[{index}]")
        item = {
            "url": _string(raw.get("url"), f"items[{index}].url", required=True,
                           max_length=_MAX_URL_LENGTH),
            "title": _string(raw.get("title"), f"items[{index}].title",
                             max_length=_MAX_TEXT_LENGTH),
            "page": _integer(raw.get("page"), f"items[{index}].page", default=1,
                             minimum=1, maximum=1_000_000),
            "thumbnail": _string(raw.get("thumbnail"),
                                 f"items[{index}].thumbnail", max_length=_MAX_URL_LENGTH),
            "uploader": _string(raw.get("uploader"), f"items[{index}].uploader",
                                max_length=_MAX_TEXT_LENGTH),
            "uploader_mid": _integer(raw.get("uploader_mid"),
                                     f"items[{index}].uploader_mid", default=0,
                                     minimum=0, maximum=10 ** 20),
            "duration": _number(raw.get("duration"), f"items[{index}].duration",
                                default=0, minimum=0, maximum=10 ** 9),
            "bvid": _string(raw.get("bvid"), f"items[{index}].bvid", max_length=128),
            "source": _string(raw.get("source"), f"items[{index}].source",
                              max_length=128),
            "auto_attempt": _integer(raw.get("auto_attempt"),
                                     f"items[{index}].auto_attempt", default=0,
                                     minimum=0, maximum=100),
        }
        items.append(item)
    # PROD-12:批量条目通常没有逐条 size;**不为预检逐条解析**。只有每一项
    # 都能从 TECH-06 解析缓存拿到统一估算时才预检;缺任何一项就跳过——
    # 预检缺失绝不拦正常提交。
    disk_error = _batch_disk_precheck(items, label)
    if disk_error is not None:
        return disk_error
    task_ids = downloader.start_batch(items, label)
    return jsonify({"ok": True, "task_ids": task_ids, "count": len(task_ids)})


# ---------- 内容浏览(慢数据源统一「缓存优先 + 后台拉新」) ----------

@app.route("/api/cache/<key>")
@api_errors
def cache_get(key):
    """读取当前账号 exact 完整认证上下文的上次结果；miss 仍保持 HTTP 200。"""
    context = _request_auth_context()
    entry = pagecache.load(key, context=context)
    if not entry:
        return jsonify({"ok": False})
    return jsonify({"ok": True, "saved_at": entry.get("saved_at"),
                    "data": entry.get("data")})


@app.route("/api/history")
@api_errors
def history():
    """观看历史。?page=1&size=50"""
    page = _integer(request.args.get("page"), "page", default=1,
                    minimum=1, maximum=1_000_000)
    size = _integer(request.args.get("size"), "size", default=50,
                    minimum=1, maximum=100)
    context = _request_auth_context()
    items = _account_call(bapi.fetch_history, page, size, context=context)
    return jsonify({"ok": True, "items": items})


@app.route("/api/follow-updates")
@api_errors
def follow_updates():
    """关注 UP 最近投稿。?force=true 跳过内存缓存。"""
    force = _boolean(request.args.get("force"), "force", default=False)
    context = _request_auth_context()
    items = _account_call(bapi.fetch_follow_updates, force=force, context=context)
    pagecache.save("follow_updates", {"ok": True, "items": items},
                   context=context)
    return jsonify({"ok": True, "items": items})


@app.route("/api/home-feed")
@api_errors
def home_feed():
    """首页推荐流（登录态个性化）。?fresh_idx=1 翻页递增，?ps=12 每页条数(1..30)。

    推荐内容即时性强，翻页不落缓存；但 B 站风控时 rcmd 接口不报错、只返回
    空列表，裸等现拉会让首屏停在空态。fresh_idx=1 拿到非空结果时落一份
    账号级磁盘缓存，供下次打开先出内容再后台刷新。
    ps 供前端按视口高度首屏一次要够铺满整页的条数，避免多次往返。
    """
    fresh_idx = _integer(request.args.get("fresh_idx"), "fresh_idx", default=1,
                         minimum=1, maximum=10_000)
    ps = _integer(request.args.get("ps"), "ps", default=12, minimum=1, maximum=30)
    context = _request_auth_context()
    items = _account_call(bapi.fetch_home_feed, fresh_idx, ps=ps, context=context)
    if fresh_idx == 1 and items:
        pagecache.save("home_feed", {"ok": True, "items": items}, context=context)
    return jsonify({"ok": True, "items": items})


# ---------- A3: 自定义 UP 清单 ----------

def _parse_mid_from_input(s: str) -> Optional[int]:
    """从主页 URL 或纯 mid 数字中提取 mid。支持:
       - https://space.bilibili.com/12345
       - 12345
    """
    s = (s or "").strip()
    m = re.search(r"space\.bilibili\.com/(\d+)", s)
    if m:
        return int(m.group(1))
    if s.isdigit():
        return int(s)
    return None


@app.route("/api/up-list")
def up_list_get():
    ups = up_list.list_ups()
    # 一次读回全部游标:逐 UP 调 get_last_seen 是「文件大小 × UP 数」的重复解析
    last_seen_map = up_list.get_last_seen_all()
    for u in ups:
        last = last_seen_map.get(str(u["mid"]))
        u["fetched_at"] = (last or {}).get("fetched_at")
    collections = up_list.list_collections()
    for item in collections:
        # 已见集合不下发给前端(可能几百条),只给规模与检查时间
        item["seen_count"] = len(item.pop("seen_bvids", []) or [])
    return jsonify({"ok": True, "ups": ups, "collections": collections})


@app.route("/api/up-list/add", methods=["POST"])
@api_errors
def up_list_add():
    """添加 UP：input 可为主页 URL 或纯 mid。"""
    body = _json_object()
    value = _string(body.get("input"), "input", required=True,
                    max_length=_MAX_URL_LENGTH)
    mid = _parse_mid_from_input(value)
    if not mid:
        raise ApiError(400, "invalid_field",
                       "请输入 B 站主页链接或 UP 的 mid", field="input")
    # 清单里已有且投稿游标齐全:直接返回,不再走 register_up 的 B 站拉取
    # (主页卡+最新投稿两连发,实测 0.5-1.6s)。重新开启自动下载是高频操作,
    # 没必要每次都打上游;游标缺失(异常状态)才需要补一次全量注册。
    existing = next((u for u in up_list.list_ups() if int(u["mid"]) == mid), None)
    if existing is not None and up_list.get_last_seen(mid):
        return jsonify({"ok": True, "up": existing})
    user = bapi.register_up(mid)
    return jsonify({"ok": True, "up": user})


@app.route("/api/up-list/remove", methods=["POST"])
@api_errors
def up_list_remove():
    body = _json_object()
    mid = _integer(body.get("mid"), "mid", minimum=1, maximum=10 ** 20)
    ok = up_list.remove_up(mid)
    return jsonify({"ok": ok})


@app.route("/api/up-list/set-quality", methods=["POST"])
@api_errors
def up_list_set_quality():
    """设置某 UP 新视频自动下载的默认清晰度；空串表示自动最高。"""
    body = _json_object()
    mid = _integer(body.get("mid"), "mid", minimum=1, maximum=10 ** 20)
    quality = _string(body.get("quality"), "quality", max_length=_MAX_TEXT_LENGTH)
    ok = up_list.set_quality(mid, quality)
    return jsonify({"ok": ok})


@app.route("/api/up-list/reset-seen", methods=["POST"])
@api_errors
def up_list_reset_seen():
    body = _json_object()
    mid = _integer(body.get("mid"), "mid", minimum=1, maximum=10 ** 20)
    up_list.reset_seen(mid)
    return jsonify({"ok": True})


def _collection_args(body: dict):
    """合集订阅路由共用的参数校验。"""
    kind = _string(body.get("kind"), "kind", required=True, max_length=16)
    if kind not in up_list.COLLECTION_KINDS:
        raise ApiError(400, "invalid_field", "kind 必须是 season 或 fav",
                       field="kind")
    cid = _integer(body.get("id"), "id", minimum=1, maximum=10 ** 20)
    return kind, cid


@app.route("/api/collection/add", methods=["POST"])
@api_errors
def collection_add():
    """订阅合集/收藏夹的新入库视频自动下载。{kind, id, title, cover, quality}

    首次订阅以当前全部条目为基线(只下之后新增的),与 UP 订阅语义一致。
    """
    body = _json_object()
    kind, cid = _collection_args(body)
    title = _string(body.get("title"), "title", max_length=_MAX_TEXT_LENGTH)
    cover = _string(body.get("cover"), "cover", max_length=_MAX_URL_LENGTH)
    quality = _string(body.get("quality"), "quality", max_length=32)
    # 已订阅:直接返回,不再拉一次全集内容(省一次上游请求,也避免拉取失败误报 502)
    existing = next((c for c in up_list.list_collections()
                     if c["kind"] == kind and c["id"] == cid), None)
    if existing is not None:
        existing.pop("seen_bvids", None)
        return jsonify({"ok": True, "collection": existing, "baseline_count": 0,
                        "already": True})

    context = _request_auth_context()
    try:
        items = _account_call(
            bapi.fetch_season_content if kind == "season"
            else bapi.fetch_fav_content, cid, context=context)
    except UpstreamRateLimitError:
        # 限流是账号级冷却,必须原样透出(前端按 429 提示),不能伪装成"读不到内容"
        raise
    except auth.AuthContextChangedError:
        raise
    except bapi.PagedFetchTruncatedError as exc:
        # 翻页预算用尽仍有余量:能完整读到就按条数判断(501–520 条走
        # collection_too_large),超过读取上限则明确失败——绝不把读到的
        # 一部分当全集建基线(漏掉的条目会被下一轮当成「从没见过」整批下载)。
        log.warning("合集订阅读取超过翻页上限 kind=%s id=%s:%s", kind, cid, exc)
        raise ApiError(
            400, "collection_page_limit",
            f"{exc}；未建立订阅，可手动分批下载（不订阅）") from exc
    except Exception as exc:
        # 拉不到基线时明确失败:没有基线的订阅会把整个合集一次性下完
        log.exception("合集订阅建立基线失败 kind=%s id=%s", kind, cid)
        raise ApiError(502, "baseline_failed",
                       "无法读取该合集/收藏夹内容，未建立订阅（避免把历史内容全部下载）") from exc
    baseline = [it.get("bvid") for it in items if it.get("bvid")]
    if not baseline:
        # 空基线 = 该订阅此后永远把「当前条目」重建为基线、一条不下:
        # 之后新增的视频会被当成基线吞掉,追更静默失效且用户无自救路径。
        # 明确拒绝,让用户在内容非空时再订阅。
        raise ApiError(400, "empty_collection",
                       "该合集/收藏夹当前没有可读取的视频条目，无法建立基线；"
                       "请确认内容非空后再订阅")
    try:
        entry = up_list.add_collection(kind, cid, title=title, cover=cover,
                                       seen_bvids=baseline, quality=quality)
    except up_list.UpListCapacityError as exc:
        # 容量错误已由全局 handler 转成明确提示;这里补上"未建立订阅"的语境。
        # 文案本身(up_list)已含当前条数 / 上限 / 下一步(减条目或手动分批下载)。
        raise ApiError(400, "collection_too_large", f"{exc}；未建立订阅") from exc
    entry.pop("seen_bvids", None)
    return jsonify({"ok": True, "collection": entry,
                    "baseline_count": len(baseline)})


@app.route("/api/collection/remove", methods=["POST"])
@api_errors
def collection_remove():
    body = _json_object()
    kind, cid = _collection_args(body)
    ok = up_list.remove_collection(kind, cid)
    return jsonify({"ok": ok})


@app.route("/api/collection/set-quality", methods=["POST"])
@api_errors
def collection_set_quality():
    body = _json_object()
    kind, cid = _collection_args(body)
    quality = _string(body.get("quality"), "quality", max_length=32)
    ok = up_list.set_collection_quality(kind, cid, quality)
    return jsonify({"ok": ok})


@app.route("/api/collection/reset-seen", methods=["POST"])
@api_errors
def collection_reset_seen():
    """清空某合集的已见基线(条目超限或想重新对齐时用)。

    清空后下一轮检查会以当前全部条目重建基线,不会立刻重下历史内容。
    """
    body = _json_object()
    kind, cid = _collection_args(body)
    ok = up_list.reset_collection_seen(kind, cid)
    return jsonify({"ok": ok})


@app.route("/api/up-list/check", methods=["POST"])
def up_list_check():
    """异步触发一轮追更；在返回 started=True 前原子预约业务锁。"""
    global _manual_check_thread

    with _manual_check_lock:
        current = _manual_check_thread
        if current is not None and current.is_alive():
            return jsonify({"ok": True, "started": False,
                            "message": "已有检查在进行中,本次未启动新一轮"})
        _manual_check_thread = None

        reservation = auto_refresh.try_reserve_refresh()
        if reservation is None:
            return jsonify({"ok": True, "started": False,
                            "message": "已有检查在进行中,本次未启动新一轮"})

        def _run():
            global _manual_check_thread
            try:
                n = auto_refresh.run_refresh_with_status(
                    "manual", _reservation=reservation)
                log.info("手动检查完成,入队 %d 条", n)
            except Exception:
                log.exception("手动检查异常")
            finally:
                # run_refresh_with_status 已先释放业务预约；这里再清 worker 登记，
                # 锁序不会形成 _manual_check_lock ↔ auto_refresh._lock 反转。
                me = threading.current_thread()
                with _manual_check_lock:
                    if _manual_check_thread is me:
                        _manual_check_thread = None

        worker = None
        try:
            worker = threading.Thread(
                target=_run, daemon=True, name="bd-manual-check")
            _manual_check_thread = worker
            worker.start()
        except Exception:
            if _manual_check_thread is worker:
                _manual_check_thread = None
            reservation.release()
            raise
    return jsonify({"ok": True, "started": True, "message": "已在后台开始检查"})


# ---------- A4: 收藏夹浏览 ----------
@app.route("/api/fav-folders")
@api_errors
def fav_folders():
    context = _request_auth_context()
    folders = _account_call(bapi.fetch_fav_folders, context=context)
    pagecache.save("fav_folders", {"ok": True, "folders": folders},
                   context=context)
    return jsonify({"ok": True, "folders": folders})


@app.route("/api/fav-seasons")
@api_errors
def fav_seasons():
    context = _request_auth_context()
    seasons = _account_call(bapi.fetch_collected_seasons, context=context)
    pagecache.save("fav_seasons", {"ok": True, "seasons": seasons},
                   context=context)
    return jsonify({"ok": True, "seasons": seasons})


@app.route("/api/season-content")
@api_errors
def season_content():
    season_id = _integer(request.args.get("season_id"), "season_id",
                         minimum=1, maximum=10 ** 20)
    context = _request_auth_context()
    items = _account_call(bapi.fetch_season_content, season_id, context=context)
    return jsonify({"ok": True, "items": items})


@app.route("/api/fav-content")
@api_errors
def fav_content():
    raw_media_id = request.args.get("media_id")
    if raw_media_id in (None, ""):
        raw_media_id = request.args.get("fid")
    media_id = _integer(raw_media_id, "media_id", minimum=1, maximum=10 ** 20)
    context = _request_auth_context()
    items = _account_call(bapi.fetch_fav_content, media_id, context=context)
    return jsonify({"ok": True, "items": items})


# 收藏夹卡拼图封面:收藏夹列表接口 cover 常为空,用夹内最新收藏视频的封面
# 拼图兜底。一夹一请求,不该每次进页都打,内存缓存 10 分钟(本地单用户应用,
# 不按账号分键;切换账号后最多 10 分钟内仍是旧账号的封面)。
_FAV_FOLDER_COVERS_TTL = 600.0
_fav_folder_covers_cache: dict = {"at": 0.0, "payload": None}


@app.route("/api/fav-folder-covers")
@api_errors
def fav_folder_covers():
    now = time.monotonic()
    payload = _fav_folder_covers_cache["payload"]
    if payload and now - _fav_folder_covers_cache["at"] < _FAV_FOLDER_COVERS_TTL:
        return jsonify(payload)
    context = _request_auth_context()
    folders = _account_call(bapi.fetch_fav_folders, context=context)
    covers = _account_call(bapi.fetch_fav_folder_covers, folders, context=context)
    payload = {"ok": True, "covers": covers}
    _fav_folder_covers_cache.update({"at": now, "payload": payload})
    return jsonify(payload)


@app.route("/api/followings")
@api_errors
def followings():
    force = _boolean(request.args.get("force"), "force", default=False)
    context = _request_auth_context()
    result = _account_call(bapi.fetch_followings_all, force=force, context=context)
    # 本地自动下载清单与站内关注合并：前端「关注 UP」视图一页看全两种状态。
    # added_at 是「加入自动下载清单」的时间,手动加入且未关注时用它当时间键;
    # last_pub_at 是本地游标里最近一次扫到的投稿时间(未跟踪的 UP 没有)。
    local_ups = []
    last_seen_map = up_list.get_last_seen_all()
    for up in up_list.list_ups():
        mid = int(up["mid"])
        last = last_seen_map.get(str(mid)) or {}
        local_ups.append({
            "mid": mid,
            "uname": up.get("uname", ""),
            "face": (up.get("face") or "").replace("http:", "https:"),
            "quality": up.get("quality", ""),
            "added_at": bapi._int_or_zero(up.get("added_at")),
            "last_pub_at": bapi._int_or_zero(last.get("ts")),
        })
    body = {"ok": True, "items": result["items"], "total": result["total"],
            "local_ups": local_ups, "truncated": bool(result.get("truncated"))}
    pagecache.save("followings", body, context=context)
    return jsonify(body)


@app.route("/api/search")
@api_errors
def search():
    """站内搜索:?type=video|user&q=关键词&page=1。

    首页推荐与关注 UP 页的搜索框用它当真正的搜索栏,而不是只过滤当前列表。
    """
    kind = _string(request.args.get("type"), "type", required=True, max_length=16)
    keyword = _string(request.args.get("q"), "q", required=True, max_length=100)
    if kind not in ("video", "user"):
        raise ApiError(400, "invalid_field", "type 必须是 video 或 user", field="type")
    keyword = keyword.strip()
    if not keyword:
        raise ApiError(400, "invalid_field", "搜索词不能为空", field="q")
    page = _integer(request.args.get("page"), "page", minimum=1,
                    maximum=50, default=1)
    context = _request_auth_context()
    # 风控/上游业务错误都交给 api_errors 统一翻译:本地捕获会丢掉 Retry-After
    # (前端批量分批靠它退避),还会让同一类失败在不同路由有不同的 code。
    if kind == "video":
        items = _account_call(bapi.search_videos, keyword, page, context=context)
    else:
        items = _account_call(bapi.search_users, keyword, page, context=context)
    return jsonify({"ok": True, "type": kind, "q": keyword, "items": items})


@app.route("/api/relation/status")
@api_errors
def relation_status():
    """批量查关注关系:?mids=1,2,3 → {mid: true/false}。

    刻意不逐个调 /x/relation(一张列表页十几张卡会把 B 站风控打到 412),
    改为复用 fetch_followings_all 的 10 分钟缓存做本地匹配——关注 UP 页
    本来就要拉这份数据,这里不额外增加请求。
    """
    # mids 是「逗号分隔的数字列表」,不是自由文本:100 个 UP 的 id 拼起来
    # 就有 1000+ 字符,用通用文本上限(256)会直接 400——页面卡片一多,
    # 关注状态就全查不到,按钮永远停在未知态(2026-11-22 实测)。
    raw = _string(request.args.get("mids"), "mids", required=True,
                  max_length=_MAX_MIDS_TEXT)
    wanted = []
    for part in raw.split(","):
        part = part.strip()
        if not part.isdigit():
            continue
        value = int(part)
        if 1 <= value <= 10 ** 20 and value not in wanted:
            wanted.append(value)
    if not wanted:
        raise ApiError(400, "invalid_field", "mids 里没有合法的 UP 主 ID", field="mids")
    if len(wanted) > 200:
        raise ApiError(400, "invalid_field", "单次最多查询 200 个 UP 主", field="mids")

    context = _request_auth_context()
    # 主路径:关注列表倒推。
    # 为什么不优先用 /x/relation/relations:它对本会话极不稳定,实测反复 412,
    # 而 412 会触发全局冷却,连首页推荐、搜索一起停 10 分钟——代价远大于收益。
    # 关注列表有 10 分钟缓存、关注 UP 页本来也要用,写操作成功时会主动作废,
    # 所以「刚取关却还显示已关注」的旧问题在缓存失效后已经消失。
    try:
        payload = _account_call(bapi.fetch_followings_all, context=context)
    except bapi.NotLoggedInError:
        # 未登录时不能报错打断整页渲染:卡片按「未关注」显示,点了会提示去登录。
        return jsonify({"ok": True, "logged_in": False, "statuses": {}})
    except UpstreamRateLimitError:
        return _json_error("B 站限流中,关注状态稍后再试", 429, "upstream_rate_limited")
    except auth.AuthContextChangedError:
        # 账号切换不是「暂时查不到」:必须以 409 回到前端,让在途响应作废。
        raise
    except Exception:
        return _json_error("关注状态暂时查不到,请稍后重试", 502, "relation_unavailable")
    followed = {int(item.get("mid") or 0) for item in payload.get("items") or []}
    return jsonify({
        "ok": True,
        "logged_in": True,
        "source": "followings",
        "statuses": {str(mid): mid in followed for mid in wanted},
    })


@app.route("/api/relation/modify", methods=["POST"])
@api_errors
def relation_modify():
    """关注/取消关注。{mid:int, action:"follow"|"unfollow"}

    写操作直接作用于登录账号；重复关注按成功处理，其余错误透出 B 站 message。
    """
    body = _json_object()
    mid = _integer(body.get("mid"), "mid", minimum=1, maximum=10 ** 20)
    action = _string(body.get("action"), "action", required=True, max_length=16)
    if action not in ("follow", "unfollow"):
        raise ApiError(400, "invalid_field",
                       "action 必须是 follow 或 unfollow", field="action")
    context = _request_auth_context()
    _account_call(bapi.modify_relation, mid, action, context=context)
    return jsonify({"ok": True, "mid": mid, "action": action})


@app.route("/api/watchlater")
@api_errors
def watchlater():
    context = _request_auth_context()
    items = _account_call(bapi.fetch_watchlater, context=context)
    pagecache.save("watchlater", {"ok": True, "items": items}, context=context)
    return jsonify({"ok": True, "items": items})


def _task_map(tasks_snapshot):
    """把深拷贝任务快照整理为稳定 ID Map；忽略无 ID 的损坏记录。"""
    result = {}
    for task in tasks_snapshot:
        task_id = str(task.get("task_id") or "")
        if task_id:
            result[task_id] = task
    return result


def _sse_message(event: str, payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


def _reserve_sse_slot():
    """取得共享 SSE 槽并返回幂等释放函数。"""
    if not _sse_slots.acquire(blocking=False):
        raise ApiError(
            503, "sse_capacity_exceeded",
            f"实时连接已达 {_MAX_SSE_CONNECTIONS} 条上限，请稍后重试")
    guard = threading.Lock()
    released = False

    def release() -> None:
        nonlocal released
        with guard:
            if released:
                return
            released = True
        _sse_slots.release()

    return release


@app.route("/api/tasks/events")
def task_events():
    """单一任务事件流：首包 snapshot，随后按任务 ID 推 patch。"""
    release_slot = _reserve_sse_slot()

    def gen():
        try:
            revision = 1
            previous = _task_map(downloader.list_tasks())
            last_emit = time.monotonic()
            yield _sse_message("snapshot", {
                "revision": revision,
                "tasks": list(previous.values()),
            })
            while True:
                time.sleep(1.0)
                current = _task_map(downloader.list_tasks())
                upserts = [task for task_id, task in current.items()
                           if previous.get(task_id) != task]
                removed = [task_id for task_id in previous
                           if task_id not in current]
                if upserts or removed:
                    revision += 1
                    yield _sse_message("patch", {
                        "revision": revision,
                        "upserts": upserts,
                        "removed": removed,
                    })
                    previous = current
                    last_emit = time.monotonic()
                elif time.monotonic() - last_emit >= 15.0:
                    yield _sse_message("heartbeat", {"revision": revision})
                    last_emit = time.monotonic()
        except GeneratorExit:
            return
        except Exception:
            log.exception("任务聚合事件流异常")
            yield _sse_message("stream-error", {
                "code": "task_stream_failed",
                "message": "任务事件流中断",
            })
        finally:
            release_slot()

    try:
        response = Response(stream_with_context(gen()), mimetype="text/event-stream")
    except Exception:
        release_slot()
        raise
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    response.call_on_close(release_slot)
    return response


@app.route("/api/tasks")
def tasks():
    return jsonify({"ok": True, "tasks": downloader.list_tasks()})


@app.route("/api/stats")
@api_errors
def stats():
    """统计面板:总下载数、总字节数、本月/今日(自然月)。计算在 taskstore.compute_stats。"""
    return jsonify({"ok": True, **taskstore.compute_stats()})


@app.route("/api/config")
def get_config():
    return jsonify({"ok": True, **config.get_config()})


@app.route("/api/config", methods=["POST"])
@api_errors
def set_config():
    """部分更新配置。"""
    body = _json_object()
    if not body:
        raise ApiError(400, "missing_field", "无更新字段")
    result = config.set_config(body)
    if not result.get("ok"):
        status = 500 if result.get("persist_error") else 400
        return _json_error(result.get("error", "配置更新失败"), status,
                           "config_persist_failed" if status == 500
                           else "invalid_config")
    return jsonify(result)


@app.route("/api/task/<task_id>/reveal", methods=["POST"])
@api_errors
def task_reveal(task_id):
    """在文件管理器中定位任务产物；找不到时打开下载目录。"""
    task_id = _string(task_id, "task_id", required=True, max_length=_MAX_TEXT_LENGTH)
    task_files = downloader.find_task_files(task_id)
    # 唤起文件管理器可能失败(服务器模式的容器里没有 xdg-open、也没有桌面
    # 会话)。以前返回值被忽略、照回 ok:true——用户点了按钮什么都没发生
    # (2026-12-07 审查)。打不开就如实说。
    if task_files:
        if downloader.reveal_path(task_files[0]):
            return jsonify({"ok": True, "found": True})
        return jsonify({"ok": False, "found": True,
                        "error": "这个环境打不开文件管理器（服务器模式下请到下载目录自行查看）"})
    if downloader.open_dir(config.DOWNLOAD_DIR):
        return jsonify({"ok": True, "found": False})
    return jsonify({"ok": False, "found": False,
                    "error": "这个环境打不开下载目录（服务器模式下请到挂载的下载卷自行查看）"})


# 在线解析的发起原因(打点用):悬停预热 / 静默预热 / 用户点击 / 断流恢复。
# 与前端 static/js/player.js 的 PARSE_REASONS 保持一致。
_PARSE_REASONS = frozenset({"hover", "warm", "play", "recover"})


@app.route("/api/online/qualities")
@api_errors
def online_qualities():
    """按应用已登录的 Cookie 解析在线播放档位,返回可直连的 token。

    前端拿到的只是 token,拿不到也构造不出 CDN 地址——避免这个接口变成
    任意 URL 代理。
    """
    url = _string(request.args.get("url"), "url", required=True,
                  max_length=_MAX_TEXT_LENGTH)
    # reason:这次解析是谁发起的(2026-11-30 TECH-14 打点)。前端区分
    # 悬停预热 / 静默预热 / 用户点击 / 断流恢复——没有它就回答不了
    # 「静默预热占了多少请求」。
    #
    # 白名单外的值归一化成空串而**不报错**:打点参数不该让正常播放失败。
    # 缺省也按空串(语义「未标注」),**不默认成 play**——否则没打点的请求
    # 会被算成用户点击量,污染统计。绝不拼进发给 B 站的 params。
    reason = _string(request.args.get("reason"), "reason", max_length=16)
    if reason not in _PARSE_REASONS:
        reason = ""
    if reason:
        log.info("在线解析 reason=%s", reason)
    # 2026-11-23 审查(遗留项 21):子串检查挡不住 https://evil.com/?x=
    # bilibili.com 一类绕过;generic 提取器又允许任意站点出 formats,下游
    # token 代理会变成任意 URL 读回。改为 urlparse+hostname 白名单。
    # 2026-11-28:输入闸门与回源闸门拆成两份清单——回源清单会随 B 站换
    # CDN 供应商增补,若与输入闸门共用一份,每补一个 CDN 域就等于对用户
    # 开放一个可被 generic 提取器解析的站点,SSRF 面跟着一起变大。
    if not online.input_url_allowed(url):
        raise ApiError(400, "invalid_field", "只支持 B 站视频链接", field="url")
    try:
        payload = online.resolve(url)
    except online.StreamHostNotAllowedError as exc:
        # 白名单没跟上 B 站 CDN 变更:如实说,别退化成 500 + traceback。
        return _json_error(str(exc), 502, "stream_host_not_allowed")
    if not payload.get("qualities"):
        return _json_error("没有解析到可播放的清晰度", 502, "no_stream")
    # PROD-05:续播位置搭在既有响应里,前端不必再发一次请求。服务端进度
    # 来自 playurl 响应(不新增上游调用),本机进度按账号分桶;两者都取不到
    # 或计算失败时回 position=0,绝不让续播把正常播放弄失败。
    try:
        resume = online.resume_info(url, payload)
    except Exception:
        log.exception("计算续播位置失败,按从头播放处理")
        resume = {"position": 0.0, "duration": 0.0, "updated_at": 0, "source": ""}
    body = {key: value for key, value in payload.items() if key != "watch"}
    body["resume"] = resume
    return jsonify(body)


# 单条进度记录的位置/时长上限(秒):10^7 秒 ≈ 115 天,足够容纳任何视频,
# 只用于挡住明显伪造的超大数值。
_MAX_PLAY_SECONDS = 10 ** 7


@app.route("/api/online/progress", methods=["POST"])
@api_errors
def online_progress():
    """记录一条在线播放进度(本机,按账号分桶)。

    保存是旁路:进度写不进去也回 200 + ``saved=false``,不让播放因为
    记录进度而报错。不向 B 站回写、不发心跳(产品边界,见 PROD-05)。
    """
    body = _json_object()
    url = _string(body.get("url"), "url", required=True,
                  max_length=_MAX_URL_LENGTH)
    if not online.input_url_allowed(url):
        raise ApiError(400, "invalid_field", "只支持 B 站视频链接", field="url")
    position = _number(body.get("position"), "position", minimum=0,
                       maximum=_MAX_PLAY_SECONDS)
    duration = _number(body.get("duration"), "duration", default=0, minimum=0,
                       maximum=_MAX_PLAY_SECONDS)
    try:
        result = online.save_progress(url, position, duration)
    except Exception:
        log.exception("保存播放进度异常(不影响播放)")
        result = {"saved": False, "reason": "error"}
    return jsonify({"ok": True, **result})


@app.route("/online/stream/<token>")
@api_errors
def online_stream(token):
    """转发一条媒体轨(视频或音频)给浏览器。

    刻意不放在 /api/ 下:after_request 会给 /api/ 加 no-store,视频流需要
    让浏览器缓存已取到的片段,否则每次拖动都重新拉。
    """
    token = _string(token, "token", required=True, max_length=128)
    upstream, error = online.open_upstream(token, request.headers.get("Range"))
    if error:
        message, code = error
        return _json_error(message, 404 if code == "token_expired" else 502, code)

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    response = Response(stream_with_context(generate()),
                        status=upstream.status_code)
    for header in ("Content-Type", "Content-Length", "Content-Range",
                   "Accept-Ranges", "ETag", "Last-Modified"):
        value = upstream.headers.get(header)
        if value:
            response.headers[header] = value
    # CDN 有时只回 application/octet-stream;<video>/<audio> 要按 mp4 分片解码
    if response.headers.get("Content-Type") in (None, "", "application/octet-stream"):
        response.headers["Content-Type"] = "video/mp4"
    response.headers["Cache-Control"] = "private, max-age=600"
    response.call_on_close(upstream.close)
    return response


@app.route("/api/play/resolve")
@api_errors
def play_resolve():
    """按视频链接查本地是否已有可播文件；前端点标题时就地播放，不再开新窗口。"""
    url = _string(request.args.get("url"), "url", required=True,
                  max_length=_MAX_TEXT_LENGTH)
    info = taskstore.find_playable(url)
    if not info:
        return _json_error("这个视频还没有下载到本地", 404, "not_downloaded")
    return jsonify({"ok": True, "stream": f"/api/stream/{info['task_id']}", **info})


@app.route("/api/stream/<task_id>")
@api_errors
def task_stream(task_id):
    """本地播放流。conditional=True 由 werkzeug 负责 Range/206，
    几百 MB 的 MP4 才拖得动进度条。"""
    task_id = _string(task_id, "task_id", required=True,
                      max_length=_MAX_TEXT_LENGTH)
    path = taskstore.playable_file(task_id)
    if not path or not path.is_file():
        return _json_error("本地视频文件已不存在", 404, "media_not_found")
    response = send_file(path, conditional=True, as_attachment=False)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Accept-Ranges"] = "bytes"
    return response


@app.route("/api/task/<task_id>/redownload", methods=["POST"])
@api_errors
def task_redownload(task_id):
    """失败 / 中断 / 已取消的任务重新下载：用原 URL、原清晰度、原分 P 重建一条新任务。

    为什么要有这条：任务内部的自动重试只有 2 次退避机会，耗尽之后、或应用
    重启把活跃任务改标 interrupted 之后，用户手上只剩一条死记录，没有一条
    「再来一次」的路——只能把链接重新粘一遍。重新下载沿用原 URL 与原档位，
    旧记录保留（历史不丢），新任务另起一条，不覆盖旧任务的产物。
    """
    task_id = _string(task_id, "task_id", required=True, max_length=_MAX_TEXT_LENGTH)
    task = downloader.get_task(task_id)
    if not task:
        raise ApiError(404, "not_found", "任务不存在")
    status = str(task.get("status") or "")
    if status not in ("failed", "interrupted", "cancelled"):
        raise ApiError(400, "invalid_state",
                       "只有失败、中断或已取消的任务可以重新下载",
                       field="status")
    url = str(task.get("url") or "")
    if not url:
        raise ApiError(400, "invalid_state", "这条任务没有可用的链接")
    try:
        new_id = downloader.start_download(
            url, str(task.get("label") or ""), int(task.get("page") or 1),
            uploader_mid=task.get("uploader_mid") or 0)
    except downloader.DuplicateActiveTask as exc:
        return _json_error("该视频相同清晰度正在下载中", 409,
                           "duplicate_task", task_id=exc.task_id)
    except parsing.ParseBusyError as exc:
        # 解析闸门排队超时:不是「解析失败」,是「现在排不上队」。
        # 必须排在下面的 RuntimeError 之前(ParseBusyError 是它的子类),
        # 否则会翻成 502「重新解析失败」,用户以为是链接坏了。
        return _json_error(str(exc), 429, "parse_busy")
    except RuntimeError as exc:
        # 重新解析失败（稿件被删、链接失效、上游风控）不是服务端故障，
        # 如实回 502 + 原因，不甩 500 + traceback。
        return _json_error(f"重新解析失败：{exc}", 502, "parse_failed")
    return jsonify({"ok": True, "task_id": new_id, "previous_task_id": task_id})


@app.route("/api/task/<task_id>/resolve-conflict", methods=["POST"])
@api_errors
def task_resolve_conflict(task_id):
    task_id = _string(task_id, "task_id", required=True, max_length=_MAX_TEXT_LENGTH)
    body = _json_object()
    action = _string(body.get("action"), "action", required=True, max_length=32)
    allowed = {"rename_with_index", "cancel", "open_existing"}
    if action not in allowed:
        raise ApiError(400, "invalid_field", "非法处理动作", field="action")
    result = downloader.resolve_rename_conflict(task_id, action)
    if not result.get("ok"):
        return _json_error(result.get("error", "处理失败"), 400,
                           "conflict_action_failed")
    if action == "open_existing" and result.get("path"):
        downloader.reveal_path(result["path"])
    return jsonify(result)


@app.route("/api/app/info")
@api_errors
def app_info():
    """运行时形态与版本信息(诊断用)。

    打包版才提供「退出应用」入口——源码运行(启动.command)的退出方式是
    在启动终端按 Ctrl-C,不由接口代劳。

    这里顺带返回「这个环境能不能干活」的几项事实:
      - ``app_version``:应用版本(桌面壳算出来的为准,见 ``_app_version``);
      - ``yt_dlp_version``:解析/下载引擎的版本;
      - ``ffmpeg``:``{ok, version}``——缺 ffmpeg 时几乎所有视频档位都会在
        合并音视频那一步失败(安装包形态的高频故障),界面据此给出提示;
      - ``python_version``:解释器版本;
      - ``packaged``:是不是打包版。

    不含任何凭据与本机路径(路径类信息一律不出现在接口响应里)。
    """
    import runtime_paths

    return jsonify({
        "ok": True,
        "packaged": runtime_paths.is_frozen(),
        "app_version": _app_version(),
        "yt_dlp_version": _yt_dlp_version(),
        "ffmpeg": _ffmpeg_info(),
        "python_version": platform.python_version(),
    })


@app.route("/api/app/update-check")
@api_errors
def app_update_check():
    """检查 GitHub 上有没有新版本(TECH-17 · 产品方案 PROD-16)。

    **独立的路由,不做成 ``/api/app/info`` 的一部分**:检查更新是用户
    主动点按钮触发的动作,挂到 info 上等于每次打开诊断面板就打一次外网。
    只有点击才出网,平时零出站。

    失败也回 200 + ``{"ok": false, "reason": ...}``:用户点一下按钮不该
    看到「服务器处理失败」——那既不像错误信息,也没告诉用户下一步做什么。
    真实原因在 ``reason`` / ``message`` 里,由前端翻译成文案。

    实现全部委托给 ``update_check`` 模块:目标主机写死、请求不带任何
    凭据与本机信息、结果缓存 1 小时、**不经 B 站的 request_governor**
    (它的冷却不区分目标主机,GitHub 的一次 429 会被当成 B 站限流)。
    """
    # 模块在路由里 import(而不是顶层):打包白名单是显式清单
    # (scripts/build_local.sh 的暂存清单),漏收一个模块不该让整个
    # 应用起不来——只在用户真的点「检查更新」时才需要它。
    try:
        import update_check
    except ImportError as exc:  # noqa: BLE001 - 打包漏收模块时的降级
        log.warning("检查更新模块不可用:%s", exc)
        return jsonify({
            "ok": False,
            "update_available": False,
            "current_version": _app_version(),
            "latest_version": "",
            "latest_is_prerelease": False,
            "release_url": "",
            "reason": "unavailable",
            "message": "当前安装包缺少检查更新组件，无法检查",
            "checked_at": int(time.time()),
            "from_cache": False,
            "retry_after_seconds": 0,
        })

    result = update_check.check_for_update(local_version=_app_version())
    return jsonify(result)


@app.route("/api/health")
@api_errors
def health():
    """启动自检 + 关键运行状态(TECH-08)。

    只读、绝不含凭据:返回的是「上一次启动到这一次启动之间,用户的下载
    历史有没有出事」以及若干运行指标。前端据此在下载页页头给一条可关闭的
    警示条——否则 tasks.json 被损坏备份后以空表启动,用户的下载历史看起来
    就是凭空消失了(没有任何界面提示)。

    ``notices`` 里的每一项是 ``{kind, detail, at, ...}``:
      - ``corrupt_backup``:某个状态文件损坏,已备份为 ``.corrupt-<ts>``;
      - ``corrupt_backup_failed``:文件损坏且备份失败(更严重,原文件可能还在);
      - ``capacity_exceeded``:状态文件超过安全上限,启动已失败(由 taskstore 补录);
      - ``schema_migrated``:旧 schema 已迁移写回(由 taskstore 补录);
      - ``fsync_failed``:落盘后 fsync 失败,内容在但失去断电保护;
      - ``download_dir_fallback``:配置的下载目录不可用,本次已回退默认目录
        (由 config 启动加载补录;detail 里的路径已折叠家目录)。
    """
    import runtime_paths
    import storage

    notices = storage.get_startup_notices()
    return jsonify({
        "ok": True,
        "version": _app_version(),
        "packaged": runtime_paths.is_frozen(),
        "notices": notices,
        "notice_count": len(notices),
        "ffmpeg": _ffmpeg_info(),
    })


@app.route("/api/diagnostics")
@api_errors
def diagnostics():
    """诊断快照(PROD-14 · 只读、零上游请求)。

    这是**聚合层**,不重造任何采集逻辑:版本/ffmpeg 走 ``/api/app/info``
    的同一批函数,启动自检走 ``storage.get_startup_notices``,登录态走
    ``auth.get_auth_context`` 的本地快照,治理器/追更/任务/磁盘各取现成
    接口的事实源。

    **为什么不用 ``auth.get_login_status()``**:那个函数会打一次 nav 接口
    取昵称与头像。诊断是用户点「复制诊断信息」就会调的接口,不该为了一个
    昵称产生 B 站请求——本机不缓存昵称,拿不到就留空(见 ``_diagnostic_auth``)。

    脱敏(导出的 JSON 可能被贴进公开 issue):
      - 不含 Cookie / token / SESSDATA / bili_jct(认证快照只留来源与是否登录);
      - 不含账号指纹(64 位 hex)与 incarnation(32 位 hex);
      - 下载目录折叠家目录为 ``~``,不泄露系统用户名;
      - 失败原因复用 ``downloader._redact_reason``,再压掉 hex 标识与长数字。

    响应结构与字段含义见 ``_diagnostic_snapshot``。
    """
    response = jsonify({"ok": True, **_diagnostic_snapshot()})
    response.headers["Cache-Control"] = "no-store"
    return response


def _diagnostic_snapshot() -> dict:
    """组装诊断快照。**只读本地状态**:不调上游、不建目录、不改文件。"""
    import runtime_paths

    tasks = taskstore.list_tasks()
    return {
        "generated_at": int(time.time()),
        "packaged": runtime_paths.is_frozen(),
        "app_version": _app_version(),
        "yt_dlp_version": _yt_dlp_version(),
        "ffmpeg": _ffmpeg_info(),
        "python_version": platform.python_version(),
        "notices": _diagnostic_notices(),
        "auth": _diagnostic_auth(),
        "governor": _diagnostic_governor(),
        "auto_refresh": _diagnostic_auto_refresh(),
        "tasks": _diagnostic_tasks(tasks),
        "download_dir": _diagnostic_download_dir(),
        "recent_errors": _diagnostic_recent_errors(tasks),
    }


# 十六进制标识(任务 id 32 位、账号指纹 64 位、incarnation 32 位)。
# 前后不能紧贴十六进制字符,避免把长串截一半。
_DIAG_HEX_ID = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{16,}(?![0-9a-f])")
# 9 位以上长数字:B 站 UID 是 5–10 位,9 位起才可能是账号级标识。
_DIAG_LONG_DIGITS = re.compile(r"\d{9,}")
# 凭据参数(与 downloader._redact_reason 的口径一致,这里是第二道闸)。
# fingerprint / incarnation 不是凭据,但它们的**值**是账号标识,连参数名一起
# 压掉最省心(诊断文本里没有需要保留这两个词的地方)。
_DIAG_CREDENTIAL = re.compile(
    r"(?i)(?:sessdata|bili_jct|dedeuserid|access_key|csrf|fingerprint|incarnation)"
    r"\s*[=:]\s*\S+")

# 「最近若干条失败原因」的上限:诊断是给用户贴进 issue 的,10 条足够定位。
_DIAG_RECENT_ERRORS_MAX = 10


def _scrub_diagnostic_text(text, *, mask_digits: bool = True) -> str:
    """把一段自由文本里的凭据与账号标识压掉。

    凭据参数整对替换成 ``<credential>``(连参数名也不留:导出可能被贴进公开
    issue,``SESSDATA`` 这种字样本身就不该出现在那里)。``mask_digits`` 只对
    失败原因开启:错误文本里可能带 UP UID;而启动自检的文件名里有
    ``.corrupt-<时间戳>``(时间戳是允许保留的事实)。
    """
    raw = str(text or "")
    if not raw:
        return ""
    raw = _DIAG_CREDENTIAL.sub("<credential>", raw)
    raw = _DIAG_HEX_ID.sub("<id>", raw)
    if mask_digits:
        raw = _DIAG_LONG_DIGITS.sub("<n>", raw)
    return raw


def _diagnostic_display_path(raw) -> str:
    """本机路径 → 可导出的展示路径(家目录折叠成 ``~``)。

    诊断 JSON 会被用户贴进 issue:家目录名属于身份信息,打包扫描器的关键词
    表也把家目录名当泄露词。折叠后既保留「文件在哪」的信息,又不泄露用户名。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    expanded = os.path.abspath(os.path.expanduser(text))
    home = os.path.expanduser("~")
    if home and home not in ("/", "\\"):
        if expanded == home:
            return "~"
        # rstrip 只去掉结尾的分隔符:Windows 的家目录本身不带尾反斜杠。
        prefix = home.rstrip("\\/") + os.sep
        if expanded.startswith(prefix):
            return "~" + os.sep + expanded[len(prefix):]
    return expanded


def _diagnostic_notices() -> list[dict]:
    """启动自检:只留 kind / detail / at / count。

    ``record_startup_notice`` 的 ``file`` / ``backup`` 是**绝对路径**(带家目录与
    数据目录),诊断导出不要它们;``detail`` 里已经有文件名。
    """
    notices = []
    for notice in storage.get_startup_notices():
        entry = {
            "kind": str(notice.get("kind") or ""),
            "detail": _scrub_diagnostic_text(notice.get("detail") or "",
                                             mask_digits=False),
            "at": int(notice.get("at") or 0),
        }
        count = notice.get("count")
        if isinstance(count, int):
            entry["count"] = count
        notices.append(entry)
    return notices


def _diagnostic_auth() -> dict:
    """登录来源与状态。**只读本机认证上下文,不产生任何上游请求**。

    本机不缓存昵称(``get_login_status`` 的昵称来自 nav 接口),所以
    ``nickname`` 恒为空串——不为了一个昵称去打 B 站。指纹 / incarnation /
    generation / Cookie 一律不出现在响应里(INV-AUTH-04)。
    """
    try:
        context = auth.get_auth_context()
    except Exception as exc:  # noqa: BLE001 - 诊断接口不该因此 500
        log.warning("诊断:读取认证上下文失败:%s", exc)
        return {"source": "unknown", "logged_in": False, "nickname": ""}
    return {
        "source": str(context.get("source") or "none"),
        "logged_in": bool(context.get("authenticated")),
        "nickname": "",
    }


def _diagnostic_governor() -> dict:
    """请求治理器快照(字段白名单,与 /api/governor/status 同口径)。"""
    snapshot = governor.snapshot()
    return {
        "cooldown_until": int(snapshot.cooldown_until),
        "cooldown_seconds": int(snapshot.cooldown_seconds),
        "in_flight": int(snapshot.in_flight),
        "total_requests": int(snapshot.total_requests),
        "rate_limit_events": int(snapshot.rate_limit_events),
        "last_status": int(snapshot.last_status),
    }


# 追更生命周期里允许导出的字段(白名单:未来新增字段不会自动漏进诊断)。
_DIAG_AUTO_REFRESH_FIELDS = (
    "last_trigger", "last_started_at", "last_finished_at", "last_success_at",
    "last_error", "last_enqueued", "last_partial_errors",
    "last_rate_limited", "cooldown_until", "next_run_at",
    "running", "scheduler_running",
)


def _diagnostic_auto_refresh() -> dict:
    """追更最近一轮状态(``get_status`` 只读内存,不触发新一轮检查)。"""
    status = auto_refresh.get_status()
    result = {key: status.get(key) for key in _DIAG_AUTO_REFRESH_FIELDS}
    if result.get("last_error"):
        result["last_error"] = _scrub_diagnostic_text(
            downloader._redact_reason(result["last_error"]))
    return result


def _diagnostic_tasks(tasks: list[dict]) -> dict:
    """任务统计:总数 / 各状态计数 / 已完成的总字节。

    ``total_bytes`` 与 ``taskstore.compute_stats`` 的累加部分同口径(只累加
    ``status == done`` 的 ``downloaded_bytes``),但**不做**它的目录回退扫描:
    诊断要的是「任务记录说下载了多少」,和每次打开抽屉都去 rglob 一遍磁盘
    是两回事。这里从调用方已经取好的快照算,``list_tasks`` 的深拷贝只走一遍。
    """
    by_status: dict[str, int] = {}
    total_bytes = 0
    for task in tasks:
        status = str(task.get("status") or "unknown")
        by_status[status] = by_status.get(status, 0) + 1
        if status == "done":
            try:
                total_bytes += int(task.get("downloaded_bytes") or 0)
            except (TypeError, ValueError):
                continue
    return {
        "total": len(tasks),
        "by_status": {key: by_status[key] for key in sorted(by_status)},
        "total_bytes": total_bytes,
    }


def _diagnostic_download_dir() -> dict:
    """下载目录:展示路径 / 是否存在 / 可写 / 剩余空间。

    只用 ``shutil.disk_usage`` + ``os.access``——**不建目录、不落探测文件**,
    诊断是只读接口;也不起子进程(app.py 的既有约定)。
    """
    target = os.path.expanduser(str(config.DOWNLOAD_DIR or ""))
    info = {
        "path": _diagnostic_display_path(target),
        "exists": False,
        "writable": False,
        "free_bytes": 0,
        "total_bytes": 0,
    }
    if not target:
        return info
    info["exists"] = os.path.isdir(target)
    info["writable"] = bool(info["exists"] and os.access(target, os.W_OK))
    # 目录不存在时向上找最近的已存在祖先:用户删掉下载目录后,诊断仍能说清
    # 盘上还剩多少(逐级上溯,不然「父目录也没了」就只剩 0)。
    probe = target
    while probe and not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return info
    info["free_bytes"] = int(usage.free)
    info["total_bytes"] = int(usage.total)
    return info


def _diagnostic_recent_errors(tasks: list[dict]) -> list[dict]:
    """最近若干条失败任务的脱敏原因(最多 10 条,新的在前)。

    只给时间与原因:任务 id 是 32 位 hex、标题是用户内容,都不进诊断。
    """
    items = []
    for task in tasks:
        if str(task.get("status") or "") != "failed":
            continue
        reason = _scrub_diagnostic_text(
            downloader._redact_reason(task.get("error") or ""))
        if not reason:
            continue
        try:
            at = int(task.get("finished_at") or 0)
        except (TypeError, ValueError):
            at = 0
        items.append({"at": at, "error": reason})
    items.sort(key=lambda item: item["at"], reverse=True)
    return items[:_DIAG_RECENT_ERRORS_MAX]


def _app_version() -> str:
    """应用版本号;读不到时返回空串(不猜、不硬编码)。

    优先用桌面壳算出来的版本(``desktop.APP_VERSION``):
    打包形态下 VERSION 随 spec 的 datas 进 bundle,落点由 PyInstaller 决定,
    让 app.py 自己找文件不可靠;而 desktop.py 是打包入口,由它统一读一次
    最稳。源码形态下桌面壳不在 sys.modules 里(``python app.py`` 直接起服务),
    于是退回直接读 VERSION 文件。

    两个候选模块名:
      - ``desktop``:源码形态下有人 import 过桌面壳时命中;
      - ``__main__``:打包形态下的入口脚本——PyInstaller 把入口脚本以
        ``__main__`` 的身份执行,它**不会**以 ``desktop`` 注册进 sys.modules,
        所以必须顺带看 ``__main__``。
    """
    for module_name in ("desktop", "__main__"):
        module = sys.modules.get(module_name)
        version = getattr(module, "APP_VERSION", "") if module else ""
        if version:
            return str(version)

    import runtime_paths

    try:
        version_file = runtime_paths.base_dir() / "VERSION"
        if version_file.is_file():
            return version_file.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _yt_dlp_version() -> str:
    """yt-dlp 的版本号;读不到返回空串(不猜)。"""
    try:
        from yt_dlp.version import __version__

        return str(__version__)
    except Exception as exc:  # noqa: BLE001 - 版本信息不该让接口 500
        log.debug("读 yt-dlp 版本失败:%s", exc)
        return ""


def _ffmpeg_detector():
    """找到 ffmpeg 检测函数(桌面壳提供),找不到返回 None。

    检测逻辑放在 ``desktop.py``:那里已经管着 bundle 内置可执行目录
    (``prepare_environment`` 把 ``bundle_root()/bin`` 补进 PATH),
    「这个环境有没有 ffmpeg」是同一个问题的两面。

    本模块**不直接起子进程**——路由层不碰系统命令是既有约定
    (见 tests/test_filename_alignment.py 的契约断言)。

    实现委托给 ``downloader._ffmpeg_detector``:查找顺序只有一份,
    app.py 与下载前置检查不会因为「各自实现一遍」而给出不同的结论。

    查找顺序:
      - ``__main__``:打包形态下入口脚本以 ``__main__`` 的身份执行,
        ``desktop`` 不会被注册进 sys.modules,只能从这儿取;
      - ``import desktop``:源码形态(以及测试)走这条。
    """
    return downloader._ffmpeg_detector()


def _ffmpeg_info(refresh: bool = False) -> dict:
    """ffmpeg 的可用性与版本:``{ok, version}``。

    缺 ffmpeg 是安装包形态的高频故障(音视频合并失败),所以这里给结构化
    结果而不是布尔,让界面能说出「有但版本多少」。

    **口径的唯一来源是 ``downloader.ffmpeg_status``**——它与下载前置检查
    (``downloader.ffmpeg_available``)走同一个函数。两边各写一份判定的
    后果是界面说「有 ffmpeg」而下载却失败,或反过来。

    响应里**不含可执行文件路径**:那是本机信息,不该从接口出去。
    """
    return downloader.ffmpeg_status(refresh=refresh)


@app.route("/api/app/quit", methods=["POST"])
@api_errors
def app_quit():
    """请求退出应用(仅打包版)。

    桌面壳有个守护线程盯着数据目录里的 quit.request:看到就优雅停掉
    HTTP 服务、关窗口、退出进程。走文件而不是直接杀进程,是为了让
    正在写的任务记录能落盘(直接 os._exit 会打断持久化)。
    """
    import runtime_paths

    if not runtime_paths.is_frozen():
        raise ApiError(400, "not_packaged",
                       "源码运行模式下请在启动终端按 Ctrl-C 退出")
    request_file = runtime_paths.data_dir() / "quit.request"
    try:
        request_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as exc:
        raise ApiError(500, "quit_failed", f"无法写入退出请求:{exc}") from exc
    return jsonify({"ok": True})


if __name__ == "__main__":
    config.validate_server_mode()
    if config.BIND_HOST == "127.0.0.1":
        print(f"\n  浏览器打开: http://localhost:{PORT}\n")
    else:
        print(f"\n  远程访问模式：监听 {config.BIND_HOST}:{PORT}，"
              f"白名单 {len(config.TRUSTED_HOSTS)} 项，访问口令已启用\n")
    pagecache.purge_stale()  # 清掉超 30 天没更新的缓存文件
    auto_refresh.start_loop()  # 订阅追更轮询(间隔见 config.AUTO_REFRESH_MINUTES)
    # 启动自检:状态文件被损坏备份过 / 超限 / 迁移过,都在控制台点名,
    # 免得用户的下载历史「凭空消失」而没有任何线索。
    for _notice in storage.get_startup_notices():
        print(f"  [启动自检] {_notice.get('detail', _notice)}")
    app.run(host=config.BIND_HOST, port=PORT, debug=False, threaded=True,
            use_reloader=False)
