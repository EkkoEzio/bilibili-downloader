"""在线播放:按登录态解析 B 站 DASH 直链,并代理两条媒体轨。

为什么不用 B 站 iframe:iframe 是第三方环境,浏览器默认拦跨站 Cookie,
B 站认不出登录态,只给 360P/480P;而且 iframe 里的进度条、倍速都由对方
控制,自己拿不到。这里改成「后端用应用已登录的 Cookie 解析直链 + 前端自己
播」,拿到的是同一条登录态下的 1080P,还顺带拿到了 Range(能拖进度)。

DASH 的音视频是分开的两条流,浏览器 <video> 不会自动把两条合起来,所以
前端用 <video> + <audio> 同步播放;后端只负责把两条流按需转发。

解析走两条路:普通 BV 视频优先直连 view + playurl 两个轻接口(合计约
0.5s);yt-dlp 完整提取要 2s+ 且是秒级 CPU 大户,只作番剧/异常时的回落,
行为与旧路径一致。

安全:前端拿不到也不会构造 CDN URL——只拿到一个内存 token,映射关系
只存在于本进程。转发时固定补上 B 站要求的 Referer/UA(实测视频轨缺
Referer 直接 403),因此不存在拿本接口当任意 URL 代理的可能。
"""
import logging
import math
import re
import secrets
import threading
import time
from typing import Optional, Sequence
from urllib.parse import urlparse

import requests

import bilibili_api
import bilibili_auth
import config
import parsing
import quality
import storage
from bilibili_auth import BROWSER_HEADERS

log = logging.getLogger("bd.online")

# CDN 直链自带 e= 过期参数(约 2 小时),再留出余量。
# TTL 按「最近一次取用」滑动续期:正在看的视频不会在 30 分钟处断流;
# 绝对上限防止续过 CDN 直链自身的约 2 小时有效期(续过了上游会 403)。
TOKEN_TTL_SECONDS = 30 * 60
TOKEN_MAX_SECONDS = 105 * 60
# 解析结果缓存:同一个视频反复点播放不必每次跑 yt-dlp(要几秒)。
PARSE_TTL_SECONDS = 10 * 60
# 直链被 CDN 拒绝(403)后按当前网络重新签发的冷却窗口:同一视频在窗口内
# 只重新解析一次(音视频两轨、并发 Range 请求共用这一份结果)。
REISSUE_COOLDOWN_SECONDS = 3.0

_UPSTREAM_TIMEOUT = (10, 60)

# 顶层 requests.api.get 的原始实现:测试把顶层 requests.get 换成桩时让路,
# 生产才走连接池会话(与 bilibili_api._get 同一套兼容模式)。
_requests_get = requests.get
# CDN 转发用带连接池的会话:拖进度条会产生大量 Range 请求,复用 TCP/TLS
# 连接,省去每次 0.1s 级的握手(2026-11-17 对 API 会话的同类实测)。
_CDN_SESSION = requests.Session()

_lock = threading.Lock()
_tokens: dict[str, dict] = {}          # token -> {"url", "headers", "expires"}
_parse_cache: dict[str, dict] = {}     # url -> {"payload", "expires"}


_reissue_lock = threading.Lock()
_reissue_cache: dict[str, dict] = {}   # 视频链接 -> {"payload", "at"}:冷却窗口内的重签结果


class VideoUnavailableError(RuntimeError):
    """视频本身不可播(已删除/所在地区受限),不是服务端故障。"""


class StreamHostNotAllowedError(RuntimeError):
    """上游下发的直链主机族不在回源白名单内(白名单滞后于 B 站 CDN 变更)。

    不是「视频不可播」,也不是服务端故障,是白名单没跟上上游换 CDN 供应商。
    对外要说清楚,不能退化成 500 + traceback(2026-11-28)。
    """


# yt-dlp 的 B 站提取器对「已删除」与「地区限制」给的是同一句话;BV 号本身
# 不存在(稿件被删后卡片还在列表里)则是提取器内部报错 KeyError('bvid')。
_UNAVAILABLE_RE = re.compile(
    r"deleted or geo-restricted|caused by KeyError\('bvid'\)", re.IGNORECASE)
_UNAVAILABLE_MESSAGE = ("这个视频已失效,或在你当前网络所在的地区不可播放;"
                        "可以点右上角「B 站」在原站观看")


_UNSET = object()


def _cleanup(now: float, current=_UNSET) -> None:
    """回收过期 token / 解析缓存 / 重签记录,并淘汰不属于当前账号的 token。

    调用方必须已持 ``_lock``。``current`` 是**进锁之前**读好的当前认证上下文
    (见 _purge_stale);省略时才由这里现读——那会持着 ``_lock`` 去等
    bilibili_auth 的会话锁,只有不占取流热路径的调用方(测试)可以这么做。
    """
    for store in (_tokens, _parse_cache):
        for key in [k for k, v in store.items() if v.get("expires", 0) <= now]:
            store.pop(key, None)
    # 重签结果的冷却记录:过期即清,别让长时间运行的进程一直攒着。
    for source, entry in list(_reissue_cache.items()):
        if now - entry.get("at", 0) > REISSUE_COOLDOWN_SECONDS:
            _reissue_cache.pop(source, None)
    # 认证已失效的 token 一并淘汰:token 里锁的是解析时的上游直链,切换
    # 账号/登出后不该再被取用(2026-11-23 审查)。切换期间旧 token 只保留
    # 到 TTL,不做强制全局清空,避免正在播的会话被硬断。
    if current is _UNSET:
        try:
            current = bilibili_auth.get_auth_context()
        except Exception:
            return
    for token, item in list(_tokens.items()):
        ctx = item.get("context")
        if ctx is not None and ctx != _context_key_of(current):
            _tokens.pop(token, None)


