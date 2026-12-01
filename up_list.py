"""自定义 UP 清单(加入清单 = 自动下载该 UP 的新投稿)。

数据格式 data/up_list.json:
{
  "ups": [{"mid", "uname", "face", "added_at", "quality"}],  # 用户管理的 UP 列表
      # quality: 该 UP 新视频自动下载用的默认清晰度("" = 最高画质自动)
  "last_seen": {
    "<mid>": {
      "bvid": ..., "ts": ..., "title": ..., "fetched_at": ...,
      "same_ts_bvids": [...],
      "scan": {
        "ps": ..., "next_pn": ..., "deep_next_pn": ...,
        "head_next_pn": ..., "head_repair_until_pn": ...,
        "terminal_pn": ... | null, "head_bvid": ..., "head_ts": ...,
        "items": [...]
      }
    }
  },
      # (ts,bvid集合) 是已完整覆盖的复合游标；scan 是达到单轮页预算后的续扫点。
      # fetched_at 是上次完成拉取时刻(自适应页大小用)。
}

2026-08-18 改版:去掉「auto 开关 + 待确认 + 本地历史」。清单里的 UP 一律
自动下载新投稿(任务直接进下载队列),清晰度按每个 UP 的 quality 配置。

读/写都用文件锁保证并发安全。
"""
import threading
import time
from typing import Optional

import storage
from config import UP_LIST_FILE

_lock = threading.Lock()

# 个人本地清单的硬边界。达到上限时明确拒绝，绝不静默截断，否则用户会误以为
# 被裁掉的 UP/续扫投稿仍在受管。
MAX_UPS = 100
MAX_SCAN_ITEMS = 500


class UpListCapacityError(RuntimeError):
    """UP 清单或单个续扫状态超过安全容量。"""

    def __init__(self, capacity: str, limit: int, current: int,
                 requested: int = 0) -> None:
        self.capacity = str(capacity)
        self.limit = int(limit)
        self.current = int(current)
        self.requested = int(requested)
        if self.capacity == "ups":
            detail = f"UP 清单容量不足（当前 {self.current}，上限 {self.limit}）"
        elif self.capacity == "collection_items":
            # PROD-03:超限文案要能独立读懂——当前条数 / 上限 / 下一步。
            # 「未建立订阅」由 /api/collection/add 的 collection_too_large 补在
            # 外层,这里给的是同一条错误的核心事实。这条自带下一步,不再拼
            # 通用后缀(否则「请先清理后重试」会与「减到上限以内」重复)。
            super().__init__(
                f"该合集/收藏夹含 {self.current} 条，超过单订阅去重上限 "
                f"{self.limit} 条；请先在 B 站把条目减到 {self.limit} 条"
                f"以内，或改为手动分批下载（不订阅）")
            return
        elif self.capacity == "collections":
            detail = (f"合集/收藏夹订阅数已达上限（当前 {self.current}，"
                      f"上限 {self.limit}）")
        elif self.capacity == "part_probe":
            detail = (f"分 P 抽查记录含 {self.current} 项，"
                      f"超过安全上限 {self.limit}")
        else:
            detail = f"续扫状态含 {self.current} 项，超过安全上限 {self.limit}"
        super().__init__(f"{detail}；请先清理后重试")


class UpListWriteError(RuntimeError):
    """UP 清单或游标未能可靠写入磁盘。"""


# 每个 UP 的默认清晰度档位:纯分辨率(""=最高,自动挑最高帧率)。
# 2026-11-17 改版:档位从「精确标签(1080P60 等)」改成「分辨率档」——同分辨率
# 默认最高帧率(144→60→30),没有所选档位时自动降档到所选以下最高。
# 档位→实际流的解析在 quality.resolve_quality_label;quality.js 的 QUALITY_OPTIONS
# (手动下载/合集/收藏下拉,含仅音频)不受影响。
# 2026-11-22 改版:720 档退役,最低可选 1080——选 1080 而视频最高不足 1080 时,
# 由 resolve_quality_label 按所选以下最高可用档兜底(用户要求)。
# 存量旧值由 _norm_quality 归一:1080P60/1080P→1080;720P60/720P/720→1080
# (旧 720 选择不再可选,就近归一到新的最低档);已下线档位(480P/360P/1440P)回落最高。
QUALITY_CHOICES = ("", "2160P", "2K", "1080", "音频")

