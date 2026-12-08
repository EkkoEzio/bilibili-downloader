"""B 站读接口客户端：账号数据按 fingerprint + incarnation + generation 隔离。

所有慢请求先取得同一份认证上下文与 Cookie 快照，返回/写缓存前再次确认
完整上下文仍有效。账号、生命期或代际切换前发出的旧请求可以完成网络 I/O，
但不得污染当前缓存，也不会作为当前认证上下文的成功响应返回。
"""
import base64
import hashlib
import json
import logging
import math
import random
import re
import string
import threading
import time
import urllib.parse
import uuid
from typing import Optional

import requests

import up_list
from bilibili_auth import (
    AuthContextChangedError,
    BROWSER_HEADERS,
    _cookiejar_value,
    _session_lock,
    commit_if_current,
    get_auth_context,
    get_cookiejar,
    is_auth_context_current,
)
from request_governor import (UpstreamError, UpstreamRateLimitError, governed_get,
                               governor)

NAV_API = "https://api.bilibili.com/x/web-interface/nav"
log = logging.getLogger("bd.bilibili_api")

# 顶层 requests.api.get 的原始实现:测试把它替换成桩时,_get 要让路给桩。
_requests_get = requests.get


class NotLoggedInError(RuntimeError):
    """预期内的未登录状态（cookiejar 缺失），不是未知异常。

    API 层把它映射成 401 auth_required，让前端提示「请先登录」而不是
    「服务器处理失败」；继承 RuntimeError 保持既有 except 兼容。
    """


class PagedFetchTruncatedError(RuntimeError):
    """分页预算用尽，但上游仍声明还有下一页。

    PROD-03 同批修的静默截断：以前 `_paged_get` 在 `max_pages` 用尽且
    `has_more` 仍为真时直接返回已取条数，调用方把它当完整列表——收藏夹
    内容在 400 条处被裁掉却「通过」了 500 条的上限检查，等于静默裁剪。
    `items` 只给仍需要「部分列表 + 显式 truncated 标记」的调用方
    （`fetch_followings_all`）使用；其余调用方一律让它上抛。
    """

    def __init__(self, what: str, max_pages: int, ps: int,
                 items: Optional[list] = None) -> None:
        self.what = str(what)
        self.max_pages = int(max_pages)
        self.ps = int(ps)
        self.limit = self.max_pages * self.ps
        self.items = list(items or [])
        self.fetched = len(self.items)
        super().__init__(
            f"{self.what}超过读取上限：已读取 {self.fetched} 条，"
            f"读取上限 {self.limit} 条"
            f"（最多 {self.max_pages} 页 × 每页 {self.ps} 条）")


# 现有测试会把本模块符号替换成仅接受零参数的 lambda。替换时进入兼容模式，
# 不读取/写入真实认证状态；生产路径仍自动绑定完整认证上下文。
_ORIGINAL_GET_COOKIEJAR = get_cookiejar


# 带 keep-alive 连接池的会话:每次调用复用 TCP/TLS 连接,对 B 站可省
# 约 0.05–0.15s 握手(2026-11-17 实测冷连接 0.10–0.19s vs 复用 0.04–0.10s)。
# cookies/headers 仍逐调用显式传入,会话级状态不参与;urllib3 连接池线程安全。
_UPSTREAM_SESSION = requests.Session()


def _get(url: str, *, kind: str = "default", **kwargs):
    """通过统一请求治理器调用当前 requests.get（保留测试替换能力）。"""
    # 测试通过 monkeypatch.setattr(bilibili_api.requests, "get", ...) 替换
    # 顶层 requests.get;此时放过替换(测试不该走真连接池),生产才走会话。
    getter = requests.get if requests.get is not _requests_get else _UPSTREAM_SESSION.get
    return governed_get(getter, url, kind=kind, **kwargs)


def _safe_json(resp):
    try:
        data = resp.json()
        if isinstance(data, dict):
            governor.note_api_code(data.get("code"),
                                   endpoint=getattr(resp, "url", ""))
        return data
    except UpstreamRateLimitError:
        raise
    except Exception:
        return None


def _context_key(context) -> Optional[tuple]:
    """仅已确认账号身份的完整 incarnation context 可作为缓存命名空间。"""
    if not isinstance(context, dict) or context.get("authenticated") is not True:
        return None
    fingerprint = str(context.get("fingerprint") or "").lower()
    incarnation = str(context.get("incarnation") or "").lower()
    try:
        generation = int(context.get("generation"))
    except (TypeError, ValueError):
        return None
    hex_chars = set("0123456789abcdef")
    if (len(fingerprint) != 64 or any(ch not in hex_chars for ch in fingerprint)
            or len(incarnation) != 32
            or any(ch not in hex_chars for ch in incarnation)
            or generation < 0):
        return None
    return (str(context.get("source") or "none"), fingerprint,
            incarnation, generation)


def _ensure_context_current(context) -> None:
    if context is not None and not is_auth_context_current(context):
        raise AuthContextChangedError("登录状态已变化，请重试")


def _auth_session(context=None):
    """取得一致的 ``(context, cookiejar)``；测试桩维持旧零参数契约。"""
    if context is not None:
        snapshot = dict(context)
        _ensure_context_current(snapshot)
        cookiejar = get_cookiejar(snapshot)
        _ensure_context_current(snapshot)
        return snapshot, cookiejar

    if get_cookiejar is not _ORIGINAL_GET_COOKIEJAR:
        return None, get_cookiejar()

    # Cookie 首次暴露 DedeUserID 时认证层会升级 generation，重取即可。
    for _ in range(3):
        snapshot = get_auth_context()
        cookiejar = get_cookiejar()
        if is_auth_context_current(snapshot):
            return snapshot, cookiejar
    raise AuthContextChangedError("登录状态正在切换，请稍后重试")


def _commit_data_cache(context, update) -> bool:
    """把短内存提交与认证切换串行化；未确认账号时禁止缓存。"""
    key = _context_key(context)
    if key is None:
        _ensure_context_current(context)
        return False

    def commit():
        with _fetch_lock:
            update(key)
        return True

    return bool(commit_if_current(context, commit))


def _my_mid(cj) -> Optional[int]:
    try:
        resp = _get(NAV_API, cookies=cj, headers=BROWSER_HEADERS, timeout=10)
        data = _safe_json(resp)
        return (data or {}).get("data", {}).get("mid")
    except UpstreamRateLimitError:
        raise
    except Exception:
        return None


