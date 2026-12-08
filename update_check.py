"""检查 GitHub 上有没有新版本(TECH-17 · 产品方案 PROD-16)。

这是本应用第一个**非 B 站**的出站目标。信任边界与例外理由登记在
`docs/architecture/07-security-privacy.md`,这里是它的实现。

三条硬约束贯穿全模块:

1. **目标主机写死**。只有 `api.github.com` 一个,仓库坐标是模块常量。
   本模块**不读** query / 表单 / body——没有任何用户输入能进 URL,
   因此不存在「把 URL 参数当 SSRF 口子」的可能。
2. **不带凭据**。不带 Cookie / Authorization / 账号标识 / 任务信息 / 本机路径;
   请求头最小化(UA + Accept + API 版本);日志只记结论,不记响应体。
3. **不经 B 站的 `request_governor`**。那个治理器的冷却是**账号级**的、
   **不区分目标主机**:GitHub 的一次 429 会被当成「B 站限流」把整个应用拖进
   冷却;反过来,B 站冷却期间它也会把这次检查拦掉(用户明明在查 GitHub,
   却因为 B 站在风控而查不到)。本模块自带超时与失败处理,不带任何共享冷却。

失败一律返回**结构化结果**(`{"ok": False, "reason": ...}`)而不是抛异常:
用户点一下「检查更新」不该看到「服务器处理失败」。

只报告版本号与 Release 页链接,**不自动下载、不自动安装**。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple, Optional
from urllib.parse import quote, urljoin, urlsplit

import requests

import runtime_paths

log = logging.getLogger("bd.update")


# ---------------------------------------------------------------------------
# 出站目标(写死;不接受任何用户输入)
# ---------------------------------------------------------------------------

API_HOST = "api.github.com"
REPO_OWNER = "EkkoEzio"
REPO_NAME = "bilibili-downloader"

RELEASES_LATEST_URL = (
    f"https://{API_HOST}/repos/{REPO_OWNER}/{REPO_NAME}/releases/latest")
RELEASES_PAGE = f"https://github.com/{REPO_OWNER}/{REPO_NAME}/releases"

# 超时 5 秒(产品方案 PROD-16 的约束)。requests 的 timeout 是
# 「连接 + 读」各自的上限,不是整段的墙钟上限——真要对齐整段 5 秒
# 得自己掐表,那点收益不值这个复杂度。
TIMEOUT_SECONDS = 5.0

# 同主机重定向最多跟几跳(GitHub API 正常不重定向;真发生了也只是
# 路径级变化)。跨主机重定向一律拒绝,不做「换个主机继续」。
MAX_REDIRECTS = 3

# 请求头:最小必要集合。没有 Cookie、没有 Authorization、没有账号标识、
# 没有本地版本号、没有本机路径——UA 是固定字符串,不带版本指纹。
REQUEST_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "bili-downloader-update-check",
    "X-GitHub-Api-Version": "2022-11-28",
}

# 结果缓存(进程内)。成功 1 小时:一个用户一天最多打 GitHub 24 次,
# 远低于匿名 API 的 60 次/小时配额。失败只缓存 5 分钟:失败多半是
# 网络问题(离线/超时)——这类失败根本没到 GitHub,不消耗配额,缓存短
# 一点让用户修好网络后马上能重试;但也要挡住「狂点」:5 分钟最多 12 次
# 失败请求,加上成功后每小时 1 次,总量离 60 次/小时还远。
CACHE_TTL_SECONDS = 3600
FAILURE_CACHE_TTL_SECONDS = 300


# ---------------------------------------------------------------------------
# 版本号解析与比较(语义化版本,逐段比数字)
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<pre>[0-9A-Za-z][0-9A-Za-z.-]*))?"
    r"(?:\+(?P<build>[0-9A-Za-z][0-9A-Za-z.-]*))?$"
)


class Version(NamedTuple):
    """解析后的版本号。

    ``prerelease`` 是预发布标识符元组,空元组 = 正式版。
    ``raw`` 是原始文本(例如 ``v2.14.0``),展示时用它,免得再拼一次。
    """

    major: int
    minor: int
    patch: int
    prerelease: tuple
    raw: str

    @property
    def core(self) -> tuple:
        return (self.major, self.minor, self.patch)


def parse_version(text: Any) -> Optional[Version]:
    """把 ``v2.14.0`` / ``2.13.1`` / ``2.14.0-beta.1`` 解析成 Version。

    解析不了就返回 None——调用方据此走「无法比较」的分支,**不抛异常**。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    matched = _VERSION_RE.match(raw)
    if not matched:
        return None
    pre = matched.group("pre")
    identifiers: tuple = ()
    if pre:
        identifiers = tuple(part for part in pre.split(".") if part)
    return Version(
        major=int(matched.group("major")),
        minor=int(matched.group("minor")),
        patch=int(matched.group("patch")),
        prerelease=identifiers,
        raw=raw,
    )


