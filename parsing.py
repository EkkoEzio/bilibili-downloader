"""yt-dlp 解析:单视频(含多 P)、收藏夹/合集/UP 主页等列表,及清晰度选项归一化。
只读不下载;下载执行在 downloader.py。

TECH-06 三件事都在本模块落地:
1. 批量轻路径:能从 URL 取出 BV 号的纯视频链接走 bilibili_api.fetch_video_view
   (受 governor 治理、约 0.3s),不跑 yt-dlp 完整提取(约 2.5s/个,进程级 CPU
   大户);轻路径失败(番剧/非 BV/上游异常)再回落 yt-dlp。
2. 进程级解析并发闸:BoundedSemaphore 包住 yt-dlp 提取,所有入口共用;
   等待超过阈值返回明确错误而不是无限排队。
3. 解析结果短期复用:以「认证上下文 + URL」为键的 10 分钟内存缓存,
   /api/parse 的结果可被 /api/download 与 redownload 直接复用。
"""
import copy
import logging
import re
import threading
import time
from typing import Optional

import yt_dlp

from bilibili_auth import (AuthContextChangedError, get_auth_context,
                            get_ytdlp_cookie_arg)
from quality import classify_formats
from request_governor import UpstreamError, UpstreamRateLimitError, governor

import bilibili_api
import config

log = logging.getLogger("bd.parsing")

# 批量入口与 yt-dlp 提取阶段共享的硬边界。多取 1 项用于让路由区分“正好 100”
# 与“实际还有更多”，避免先完整展开超大播放列表再拒绝。
MAX_PLAYLIST_ITEMS = 100

# ---------- 进程级解析并发闸(TECH-06) ----------
#
# 为什么是 2:yt-dlp 提取是进程级 CPU 大户,一次完整提取约 2.5s 并吃满一个
# 核。并发 2 与下载侧的 config.MAX_CONCURRENT(默认 2)同量级:既让两条提取
# 重叠时能利用多核(GIL 外的解密/网络等待),又不至于把整个进程占满到
# 搜索/收藏夹等轻接口被拖死(2026-11-17 实测并发提取把搜索堵到 23s)。
# 再高(3+)收益递减而轻接口的延迟线性恶化;再低(1)等于没有闸。
PARSE_CONCURRENCY = 2

# 闸门等待上限(秒)。超过就明确失败,不让请求无限排队。
#
# 2 个槽位、单次提取约 2.5s 意味着正常排队等待以秒计;30s 已经远超
# 「用户愿意等一次解析」的耐心(前端超时/关抽屉),继续排下去只是把
# 失败推后,还占着上游 governor 的接口间隔。
PARSE_QUEUE_TIMEOUT = 30.0

# 解析结果短期缓存 TTL(秒)。与 online.resolve 的 PARSE_TTL_SECONDS 同口径:
# 够覆盖「解析 → 选清晰度 → 点下载」这一次交互(用户可能翻想十几秒),
# 又不至于让过期的清晰度列表长期存活。
PARSE_CACHE_TTL = 10 * 60

# 纯视频链接的 BV 号。必须锚在 bilibili.com 主机上:同一个 BV 号可能
# 出现在别处(专栏引用、动态正文),那类 URL 不是视频页,轻路径会拿到
# 与用户意图不符的标题。刻意不照抄 extras.bvid_from_url 的「全文搜 BV」
# —— 那里是「已下载判定」用的宽松口径,这里要拿标题/封面/分 P,必须准。
_BV_VIDEO_RE = re.compile(
    r"^(?:https?:)?(?://)?(?:[\w-]+\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10})(?:[/?#]|$)",
    re.IGNORECASE)

# URL 里显式的分 P 参数。存在即表示「用户只要这一 P」。
_PAGE_PARAM_RE = re.compile(r"[?&]p=(\d+)")


class ParseBusyError(RuntimeError):
    """解析闸门排队超时:上游解析请求过多,让调用方明确失败而不是无限等。

    与「解析失败」(视频本身不可播)是两回事:这里什么都没开始做,只是
    没排上队。调用方应翻成 429 而不是 500。
    """

    def __init__(self, message: str = "", *, wait_seconds: float = 0.0) -> None:
        super().__init__(message or "解析请求过多，请稍后重试")
        self.wait_seconds = float(wait_seconds or 0.0)