def _duration_seconds(it: dict) -> int:
    """条目时长(秒)。优先数值 duration;只有 "MM:SS" 的 length 串时解析它。

    关注动态走 space 投稿 vlist,条目里只有 length 字符串、没有数值 duration,
    不解析就会整页缺时长角标(2026-11-11 复查:首页有、关注动态全没有)。
    length 也可能是秒数(不同接口口径不一),所以先按数值解析再退回时间串。
    """
    raw = it.get("duration")
    if raw not in (None, ""):
        try:
            seconds = int(float(raw))
            if seconds > 0:
                return seconds
        except (TypeError, ValueError):
            pass
    parts = str(it.get("length") or "").strip().split(":")
    if not 1 <= len(parts) <= 3:
        return 0
    try:
        total = 0
        for part in parts:
            total = total * 60 + int(part)
    except (TypeError, ValueError):
        return 0
    return total if total > 0 else 0


def _stat_counts(it: dict) -> tuple[str, str]:
    """播放数与点赞数的中文短格式,各接口口径不一致,这里统一兜底。

    B 站不同列表接口把计数放在不同容器里:投稿流、历史、稍后再看放在 stat,
    收藏夹资源放在 cnt_info;而且有的接口(稍后再看、合集内容)只给播放、
    没有点赞。取不到一律返回空串,前端按字段有无决定是否显示该指标 ——
    这样各页面共用同一套卡片字段,差异只体现在数据本身,不再体现在卡片外观。
    """
    def pick(*values):
        for value in values:
            if value not in (None, ""):
                return value
        return None

    stat = it.get("stat") if isinstance(it.get("stat"), dict) else {}
    cnt = it.get("cnt_info") if isinstance(it.get("cnt_info"), dict) else {}
    view = pick(stat.get("view"), stat.get("play"), cnt.get("play"), cnt.get("view"),
                it.get("play"), it.get("view"))
    like = pick(stat.get("like"), cnt.get("like"), it.get("like"))
    return _format_count(view), _format_count(like)


def _video_item(it: dict, *, owner_key="owner", name_key="name", pic_key="pic",
                view_at_key="view_at", mark_invalid=False, **extra) -> dict:
    """把 B 站各接口的原始条目归一化成前端统一的视频卡字段。"""
    owner = (it.get(owner_key) or {}) if owner_key else {}
    bvid = it.get("bvid") or ""
    title = it.get("title") or ""
    if mark_invalid and it.get("attr"):
        title = title or "已失效视频"
    stat_view, stat_like = _stat_counts(it)
    item = {
        "bvid": bvid,
        "title": title,
        "uploader": (owner.get(name_key) or "") if owner_key else (it.get(name_key) or ""),
        "uploader_mid": owner.get("mid") if owner_key else None,
        "thumbnail": (it.get(pic_key) or "").replace("http:", "https:"),
        "duration": _duration_seconds(it),
        "url": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
        # 播放/点赞:所有视频列表页共用同一口径,取不到就是空串
        "stat_view": stat_view,
        "stat_like": stat_like,
    }
    if view_at_key:
        item["view_at"] = it.get(view_at_key, 0) or 0
    if extra:
        item.update(extra)
    return item


def _paged_get(url: str, base_params: dict, *, what: str, max_pages: int, ps: int,
               gap: float = 0.3, mid_param: str = "", parse,
               context=None, cookiejar=None) -> list:
    """通用分页拉取；整轮分页固定使用一份认证快照。

    页数预算用尽而上游仍声明 ``has_more`` 时抛 ``PagedFetchTruncatedError``
    （PROD-03）：以前这里直接返回已取部分，调用方无法分辨「取完了」与
    「被页数预算裁掉了」。静默截断会让上限判定、基线、追更去重全部失真。
    """
    if cookiejar is None:
        context, cookiejar = _auth_session(context)
    else:
        _ensure_context_current(context)
    if cookiejar is None:
        raise NotLoggedInError(f"未登录,无法获取{what}")
    if mid_param:
        mid = _my_mid(cookiejar)
        if not mid:
            raise UpstreamError("无法获取用户 ID")
        base_params = {**base_params, mid_param: mid}
    out = []
    truncated = False
    for pn in range(1, max_pages + 1):
        resp = _get(url, cookies=cookiejar, headers=BROWSER_HEADERS,
                    params={**base_params, "pn": pn, "ps": ps}, timeout=12)
        data = _safe_json(resp)
        if not data or data.get("code") != 0:
            raise UpstreamError((data or {}).get(
                "message", f"获取{what}失败(可能被风控,稍后再试)"))
        items, has_more = parse(data.get("data") or {}, len(out))
        out.extend(items)
        if not has_more:
            break
        if pn >= max_pages:
            truncated = True
            break
        if gap:
            time.sleep(gap)
    # 认证上下文校验先于截断判定:账号切换中途发生时,调用方应看到
    # AuthContextChangedError(旧账号数据不得作为新账号结果返回),
    # 而不是一条「读超上限」。
    _ensure_context_current(context)
    if truncated:
        raise PagedFetchTruncatedError(what, max_pages, ps, out)
    return out


def fetch_history(page: int = 1, size: int = 50, *, context=None) -> list[dict]:
    """拉取观看历史；返回归一化的视频列表（最新在前）。"""
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法获取观看历史")
    last = None
    for attempt in range(3):
        try:
            resp = _get("https://api.bilibili.com/x/v2/history",
                        cookies=cookiejar, headers=BROWSER_HEADERS,
                        params={"pn": page, "ps": min(size, 100)}, timeout=12)
            # 上游对风控可能回 200+HTML:裸 resp.json() 会抛 JSONDecodeError
            # 直接变 500,_safe_json 统一防御(成功路径内部已上报 api code)。
            data = _safe_json(resp)
            break
        except requests.RequestException as exc:
            last = exc
            time.sleep(1 + attempt)
    else:
        raise UpstreamError(f"网络错误(已重试 3 次):{last}")
    if not isinstance(data, dict) or data.get("code") != 0:
        raise UpstreamError((data or {}).get("message", "获取失败")
                           if isinstance(data, dict) else "获取失败")
    items = []
    for it in data.get("data", []) or []:
        dur = it.get("duration", 0)
        watched = max(0, int(it.get("progress") or 0))
        pct = round(watched / dur * 100, 1) if dur else 0
        items.append(_video_item(it, watched_seconds=watched, watched_pct=pct))
    _ensure_context_current(context)
    return items


def fetch_watchlater(*, context=None) -> list[dict]:
    """拉取「稍后再看」列表。"""
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法获取稍后再看")
    resp = _get("https://api.bilibili.com/x/v2/history/toview",
                cookies=cookiejar, headers=BROWSER_HEADERS, timeout=12)
    data = _safe_json(resp)
    if not data or data.get("code") != 0:
        raise UpstreamError((data or {}).get("message", "获取稍后再看失败"))
    # toview 条目自带 pubdate(发布时间):与首页卡片同一口径展示。
    # 原映射 tview_at 在该接口里不存在,发布时间一直显示为空(2026-11-18 用户反馈)。
    out = [_video_item(it, view_at_key="pubdate")
           for it in (data.get("data", {}) or {}).get("list", []) or []]
    _ensure_context_current(context)
    return out