# 旧精确标签 → 新分辨率档(读旧清单/旧 API 调用时归一)
_LEGACY_QUALITY = {
    "1080P60": "1080", "1080P": "1080",
    "720P60": "1080", "720P": "1080", "720": "1080",
}


def _norm_quality(quality: str) -> str:
    """任意输入归一成合法档位:新档位原样,旧标签映射,其余回落最高。"""
    q = (quality or "").strip()
    if q in QUALITY_CHOICES:
        return q
    return _LEGACY_QUALITY.get(q, "")


def _read() -> dict:
    data = storage.read_json(UP_LIST_FILE, default={"ups": [], "last_seen": {}})
    # default 只在文件缺失/损坏时生效;手改或极旧遗留的合法 JSON 可能缺键,
    # set_quality/remove_up 等写函数直接 data["ups"] 会 KeyError 变 500。
    if not isinstance(data, dict):
        return {"ups": [], "last_seen": {}}
    data.setdefault("ups", [])
    data.setdefault("last_seen", {})
    return data


def _write(data: dict) -> bool:
    return storage.write_json(UP_LIST_FILE, data, indent=1)


def _commit(data: dict) -> None:
    if not _write(data):
        raise UpListWriteError("UP 清单保存失败")


def list_ups() -> list[dict]:
    with _lock:
        ups = _read().get("ups", [])
        if len(ups) > MAX_UPS:
            raise UpListCapacityError("ups", MAX_UPS, len(ups))
    # 老数据带 auto 字段(开关已废除),读时丢弃;quality 归一到当前档位
    for u in ups:
        u.pop("auto", None)
        # 旧值(1080P60/480P 等已下线/改名档位)留在存量记录里会变成「界面显示
        # 一个档位、实际按另一个挑流」:读时统一映射到当前档位(1080P60→1080
        # 等,见 _LEGACY_QUALITY),与前端 subscriptions.js 的 _normQuality 同一套。
        # 合集/收藏订阅的旧标签同样归一(见 list_collections)。
        u["quality"] = _norm_quality(u.get("quality"))
    return ups


def add_up(mid: int, uname: str = "", face: str = "",
           initial_seen: Optional[dict] = None) -> dict:
    """新增 UP；可把初始游标与列表项作为一次 JSON 事务提交。"""
    with _lock:
        data = _read()
        data.setdefault("ups", [])
        data.setdefault("last_seen", {})
        # 已存在:不重复加,但补齐缺失的名称/头像(存量记录回填)
        for u in data["ups"]:
            if int(u["mid"]) == int(mid):
                changed = False
                u.pop("auto", None)
                u.setdefault("quality", "")
                if uname and not u.get("uname"):
                    u["uname"] = uname
                    if face:
                        u["face"] = face
                    changed = True
                if initial_seen is not None and str(mid) not in data["last_seen"]:
                    data["last_seen"][str(mid)] = dict(initial_seen)
                    changed = True
                if changed:
                    _commit(data)
                return u
        if len(data["ups"]) >= MAX_UPS:
            raise UpListCapacityError("ups", MAX_UPS, len(data["ups"]), 1)
        u = {"mid": int(mid), "uname": uname, "face": face,
             "added_at": int(time.time()), "quality": ""}
        data["ups"].append(u)
        if initial_seen is not None:
            data["last_seen"][str(mid)] = dict(initial_seen)
        _commit(data)
        return u


def set_quality(mid: int, quality: str) -> bool:
    """设置该 UP 新视频自动下载的默认清晰度("" = 最高,自动挑最高帧率)。"""
    quality = _norm_quality(quality)
    with _lock:
        data = _read()
        for u in data["ups"]:
            if int(u["mid"]) == int(mid):
                u["quality"] = quality
                _commit(data)
                return True
        return False


def set_uname(mid: int, uname: str) -> bool:
    """写入 UP 名称。给「添加时没拿到名称、后续拉取到数据」的存量记录回填用
    (mid 人记不住,界面必须能显示名称)。"""
    if not uname:
        return False
    with _lock:
        data = _read()
        for u in data["ups"]:
            if int(u["mid"]) == int(mid):
                u["uname"] = uname
                _commit(data)
                return True
        return False


def remove_up(mid: int) -> bool:
    with _lock:
        data = _read()
        before = len(data["ups"])
        data["ups"] = [u for u in data["ups"] if int(u["mid"]) != int(mid)]
        data["last_seen"].pop(str(mid), None)
        removed = len(data["ups"]) < before
        if removed:
            _commit(data)
        return removed