def _prerelease_key(identifiers: tuple) -> tuple:
    """预发布标识符的排序键(语义化版本的规则)。

    纯数字标识符的优先级**低于**字母标识符;数字之间按数值比;
    字母之间按 ASCII 比;位数多的一段在前面都相等时优先级更高
    (Python 的元组比较天然满足最后一条)。
    """
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in identifiers
    )


def compare_versions(left: Any, right: Any) -> Optional[int]:
    """比较两个版本号:-1 = left 更旧,0 = 相同,1 = left 更新。

    **按语义化版本逐段比数字**,不是字符串比大小——字符串比较会把
    ``2.9.0`` 判成比 ``2.13.0`` 新(因为 '9' > '1')。

    任一侧解析不了就返回 None(调用方当成「比较不出来」,不崩)。
    """
    a = parse_version(left)
    b = parse_version(right)
    if a is None or b is None:
        return None
    if a.core != b.core:
        return -1 if a.core < b.core else 1
    # 核心版本相同:正式版高于任何预发布版
    if not a.prerelease and b.prerelease:
        return 1
    if a.prerelease and not b.prerelease:
        return -1
    if a.prerelease == b.prerelease:
        return 0
    return -1 if _prerelease_key(a.prerelease) < _prerelease_key(b.prerelease) else 1


# ---------------------------------------------------------------------------
# 本地版本
# ---------------------------------------------------------------------------

def read_local_version() -> str:
    """读本地版本号(``VERSION`` 文件);读不到返回空串(不猜)。

    打包形态下 ``VERSION`` 随 spec 的 datas 进 bundle,落点就是
    ``runtime_paths.base_dir()``;源码形态下是项目根。两处都试。
    """
    candidates = []
    try:
        candidates.append(runtime_paths.base_dir() / "VERSION")
    except Exception:  # noqa: BLE001 - 路径推不出来就当没有
        pass
    try:
        candidates.append(Path(__file__).resolve().parent / "VERSION")
    except Exception:  # noqa: BLE001
        pass
    for version_file in candidates:
        try:
            if version_file.is_file():
                value = version_file.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except OSError:
            continue
    return ""


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class _NoAuth(requests.auth.AuthBase):
    """空认证:显式占住 auth 位,requests 才不会去读 ~/.netrc。

    requests 只在「trust_env 且没给 auth」时才把 ~/.netrc 里匹配
    api.github.com 的账号拼成 Basic Auth 发出去——匿名的检查更新会带着
    开发者/用户的 GitHub 凭据出门(2026-12-07 审查)。不能用
    ``Session.trust_env = False``:那会连 HTTPS_PROXY / CA 环境变量一起
    关掉,经代理访问 GitHub 的部署会直接断网。
    """

    def __call__(self, request):
        return request


_NO_AUTH = _NoAuth()


def _http_get(url: str, **kwargs):
    """本模块**唯一**的出网入口。

    单独包一层是为了可测:测试替换这个函数即可拦截请求,不必去改
    全局 ``requests.get``(那会波及同进程里其它模块的桩)。
    """
    return requests.get(url, auth=_NO_AUTH, **kwargs)


def _get_header(headers: Any, name: str) -> str:
    """取一个响应头(大小写不敏感);取不到返回空串。"""
    if not headers:
        return ""
    try:
        items = list(headers.items())
    except AttributeError:
        return ""
    lowered = name.lower()
    for key, value in items:
        if str(key).lower() == lowered:
            return str(value or "")
    return ""


def _same_host_redirect(location: str, current_url: str) -> str:
    """重定向目标解析:只接受同主机(``api.github.com``)的 https 目标。

    跨主机返回空串——GitHub API 正常不重定向,真跳到别处时我们宁可
    停下来报错,也不把请求送出去。相对路径按当前 URL 解析。
    """
    raw = str(location or "").strip()
    if not raw:
        return ""
    try:
        absolute = urljoin(current_url, raw)
        parts = urlsplit(absolute)
    except ValueError:
        return ""
    if parts.scheme != "https":
        return ""
    if (parts.hostname or "").lower() != API_HOST:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    # 只认标准端口:api.github.com:8443 是另一套服务,不该被当成同一个目标。
    if port not in (None, 443):
        return ""
    return absolute