# 进程级并发闸:所有入口(悬停预热/静默预热/批量解析/下载前解析)共用一个。
_parse_gate = threading.BoundedSemaphore(PARSE_CONCURRENCY)

# 解析结果缓存:(认证上下文键, 种类, URL) -> {"payload", "expires"}
_parse_cache: dict[tuple, dict] = {}
_parse_cache_lock = threading.Lock()


def _ydl_opts(extra: Optional[dict] = None,
              context: Optional[dict] = None) -> dict:
    """解析/下载共用的基础 opts:静默 + cookie + 限速(字节/秒,None 表示不限)。

    context:调用方绑定的认证上下文(遗留项 20)。None 走环境当前上下文,
    与旧行为一致;显式传入时 get_ytdlp_cookie_arg 对失效上下文返回匿名,
    不再错拿「环境当前」身份的凭据。

    名字保持 _ydl_opts:downloader.py 再导出后,测试在 downloader 命名空间
    打补丁(monkeypatch.setattr(downloader, "_ydl_opts", ...))仍生效。"""
    opts = {"quiet": True, "no_warnings": True, "noprogress": True}
    opts.update(get_ytdlp_cookie_arg(context))
    rl = config.get_ratelimit_bytes()
    if rl is not None:
        opts["ratelimit"] = rl
    if extra:
        opts.update(extra)
    return opts


def _summarize(info: dict) -> dict:
    """从 yt-dlp 单视频 info 提取展示用字段 + 归一化清晰度 + 预估大小。"""
    raw_formats = info.get("formats", [])
    formats = raw_formats if isinstance(raw_formats, list) else []
    options = classify_formats(formats)
    video_opts = [o for o in options if o["kind"] == "video"]
    av_opts = [o for o in options if o["kind"] == "av"]
    best = (video_opts[0]["label"] if video_opts
            else (av_opts[0]["label"] if av_opts else ""))
    fmt_map = {f.get("format_id"): f for f in formats if isinstance(f, dict)}
    for o in options:
        fid = o["format_id"]
        f = fmt_map.get(fid, {})
        size = f.get("filesize") or f.get("filesize_approx") or 0
        if not size and f.get("tbr"):
            dur = info.get("duration") or 0
            size = int(f["tbr"] * 1024 / 8 * dur)
        o["size_mb"] = round(size / 1024 / 1024, 1) if size else 0
    return {
        "title": info.get("title", ""),
        "uploader": info.get("uploader", ""),
        "uploader_mid": info.get("uploader_id") or "",
        "duration": info.get("duration", 0),
        "thumbnail": info.get("thumbnail", ""),
        "formats": options,
        "best_label": best,
    }


def _acquire_parse_slot(timeout: Optional[float] = None) -> None:
    """抢解析并发槽;等待超过 timeout 就明确失败(不无限排队)。

    用 acquire(timeout=...) 而不是无参 acquire:无参版本会让请求无限期
    挂在闸门上,前端看到的是「一直转圈」而不是「解析请求过多」。

    timeout 为 None 时在**调用时**读模块常量(不是定义时的默认值),
    这样测试与运维可以临时调阈值。
    """
    wait = PARSE_QUEUE_TIMEOUT if timeout is None else float(timeout)
    if not _parse_gate.acquire(timeout=max(0.0, wait)):
        raise ParseBusyError(
            f"解析请求过多，请稍后重试（等待超过 {int(wait)} 秒）",
            wait_seconds=wait)