def fetch_video_view(bvid: str, *, context=None) -> Optional[dict]:
    """view 接口:单视频的标题/时长/分 P cid。任何失败返回 None。

    在线播放解析的快速路径第一步:yt-dlp 完整提取一次要 2s+(秒级 CPU 大户),
    这个轻接口实测约 0.25s。失败(番剧走不了 BV、风控、未登录)由调用方
    回落 yt-dlp,行为与旧路径一致。
    """
    try:
        context, cookiejar = _auth_session(context)
    except AuthContextChangedError:
        # 账号正在切换不是「这次没拿到」:吞掉会让批量轻路径带着失效上下文
        # 匿名回落 yt-dlp,不回 409(INV-AUTH-02,2026-12-07 审查)。
        raise
    except Exception:
        return None
    if cookiejar is None:
        return None
    try:
        resp = _get("https://api.bilibili.com/x/web-interface/view",
                    cookies=cookiejar, headers=BROWSER_HEADERS,
                    params={"bvid": bvid}, timeout=10)
        data = _safe_json(resp)
        if not isinstance(data, dict) or data.get("code") != 0:
            return None
        view = data.get("data") or None
        _ensure_context_current(context)
        return view
    except UpstreamRateLimitError:
        # 风控不是「这次解析没拿到」的普通失败:吞掉会让追更把 412 当成
        # 「该稿 view 失败、下一轮再试」,既不短路账号级冷却也不落 rate_limited
        # 状态。与 _safe_json / parsing 轻路径的既有语义一致,原样上抛。
        raise
    except Exception:
        return None


def fetch_playurl(bvid: str, cid: int, *, context=None) -> Optional[dict]:
    """playurl 接口:按登录态返回 DASH 直链(与官方网页播放器同源)。

    未签名的历史端点对登录 Cookie 仍完整生效(2026-11-20 实测 code=0);
    fnval=4048 拉全 DASH 标志位(含 HDR/4K/杜比/FLAC),fourk=1 允许 4K。
    失败返回 None,调用方回落 yt-dlp。
    """
    try:
        context, cookiejar = _auth_session(context)
    except AuthContextChangedError:
        raise  # 同 fetch_video_view:账号切换不是「这次没拿到」
    except Exception:
        return None
    if cookiejar is None:
        return None
    try:
        resp = _get("https://api.bilibili.com/x/player/playurl",
                    cookies=cookiejar, headers=BROWSER_HEADERS,
                    params={"bvid": bvid, "cid": cid, "qn": 127,
                            "fnval": 4048, "fourk": 1},
                    timeout=10)
        data = _safe_json(resp)
        if not isinstance(data, dict) or data.get("code") != 0:
            return None
        payload = data.get("data") or None
        _ensure_context_current(context)
        return payload
    except AuthContextChangedError:
        raise  # 解析期间账号变了:不吞成匿名结果(INV-AUTH-02)
    except Exception:
        return None


def fetch_fav_folders(*, context=None) -> list[dict]:
    """列出我的收藏夹列表。"""
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法获取收藏夹")
    mid = _my_mid(cookiejar)
    if not mid:
        raise UpstreamError("无法获取用户 ID")
    resp = _get("https://api.bilibili.com/x/v3/fav/folder/created/list-all",
                cookies=cookiejar, headers=BROWSER_HEADERS,
                params={"up_mid": mid}, timeout=12)
    data = _safe_json(resp)
    if not data or data.get("code") != 0:
        raise UpstreamError((data or {}).get("message", "获取收藏夹失败"))
    out = []
    for folder in (data.get("data", {}) or {}).get("list", []) or []:
        out.append({
            "id": folder.get("id"),
            "fid": folder.get("fid"),
            "title": folder.get("title", ""),
            "media_count": folder.get("media_count", 0),
            "cover": (folder.get("cover") or "").replace("http:", "https:"),
        })
    _ensure_context_current(context)
    return out


def fetch_collected_seasons(max_pages: int = 5, *, context=None) -> list[dict]:
    """「我追的合集/收藏夹」列表。"""
    def parse(data, _fetched):
        items = [{"id": folder.get("id"),
                  "title": folder.get("title", ""),
                  "media_count": folder.get("media_count", 0),
                  "cover": (folder.get("cover") or "").replace("http:", "https:"),
                  # 合集更新时间:前端按「自动下载优先 → 组内时间倒序」排序要用,
                  # 接口本来就带,解析时不再丢弃(零额外请求)。
                  "mtime": _int_or_zero(folder.get("mtime")),
                  # 合集 UP:卡片元信息行展示作者与关注按钮用,列表接口自带,
                  # 同样零额外请求;取不到就是空,前端自行隐藏。
                  "uploader": ((folder.get("upper") or {}).get("name")) or "",
                  "uploader_mid": (folder.get("upper") or {}).get("mid")}
                 for folder in data.get("list") or []]
        return items, bool(data.get("has_more"))

    return _paged_get("https://api.bilibili.com/x/v3/fav/folder/collected/list",
                      {"platform": "web"}, what="合集列表",
                      max_pages=max_pages, ps=20, mid_param="up_mid", parse=parse,
                      context=context)


def fetch_season_content(season_id: int, ps: int = 20, max_pages: int = 30,
                         *, context=None) -> list[dict]:
    """拉取合集内的视频。"""
    def parse(data, _fetched):
        items = [_video_item(media, owner_key="upper", pic_key="cover",
                             # 发布时间:合集内容接口条目自带 pubtime(2026-11-18 实测),
                             # 卡片元信息行与首页口径一致,零额外请求。
                             view_at_key="pubtime", mark_invalid=True)
                 for media in data.get("medias") or []]
        return items, bool(data.get("has_more"))

    return _paged_get("https://api.bilibili.com/x/space/fav/season/list",
                      {"season_id": season_id}, what="合集内容",
                      max_pages=max_pages, ps=ps, parse=parse, context=context)


def fetch_fav_content(media_id: int, ps: int = 20, max_pages: int = 26,
                      *, context=None) -> list[dict]:
    """拉取某个收藏夹内的视频。

    max_pages=26（PROD-03）：单订阅去重上限 500 条 = 25 页 × 20 条，多留
    1 页把 501–520 条也读出来交给上限判断；再多（>520）由 ``_paged_get``
    抛 ``PagedFetchTruncatedError``，路由回 ``collection_page_limit``，
    不再在 400 条处静默截断后假装通过。
    """
    def parse(data, _fetched):
        items = [_video_item(media, owner_key="upper", pic_key="cover",
                             # 发布时间:收藏夹内容接口条目自带 pubtime
                             # (2026-11-18 实测),与首页卡片口径一致,零额外请求。
                             view_at_key="pubtime", mark_invalid=True,
                             # 收藏时间:收藏夹卡「最近收藏 x天前」从详情学习,
                             # 列表接口没有该字段,不额外发请求。
                             fav_at=media.get("fav_time") or 0)
                 for media in data.get("medias") or []]
        return items, bool(data.get("has_more"))

    return _paged_get("https://api.bilibili.com/x/v3/fav/resource/list",
                      {"media_id": media_id, "order": "mtime"}, what="收藏夹内容",
                      max_pages=max_pages, ps=ps, parse=parse, context=context)