def get_last_seen(mid: int) -> Optional[dict]:
    with _lock:
        return _read().get("last_seen", {}).get(str(mid))


def get_last_seen_all() -> dict:
    """一次性读回全部游标,键为字符串 mid。

    ``get_last_seen`` 每次调用都要整读一遍 ``up_list.json``。合集订阅加入后
    这份文件会带上每个订阅几百条的已见集合,批量读取方(/api/up-list、
    /api/followings、追更循环)逐 UP 调它就是把文件大小 × UP 数的 JSON
    解析重复 N 次。返回外层浅拷贝,调用方只读不改。
    """
    with _lock:
        return dict(_read().get("last_seen", {}))


def mark_seen(mid: int, bvid: str, ts: int, title: str = "",
              fetched_at: Optional[int] = None) -> None:
    """提交一个已完整覆盖的 ``(ts, bvid)`` 游标成员。

    B 站可能在同一秒发布多条投稿，单个 bvid 不能代表整秒边界；因此相同 ts
    会合并进 ``same_ts_bvids``，更晚 ts 才重置集合。较旧结果不得让游标回退。
    完整扫描提交游标时一并清掉 continuation，避免旧续点污染下一轮。
    """
    try:
        cursor_ts = max(0, int(ts))
    except (TypeError, ValueError):
        cursor_ts = 0
    cursor_bvid = str(bvid or "")
    with _lock:
        data = _read()
        data.setdefault("last_seen", {})
        entry = dict(data["last_seen"].get(str(mid), {}) or {})
        try:
            old_ts = max(0, int(entry.get("ts") or 0))
        except (TypeError, ValueError):
            old_ts = 0

        old_anchor = str(entry.get("bvid") or "")
        same = {str(v) for v in (entry.get("same_ts_bvids") or []) if v}
        if old_anchor:
            same.add(old_anchor)

        if cursor_ts > old_ts:
            entry.update({"bvid": cursor_bvid, "ts": cursor_ts, "title": title})
            same = {cursor_bvid} if cursor_bvid else set()
        elif cursor_ts == old_ts:
            if cursor_bvid:
                same.add(cursor_bvid)
            if not old_anchor and cursor_bvid:
                entry.update({"bvid": cursor_bvid, "title": title})
            entry["ts"] = cursor_ts
        # cursor_ts < old_ts 时只允许刷新 fetched_at，绝不回退高水位。

        entry["same_ts_bvids"] = sorted(same)
        entry.pop("scan", None)
        if fetched_at is not None:
            entry["fetched_at"] = int(fetched_at)
        data["last_seen"][str(mid)] = entry
        _commit(data)


def save_scan_state(mid: int, state: dict) -> None:
    """持久化未完成分页扫描的续点，但不推进已提交游标。"""
    scan = dict(state)
    items = scan.get("items", [])
    if not isinstance(items, list):
        raise ValueError("续扫状态 items 必须是 list")
    if len(items) > MAX_SCAN_ITEMS:
        raise UpListCapacityError(
            "scan_items", MAX_SCAN_ITEMS, len(items))
    with _lock:
        data = _read()
        data.setdefault("last_seen", {})
        entry = dict(data["last_seen"].get(str(mid), {}) or {})
        entry["scan"] = scan
        data["last_seen"][str(mid)] = entry
        _commit(data)


# ---------- 多 P 新增分 P 抽查(PROD-02,2026-12-01) ----------
#
# 状态嵌在 last_seen[mid]["part_probe"] 里,不新增文件:
#   {bvid: {"pages": 3, "title": "...", "checked_at": 1764…}}
# 它只服务「这个 UP 下任务史里真的下过的稿件」的分 P 数变化检测,与
# committed 游标(ts/bvid/same_ts_bvids/scan)完全独立:抽查不推进、不回退
# 游标。mark_seen / save_scan_state 都是 read-modify-write 且只动自己的键,
# 会原样保留 part_probe。
#
# 上限:每 UP 最多记录 PART_PROBE_MAX 个稿件(与 auto_refresh 的候选截断同源),
# 超过 PART_PROBE_TTL 未检查的记录丢弃。丢弃后该稿件下次变回「首次检查」
# (只记 pages、不入队)——宁可漏一次,也绝不多下用户没要的分 P。
PART_PROBE_MAX = 100
PART_PROBE_TTL = 30 * 24 * 3600