def _extract_info(url: str, opts: dict, error_prefix: str) -> dict:
    """所有 yt-dlp 解析共用媒体启动闸门，限制解析/下载的突发启动。

    顺序刻意是「先等 governor 冷却，再抢并发闸」：
    governor 的 media 间隔/账号冷却是上游侧的准入条件，抢在闸门之前等，
    才不会让排队的线程提前消费掉接口间隔；而闸门管的是本进程的 CPU
    并发（INV-PARSE-03）。反过来写会把 governor 的冷却语义吃掉。
    """
    governor.wait("media", endpoint=url)
    _acquire_parse_slot()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        # 链接解析不出来(稿件失效/格式不支持/网络)是预期失败,不是服务端故障:
        # 用 UpstreamError 让路由翻成 502 + 原因,而不是 500 + traceback。
        raise UpstreamError(f"{error_prefix}:{e}") from e
    finally:
        _parse_gate.release()
    if not isinstance(info, dict):
        raise UpstreamError(f"{error_prefix}:返回数据格式无效")
    return info


# ---------- 解析结果短期复用(TECH-06) ----------

def _context_key(context: Optional[dict]) -> str:
    """认证上下文的可比较键;无账号时给 "anon"。

    与 online._context_key_of 同口径:只有**已确认账号身份**的完整
    incarnation context 才能作为缓存命名空间,否则 A 账号解析后切到 B,
    B 会在 TTL 内拿到 A 的结果(2026-11-23 审查的口径)。

    context 为 None 表示「环境当前上下文」:此时取一次当前快照再算键,
    这样 `parse_video(url)` 与 `parse_video(url, context=当前)` 落在同一个
    键上 —— 下载前的解析正是走前一种形态,否则缓存永远命中不了。
    """
    if context is None:
        try:
            context = get_auth_context()
        except Exception:
            return "anon"
    try:
        key = bilibili_api._context_key(context)
    except Exception:
        key = None
    return repr(key) if key is not None else "anon"


def _cache_key(url: str, context: Optional[dict], kind: str = "video") -> tuple:
    """缓存键 = (认证上下文, 种类, URL)。

    种类必须参与键:同一个 URL 的「整条视频」解析与「第 N 分 P」解析是
    两份不同的结果(前者含 parts/is_multi_part,后者含该 P 的 formats)。
    不分类会互相覆盖,前端就会把「多 P 摘要」当成「单 P 清晰度」。
    """
    return (_context_key(context), str(kind), str(url or ""))


def cache_get(url: str, context: Optional[dict] = None,
              kind: str = "video") -> Optional[dict]:
    """取解析缓存;未命中/已过期返回 None。只缓存成功结果。

    返回**深拷贝**:缓存里的 payload 会被 /api/parse 之外的调用方拿到
    (start_download 会把 formats 列表传进下载队列),别名共享会让某次
    就地修改污染后续所有命中。formats 只有十几项,拷贝成本可忽略。
    """
    key = _cache_key(url, context, kind)
    now = time.time()
    with _parse_cache_lock:
        entry = _parse_cache.get(key)
        if not entry:
            return None
        if entry.get("expires", 0) <= now:
            _parse_cache.pop(key, None)
            return None
        payload = entry.get("payload")
    return copy.deepcopy(payload) if payload is not None else None


def cache_put(url: str, payload: dict, context: Optional[dict] = None,
              kind: str = "video") -> None:
    """写解析缓存。失败(None/空)不写:失败结果不该被复用。

    存**深拷贝**:payload 同时也是要返回给调用方的那个对象,调用方
    就地改一下(下游会把 formats 列表传进下载队列)就会污染缓存,
    让后面所有命中拿到被改过的结果。
    """
    if not payload:
        return
    now = time.time()
    with _parse_cache_lock:
        # 顺手清掉过期条目,避免长时间运行的进程无限攒。
        for stale in [k for k, v in _parse_cache.items()
                      if v.get("expires", 0) <= now]:
            _parse_cache.pop(stale, None)
        _parse_cache[_cache_key(url, context, kind)] = {
            "payload": copy.deepcopy(payload),
            "expires": now + PARSE_CACHE_TTL}


def cache_clear() -> None:
    """清空解析缓存(登出/切号/测试用)。"""
    with _parse_cache_lock:
        _parse_cache.clear()