def fetch_fav_folder_covers(folders, *, context=None) -> list[dict]:
    """每个收藏夹最新收藏的封面(收藏夹卡拼图封面用)。

    收藏夹列表接口(created/list-all)的 cover 常为空,卡片会落到
    「暂无封面」;这里按收藏时间倒序(order=mtime)取每个夹最近一批
    视频的封面,一夹一请求,单夹失败不影响其他夹。"""
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法获取收藏夹封面")
    out = []
    for index, folder in enumerate(folders or []):
        fid = folder.get("id")
        covers: list[str] = []
        if fid and (folder.get("media_count") or 0) > 0:
            try:
                resp = _get("https://api.bilibili.com/x/v3/fav/resource/list",
                            cookies=cookiejar, headers=BROWSER_HEADERS,
                            params={"media_id": fid, "order": "mtime",
                                    "pn": 1, "ps": 18},
                            timeout=12)
                data = _safe_json(resp)
                for media in ((data or {}).get("data") or {}).get("medias") or []:
                    pic = (media.get("cover") or "").replace("http:", "https:")
                    if pic:
                        covers.append(pic)
                    if len(covers) >= 9:
                        break
            except UpstreamRateLimitError:
                # 2026-11-23 审查(遗留项 22):单夹网络失败可以吞(单夹失败
                # 不影响其他夹),但 412/429 是风控信号,吞掉后空封面会被
                # 路由当成功写进 10 分钟缓存——限流期内用户只看到
                # 「收藏夹没有封面」。如实上抛,交给 api_errors 回 429。
                raise
            except Exception:
                covers = []
        out.append({"id": fid, "covers": covers})
        if index < len(folders) - 1:
            time.sleep(0.3)
    _ensure_context_current(context)
    return out


def fetch_followings(page: int = 1, size: int = 50, *, context=None) -> list[dict]:
    """拉取我关注的 UP 主列表。page 接到 pn 请求参数(此前被静默忽略)。"""
    def parse(data, _fetched):
        items = [{"mid": following.get("mid"), "uname": following.get("uname", ""),
                  "face": (following.get("face") or "").replace("http:", "https:")}
                 for following in data.get("list") or []]
        return items, False

    return _paged_get("https://api.bilibili.com/x/relation/followings",
                      {"order": "desc", "pn": int(page or 1)}, what="关注列表",
                      max_pages=1, ps=min(size, 50), mid_param="vmid", parse=parse,
                      context=context)


_followings_cache = {"items": [], "total": 0, "ts": 0.0, "context": None}
# 数据域锁只保护内存 check/commit，慢网络请求一律锁外。
_fetch_lock = threading.Lock()
_followings_refresh_lock = threading.Lock()


def _invalidate_followings() -> None:
    """作废关注列表缓存(关注/取关后必须调用)。

    只清这一份,不动 WBI 与账号级冷却——412/429 的冷却期是上游给的,
    在这里清掉只会让下一次调用继续撞风控。
    """
    with _fetch_lock:
        _followings_cache.update(items=[], total=0, ts=0.0, context=None)
_follow_refresh_lock = threading.Lock()