def _purge_stale(now: float) -> None:
    """锁外读认证上下文,再持锁清理(调用方不持 ``_lock``)。

    读认证上下文要等 bilibili_auth 的会话锁:浏览器来源下 cookie jar 每
    300 秒过期一次,重建(解密浏览器 Cookie,约 2 秒)期间那把锁被占着。
    旧写法把这次读取放在 ``with _lock`` 里面,于是取流热路径上的每个
    ``lookup()``(每个 Range 请求都要过)跟着一起等——正在播的视频卡顿
    数秒(2026-12-07 实测:lookup 阻塞 1 秒)。先读上下文、再进锁,``_lock``
    里只剩纯内存比较。
    """
    try:
        current = bilibili_auth.get_auth_context()
    except Exception:
        current = None
    with _lock:
        _cleanup(now, current)


def _context_key_of(context) -> str:
    """认证上下文的可比较键;无上下文给 "anon"。

    两种口径(别混)：

    - **已确认账号身份**：用完整 incarnation 键(bilibili_api._context_key 的
      口径)——缓存命名空间。
    - **未确认身份**(未登录 / 只有来源级指纹)：用**身份标记键**
      (bilibili_auth.context_identity_key)，它同样带 incarnation 与
      generation。旧实现这里一律给 "anon"，于是「第 2 代匿名」与「第 5 代
      匿名」共用一个不带身份标记的槽位——旧账号的结果就落进了那个槽
      (INV-AUTH-02)。

    没有任何上下文的(None)才给 "anon"：那表示「这次解析压根没绑定身份」。
    """
    if not isinstance(context, dict):
        return "anon"
    try:
        key = bilibili_api._context_key(context)
    except Exception:
        key = None
    if key is not None:
        return repr(key)
    return bilibili_auth.context_identity_key(context) or "anon"


# ---------------------------------------------------------------------------
# 播放进度(PROD-05,2026-12-01)
# ---------------------------------------------------------------------------
# 两条进度来源:
#   1) 服务端(B 站账号进度):/x/player/playurl 的响应里已经带
#      last_play_time(毫秒)与 last_play_cid。探针实测(2026-12-01):
#      last_play_time=18000 对应 /x/v2/history 里的 progress=18(秒),单位是
#      毫秒;它随现有解析请求一起返回,**不新增任何上游调用**。
#   2) 本机(应用内播放):data/play-progress.json,按账号安全键分桶
#      (bilibili_auth.context_account_key,只含哈希与计数),切换账号不串进度。
#
# 起播位置 = 两者 updated_at 较新者;不足 1% 或超过 95% 从头
# (看完了/刚开头都不值得跳)。任何一边取不到都静默降级,绝不报错。
#
# 服务端进度**没有时间戳**(只有 last_play_time 这个位置),所以它的
# updated_at 用「首次看到这个位置值」的时刻:值不变就沿用旧时刻,值变了
# 才当成上游刚更新。否则每次重新解析都会把几分钟前的网页进度刷新成
# 「刚刚」,反过来压过应用内刚看到的位置(应用不回写 B 站)。
PROGRESS_FILE = config.DATA_DIR / "play-progress.json"
PROGRESS_VERSION = 2
PROGRESS_MAX_ENTRIES = 300          # 每个账号桶的容量上限(LRU 截断)
PROGRESS_MIN_RATIO = 0.01           # 不足 1%:从头
PROGRESS_MAX_RATIO = 0.95           # 超过 95%:从头
_PROGRESS_MAX_BYTES = 2 * 1024 * 1024
_progress_lock = threading.Lock()


def _video_progress_key(url: str):
    """URL → (bvid, page);不是普通 BV 视频返回 None。

    多 P 视频按分 P 分开记录(键形如 ``BV1xx:p2``),否则 p2 的进度会覆盖
    p1 的——两集时长往往不同,混用会跳到完全不对的位置。
    """
    match = _BV_RE.search(url or "")
    if not match:
        return None
    page_match = _PAGE_RE.search(url or "")
    return match.group(1), (int(page_match.group(1)) if page_match else 1)


def _progress_entry_key(bvid: str, page: int) -> str:
    return bvid if page <= 1 else f"{bvid}:p{page}"