def parse_video_with_info(url: str, context: Optional[dict] = None) -> tuple[dict, dict]:
    """parse_video 但同时返回底层 yt-dlp info,供需要原始 formats(直链)
    的调用方一次解析两用。同 URL 连跑两遍 yt-dlp 是双倍秒级 CPU 开销,
    曾把同进程的其它接口拖慢(2026-11-17 搜索被预热解析堵 23s)。"""
    opts = _ydl_opts({"skip_download": True}, context=context)
    info = _extract_info(url, opts, "解析失败")

    if info.get("_type") == "playlist":
        raw_entries = info.get("entries")
        entries = raw_entries if isinstance(raw_entries, list) else []
        playlist_title = str(info.get("title") or "")
        parts = []
        fallback_thumbnail = ""
        for idx, entry in enumerate(entries, 1):
            if not isinstance(entry, dict):
                continue
            if not fallback_thumbnail and entry.get("thumbnail"):
                fallback_thumbnail = str(entry.get("thumbnail") or "")
            entry_title = str(entry.get("title") or "").strip()
            if not entry_title or entry_title == playlist_title:
                entry_title = f"{playlist_title} 第{idx}集"
            parts.append({
                "page": idx,
                "title": entry_title,
                "duration": entry.get("duration") or 0,
            })
        if not parts:
            raise UpstreamError("未找到可用分 P 条目")
        summary = {
            "title": playlist_title,
            "uploader": info.get("uploader", ""),
            "uploader_mid": info.get("uploader_id") or "",
            "duration": parts[0]["duration"],
            "thumbnail": str(info.get("thumbnail") or "") or fallback_thumbnail,
            "formats": [],
            "best_label": "",
        }
        return {**summary, "is_multi_part": True, "parts": parts}, info

    summary = _summarize(info)
    return {**summary, "is_multi_part": False, "parts": []}, info


def parse_video(url: str, context: Optional[dict] = None,
                *, use_cache: bool = True) -> dict:
    """解析单视频或多 P；坏分 P 被隔离，保留有效条目的原始页码。

    use_cache:先查短期缓存(命中就不提取)。/api/parse 与 /api/download
    共用同一份缓存,用户在「解析 → 选清晰度 → 点下载」这一次交互里,
    下载前那一次解析就是白重复的(约 2.5s CPU)。
    """
    if use_cache:
        cached = cache_get(url, context, kind="video")
        if cached is not None:
            return cached
    summary, _info = parse_video_with_info(url, context=context)
    if use_cache:
        cache_put(url, summary, context, kind="video")
    return summary


def parse_part(url: str, page: int, context: Optional[dict] = None,
               *, use_cache: bool = True) -> dict:
    """多 P 视频:解析指定分 P 的清晰度。

    缓存键里带 page:不同分 P 的 formats 不同,共用一个键会串档。
    """
    part_url = url.split("?")[0] + f"?p={page}"
    if use_cache:
        cached = cache_get(part_url, context, kind="part")
        if cached is not None:
            return cached
    opts = _ydl_opts({"skip_download": True}, context=context)
    info = _extract_info(part_url, opts, "解析分 P 失败")
    summary = _summarize(info)
    summary["title"] = info.get("title", "")
    if use_cache:
        cache_put(part_url, summary, context, kind="part")
    return summary