def _int_or_zero(value) -> int:
    """接口数值字段兜底:非数值/None 一律 0,避免一条脏数据打断整页解析。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def fetch_followings_all(force: bool = False, max_pages: int = 10,
                         *, context=None) -> dict:
    """拉取全部关注 UP；缓存按完整认证上下文隔离。"""
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法获取关注列表")
    cache_key = _context_key(context)
    started_at = time.time()
    cached_result = None
    with _fetch_lock:
        if (cache_key is not None
                and _followings_cache.get("context") == cache_key
                and not force and _followings_cache.get("items")
                and started_at - float(_followings_cache.get("ts", 0)) < 600):
            cached_result = {"items": _followings_cache["items"],
                             "total": _followings_cache.get("total", 0)}
    if cached_result is not None:
        _ensure_context_current(context)
        return cached_result

    with _followings_refresh_lock:
        cached_result = None
        with _fetch_lock:
            if (cache_key is not None
                    and _followings_cache.get("context") == cache_key
                    and _followings_cache.get("items")
                    and (float(_followings_cache.get("ts", 0)) >= started_at
                         or (not force and time.time()
                             - float(_followings_cache.get("ts", 0)) < 600))):
                cached_result = {"items": _followings_cache["items"],
                                 "total": _followings_cache.get("total", 0)}
        if cached_result is not None:
            _ensure_context_current(context)
            return cached_result
        box = {"total": 0}

        def parse(data, fetched):
            box["total"] = data.get("total", 0)
            items = [{"mid": following.get("mid"),
                      "uname": following.get("uname", ""),
                      "face": (following.get("face") or "").replace("http:", "https:"),
                      # 关注时间与个性签名:列表接口本来就带,卡片要显示,
                      # 解析时不再丢弃(零额外请求)。
                      "mtime": _int_or_zero(following.get("mtime")),
                      "sign": str(following.get("sign") or "")}
                     for following in data.get("list") or []]
            has_more = not (fetched + len(items) >= box["total"] or not items)
            box["has_more"] = has_more
            return items, has_more

        try:
            all_items = _paged_get(
                "https://api.bilibili.com/x/relation/followings",
                {"order": "desc"}, what="关注列表", max_pages=max_pages, ps=50,
                gap=0.2, mid_param="vmid", parse=parse,
                context=context, cookiejar=cookiejar)
        except PagedFetchTruncatedError as exc:
            # 唯一保留「部分列表 + 显式 truncated」契约的调用方:关注 >500 时
            # 前端已有「关注太多,仅加载了前 500 个」文案(关注页不是订阅,
            # 整页失败等于把可用功能变成不可用)。拿回已取部分,并把
            # truncated 如实置真——这不是静默截断。
            all_items = exc.items
            box["has_more"] = True

        def update(key):
            _followings_cache.update(items=all_items, total=box["total"],
                                     ts=time.time(), context=key)

        _commit_data_cache(context, update)
        result = {"items": all_items, "total": box["total"]}
        if box.get("has_more"):
            # 页数预算(10 页 × 50)耗尽仍还有更多:显式带 truncated,
            # 不静默截断后假装完整。
            result["truncated"] = True
        return result


_wbi_ie = None


class _WbiSigner:
    """WBI 签名器：nav 取 img_key/sub_url key → mixin key 表 → 参数重排 + md5。

    自实现替代旧实现构造的 ``BiliBiliIE``（yt-dlp 私有 ``_sign_wbi``）：
    旧实现里 key 每 30 秒过期后由 yt-dlp 内部自发一次 nav 请求，**不经
    governor**，绕开了 INV-BAPI-01「所有直接 HTTP 必须走 governed_get」。
    现在 key 按认证上下文缓存 30 分钟，过期或上游报 key 失配
    （code -403 / 「wbi 校验失败」）时强制刷新一次重签。

    签名与 yt-dlp ``BilibiliBaseIE._sign_wbi`` 逐字节一致（测试里有对拍）：
    wts = 当前秒；键值过滤 ``!'()*``；按 key 排序后 urlencode；
    w_rid = md5(query + mixin_key)。置换表来自 getMixinKey()（vendor js）。
    """

    # getMixinKey() 的固定置换表（与 yt-dlp bilibili.py 相同）
    _MIXIN_KEY_ENC_TAB = [
        46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43,
        5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16,
        24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59,
        6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
    ]
    # 上游 key 的真实轮换周期未公开；yt-dlp 对单会话取 30 秒。这里按认证
    # 上下文缓存 30 分钟（nav 本身也是一次账号级请求），失败仍有强刷兜底。
    KEY_TTL_SECONDS = 30 * 60

    def __init__(self, cookiejar) -> None:
        self._cookiejar = cookiejar
        self._key: Optional[str] = None
        self._key_ts = 0.0

    # ---- key 获取与缓存 ------------------------------------------------

    def _fetch_key(self) -> str:
        """nav 拉 img_key/sub_url，按 mixin 表合成签名 key。走 governor。"""
        resp = _get(NAV_API, kind="auth", cookies=self._cookiejar,
                    headers=BROWSER_HEADERS, timeout=10)
        data = _safe_json(resp)
        wbi = ((data or {}).get("data") or {}).get("wbi_img") or {}
        parts = []
        for url in (wbi.get("img_url"), wbi.get("sub_url")):
            name = str(url or "").rpartition("/")[2].partition(".")[0]
            if name:
                parts.append(name)
        if len(parts) != 2:
            raise UpstreamError("nav 未返回 WBI key,无法签名")
        raw_key = "".join(parts)
        key = "".join(raw_key[i] for i in self._MIXIN_KEY_ENC_TAB
                      if i < len(raw_key))[:32]
        if not key:
            raise UpstreamError("WBI mixin key 合成失败")
        self._key = key
        self._key_ts = time.time()
        return key

    def get_key(self) -> str:
        """按 TTL 取签名 key；过期即刻刷新（key 轮换后旧签名全部失效）。"""
        if self._key is None or time.time() - self._key_ts > self.KEY_TTL_SECONDS:
            return self._fetch_key()
        return self._key

    def force_refresh_key(self) -> str:
        """上游报 key 失配时调用：忽略 TTL 强刷一次。"""
        return self._fetch_key()

    # ---- 签名 ----------------------------------------------------------

    @staticmethod
    def _sign_params(params: dict, key: str, wts: Optional[int] = None) -> dict:
        """与 yt-dlp ``_sign_wbi`` 同算法；wts 可注入便于对拍测试。"""
        params["wts"] = round(wts if wts is not None else time.time())
        ordered = {
            k: "".join(filter(lambda char: char not in "!'()*", str(v)))
            for k, v in sorted(params.items())
        }
        query = urllib.parse.urlencode(ordered)
        ordered["w_rid"] = hashlib.md5(f"{query}{key}".encode()).hexdigest()
        return ordered

    def sign(self, params: dict, *, wts: Optional[int] = None) -> dict:
        """签名参数并附带 w_rid/wts。"""
        return self._sign_params(params, self.get_key(), wts=wts)

    def refresh_and_sign(self, params: dict) -> dict:
        """用强刷后的 key 重签（上游报 -403 / wbi 失配的恢复路径）。"""
        return self._sign_params(params, self.force_refresh_key())

    @staticmethod
    def is_key_mismatch(data) -> bool:
        """识别「上游认为 w_rid 不对」的响应形态。

        code -403 是 B 站对签名失配的典型答复；但 -403 也用于「访问权限
        不足」。只有 message 带 wbi/校验/verify 特征（或 message 为空）时
        才当作 key 失配，避免把权限错误误判成签名问题反复重签。
        """
        if not isinstance(data, dict):
            return False
        if data.get("code") not in (-403,):
            return False
        message = str(data.get("message") or "").strip()
        if not message:
            return True
        lowered = message.lower()
        return any(kw in lowered for kw in ("wbi", "校验", "verify"))

    # ---- 追更 / 空间接口的抗风控参数 --------------------------------------

    @staticmethod
    def dm_params() -> dict:
        """与 yt-dlp ``_dm_params`` 同取值的 dm_img_* 参数。

        yt-dlp 自己调同类空间接口时会带这些浏览指纹参数，缺失本身是一种
        特征；取值规则照抄 yt-dlp 2026.10.26（bilibili.py L197-210）：
        - ``dm_img_list`` 固定空数组（mousemove 留空即可播放）；
        - ``dm_img_str`` 为 16–64 个可打印字符的 base64（去尾 2 字符）；
        - ``dm_img_inter`` 为紧凑 JSON（无空格），wh/of 用屏幕分辨率与
          滚动偏移公式。
        """
        def get_wh(width: int = 1920, height: int = 1080) -> list:
            rnd = math.floor(114 * random.random())
            return [2 * width + 2 * height + 3 * rnd,
                    4 * width - height + rnd, rnd]

        def get_of(scroll_top: int = 10, scroll_left: int = 10) -> list:
            rnd = math.floor(514 * random.random())
            return [3 * scroll_top + 2 * scroll_left + rnd,
                    4 * scroll_top - 4 * scroll_left + 2 * rnd, rnd]

        dims = random.choices(
            [(1920, 1080), (1366, 768), (1536, 864), (1280, 720),
             (2560, 1440), (1440, 900), (1600, 900)],
            weights=[18, 18, 17, 8, 7, 5, 5])[0]
        return {
            "dm_img_list": "[]",
            "dm_img_str": base64.b64encode(
                "".join(random.choices(string.printable,
                                       k=random.randint(16, 64))).encode()
            )[:-2].decode(),
            "dm_cover_img_str": base64.b64encode(
                "".join(random.choices(string.printable,
                                       k=random.randint(32, 128))).encode()
            )[:-2].decode(),
            "dm_img_inter": json.dumps(
                {"ds": [], "wh": get_wh(*dims),
                 "of": get_of(random.randint(0, 100), 0)},
                separators=(",", ":")),
        }


# buvid3 按「上下文缓存」只驻内存（不落盘）：缺它时 arc/search 更容易被风控。
# 格式仿 yt-dlp（``uuid4()+infoc``），由 Cookie 特征决定，不随请求重掷。
_buvid_cache: dict = {"key": None, "buvid3": ""}
_buvid_lock = threading.Lock()


def _buvid3_for(context) -> str:
    """取当前认证上下文的 buvid3；没有就生成并按上下文缓存（只内存）。

    未确认账号（``_context_key`` 为 None，含测试桩路径）时不写缓存，
    每次生成一个新的 —— 与「按上下文缓存」语义一致：没有身份就没有命名空间。
    """
    key = _context_key(context)
    if key is None:
        return f"{uuid.uuid4()}infoc"
    with _buvid_lock:
        if _buvid_cache.get("key") == key and _buvid_cache.get("buvid3"):
            return str(_buvid_cache["buvid3"])
        value = f"{uuid.uuid4()}infoc"
        _buvid_cache.update(key=key, buvid3=value)
        return value


def reset_buvid_cache() -> None:
    """登录世代切换时清 buvid3 缓存（只内存，不影响凭据）。"""
    with _buvid_lock:
        _buvid_cache.update(key=None, buvid3="")


_RELATION_MODIFY_ENDPOINT = "https://api.bilibili.com/x/relation/modify"
_RELATION_ACTS = {"follow": 1, "unfollow": 2}


def modify_relation(mid: int, action: str, *, context=None) -> None:
    """关注/取消关注某 UP（写操作，作用于登录账号）。

    act=1 关注、act=2 取消关注；认证走 SESSDATA，防 CSRF 走 bili_jct。
    重复关注(22013)按成功处理，其余非 0 code 透出 B 站原始 message。
    """
    act = _RELATION_ACTS.get(str(action))
    if act is None:
        raise ValueError(f"非法关注动作:{action}")
    mid = int(mid)
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法修改关注关系")
    csrf = _cookiejar_value(cookiejar, "bili_jct")
    if not csrf:
        raise NotLoggedInError("登录凭据缺少 bili_jct，无法执行关注/取关（请重新扫码登录）")
    try:
        resp = governor.call(
            "sensitive", requests.post, _RELATION_MODIFY_ENDPOINT,
            data={"fid": str(mid), "act": str(act), "re_src": "11",
                  "csrf": csrf, "csrf_token": csrf},
            cookies=cookiejar,
            headers={**BROWSER_HEADERS,
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Referer": f"https://space.bilibili.com/{mid}"},
            timeout=12,
        )
        data = _safe_json(resp)
        if not isinstance(data, dict):
            raise UpstreamError("关注接口返回非 JSON 数据")
        governor.note_api_code(data.get("code"),
                               endpoint=_RELATION_MODIFY_ENDPOINT)
        code = data.get("code")
        # B 站对「重复关注」实际返回 22014(22013 是「考虑一下」类别的旧认知),
        # 两个 code 都按成功处理——重复关注是幂等操作,不该报错(2026-11-17 实测)
        already = (code in (22013, 22014) and act == 1)
        if code != 0 and not already:
            raise UpstreamError(data.get("message") or "操作失败")
        _ensure_context_current(context)
        # 关注关系变了,「关注列表」缓存必须立刻作废:
        # 它带着 10 分钟 TTL,不作废的话刚取关的 UP 在卡片上还会显示
        # 「已关注」,刷新几次都下不来(2026-11-16 用户实测报障)。
        _invalidate_followings()
    except UpstreamRateLimitError:
        raise
    except AuthContextChangedError:
        raise
    except RuntimeError:
        raise
    except Exception as exc:
        raise UpstreamError(f"修改关注关系失败: {exc}") from exc


def _get_wbi_ie(context=None):
    """返回绑定完整认证上下文的 WBI 签名器，锁外构造、锁内短提交。

    签名器是自实现的 ``_WbiSigner``（不再构造 yt-dlp ``BiliBiliIE``）；
    nav 取 key 在首次签名时才发生，且经 governor。缓存语义不变：
    按认证上下文隔离，``commit_if_current`` 保证慢构造期间账号切换
    不会让旧账号的签名器落进当前缓存。
    """
    global _wbi_ie
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法初始化 WBI 签名器")
    cache_key = _context_key(context)
    with _session_lock:
        cached = _wbi_ie
        if (cache_key is not None and isinstance(cached, dict)
                and cached.get("context") == cache_key):
            signer = cached.get("ie")
        else:
            signer = None
    if signer is not None:
        _ensure_context_current(context)
        return signer

    # 不能在 _session_lock 内调用此函数：它会读取认证 context，普通 Lock 会自锁。
    candidate = _WbiSigner(cookiejar)
    if cache_key is None:
        _ensure_context_current(context)
        return candidate

    def commit():
        global _wbi_ie
        if (isinstance(_wbi_ie, dict)
                and _wbi_ie.get("context") == cache_key
                and _wbi_ie.get("ie") is not None):
            return _wbi_ie["ie"]
        _wbi_ie = {"ie": candidate, "context": cache_key}
        return candidate

    return commit_if_current(context, commit)


_SEARCH_ENDPOINT = "https://api.bilibili.com/x/web-interface/wbi/search/type"

# 搜索结果内存缓存:同词同页在 TTL 内直接复用上次成功结果。
_SEARCH_CACHE: dict = {}
_SEARCH_CACHE_TTL = 5 * 60
_SEARCH_CACHE_MAX = 200
_SEARCH_CACHE_LOCK = threading.Lock()


def _search_cache_get(key: str):
    """搜索是 sensitive 接口,重复查询不值得再付一次接口间隔加一次上游
    请求(2026-11-17 实测同词复查 1.6s,其中约 1.1s 在等 sensitive 间隔)。
    只缓存上游明确成功的结果;412/429 等异常在进入缓存前就已抛出。"""
    with _SEARCH_CACHE_LOCK:
        hit = _SEARCH_CACHE.get(key)
        if hit is None:
            return None
        ts, data = hit
        if time.time() - ts > _SEARCH_CACHE_TTL:
            _SEARCH_CACHE.pop(key, None)
            return None
        return data


def _search_cache_put(key: str, data) -> None:
    with _SEARCH_CACHE_LOCK:
        if len(_SEARCH_CACHE) >= _SEARCH_CACHE_MAX:
            # 简单淘汰最旧的一批,防止长会话里关键词无限增长。
            stale = sorted(_SEARCH_CACHE, key=lambda k: _SEARCH_CACHE[k][0])
            for old_key in stale[:max(1, _SEARCH_CACHE_MAX // 4)]:
                _SEARCH_CACHE.pop(old_key, None)
        _SEARCH_CACHE[key] = (time.time(), data)


def _search_raw(search_type: str, keyword: str, page: int = 1, *, context=None):
    """走 WBI 签名的站内搜索。失败抛 UpstreamRateLimitError 或 RuntimeError。

    全程使用调用方传入的同一认证快照:路由层在请求开始时就绑定了账号,
    这里若自行重取,慢请求期间账号切换后会拿新账号 Cookie 打请求、却把
    结果写进旧账号(或 anonymous)的缓存键(2026-11-23 审查)。"""
    ctx_key = _context_key(context) if context is not None else "anonymous"
    cache_key = f"{ctx_key}:{search_type}:{keyword}:{page}"
    cached = _search_cache_get(cache_key)
    if cached is not None:
        return cached
    if context is not None:
        snapshot = dict(context)
        _ensure_context_current(snapshot)
        cookiejar = get_cookiejar(snapshot)
        _ensure_context_current(snapshot)
    else:
        snapshot, cookiejar = _auth_session()
    ie = _get_wbi_ie(snapshot)
    base_params = {
        "search_type": search_type,
        "keyword": keyword,
        "page": str(page),
        "page_size": "20",
    }
    signed = ie.sign(base_params)
    resp = _get(_SEARCH_ENDPOINT, kind="sensitive", params=signed,
                cookies=cookiejar,
                headers={**BROWSER_HEADERS,
                         "Referer": "https://search.bilibili.com/"},
                timeout=15)
    data = _safe_json(resp)
    if not isinstance(data, dict):
        raise UpstreamError("搜索接口返回非 JSON 数据")
    if _WbiSigner.is_key_mismatch(data):
        # 签名 key 轮换/失配:强刷一次重签,只重试一次,失败如实报错。
        resp = _get(_SEARCH_ENDPOINT, kind="sensitive",
                    params=ie.refresh_and_sign(base_params),
                    cookies=cookiejar,
                    headers={**BROWSER_HEADERS,
                             "Referer": "https://search.bilibili.com/"},
                    timeout=15)
        data = _safe_json(resp)
        if not isinstance(data, dict):
            raise UpstreamError("搜索接口返回非 JSON 数据")
    if data.get("code") != 0:
        raise UpstreamError(data.get("message") or "搜索失败")
    # 慢请求期间账号已切换:结果属于旧账号,不写缓存也不交给调用方,
    # 让上层按 auth_context_changed 报错重试。
    _ensure_context_current(snapshot)
    result = data.get("data") or {}
    if result:
        # 上游给空 data(疑似风控静默空)不缓存,让它每次都走真实请求。
        _search_cache_put(cache_key, result)
    return result


def _strip_em(text: str) -> str:
    """搜索结果标题里的 <em class="keyword"> 高亮标签要去掉(前端自己不做 HTML)。"""
    return re.sub(r"</?em[^>]*>", "", str(text or "")).strip()


def search_videos(keyword: str, page: int = 1, *, context=None) -> list[dict]:
    """站内搜视频,返回与列表页一致的条目字段,可直接喂给同一套卡片渲染。"""
    data = _search_raw("video", keyword, page, context=context)
    items = []
    for raw in data.get("result") or []:
        bvid = raw.get("bvid") or ""
        if not bvid:
            continue
        items.append({
            "bvid": bvid,
            "title": _strip_em(raw.get("title")),
            "uploader": _strip_em(raw.get("author")),
            "uploader_mid": _int_or_zero(raw.get("mid")),
            "thumbnail": (raw.get("pic") or "").replace("http:", "https:"),
            "url": f"https://www.bilibili.com/video/{bvid}",
            "duration": _duration_seconds({"duration": raw.get("duration")}),
            "stat_view": _format_count(raw.get("play")),
            "stat_like": _format_count(raw.get("like")),
            "published_at": _int_or_zero(raw.get("pubdate")),
        })
    return items


def search_users(keyword: str, page: int = 1, *, context=None) -> list[dict]:
    """站内搜 UP 主,字段对齐「关注 UP」页的卡片。"""
    data = _search_raw("bili_user", keyword, page, context=context)
    users = []
    for raw in data.get("result") or []:
        mid = _int_or_zero(raw.get("mid"))
        if not mid:
            continue
        users.append({
            "mid": mid,
            "uname": _strip_em(raw.get("uname")),
            "face": (raw.get("upic") or "").replace("http:", "https:"),
            "sign": _strip_em(raw.get("usign")),
            "fans": _int_or_zero(raw.get("fans")),
            "videos": _int_or_zero(raw.get("videos")),
            "followed": False,
        })
    return users


def fetch_up_card(mid: int) -> Optional[dict]:
    """公开用户卡片接口；普通失败返回 None，明确限流向上传播。"""
    try:
        response = _get("https://api.bilibili.com/x/web-interface/card",
                        params={"mid": mid}, headers=BROWSER_HEADERS, timeout=10)
        data = _safe_json(response)
        if not data or data.get("code") != 0:
            return None
        card = (data.get("data") or {}).get("card") or {}
        return {"uname": card.get("name", ""), "face": card.get("face", "")}
    except UpstreamRateLimitError:
        raise
    except Exception:
        return None


def fetch_up_videos(mid: int, ps: int = 10, pn: int = 1,
                    *, context=None) -> list[dict]:
    """WBI 签名调 arc/search，返回某 UP 最近投稿。

    抗风控(TECH-05,基线:12 天 3 次 412 全部来自本接口):
    - 带上 yt-dlp 同款 dm_img_* 浏览指纹参数(缺失本身是请求特征);
    - 缺 buvid3 时按认证上下文生成一个(只驻内存),随请求带上;
    - 上游报签名失配时强刷 key 重签一次。
    效果需至少两周日志观测后评估,不放松 governor 的 sensitive 间隔。
    """
    try:
        context, cookiejar = _auth_session(context)
        ie = _get_wbi_ie(context)
        base_params = {"mid": str(mid), "ps": str(ps), "pn": str(pn),
                       "order": "pubdate"}
        params = {**base_params, **_WbiSigner.dm_params(),
                  "buvid3": _buvid3_for(context)}
        signed = ie.sign(params)
        endpoint = "https://api.bilibili.com/x/space/wbi/arc/search"
        resp = _get(endpoint, kind="sensitive", params=signed,
                    cookies=cookiejar,
                    headers={**BROWSER_HEADERS,
                             "Referer": f"https://space.bilibili.com/{mid}"},
                    timeout=12)
        data = _safe_json(resp)
        if not data:
            raise UpstreamError("UP 投稿接口返回非 JSON 数据")
        if _WbiSigner.is_key_mismatch(data):
            resp = _get(endpoint, kind="sensitive",
                        params=ie.refresh_and_sign(params),
                        cookies=cookiejar,
                        headers={**BROWSER_HEADERS,
                                 "Referer": f"https://space.bilibili.com/{mid}"},
                        timeout=12)
            data = _safe_json(resp)
            if not data:
                raise UpstreamError("UP 投稿接口返回非 JSON 数据")
        if data.get("code") != 0:
            raise UpstreamError(data.get("message") or "获取 UP 投稿失败")
        _ensure_context_current(context)
    except (UpstreamRateLimitError, AuthContextChangedError):
        raise
    except Exception as exc:
        raise UpstreamError(f"获取 UP {mid} 投稿失败: {exc}") from exc

    return [_video_item(video, owner_key=None, name_key="author",
                        view_at_key="created", uploader_mid=mid)
            for video in (data.get("data", {}) or {}).get("list", {}).get("vlist", []) or []]


_follow_cache = {"items": None, "ts": 0.0, "context": None}


def fetch_follow_updates(max_ups: int = 30, ps: int = 10, force: bool = False,
                         *, context=None) -> list[dict]:
    """合并关注 UP 最近投稿；缓存按完整认证上下文隔离。"""
    context, cookiejar = _auth_session(context)
    if cookiejar is None:
        raise NotLoggedInError("未登录,无法获取关注动态")
    cache_key = _context_key(context)
    started_at = time.time()
    cache_hit = False
    cached_result = None
    with _fetch_lock:
        if (cache_key is not None and _follow_cache.get("context") == cache_key
                and not force and _follow_cache.get("items") is not None
                and started_at - float(_follow_cache.get("ts", 0)) < 300):
            cached_result = _follow_cache["items"]
            cache_hit = True
    if cache_hit:
        _ensure_context_current(context)
        return cached_result

    with _follow_refresh_lock:
        cache_hit = False
        cached_result = None
        with _fetch_lock:
            if (cache_key is not None and _follow_cache.get("context") == cache_key
                    and _follow_cache.get("items") is not None
                    and (float(_follow_cache.get("ts", 0)) >= started_at
                         or (not force and time.time()
                             - float(_follow_cache.get("ts", 0)) < 300))):
                cached_result = _follow_cache["items"]
                cache_hit = True
        if cache_hit:
            _ensure_context_current(context)
            return cached_result

        follows = fetch_followings(1, max_ups, context=context)
        results = []
        succeeded = 0
        for index, following in enumerate(follows):
            try:
                results.extend(fetch_up_videos(following["mid"], ps, context=context))
                succeeded += 1
            except (UpstreamRateLimitError, AuthContextChangedError):
                raise
            except Exception as exc:
                log.warning("关注动态:UP %s 拉取失败:%s", following.get("mid"), exc)
            if index < len(follows) - 1:
                time.sleep(1.5)

        if follows and succeeded == 0:
            raise UpstreamError("关注动态全部拉取失败，已保留上次缓存")
        results.sort(key=lambda item: item.get("view_at", 0), reverse=True)

        def update(key):
            _follow_cache.update(items=results, ts=time.time(), context=key)

        _commit_data_cache(context, update)
        return results


def _format_count(value) -> str:
    """播放/点赞数转万级中文短格式;取不到或为 0 返回空串(卡片不显示该指标)。"""
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n < 10000:
        return str(n)
    return f"{n / 10000:.1f}万"


def fetch_home_feed(fresh_idx: int = 1, ps: int = 12, *, context=None) -> list[dict]:
    """WBI 签名拉首页推荐流（登录态个性化），返回归一化视频卡列表。

    - 只保留 ``goto == "av"`` 的普通视频，过滤广告位（is_ad_loc）与直播；
    - fresh_idx 递增翻页；ps 上限 30，web 端惯用 12；
    - 透出 rcmd_reason（推荐理由）、播放/点赞数与发布时间供前端展示。
    """
    fresh_idx = max(1, int(fresh_idx))
    ps = max(1, min(30, int(ps)))
    try:
        context, cookiejar = _auth_session(context)
        ie = _get_wbi_ie(context)
        base_params = {
            "fresh_type": "4", "version": "1", "ps": str(ps),
            "fresh_idx": str(fresh_idx), "fresh_idx_1h": str(fresh_idx),
            "brush": str(fresh_idx), "fetch_row": str(
                1 + (fresh_idx - 1) * ps),
            "web_location": "143065",
        }
        signed = ie.sign(base_params)
        endpoint = "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd"
        resp = _get(endpoint, kind="sensitive", params=signed,
                    cookies=cookiejar, headers=BROWSER_HEADERS, timeout=12)
        data = _safe_json(resp)
        if not data:
            raise UpstreamError("首页推荐接口返回非 JSON 数据")
        if _WbiSigner.is_key_mismatch(data):
            resp = _get(endpoint, kind="sensitive",
                        params=ie.refresh_and_sign(base_params),
                        cookies=cookiejar, headers=BROWSER_HEADERS, timeout=12)
            data = _safe_json(resp)
            if not data:
                raise UpstreamError("首页推荐接口返回非 JSON 数据")
        if data.get("code") != 0:
            raise UpstreamError(data.get("message") or "获取首页推荐失败")
        _ensure_context_current(context)
    except (UpstreamRateLimitError, AuthContextChangedError):
        raise
    except Exception as exc:
        raise UpstreamError(f"获取首页推荐失败: {exc}") from exc

    out: list[dict] = []
    for it in (data.get("data", {}) or {}).get("item", []) or []:
        if not isinstance(it, dict) or it.get("goto") != "av":
            continue
        if it.get("is_ad_loc") or it.get("is_stock"):
            continue
        bvid = it.get("bvid") or ""
        if not bvid:
            continue
        rcmd = it.get("rcmd_reason") or {}
        reason = ""
        if rcmd.get("reason_type") == 1:
            reason = "已关注"
        elif str(rcmd.get("content") or "").strip():
            reason = str(rcmd["content"]).strip()
        # 与其它列表页共用同一套条目归一化:视频卡字段只有一处真相源
        out.append(_video_item(it, view_at_key="pubdate", rcmd_reason=reason))
    return out


def reset_data_caches() -> None:
    """登录世代变化时清身份缓存；账号级 412/429 冷却刻意保留。"""
    global _wbi_ie
    with _fetch_lock:
        _followings_cache.update(items=[], total=0, ts=0.0, context=None)
        _follow_cache.update(items=None, ts=0.0, context=None)
    with _session_lock:
        _wbi_ie = None
    reset_buvid_cache()
    governor.reset_spacing()


def register_up(mid: int) -> dict:
    """取 UP 身份与最新投稿，并把清单项、初始游标一次性持久化。"""
    uname, face = "", ""
    card = fetch_up_card(mid)
    if card:
        uname, face = card.get("uname", ""), card.get("face", "")

    now = int(time.time())
    page = fetch_up_videos(mid, ps=1)
    newest = page[0] if page else None
    if not uname and newest:
        uname = newest.get("uploader", "")
    if newest:
        bvid = newest.get("bvid", "")
        initial_seen = {
            "bvid": bvid,
            "ts": newest.get("view_at", 0),
            "title": newest.get("title", ""),
            "fetched_at": now,
            "same_ts_bvids": [bvid] if bvid else [],
        }
    else:
        initial_seen = {"bvid": "", "ts": now, "title": "", "fetched_at": now,
                        "same_ts_bvids": []}
    return up_list.add_up(mid, uname, face, initial_seen=initial_seen)