def _fetch_latest_release() -> dict:
    """向 GitHub 要最新 Release。

    返回 ``{"ok": True, "tag_name": ..., "html_url": ...}`` 或
    ``{"ok": False, "reason": ..., "message": ...}``。**不抛异常**。
    """
    url = RELEASES_LATEST_URL
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            response = _http_get(
                url,
                headers=dict(REQUEST_HEADERS),
                timeout=TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except (requests.exceptions.Timeout, TimeoutError):
            log.warning("检查更新超时(%.0fs)", TIMEOUT_SECONDS)
            return {"ok": False, "reason": "timeout",
                    "message": "检查更新超时，请检查网络后重试"}
        except requests.exceptions.RequestException as exc:
            log.warning("检查更新请求失败:%s", type(exc).__name__)
            return {"ok": False, "reason": "network_error",
                    "message": "连不上 GitHub，请检查网络后重试"}
        except Exception as exc:  # noqa: BLE001 - 桩件/未知异常也不外泄
            log.warning("检查更新请求异常:%s", type(exc).__name__)
            return {"ok": False, "reason": "network_error",
                    "message": "连不上 GitHub，请检查网络后重试"}

        status = int(getattr(response, "status_code", 0) or 0)
        headers = getattr(response, "headers", None)

        if status in (301, 302, 303, 307, 308):
            target = _same_host_redirect(
                _get_header(headers, "Location"), url)
            if not target:
                log.warning("检查更新遇到跨主机重定向,已拒绝")
                return {"ok": False, "reason": "redirect_blocked",
                        "message": "GitHub 指向了其它站点，出于安全考虑已停止检查"}
            url = target
            continue

        if status == 200:
            payload = _parse_json_body(response)
            if payload is None:
                return {"ok": False, "reason": "invalid_response",
                        "message": "GitHub 的响应格式变了，暂时无法检查更新"}
            tag = str(payload.get("tag_name") or "").strip()
            html_url = str(payload.get("html_url") or "").strip()
            if not tag:
                return {"ok": False, "reason": "invalid_response",
                        "message": "GitHub 的响应里没有版本号"}
            return {"ok": True, "tag_name": tag, "html_url": html_url}

        if status in (403, 429):
            # 公开仓库的匿名 GET,403/429 现实里就是频率超限(额度用尽或
            # 被风控)。GitHub 未认证配额是 60 次/小时/IP。
            log.warning("检查更新被 GitHub 限流 status=%s", status)
            return {"ok": False, "reason": "rate_limited",
                    "message": "GitHub 请求受限（访问太频繁），请稍后再试"}
        if status == 404:
            return {"ok": False, "reason": "no_release",
                    "message": "GitHub 上还没有发布版本"}
        log.warning("检查更新收到异常状态 status=%s", status)
        return {"ok": False, "reason": "http_error",
                "message": f"GitHub 返回了 HTTP {status}，暂时无法检查更新"}

    return {"ok": False, "reason": "too_many_redirects",
            "message": "GitHub 跳转次数过多，已停止检查"}


def _parse_json_body(response: Any) -> Optional[dict]:
    """从响应里取 JSON 对象;解析不了返回 None。

    用 ``json.loads(response.text)`` 而不是 ``response.json()``:前者
    只依赖 ``text`` 属性,桩件更好写,也不挑编码器。
    """
    try:
        text = getattr(response, "text", "") or ""
        payload = json.loads(text)
    except Exception:  # noqa: BLE001 - 坏 JSON 不是异常路径
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _safe_release_url(html_url: str, tag: str) -> str:
    """Release 页链接:优先用 GitHub 给的 html_url,但要验主机。

    上游响应是「半可信」的——它可以给我们一个任意外链。用常量拼的
    兜底链接永远安全,所以 html_url 不合格就丢掉它。
    """
    candidate = str(html_url or "").strip()
    if candidate:
        try:
            parts = urlsplit(candidate)
        except ValueError:
            parts = None
        if parts is not None and parts.scheme == "https" and \
                (parts.hostname or "").lower() in ("github.com", "www.github.com"):
            return candidate
    if tag:
        return f"{RELEASES_PAGE}/tag/{quote(tag, safe='')}"
    return RELEASES_PAGE


# ---------------------------------------------------------------------------
# 结果组装
# ---------------------------------------------------------------------------

def _base_result(local: str) -> dict:
    """结构化结果的字段契约(前端按这些字段渲染)。

    - ``ok``:这次检查本身成功没有(联网/解析层面);
    - ``update_available``:有没有可提示的稳定版更新(预发布版不算);
    - ``current_version`` / ``latest_version``:本地与远端版本号;
    - ``latest_is_prerelease``:远端是预览版;
    - ``release_url``:Release 页链接(只给 github.com);
    - ``reason``:稳定的机器可读原因码(失败时非空);
    - ``message``:可直接展示的中文文案;
    - ``checked_at``:真正发请求的时刻(unix 秒);
    - ``from_cache``:本次结果是缓存里的;
    - ``retry_after_seconds``:距离下次真正发请求还有多少秒。
    """
    return {
        "ok": False,
        "update_available": False,
        "current_version": local,
        "latest_version": "",
        "latest_is_prerelease": False,
        "release_url": "",
        "reason": "",
        "message": "",
        "checked_at": int(time.time()),
        "from_cache": False,
        "retry_after_seconds": 0,
    }


def _failure(local: str, reason: str, message: str) -> dict:
    result = _base_result(local)
    result["reason"] = str(reason)
    result["message"] = str(message)
    return result


def _evaluate(local: str) -> dict:
    """取远端版本并与本地比较,产出结构化结果。"""
    fetched = _fetch_latest_release()
    if not fetched.get("ok"):
        return _failure(local, fetched.get("reason", "network_error"),
                        fetched.get("message", "检查更新失败"))

    tag = str(fetched.get("tag_name") or "").strip()
    remote = parse_version(tag)
    if remote is None:
        return _failure(local, "invalid_version",
                        "GitHub 上的版本号无法识别")

    comparison = compare_versions(tag, local)
    if comparison is None:
        # 本地版本读不出来(VERSION 缺失/损坏):远端版本仍然是有用的事实,
        # 一并带出去;但「有没有新版」无法判断,所以不提示升级。
        result = _failure(local, "invalid_local_version",
                          "本地版本号无法识别，无法比较")
        result["latest_version"] = tag
        result["latest_is_prerelease"] = bool(remote.prerelease)
        result["release_url"] = _safe_release_url(fetched.get("html_url", ""), tag)
        return result

    is_prerelease = bool(remote.prerelease)
    # 预发布版**不提示升级**:对外发布的安装包没有配套的预发布产物,
    # 引导普通用户去装 beta 是给自己添售后。远端若是更新的预发布版,
    # 仍然报「已是最新」并把预览版号带出去(前端可选择提示一句)。
    update_available = comparison > 0 and not is_prerelease

    if update_available:
        message = f"发现新版本 {tag}"
    elif comparison > 0:
        message = f"当前已是最新版本（预览版 {tag} 暂不推荐）"
    else:
        message = "当前已是最新版本"

    result = _base_result(local)
    result.update({
        "ok": True,
        "update_available": update_available,
        "latest_version": tag,
        "latest_is_prerelease": is_prerelease,
        "release_url": _safe_release_url(fetched.get("html_url", ""), tag),
        "reason": "",
        "message": message,
    })
    return result


# ---------------------------------------------------------------------------
# 缓存(进程内)
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
# 同一时刻只允许一个出站请求:用户连点两下不应该打两次 GitHub。
_fetch_lock = threading.Lock()
_cache: dict = {}


def _cache_get(local: str = "") -> Optional[dict]:
    """取缓存项;``local`` 与缓存里记的不一致时视为没有缓存。

    本地版本在运行期不会变,但测试会换它——缓存按本地版本分键,
    免得「拿旧版本的结论去回答新版本的提问」。
    """
    now = time.time()
    with _cache_lock:
        entry = _cache.get("entry")
        if not entry:
            return None
        if entry["expires_at"] <= now:
            _cache.pop("entry", None)
            return None
        if local and entry.get("local_version") and \
                entry["local_version"] != local:
            return None
        return entry


def _cache_put(result: dict, ttl: int) -> None:
    with _cache_lock:
        _cache["entry"] = {
            "result": dict(result),
            "local_version": str(result.get("current_version") or ""),
            "expires_at": time.time() + max(0, int(ttl)),
        }


def clear_cache() -> None:
    """清掉缓存(测试用;线上没有需要它的场景)。"""
    with _cache_lock:
        _cache.pop("entry", None)


def check_for_update(*, local_version: str = "") -> dict:
    """检查有没有新版本;返回结构化结果。

    ``local_version`` 为空时自己读 ``VERSION`` 文件。**不抛异常**——
    任何失败都变成 ``{"ok": False, "reason": ...}``。

    结果在进程内缓存:成功 1 小时,失败 5 分钟(见常量处的理由)。
    """
    local = str(local_version or "").strip() or read_local_version()

    entry = _cache_get(local)
    if entry is not None:
        return _cached_result(entry)

    with _fetch_lock:
        # 等锁期间另一个线程可能已经查过了:再查一次缓存,省一次请求。
        entry = _cache_get(local)
        if entry is not None:
            return _cached_result(entry)
        try:
            result = _evaluate(local)
        except Exception as exc:  # noqa: BLE001 - 任何意外都不外泄
            log.warning("检查更新时发生意外错误:%s", type(exc).__name__)
            result = _failure(local, "internal_error", "检查更新时发生意外错误")
        ttl = CACHE_TTL_SECONDS if result.get("ok") else FAILURE_CACHE_TTL_SECONDS
        result["retry_after_seconds"] = ttl
        _cache_put(result, ttl)
        return dict(result)


def _cached_result(entry: dict) -> dict:
    result = dict(entry["result"])
    result["from_cache"] = True
    result["retry_after_seconds"] = max(
        0, int(entry["expires_at"] - time.time()))
    return result