def resolve_playlist(url: str, context: Optional[dict] = None) -> dict:
    """解析收藏夹/合集/UP主页；坏 entry 跳过，全部无效时明确失败。

    纯视频链接(BV)先走轻路径(bilibili_api.fetch_video_view,约 0.3s),
    轻路径不适用或失败再回落 yt-dlp 完整提取(约 2.5s)。批量粘贴 100 个
    单视频链接时,轻路径是唯一不触发 yt-dlp 的路径(2026-11-17 实测:
    并发提取把搜索堵到 23s)。
    """
    light = _resolve_video_items_light(url, context)
    if light is not None:
        return light

    opts = _ydl_opts({
        "skip_download": True,
        "extract_flat": True,
        "playlistend": MAX_PLAYLIST_ITEMS + 1,
    }, context=context)
    info = _extract_info(url, opts, "解析失败")

    items = []
    title = str(info.get("title") or "")
    if info.get("_type") == "playlist":
        raw_entries = info.get("entries")
        entries = raw_entries if isinstance(raw_entries, list) else []
        for idx, entry in enumerate(entries, 1):
            if not isinstance(entry, dict):
                continue
            raw_url = entry.get("url") or entry.get("id")
            item_url = str(raw_url or "").strip()
            if not item_url:
                continue
            if not item_url.startswith(("http://", "https://")):
                item_url = f"https://www.bilibili.com/video/{item_url}"
            item_title = str(entry.get("title") or "").strip()
            if not item_title:
                if "?p=" in item_url:
                    pnum = item_url.split("?p=", 1)[1].split("&", 1)[0]
                    item_title = f"第 {pnum} 集"
                else:
                    item_title = f"第 {idx} 项"
            items.append(_list_item(
                item_title, item_url, entry.get("duration") or 0,
                thumbnail=entry.get("thumbnail") or "",
                uploader=entry.get("uploader") or "",
                uploader_mid=entry.get("uploader_id") or "",
            ))
        if not items:
            raise UpstreamError("未找到可用播放列表条目")
    else:
        items.append(_list_item(
            str(info.get("title") or "(无标题)"), url,
            info.get("duration") or 0,
            thumbnail=info.get("thumbnail") or "",
            uploader=info.get("uploader") or "",
            uploader_mid=info.get("uploader_id") or "",
        ))
    return {"kind": "list", "title": title, "items": items}


# ---------- 批量轻路径(TECH-06) ----------