def _nonneg_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def get_part_probe(mid: int) -> dict:
    """返回该 UP 的分 P 抽查记录(条目已拷贝,调用方可安全修改)。"""
    with _lock:
        entry = _read().get("last_seen", {}).get(str(mid)) or {}
    raw = entry.get("part_probe") if isinstance(entry, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(bvid): dict(item) for bvid, item in raw.items()
            if bvid and isinstance(item, dict)}


def save_part_probe(mid: int, probes: dict) -> None:
    """整表替换该 UP 的分 P 抽查记录(清理/轮转都在调用方算好)。

    超限明确失败而不是静默截断:截断会丢掉旧稿件的记录,让它下一轮变回
    「首次检查」,期间新增的分 P 就再也不会被发现。
    """
    if not isinstance(probes, dict):
        raise ValueError("part_probe 必须是 dict")
    clean = {}
    for bvid, item in probes.items():
        bvid = str(bvid or "")
        if not bvid or not isinstance(item, dict):
            continue
        clean[bvid] = {
            "pages": _nonneg_int(item.get("pages")),
            "title": str(item.get("title") or ""),
            "checked_at": _nonneg_int(item.get("checked_at")),
        }
    if len(clean) > PART_PROBE_MAX:
        raise UpListCapacityError("part_probe", PART_PROBE_MAX, len(clean))
    with _lock:
        data = _read()
        last_seen = data.setdefault("last_seen", {})
        entry = dict(last_seen.get(str(mid), {}) or {})
        if clean:
            entry["part_probe"] = clean
        else:
            entry.pop("part_probe", None)
        if entry:
            last_seen[str(mid)] = entry
        else:
            # 不留下只有空壳的条目;真正没有游标时 fetch_new 看到 None 与 {}
            # 等价(两处都走 `last = last or {}`)。
            last_seen.pop(str(mid), None)
        _commit(data)


def reset_seen(mid: int) -> None:
    """重置某个 UP 的已见标记(下次检查会把他的所有视频都算新增)。"""
    with _lock:
        data = _read()
        data["last_seen"].pop(str(mid), None)
        _commit(data)


# ---------- 合集 / 收藏夹订阅(自动下载新入库视频) ----------
#
# 与 UP 订阅并存于同一份 up_list.json,但用独立键,避免改动 ups/last_seen 的
# 既有语义(那份数据结构有续扫游标等复杂状态,不应被这里污染)。
#
# collections: [{kind, id, title, cover, quality, added_at, seen_bvids}]
#   kind = "season"(追更合集) | "fav"(收藏夹)
#   seen_bvids = 已处理过的 bvid 集合(基线 + 后续新增),上限 COLLECTION_SEEN_MAX
#   首次添加时以当前全部条目为基线,之后只处理新出现的 bvid。

COLLECTION_KINDS = ("season", "fav")
# 合集/收藏夹订阅的清晰度与 UP 订阅同一套「纯分辨率档」(2026-11-17 起三处
# 分段共用 quality.js AUTO_QUALITY_SEGMENTS,下拉退役):写入/读取都用
# _norm_quality 归一——存量订阅里留着的旧精确标签(1080P60 等)映射到对应
# 分辨率档,已下线档位回落最高;下载时 resolve_quality_label 按档位解析挑流。
MAX_COLLECTIONS = 100
# 单个合集/收藏夹的已见集合上限(PROD-03:300 → 500,2026-12-01)。
# 单一事实源:订阅基线检查(本文件 add_collection)、每轮检查
# (auto_refresh._refresh_collection)、存储提交的滚动截断
# (commit_collection_seen)三处都引用它——别在别处再写字面量。
# 放宽到 500 的前提:bilibili_api._paged_get 在页数预算用尽而仍有下一页时
# 明确失败,否则收藏夹内容会在 400 条处静默截断后「通过」上限检查。
COLLECTION_SEEN_MAX = 500


def list_collections() -> list[dict]:
    """返回合集/收藏夹订阅列表(quality 统一补默认空串)。"""
    with _lock:
        items = _read().get("collections", [])
        if len(items) > MAX_COLLECTIONS:
            raise UpListCapacityError("collections", MAX_COLLECTIONS, len(items))
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        if kind not in COLLECTION_KINDS:
            continue
        try:
            cid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        entry = dict(item)
        entry["kind"] = kind
        entry["id"] = cid
        # 旧精确标签/已下线档位读时归一到当前档位体系(与前端 normAutoQuality 同一套)
        entry["quality"] = _norm_quality(entry.get("quality"))
        entry.setdefault("seen_bvids", [])
        out.append(entry)
    return out