def _read_progress_store() -> dict:
    """读本机进度表;不存在/损坏/超限一律按空表处理(进度不是关键事实)。"""
    try:
        data = storage.read_json(PROGRESS_FILE, {}, max_bytes=_PROGRESS_MAX_BYTES)
    except storage.JsonReadLimitError:
        log.warning("播放进度文件超过读取上限,按空处理")
        return {}
    except OSError:
        log.warning("读取播放进度文件失败", exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def _account_key_of(context) -> str:
    """当前上下文的账号安全键;拿不到身份返回空串(不写共享槽)。"""
    if not isinstance(context, dict):
        return ""
    try:
        return bilibili_auth.context_account_key(context) or ""
    except Exception:
        return ""


def _bucket_maps(bucket) -> tuple[dict, dict]:
    """把账号桶归一化成 (本机记录, 服务端观测),兼容旧的扁平结构。

    结构 v2:``{"items": {video_key: 记录}, "server": {video_key: 观测}}``;
    旧结构(同版本早期)是桶直接映射 video_key → 记录。
    """
    if not isinstance(bucket, dict):
        return {}, {}
    items = bucket.get("items")
    if isinstance(items, dict):
        server = bucket.get("server")
        return items, (server if isinstance(server, dict) else {})
    return bucket, {}


def _account_maps(account_key: str) -> tuple[dict, dict]:
    """读某个账号的 (本机记录, 服务端观测);账号键为空就返回空。"""
    if not account_key:
        return {}, {}
    accounts = _read_progress_store().get("accounts")
    if not isinstance(accounts, dict):
        return {}, {}
    return _bucket_maps(accounts.get(account_key))


def _coerce_record(raw) -> Optional[dict]:
    """校验一条进度记录:position/duration 是有限非负数,updated_at 是秒。"""
    if not isinstance(raw, dict):
        return None
    try:
        position = float(raw.get("position"))
        updated_at = int(raw.get("updated_at"))
    except (TypeError, ValueError):
        return None
    try:
        duration = float(raw.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if (not math.isfinite(position) or position < 0
            or not math.isfinite(duration) or duration < 0):
        return None
    return {"position": position, "duration": duration, "updated_at": updated_at}


def _coerce_observed(raw) -> Optional[dict]:
    """校验一条服务端观测:只有 position 与「首次看到这个值」的时刻。"""
    if not isinstance(raw, dict):
        return None
    try:
        position = float(raw.get("position"))
        updated_at = int(raw.get("updated_at"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(position) or position < 0:
        return None
    return {"position": position, "updated_at": updated_at}


def _trim_map(mapping: dict, *, keep: int, stamp) -> dict:
    """按 stamp(记录) 从新到旧保留 keep 条(LRU)。"""
    if len(mapping) <= keep:
        return mapping
    ordered = sorted(mapping.items(), key=lambda item: stamp(item[1]),
                     reverse=True)
    return dict(ordered[:keep])


def _record_server_seen(account_key: str, entry_key: str, position: float,
                        observed_at: int) -> None:
    """记下「首次看到 B 站当前这个进度值」的时刻。

    上游的 last_play_time 没有时间戳,只有位置。直接拿「这次请求的时刻」
    当 updated_at 会让一个几分钟前在网页端留下的旧位置压过刚刚在应用内
    看到的位置(应用不回写 B 站,服务端位置因此一直不变)。所以按值去重:
    值没变就沿用首次观测时刻,值变了才把这次观测当作「上游更新了」。
    """
    try:
        with _progress_lock:
            store = _read_progress_store()
            accounts = store.get("accounts")
            if not isinstance(accounts, dict):
                accounts = {}
            items, server = _bucket_maps(accounts.get(account_key))
            server[entry_key] = {"position": round(position, 1),
                                 "updated_at": int(observed_at)}
            server = _trim_map(
                server, keep=PROGRESS_MAX_ENTRIES,
                stamp=lambda raw: (_coerce_observed(raw) or {}).get("updated_at", 0))
            accounts[account_key] = {"items": items, "server": server}
            storage.write_json(
                PROGRESS_FILE,
                {"version": PROGRESS_VERSION, "accounts": accounts})
    except Exception:
        # 观测记录是旁路:写不进去最多让下一次比较偏保守,不影响播放。
        log.warning("记录服务端播放进度失败(不影响播放)", exc_info=True)


def _payload_duration(payload) -> float:
    try:
        duration = float((payload or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0
    return duration if math.isfinite(duration) and duration > 0 else 0.0


def _payload_watch(payload) -> Optional[dict]:
    """解析缓存里夹带的服务端进度(playurl 的 last_play_time)。

    超过 PARSE_TTL_SECONDS 的进度视为过期:解析结果命中缓存时它可能是
    十分钟前取到的,旧的进度不该压过刚发生的事实。
    """
    watch = (payload or {}).get("watch") if isinstance(payload, dict) else None
    if not isinstance(watch, dict):
        return None
    try:
        position = float(watch.get("position"))
        fetched_at = int(watch.get("fetched_at"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(position) or position <= 0:
        return None
    if time.time() - fetched_at > PARSE_TTL_SECONDS:
        return None
    return {"position": position, "fetched_at": fetched_at}


def _watch_from_playurl(playurl, cid: int, page: int = 1) -> Optional[dict]:
    """从 playurl 响应里取出「当前账号对这个分 P 的播放进度」。

    B 站字段 last_play_time 的单位是毫秒(探针实测 18000 ⇔ 观看历史 18 秒),
    last_play_cid 指向进度所属的分 P——不匹配(用户上次看的是别的 P)就
    忽略,别把上一集的进度套到这一集。第 2 P 及以后缺 last_play_cid 时
    无法判断归属,宁可不续播。取不到返回 None,调用方静默降级。
    """
    if not isinstance(playurl, dict):
        return None
    raw = playurl.get("last_play_time")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw <= 0:
        return None
    last_cid = playurl.get("last_play_cid")
    if last_cid:
        try:
            if int(last_cid) != int(cid):
                return None
        except (TypeError, ValueError):
            return None
    elif page > 1:
        return None
    return {"position": raw / 1000.0, "cid": int(cid or 0),
            "fetched_at": int(time.time())}


def resume_info(url: str, payload=None, *, context=None) -> dict:
    """计算起播位置:服务端进度与本机进度中 updated_at 较新者。

    返回始终是结构化字段(取不到就是 position=0),调用方可以直接拼进响应。
    阈值:不足 1% 或超过 95% 从头——刚打开就关掉、以及看到片尾,都不值得跳。
    """
    duration = _payload_duration(payload)
    result = {"position": 0.0, "duration": round(duration, 1),
              "updated_at": 0, "source": ""}
    try:
        pair = _video_progress_key(url)
        if pair is None:
            return result
        bvid, page = pair
        entry_key = _progress_entry_key(bvid, page)
        if context is None:
            context = bilibili_auth.get_auth_context()
        account_key = _account_key_of(context)
        items, observed_map = _account_maps(account_key)
        candidates = []
        record = _coerce_record(items.get(entry_key))
        if record and record["position"] > 0:
            if duration <= 0 and record["duration"] > 0:
                duration = record["duration"]
            candidates.append((record["updated_at"], "local", record["position"]))
        watch = _payload_watch(payload)
        if watch:
            observed = _coerce_observed(observed_map.get(entry_key))
            if observed and abs(observed["position"] - watch["position"]) < 0.5:
                # 上游位置没变:它是在首次观测的那一刻(或更早)留下的,
                # 不能因为这次重新解析就当成「刚更新」。
                server_updated_at = observed["updated_at"]
            else:
                server_updated_at = watch["fetched_at"]
                if account_key:
                    _record_server_seen(account_key, entry_key,
                                        watch["position"], watch["fetched_at"])
            candidates.append((server_updated_at, "server", watch["position"]))
        if not candidates:
            return {**result, "duration": round(duration, 1)}
        updated_at, source, position = max(candidates, key=lambda item: item[0])
        if position <= 0:
            return {**result, "duration": round(duration, 1)}
        if duration > 0:
            ratio = position / duration
            if ratio < PROGRESS_MIN_RATIO or ratio > PROGRESS_MAX_RATIO:
                # 记下来源但位置归零:前端据此知道「这条记录已看到片尾」。
                return {"position": 0.0, "duration": round(duration, 1),
                        "updated_at": int(updated_at), "source": source}
        return {"position": round(position, 1), "duration": round(duration, 1),
                "updated_at": int(updated_at), "source": source}
    except Exception:
        # 进度是旁路:任何异常都退回「从头播」,不能影响解析本身。
        log.warning("计算续播位置失败,按从头播放处理", exc_info=True)
        return result


def save_progress(url: str, position, duration=0.0, *, context=None) -> dict:
    """记录一条应用内播放进度(本机,按账号分桶)。

    返回 ``{"saved": bool, "reason": str?}``;失败不抛异常——保存进度只是
    旁路,不能让播放报错。容量按 LRU 截断:每个账号最多 PROGRESS_MAX_ENTRIES
    条,按 updated_at 从旧到新丢弃。
    """
    try:
        pair = _video_progress_key(url)
        if pair is None:
            return {"saved": False, "reason": "unsupported_url"}
        try:
            seconds = float(position)
        except (TypeError, ValueError):
            return {"saved": False, "reason": "invalid_position"}
        if not math.isfinite(seconds) or seconds < 0:
            return {"saved": False, "reason": "invalid_position"}
        try:
            total = float(duration or 0)
        except (TypeError, ValueError):
            total = 0.0
        if not math.isfinite(total) or total < 0:
            total = 0.0
        if context is None:
            context = bilibili_auth.get_auth_context()
        account_key = _account_key_of(context)
        if not account_key:
            return {"saved": False, "reason": "no_auth_context"}
        entry_key = _progress_entry_key(*pair)
        now = int(time.time())
        with _progress_lock:
            store = _read_progress_store()
            accounts = store.get("accounts")
            if not isinstance(accounts, dict):
                accounts = {}
            items, server = _bucket_maps(accounts.get(account_key))
            items[entry_key] = {
                "position": round(seconds, 1),
                "duration": round(total, 1),
                "updated_at": now,
            }
            items = _trim_map(
                items, keep=PROGRESS_MAX_ENTRIES,
                stamp=lambda raw: (_coerce_record(raw) or {}).get("updated_at", 0))
            accounts[account_key] = {"items": items, "server": server}
            ok = storage.write_json(
                PROGRESS_FILE,
                {"version": PROGRESS_VERSION, "accounts": accounts})
        if not ok:
            log.warning("播放进度保存失败(不影响播放)")
        return {"saved": bool(ok)}
    except Exception:
        log.warning("播放进度保存异常(不影响播放)", exc_info=True)
        return {"saved": False, "reason": "error"}


# token 化流代理只回源 B 站自家 CDN(2026-11-23 审查,遗留项 21)。
# 既有防线是「前端拿不到 CDN URL」,但解析入口的来源判断只是一个子串检查,
# 而 yt-dlp generic 提取器允许任意站点出 formats——token 代理会退化成
# 任意 URL 读回(SSRF:回源内网与服务自身)。白名单与 B 站 playurl 实际
# 下发的主机族对齐:bilivideo.com/.cn(主 CDN 与 PCDN)、akamaized.net
# (海外回源)、szbdyd.com(网宿)、bilibili.com(少量接口形态)。
#
# 2026-11-28 补 mountaintoys.cn:B 站新增的 PCDN 节点域
# (xy<ip>xy.edge.mountaintoys.cn)。旧清单漏了它 → 直链注册被拒 →
# 直连路径回落 yt-dlp、yt-dlp 路径又撞同一堵墙 → 整次解析 500,
# 该视频完全播不了(2026-11-25/26 应用日志实测 4 次 500)。
_STREAM_HOST_SUFFIXES = ("bilibili.com", "bilivideo.com", "bilivideo.cn",
                         "akamaized.net", "szbdyd.com", "mountaintoys.cn")

# 输入闸门与回源闸门是两份清单(2026-11-28 拆分):
#   输入闸门 = 用户能喂进来的地址,只接受 B 站视频页;
#   回源闸门 = 上游可以下发的媒体主机族,会随 B 站换 CDN 供应商而增补。
# 过去两者共用一份清单,于是每补一个 CDN 域,就等于对用户开放一个
# 能被 generic 提取器解析的站点——SSRF 面跟着白名单一起变大。
_INPUT_HOST_SUFFIXES = ("bilibili.com",)


def _host_allowed(url: str, suffixes: tuple) -> bool:
    """hostname 精确匹配或子域匹配白名单;非 HTTP(S) 一律拒绝。"""
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return any(hostname == s or hostname.endswith("." + s)
               for s in suffixes)


def input_url_allowed(url: str) -> bool:
    """用户输入闸门:只接受 B 站视频页地址(qualities 路由入口用)。"""
    return _host_allowed(url, _INPUT_HOST_SUFFIXES)


def stream_url_allowed(url: str) -> bool:
    """回源闸门:只接受 B 站自家 CDN 主机族(直链注册用)。"""
    return _host_allowed(url, _STREAM_HOST_SUFFIXES)


def _filter_backups(url: str, backups: Optional[Sequence[str]]) -> tuple:
    """备用直链去重、去掉主直链,并逐条过回源白名单(与主直链同一道闸)。

    playurl 的每个 DASH 条目除 baseUrl 外还带 2 条 backupUrl(2026-12-07 探针:
    分别在 mirroralib / mirrorcos / mirrorhwb 等别的 CDN 主机上,Range 请求回
    206 且总长与主直链一致——同一条轨的镜像)。以前只取 baseUrl、把备用
    直链丢掉:主直链落在坏节点上时,10 分钟解析缓存会一直下发它。
    """
    out: list = []
    for candidate in backups or ():
        if (not isinstance(candidate, str) or not candidate
                or candidate == url or candidate in out):
            continue
        if not stream_url_allowed(candidate):
            try:
                host = urlparse(candidate).hostname or ""
            except ValueError:
                host = "<无法解析>"
            log.warning("跳过白名单外的备用直链主机 %s", host)
            continue
        out.append(candidate)
    return tuple(out)


def _backup_urls(entry: dict) -> list:
    """playurl 条目里的备用直链(backupUrl / backup_url 两种键名是同一份内容)。"""
    raw = entry.get("backupUrl") or entry.get("backup_url") or []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def _register(url: str, headers: dict, context=None, source: str = "",
              track: Optional[dict] = None,
              backups: Optional[Sequence[str]] = None) -> str:
    """登记一条上游直链(连同它的备用直链)并发放 token。

    source 是这条轨所属的视频链接,track 说明是哪条轨(视频档位名/音频):
    直链被 CDN 拒绝时凭这两项按当前网络重新签发同一条轨(见 _reissue)。
    backups 是同一条轨在别的 CDN 主机上的镜像:主直链的节点连不上时按序
    切换(见 open_upstream),每条都单独过回源白名单。
    """
    if not stream_url_allowed(url):
        # fail-loud:白名单外的 URL 一定不是 B 站 API 给的直链,宁可这一轨
        # 播不了,也不把代理变成任意 URL 读回。
        raise ValueError(
            f"上游 URL 不在 B 站 CDN 白名单内: {urlparse(url).hostname}")
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        _tokens[token] = {"url": url, "headers": headers, "created": now,
                          "expires": now + TOKEN_TTL_SECONDS,
                          "context": _context_key_of(context),
                          "source": source, "track": dict(track or {}),
                          "backups": _filter_backups(url, backups)}
    return token


def _register_track(url: str, headers: dict, context=None, source: str = "",
                    track: Optional[dict] = None,
                    backups: Optional[Sequence[str]] = None) -> str:
    """登记一条轨;主机族不在回源白名单内时跳过这一条,返回空串。

    不抛异常:一条轨被拒不该让整次解析崩掉。旧实现直接抛 ValueError,
    直连路径被自己的 except 吞掉、白跑一次 yt-dlp 回落,yt-dlp 路径再撞
    同一堵墙 → 整个视频 500(2026-11-25/26 实测)。这里逐轨降级,
    被拒的主机名写进日志——B 站再换 CDN 域时,日志直接告诉你该补哪条。
    """
    if not url:
        return ""
    try:
        return _register(url, headers, context=context, source=source,
                         track=track, backups=backups)
    except ValueError:
        host = ""
        try:
            host = urlparse(url).hostname or ""
        except ValueError:
            host = "<无法解析>"
        log.warning("跳过白名单外的直链主机 %s(该视频这一档不可用)", host)
        return ""


def lookup(token: str) -> Optional[dict]:
    """token → 上游 URL 与请求头;过期即视为不存在。

    每次取流/取段都会经过这里,顺带把 TTL 续到「现在 + 30 分钟」:
    播放中的视频源源不断发 Range 请求,token 就一直活着——这正是
    「播到一半自动暂停」(30 分钟整 token 死透、下一取段 404)的修复。
    """
    now = time.time()
    with _lock:
        item = _tokens.get(token)
        if not item or item["expires"] <= now:
            _tokens.pop(token, None)
            return None
        item["expires"] = min(now + TOKEN_TTL_SECONDS,
                              item.get("created", now) + TOKEN_MAX_SECONDS)
        return dict(item)


def _pick_video_quality(formats: list[dict]) -> list[tuple[str, dict]]:
    """按高度归档视频轨,同高度只保留码率最高的一条(编码差异交给浏览器)。

    入参是 parsing.parse_video 已经归一化过的选项(带 kind/label/tbr),这里
    不能再过一遍 classify_formats——那是给 yt-dlp 原始 formats 用的,
    对归一化结果二次分类会因为取不到 vcodec/acodec 而全部丢掉。
    """
    by_label: dict[str, dict] = {}
    for option in formats:
        if option.get("kind") != "video":
            continue
        label = option["label"]
        tbr = option.get("tbr") or 0
        if label not in by_label or tbr > (by_label[label].get("tbr") or 0):
            by_label[label] = option
    # 档位从高到低:1080P 在 720P 前面,前端默认取第一个
    order = sorted(by_label.items(),
                   key=lambda kv: kv[1].get("height") or 0, reverse=True)
    return order


def _pick_audio(formats: list[dict]) -> Optional[dict]:
    best = None
    for option in formats:            # 入参同上:已归一化,不再二次分类
        if option.get("kind") != "audio":
            continue
        tbr = option.get("tbr") or 0
        if best is None or tbr > (best.get("tbr") or 0):
            best = option
    return best


def _format_map(info: dict) -> dict:
    return {f.get("format_id"): f for f in info.get("formats", [])
            if isinstance(f, dict)}


# 直连解析只覆盖普通 BV 视频;番剧(/bangumi/)、课程(/cheese/)等 URL
# 不匹配,直接走 yt-dlp 老路。
_BV_RE = re.compile(r"bilibili\.com/video/(BV[0-9A-Za-z]{10})")
_PAGE_RE = re.compile(r"[?&]p=(\d+)")


def _cdn_headers() -> dict:
    """CDN 直链要求的请求头(缺 Referer 视频轨 403),与 yt-dlp http_headers 等效。"""
    return {
        "User-Agent": BROWSER_HEADERS.get("User-Agent", ""),
        "Referer": "https://www.bilibili.com/",
    }


def _resolve_via_api(url: str) -> Optional[dict]:
    """快速路径:直连 view + playurl 解析普通 BV 视频,实测合计约 0.5s。

    yt-dlp 完整提取一次要 2.4-2.6s(2026-11-20 实测)且是进程级 CPU 大户,
    是在线起播等待的主因。这里任何失败(番剧/充电/风控/未登录/结构意外)都
    返回 None,由 resolve 回落到 yt-dlp,行为与旧路径完全一致。

    全程使用同一认证快照:两个接口各取一次快照会在切换期间混合身份,
    结果也可能属于已过期的旧账号(2026-11-23 审查)。

    取快照期间账号切换 → AuthContextChangedError **不吞**:吞掉等于把
    这次解析降级成「无身份的匿名结果」,旧账号的档位与 token 会落进不带
    身份标记的缓存槽(INV-AUTH-02,2026-12-01 TECH-15)。
    """
    try:
        context, _cookiejar = bilibili_auth.get_auth_snapshot()
    except bilibili_auth.AuthContextChangedError:
        raise
    except Exception:
        context = None
    try:
        return _resolve_via_api_with_context(url, context)
    finally:
        if context is not None:
            bilibili_api._ensure_context_current(context)


def _resolve_via_api_with_context(url: str, context) -> Optional[dict]:
    match = _BV_RE.search(url or "")
    if not match:
        return None
    bvid = match.group(1)
    page_match = _PAGE_RE.search(url or "")
    page = int(page_match.group(1)) if page_match else 1
    try:
        view = bilibili_api.fetch_video_view(bvid, context=context)
        if not view:
            return None
        pages = [p for p in (view.get("pages") or []) if isinstance(p, dict)]
        cid = 0
        part = {}
        if pages and 1 <= page <= len(pages):
            part = pages[page - 1]
            cid = part.get("cid") or 0
        cid = cid or view.get("cid") or (pages[0].get("cid") if pages else 0)
        if not cid:
            return None

        playurl = bilibili_api.fetch_playurl(bvid, cid, context=context)
        dash = (playurl or {}).get("dash") or {}
        video_entries = [v for v in (dash.get("video") or [])
                         if isinstance(v, dict) and (v.get("baseUrl") or v.get("base_url"))]
        audio_entries = [a for a in (dash.get("audio") or [])
                         if isinstance(a, dict) and (a.get("baseUrl") or a.get("base_url"))]
        if not video_entries:
            return None

        headers = _cdn_headers()
        # 同标签(同高度)只留码率最高的一条:与 yt-dlp 路径的归一化行为一致。
        # 杜比/FLAC 是 dash.dolby/dash.flac 里的独立轨,这里不取——<audio> 对
        # 它们的解码支持不稳,标准 AAC 轨才是旧路径的实际口径。
        by_label: dict[str, tuple[int, dict]] = {}
        for entry in video_entries:
            label = quality._format_label({"quality": entry.get("id")},
                                          entry.get("height"))
            bandwidth = entry.get("bandwidth") or 0
            current = by_label.get(label)
            if current is None or bandwidth > current[0]:
                by_label[label] = (bandwidth, entry)

        qualities = []
        rejected = 0
        for label, (_bandwidth, entry) in by_label.items():
            token = _register_track(
                entry.get("baseUrl") or entry.get("base_url") or "",
                headers, context=context, source=url,
                track={"kind": "video", "label": label},
                backups=_backup_urls(entry))
            if not token:
                rejected += 1
                continue
            qualities.append({
                "label": label,
                "height": entry.get("height") or 0,
                "token": token,
            })
        if not qualities:
            # 一条视频轨都没注册成功:要么上游没给视频轨,要么直链主机族
            # 全在回源白名单外。后者要如实报,别当成普通解析失败去回落
            # yt-dlp(回落会再撞同一堵墙,白烧一次 2.5s CPU 提取)。
            if rejected:
                raise StreamHostNotAllowedError(
                    "上游下发的播放地址不在允许的 CDN 域内，请稍后重试或改用下载")
            return None
        qualities.sort(key=lambda q: (-(q["height"] or 0),
                                      0 if "P60" in q["label"] else 1))

        audio_token = ""
        best_audio = None
        for entry in audio_entries:
            if best_audio is None or (entry.get("bandwidth") or 0) > (best_audio.get("bandwidth") or 0):
                best_audio = entry
        if best_audio:
            audio_token = _register_track(
                best_audio.get("baseUrl") or best_audio.get("base_url") or "",
                headers, context=context, source=url, track={"kind": "audio"},
                backups=_backup_urls(best_audio))

        payload = {
            "ok": True,
            "duration": part.get("duration") or view.get("duration") or 0,
            "title": view.get("title") or "",
            "qualities": qualities,
            "audio": audio_token,
        }
        # PROD-05:playurl 的响应本来就带账号播放进度(last_play_time,
        # 毫秒),随现有解析请求一起回来,不新增上游调用。取不到就不带
        # watch 字段,路由据此静默降级到本机记录或从头。
        watch = _watch_from_playurl(playurl, cid, page)
        if watch:
            payload["watch"] = watch
        return payload
    except StreamHostNotAllowedError:
        raise
    except bilibili_auth.AuthContextChangedError:
        # 账号在解析期间变了:这不是「直连路径不适用」,不能回落 yt-dlp
        # (回落会用新账号的凭据再解析一次,更糟)。抛出去让路由回 409。
        raise
    except Exception:
        log.warning("在线播放直连解析异常,回落 yt-dlp", exc_info=True)
        return None


def resolve(url: str) -> dict:
    """解析出各清晰度的视频轨与音频轨 token。结果按「URL + 认证上下文」缓存。

    先走直连 API 快速路径(约 0.5s),失败回落 yt-dlp(2.5s+,行为不变)。
    缓存不绑定认证时,A 账号解析后切到 B,B 在 TTL 内会直接拿到 A 的档位与
    token(2026-11-23 审查)。

    认证上下文在取快照期间变化时**不吞** AuthContextChangedError:
    吞掉就等于把这次解析按「无身份的匿名结果」处理,旧账号的档位与
    token 会落进一个不带身份标记的缓存槽(INV-AUTH-02)。这里让它抛出去,
    路由翻成 409 auth_context_changed,前端提示重试。
    """
    try:
        context, _cookiejar = bilibili_auth.get_auth_snapshot()
    except bilibili_auth.AuthContextChangedError:
        raise
    ctx_key = _context_key_of(context)
    now = time.time()
    # "anon" 是不带身份标记的键:那种槽位无法区分账号,旧账号的结果会被
    # 下一个会话取用(INV-AUTH-02)。不读也不写它(2026-12-01 TECH-15)。
    cacheable = ctx_key != "anon"
    if cacheable:
        with _lock:
            cached = _parse_cache.get((ctx_key, url))
            if cached and cached["expires"] > now:
                return cached["payload"]

    try:
        payload = _resolve_via_api(url)
    except StreamHostNotAllowedError:
        # 直连路径拿到的直链全在回源白名单外。换 yt-dlp 再试一次:两条路径
        # 可能落到不同的 CDN 族;仍然不行就如实报白名单滞后,不再 500。
        payload = None
    if payload is None:
        payload = _resolve_via_ytdlp(url, context=context)

    # 过期项照常回收(与缓存写入无关);清理在锁外读认证上下文,见 _purge_stale。
    _purge_stale(now)
    if cacheable:
        with _lock:
            _parse_cache[(ctx_key, url)] = {
                "payload": payload, "expires": now + PARSE_TTL_SECONDS}
    return payload


def _resolve_uncached(url: str) -> Optional[dict]:
    """绕过解析缓存重新解析一次,并把结果写回缓存。

    缓存里那份的直链已经作废才需要重签;不写回的话,前端断流自恢复再打解析
    接口,10 分钟内拿到的仍是同一批作废 token(2026-11-23 用户报障)。任何失败
    都返回 None——重签是尽力而为的自愈,认输后照旧回 502 走前端恢复。

    认证上下文变化时**不吞** AuthContextChangedError(2026-12-01 TECH-15):
    吞掉会按「无身份」处理,重签结果落进不带身份标记的缓存槽,旧账号的直链
    就被下一个会话取用(INV-AUTH-02)。
    """
    try:
        context, _cookiejar = bilibili_auth.get_auth_snapshot()
    except bilibili_auth.AuthContextChangedError:
        raise
    try:
        payload = _resolve_via_api(url)
        if payload is None:
            payload = _resolve_via_ytdlp(url, context=context)
    except StreamHostNotAllowedError:
        log.warning("在线播放重新签发直链失败:上游直链主机族不在回源白名单内")
        return None
    except bilibili_auth.AuthContextChangedError:
        raise
    except Exception as exc:
        log.warning("在线播放重新签发直链失败: %s", type(exc).__name__)
        return None
    now = time.time()
    with _lock:
        ctx_key = _context_key_of(context)
        # 没有任何身份标记的键("anon")不写缓存:那正是旧账号结果与新账号
        # 结果共用的槽位(2026-12-01 TECH-15)。
        if ctx_key != "anon":
            _parse_cache[(ctx_key, url)] = {
                "payload": payload, "expires": now + PARSE_TTL_SECONDS}
    return payload


def _resolve_via_ytdlp(url: str, context=None) -> dict:
    """yt-dlp 路径(旧行为):番剧、直连 API 失败时的回落。"""
    # 一次提取同时拿归一化档位与直链 formats:原先这里连跑两遍 yt-dlp,
    # 每个预热请求双倍秒级 CPU,会拖慢同进程的其它接口(搜索实测被堵 23s)。
    try:
        summary, info = parsing.parse_video_with_info(url)
    except RuntimeError as exc:
        # 已删除/地区限制是「这个视频不可播」,不是服务端故障:抛成带明确
        # 含义的类型,路由翻成可回显的 404,而不是 500 + 整段 traceback。
        if _UNAVAILABLE_RE.search(str(exc)):
            raise VideoUnavailableError(_UNAVAILABLE_MESSAGE) from exc
        raise
    formats = summary.get("formats", [])
    fmts = _format_map(info)

    audio_option = _pick_audio(formats)
    audio_token = ""
    if audio_option:
        audio_format = fmts.get(audio_option["format_id"]) or {}
        if audio_format.get("url"):
            audio_token = _register_track(audio_format["url"],
                                         audio_format.get("http_headers") or {},
                                         context=context, source=url,
                                         track={"kind": "audio"})

    qualities = []
    rejected = 0
    for label, option in _pick_video_quality(formats):
        raw = fmts.get(option["format_id"]) or {}
        if not raw.get("url"):
            continue
        token = _register_track(raw["url"], raw.get("http_headers") or {},
                                context=context, source=url,
                                track={"kind": "video", "label": label})
        if not token:
            rejected += 1
            continue
        qualities.append({
            "label": label,
            "height": raw.get("height") or 0,
            "token": token,
        })
    if not qualities and rejected:
        raise StreamHostNotAllowedError(
            "上游下发的播放地址不在允许的 CDN 域内，请稍后重试或改用下载")

    payload = {
        "ok": True,
        "duration": info.get("duration") or summary.get("duration") or 0,
        "title": summary.get("title") or "",
        "qualities": qualities,
        "audio": audio_token,
    }
    return payload


def _safe_reason(exc: Exception) -> str:
    """连接类异常的说明:只留异常类型与根因。

    requests 的原文是「Max retries exceeded with url: /路径?查询串 (Caused by
    ...)」,查询串里带着直链签名与账号参数(mid/buvid),不该进日志。
    """
    text = str(exc)
    start = text.find("(Caused by")
    cause = text[start:] if start != -1 else ""
    if not cause:
        return type(exc).__name__
    return "%s: %s" % (type(exc).__name__, cause)


def _upstream_headers(entry: dict, range_header: Optional[str]) -> dict:
    """转发给 CDN 的请求头:白名单透传,缺 Referer 就补上(缺了视频轨 403)。"""
    headers = {k: v for k, v in (entry.get("headers") or {}).items()
               if k.lower() in ("user-agent", "referer", "accept", "accept-language",
                                "origin", "cookie")}
    if not any(k.lower() == "referer" for k in headers):
        headers["Referer"] = "https://www.bilibili.com"
    if range_header:
        headers["Range"] = range_header
    return headers


def _fetch_upstream(url: str, headers: dict):
    """向 CDN 发一跳取流请求。返回 (response, error)。"""
    # 顶层 requests.api.get 的原始实现:测试把顶层 requests.get 换成桩时让路,
    # 生产才走连接池会话(与 bilibili_api._get 同一套兼容模式)。
    getter = requests.get if requests.get is not _requests_get else _CDN_SESSION.get
    try:
        upstream = getter(url, headers=headers, stream=True,
                          timeout=_UPSTREAM_TIMEOUT)
    except requests.RequestException as exc:
        log.warning("在线播放上游请求失败 [%s]: %s",
                    urlparse(url).hostname or "", _safe_reason(exc))
        return None, ("上游请求失败", "upstream_error")
    return upstream, None


def _match_track(payload: Optional[dict], track: dict) -> Optional[str]:
    """在重新解析的结果里找回同一条轨的 token。

    视频轨只认同档位名:换一档等于换文件,浏览器手里的字节区间就对不上;
    这种情况宁可认输(回 502),让前端断流自恢复按新档位表重开。
    """
    if not payload or not payload.get("ok"):
        return None
    if track.get("kind") == "audio":
        return payload.get("audio") or None
    label = track.get("label")
    for quality_item in payload.get("qualities") or []:
        if quality_item.get("label") == label and quality_item.get("token"):
            return quality_item["token"]
    return None


def _reissue(token: str) -> bool:
    """把 token 背后的直链换成按当前网络重新解析出的同一条轨;换不到返回 False。

    同一视频在冷却窗口内只重新解析一次:音视频两轨与并发 Range 请求同时
    撞 403 时共用这一份结果,每次解析都是一次上游请求。
    """
    with _reissue_lock:
        with _lock:
            item = _tokens.get(token)
        source = (item or {}).get("source")
        if not item or not source:
            return False
        now = time.time()
        cached = _reissue_cache.get(source)
        if cached and now - cached.get("at", 0) < REISSUE_COOLDOWN_SECONDS:
            payload = cached.get("payload")
        else:
            payload = _resolve_uncached(source)
            with _lock:
                _reissue_cache[source] = {"payload": payload, "at": now}
        fresh_token = _match_track(payload, item.get("track") or {})
        with _lock:
            fresh = _tokens.get(fresh_token or "")
            current = _tokens.get(token)
        if not fresh or not current:
            return False
        with _lock:
            current.update(url=fresh["url"], headers=fresh.get("headers") or {},
                           context=fresh.get("context"),
                           backups=tuple(fresh.get("backups") or ()))
        return True


# 节点级失败的状态码:同一条轨在别的 CDN 主机上还有镜像,换一条可能就好了。
# 403 不在其中——直链签名被拒时全部主机共用同一份签名,换主机没用,走重签。
_NODE_FAILURE_STATUSES = (404, 410)


def _fetch_alive(item: dict, range_header: Optional[str]):
    """按「当前直链 → 备用直链」逐条向 CDN 取一跳,直到某条拿到 200/206。

    返回 (response, error, status, host, used_url):
      * 成功:response 非 None,used_url 是真正响应的那条直链;
      * 失败:response 为 None——全部候选都连不上时 error 是传输层错误;
        否则 status / host 是最后一条候选的非 2xx 应答(403 交给重签)。
    """
    primary = item["url"]
    candidates = [primary] + [b for b in item.get("backups") or () if b != primary]
    transport_error = None
    status = None
    host = ""
    for url in candidates:
        upstream, error = _fetch_upstream(url, _upstream_headers(item, range_header))
        if error:
            transport_error = error
            continue
        if upstream.status_code in (200, 206):
            if url != primary:
                log.info("在线播放直链节点不可用,已切到备用直链 [%s]",
                         urlparse(url).hostname or "")
            return upstream, None, None, "", url
        status = upstream.status_code
        host = urlparse(url).hostname or ""
        upstream.close()
        if status == 403 or not (status >= 500 or status in _NODE_FAILURE_STATUSES):
            break
        log.warning("在线播放直链节点返回 %s [%s],改试备用直链", status, host)
    if transport_error is not None and status is None:
        return None, transport_error, None, "", ""
    return None, None, status, host, ""


def _promote_backup(token: str, failed_url: str, working_url: str) -> None:
    """把备用直链提升为 token 的当前直链(粘性切换)。

    后续 Range 请求直接用好用的那条,不再每次先撞坏节点;失败的主直链退到
    备用队尾(节点恢复后仍可用)。并发请求已经切换或重签过就什么都不做。
    """
    with _lock:
        item = _tokens.get(token)
        if not item or item.get("url") != failed_url:
            return
        rest = [failed_url] + [b for b in item.get("backups") or ()
                               if b not in (failed_url, working_url)]
        item["url"] = working_url
        item["backups"] = tuple(rest)


def open_upstream(token: str, range_header: Optional[str]):
    """把一条轨的请求转发给 CDN。返回 (response, error)。

    两层自愈,先便宜后昂贵:
      1. 节点级失败(连不上 / SSL EOF / 超时 / 5xx / 404):同一条轨的备用
         直链在别的 CDN 主机上,按序切一条再试;切换是粘性的——后续 Range
         请求直接用好用的那条,不再每次先撞坏节点(2026-12-03 日志:同一个
         PCDN 节点 107 秒内 SSL EOF 12 次,旧实现只能原样回 502,10 分钟
         解析缓存还继续下发它)。
      2. CDN 回 403:B 站直链与签发时的网络出口绑定,换节点/换网络后解析
         缓存里的直链全部作废(2026-11-23 用户报障:解析全 200、取流全 502,
         前端断流自恢复拿到的还是同一份缓存)。按当前网络重新解析,把新直链
         换到同一个 token 上再试一跳——浏览器继续请求原 URL,无感恢复。
    """
    item = lookup(token)
    if not item:
        return None, ("播放地址已过期,请重新打开", "token_expired")
    previous_url = item["url"]
    upstream, error, status, host, used_url = _fetch_alive(item, range_header)
    if error:
        return None, error
    if upstream is not None:
        if used_url != previous_url:
            _promote_backup(token, previous_url, used_url)
        return upstream, None

    if status == 403 and _reissue(token):
        item = lookup(token)
        if item:
            log.info("在线播放上游返回 403 [%s],已按当前网络重新签发直链", host)
            retry, error = _fetch_upstream(item["url"],
                                           _upstream_headers(item, range_header))
            if error:
                return None, error
            if retry.status_code in (200, 206):
                return retry, None
            status = retry.status_code
            retry.close()
    log.warning("在线播放上游返回 %s [%s]", status, host)
    return None, ("上游拒绝了这个播放地址", "upstream_rejected")