def _as_int(value, default: int = 0) -> int:
    """宽松转 int;脏数据回落到 default(不抛异常)。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _list_item(title: str, url: str, duration=0, *, thumbnail: str = "",
               uploader: str = "", uploader_mid="") -> dict:
    """列表条目的统一形状。

    前端 newdl.js 的批量列表与 /api/batch/download 的字段校验都依赖这个
    形状:title / url / duration 必备,thumbnail / uploader / uploader_mid
    可选(没有就空串/0,不能缺键——前端按 it.thumbnail || '' 读,缺键不报错
    但会让「有封面」的条目丢封面)。bvid 也带上:前端 itemBusinessId 用它
    算业务键,轻路径拿得到 BV 就别让前端再从 URL 猜一遍。

    uploader_mid 统一是**数字字符串**(与 yt-dlp 的 uploader_id 同形):
    /api/batch/download 用 _integer 解析它,字符串与 int 都吃得下。
    """
    item = {
        "title": str(title or ""),
        "url": str(url or ""),
        "duration": _as_int(duration),
        "thumbnail": str(thumbnail or ""),
        "uploader": str(uploader or ""),
        "uploader_mid": str(uploader_mid or ""),
    }
    bvid = _bvid_of(str(url or ""))
    if bvid:
        item["bvid"] = bvid
    return item


def _bvid_of(url: str) -> str:
    match = _BV_VIDEO_RE.search(str(url or ""))
    return match.group(1) if match else ""


def _view_parts(view: dict) -> list[dict]:
    """把 view 的 pages 归一成 [{page, title, duration}]。

    view 的字段名是 part / duration,yt-dlp 那边是 title / duration:
    这里统一成前端认的 {page, title, duration}。

    标题口径与 yt-dlp 路径**保持一致**:「视频标题 pNN 分P名」
    (2026-11-30 真网对比:yt-dlp 对 BV1rt411V7ZH 给出
    「…录像合集 p01 幼年果」)。口径不一致的话,同一个视频在两条路径
    下批量列表的标题会跳变——用户能直接看出来。
    """
    pages = [p for p in (view.get("pages") or []) if isinstance(p, dict)]
    video_title = str(view.get("title") or "").strip()
    parts = []
    for idx, page in enumerate(pages, 1):
        page_no = _as_int(page.get("page"), idx) or idx
        part_title = str(page.get("part") or "").strip()
        if not part_title:
            part_title = f"第{page_no}集"
        title = f"{video_title} p{page_no:02d} {part_title}".strip()
        parts.append({
            "page": page_no,
            "title": title,
            "duration": _as_int(page.get("duration")),
        })
    return parts


def view_parts(view: dict) -> list[dict]:
    """公开入口:view → [{page, title, duration}],口径由 ``_view_parts`` 唯一决定。

    自动追更的多 P 新分 P 发现(PROD-02)要复用同一套标题拼接,不能另造
    一份格式;这里只做转正,不复制实现。
    """
    return _view_parts(view)


def _resolve_video_items_light(url: str,
                               context: Optional[dict] = None) -> Optional[dict]:
    """轻路径:纯视频链接(BV)用 view 接口取标题/封面/UP/时长/分 P。

    返回 None 表示「轻路径不适用或失败」,调用方应回落 yt-dlp:
      - URL 不是纯视频链接(收藏夹/合集/UP 主页/番剧/短链);
      - 未登录或上游返回空/异常。

    只在 URL 上带 ?p=N 时才产出该 P 的条目(用户明说要哪一 P);
    不带时:多 P 由 view 的 pages 展开(逐 P 产出条目,不逐 P 提取),
    单 P 产出整条视频一条。
    """
    match = _BV_VIDEO_RE.search(str(url or ""))
    if not match:
        return None
    bvid = match.group(1)
    try:
        view = bilibili_api.fetch_video_view(bvid, context=context)
    except (UpstreamRateLimitError, AuthContextChangedError):
        # 防御:风控异常若从上游透传出来,不回落(回落只会再撞一次风控并
        # 白烧一次 2.5s CPU 提取)。账号正在切换同理:带着失效上下文回落
        # yt-dlp 等于匿名解析却不回 409(INV-AUTH-02,2026-12-07 审查)。
        raise
    except Exception:
        log.warning("轻路径 view 失败,回落 yt-dlp bvid=%s", bvid,
                    exc_info=True)
        return None
    if not isinstance(view, dict) or not view:
        return None

    title = str(view.get("title") or "")
    if not title:
        return None
    owner = view.get("owner") if isinstance(view.get("owner"), dict) else {}
    thumbnail = str(view.get("pic") or "")
    uploader = str(owner.get("name") or "")
    uploader_mid = str(owner.get("mid") or "")
    duration = _as_int(view.get("duration"))
    parts = _view_parts(view)
    base_url = f"https://www.bilibili.com/video/{bvid}"

    page_match = _PAGE_PARAM_RE.search(str(url or ""))
    if page_match:
        # 用户指定了分 P:只给这一 P。标题沿用 yt-dlp 的分 P 命名
        # (`标题 p02 分P名`),批量列表里两条路径的标题长得一样。
        page_no = _as_int(page_match.group(1), 1) or 1
        part = next((p for p in parts if p["page"] == page_no), None)
        # part["title"] 已是归一后的「视频标题 pNN 分P名」,直接用。
        part_title = (part or {}).get("title") or f"{title} p{page_no:02d}"
        part_duration = (part or {}).get("duration") or duration
        items = [_list_item(
            part_title,
            f"{base_url}?p={page_no}",
            part_duration,
            thumbnail=thumbnail, uploader=uploader, uploader_mid=uploader_mid,
        )]
    elif len(parts) > 1:
        # 多 P:由 view 的 pages 展开,不逐 P 提取。
        # 标题用 _view_parts 归一后的口径(与 yt-dlp 一致)。
        items = [
            _list_item(
                p["title"] or title,
                f"{base_url}?p={p['page']}",
                p["duration"],
                thumbnail=thumbnail, uploader=uploader,
                uploader_mid=uploader_mid,
            )
            for p in parts
        ]
    else:
        # 单 P:保留用户原样贴进来的 URL(与 yt-dlp 路径透传原 URL 同形)。
        items = [_list_item(
            title, url, duration,
            thumbnail=thumbnail, uploader=uploader, uploader_mid=uploader_mid,
        )]

    # INV-PARSE-01:第 101 项不得提交给用户或任务队列。这里最多交出
    # MAX_PLAYLIST_ITEMS + 1 项作为「确实超了」的证据,由路由翻成 400;
    # 真正的 100 项边界由路由判定(累计项数)。
    if len(items) > MAX_PLAYLIST_ITEMS:
        items = items[:MAX_PLAYLIST_ITEMS + 1]
    return {"kind": "list", "title": title, "items": items}