def add_collection(kind: str, cid: int, title: str = "", cover: str = "",
                   seen_bvids: Optional[list[str]] = None,
                   quality: str = "") -> dict:
    """新增合集/收藏夹订阅;已存在时只回填名称/封面,不重置已见集合。"""
    kind = str(kind or "")
    if kind not in COLLECTION_KINDS:
        raise ValueError(f"非法订阅类型:{kind}")
    cid = int(cid)
    quality = _norm_quality(quality)
    raw_baseline = [str(v) for v in (seen_bvids or []) if v]
    if len(raw_baseline) > COLLECTION_SEEN_MAX:
        # 与轮询侧保持一致:超限明确失败,不静默截断(截断会让被裁掉的旧条目
        # 在后续检查中被当成新增而重复下载)
        raise UpListCapacityError("collection_items", COLLECTION_SEEN_MAX,
                                  len(raw_baseline), 0)
    baseline = raw_baseline
    with _lock:
        data = _read()
        data.setdefault("collections", [])
        for item in data["collections"]:
            if (str(item.get("kind")) == kind
                    and int(item.get("id") or 0) == cid):
                changed = False
                if title and not item.get("title"):
                    item["title"] = title
                    changed = True
                if cover and not item.get("cover"):
                    item["cover"] = cover
                    changed = True
                item.setdefault("quality", "")
                if changed:
                    _commit(data)
                return dict(item)
        if len(data["collections"]) >= MAX_COLLECTIONS:
            raise UpListCapacityError("collections", MAX_COLLECTIONS,
                                      len(data["collections"]), 1)
        entry = {"kind": kind, "id": cid, "title": title, "cover": cover,
                 "quality": quality, "added_at": int(time.time()),
                 "seen_bvids": baseline}
        data["collections"].append(entry)
        _commit(data)
        return dict(entry)


def remove_collection(kind: str, cid: int) -> bool:
    kind = str(kind or "")
    cid = int(cid)
    with _lock:
        data = _read()
        before = len(data.get("collections", []))
        data["collections"] = [
            item for item in data.get("collections", [])
            if not (str(item.get("kind")) == kind
                    and int(item.get("id") or 0) == cid)
        ]
        removed = len(data["collections"]) < before
        if removed:
            _commit(data)
        return removed


def set_collection_quality(kind: str, cid: int, quality: str) -> bool:
    quality = _norm_quality(quality)
    kind = str(kind or "")
    cid = int(cid)
    with _lock:
        data = _read()
        for item in data.get("collections", []):
            if (str(item.get("kind")) == kind
                    and int(item.get("id") or 0) == cid):
                item["quality"] = quality
                _commit(data)
                return True
        return False


def reset_collection_seen(kind: str, cid: int) -> bool:
    """清空某合集的已见集合(下次检查会重新以当前内容为基线)。

    用于条目数超过去重上限、或用户想重新对齐基线时。
    """
    kind = str(kind or "")
    cid = int(cid)
    with _lock:
        data = _read()
        for item in data.get("collections", []):
            if (str(item.get("kind")) == kind
                    and int(item.get("id") or 0) == cid):
                item["seen_bvids"] = []
                item["checked_at"] = int(time.time())
                _commit(data)
                return True
        return False


def commit_collection_seen(kind: str, cid: int, bvids: list[str]) -> None:
    """把本轮已处理的 bvid 并入已见集合(去重 + 上限截断,保留最新)。

    传空列表表示「本轮没有新增,但仍检查过」:只更新 checked_at,不动已见集合。
    """
    kind = str(kind or "")
    cid = int(cid)
    fresh = [str(v) for v in bvids if v]
    with _lock:
        data = _read()
        for item in data.get("collections", []):
            if (str(item.get("kind")) == kind
                    and int(item.get("id") or 0) == cid):
                if fresh:
                    seen = [str(v) for v in (item.get("seen_bvids") or []) if v]
                    merged = list(dict.fromkeys([*fresh, *seen]))
                    item["seen_bvids"] = merged[:COLLECTION_SEEN_MAX]
                item["checked_at"] = int(time.time())
                _commit(data)
                return
