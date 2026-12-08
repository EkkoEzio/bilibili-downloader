"""PROD-02:多 P 新增分 P 发现(auto_refresh 分 P 抽查)。

背景(2026-12-01 探针):`x/space/wbi/arc/search` 的 vlist 条目**不含分 P 数**
(schema 不提供,不是单 P 省略),所以自动追更拿不到「这个稿现在几 P」。
新设计只对「这个 UP 下、任务史里真的有记录」的稿件逐稿查 view:

- 每轮每个 UP 至多 1 次 view,按上次检查时间 LRU 轮转;
- 首次检查只记 pages、不入队(无法区分「用户没要的旧 P」与「新增 P」);
- pages 变大时只入队 ``old_pages < page <= new_pages``;
- 状态落在 ``last_seen[mid]["part_probe"]``,不推进/回退 committed 游标;
- 失败只记日志,412/429 原样上抛给 refresh_once 的风控短路。

全部用桩,不碰真实网络。
"""
import time

import pytest

import auto_refresh
import downloader
import up_list
from request_governor import UpstreamRateLimitError

BV_A = "BV1aa411c7mD"
BV_B = "BV1bb411c7mD"
BV_C = "BV1cc411c7mD"


def _task(bvid, *, mid=1, page=1, created_at=1000, status="done",
          source="manual"):
    return {"task_id": f"{bvid}-{page}-{created_at}",
            "bvid": bvid,
            "url": f"https://www.bilibili.com/video/{bvid}",
            "page": page, "uploader_mid": mid, "status": status,
            "source": source, "created_at": created_at}


def _view(pages, title="视频"):
    return {"bvid": BV_A, "title": title,
            "owner": {"name": "UP", "mid": 1}, "pic": "",
            "pages": [{"page": i, "cid": i, "part": f"P{i}", "duration": 10}
                      for i in range(1, pages + 1)]}


def _patch(monkeypatch, *, ups=(1,), tasks=(), views=None,
           is_downloaded=None):
    """打桩:UP 清单、arc/search(空页)、view、start_batch、任务史、sleep。

    `views` 可以是 {bvid: view|None},也可以是 callable(bvid) -> view。
    返回 (view 调用序列, 每次 start_batch 的 items 列表)。
    """
    for mid in ups:
        up_list.add_up(mid, f"UP{mid}")

    calls = []
    view_map = views if isinstance(views, dict) else None

    def fake_view(bvid, *, context=None):
        calls.append(bvid)
        if view_map is not None:
            return view_map.get(bvid)
        return views(bvid) if callable(views) else None

    monkeypatch.setattr(auto_refresh.bapi, "fetch_up_videos",
                        lambda mid, ps=10, pn=1: [])
    monkeypatch.setattr(auto_refresh.bapi, "fetch_video_view", fake_view)

    batches = []

    def fake_start(items, label, max_concurrent=None):
        batches.append(list(items))
        return [f"t{i}" for i in range(len(items))]

    monkeypatch.setattr(downloader, "start_batch", fake_start)
    monkeypatch.setattr(downloader, "list_tasks", lambda: list(tasks))
    monkeypatch.setattr(downloader, "is_downloaded",
                        is_downloaded or (lambda url: False))
    monkeypatch.setattr(auto_refresh.time, "sleep", lambda _s: None)
    return calls, batches


# ---------- 候选集与轮转 ----------

def test_candidates_only_task_bvids_lru_one_view_per_up(monkeypatch):
    """候选只来自该 UP 的任务史;每轮每 UP 至多 1 次,按上次检查时间轮转。"""
    now = int(time.time())
    tasks = [
        _task(BV_A, created_at=100),
        _task(BV_B, created_at=300),
        _task(BV_C, created_at=200),
        _task("BV1otherxxxx", mid=2, created_at=999),   # 别的 UP,不得进入候选
    ]
    # BV_A / BV_B 都检查过;BV_C 从未检查(=0),应当优先。
    up_list.save_part_probe(1, {
        BV_A: {"pages": 1, "title": "", "checked_at": now - 30},
        BV_B: {"pages": 1, "title": "", "checked_at": now - 10},
    })
    calls, _ = _patch(
        monkeypatch, tasks=tasks,
        views={BV_A: _view(1), BV_B: _view(1), BV_C: _view(1),
               "BV1otherxxxx": _view(1)})

    auto_refresh.refresh_once()
    assert calls == [BV_C], "从未检查的稿件优先,且每轮每 UP 只发 1 次 view"

    auto_refresh.refresh_once()
    assert calls == [BV_C, BV_A], "第二轮换成最久未检查的 BV_A,轮转覆盖"


def test_up_without_task_history_probes_nothing(monkeypatch):
    """新订阅/从没下过:候选为空,本功能不动作(不是错误)。"""
    calls, batches = _patch(
        monkeypatch, tasks=[_task(BV_A, mid=99)],
        views={BV_A: _view(3)})
    assert auto_refresh.refresh_once() == 0
    assert calls == []
    assert batches == []


def test_candidates_capped_and_stale_probe_pruned(monkeypatch):
    """候选截断到 100 个最新稿件;30 天未检查的记录丢弃。"""
    now = int(time.time())
    # 101 个稿件:最旧的 BV00000001 会被截断掉。
    tasks = [_task(f"BV{i:08d}", created_at=i) for i in range(1, 102)]
    up_list.save_part_probe(1, {
        "BV00000001": {"pages": 9, "title": "", "checked_at": 0},
        "BV00000002": {"pages": 2, "title": "",
                       "checked_at": now - up_list.PART_PROBE_TTL - 1},
    })
    calls, _ = _patch(monkeypatch, tasks=tasks, views=lambda _b: _view(2))

    auto_refresh.refresh_once()

    assert calls and calls[0] != "BV00000001", \
        "滑出候选集(最旧、超出 100)的稿件不得再被抽查"
    probe = up_list.get_part_probe(1)
    assert "BV00000001" not in probe, "滑出候选集的记录被清理"
    assert "BV00000002" not in probe, "超过 30 天未检查的记录被丢弃"
    assert len(probe) <= up_list.PART_PROBE_MAX


def test_save_part_probe_rejects_over_capacity():
    too_many = {f"BV{i:08d}": {"pages": 1} for i in range(up_list.PART_PROBE_MAX + 1)}
    with pytest.raises(up_list.UpListCapacityError):
        up_list.save_part_probe(1, too_many)


# ---------- 首次检查 / 新增分 P ----------

def test_first_check_baselines_then_only_new_parts_enqueued(monkeypatch):
    """首次只记 pages 不入队;3→5 只入队 p4/p5,旧 P 不动,标题口径一致。"""
    _, batches = _patch(monkeypatch, tasks=[_task(BV_A)],
                        views={BV_A: _view(3)})

    assert auto_refresh.refresh_once() == 0
    assert batches == [], "首次检查绝不入队(分不清旧 P 与新增 P)"
    probe = up_list.get_part_probe(1)[BV_A]
    assert probe["pages"] == 3
    assert probe["checked_at"] > 0
    assert probe["title"] == "视频"

    monkeypatch.setattr(auto_refresh.bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(5))
    n = auto_refresh.refresh_once()

    assert n == 2
    assert len(batches) == 1
    items = batches[0]
    assert [(it["bvid"], it["page"]) for it in items] == [(BV_A, 4), (BV_A, 5)]
    assert [it["url"] for it in items] == [
        f"https://www.bilibili.com/video/{BV_A}?p=4",
        f"https://www.bilibili.com/video/{BV_A}?p=5",
    ]
    assert items[0]["title"] == "视频 p04 P4", \
        "标题必须与 parsing.view_parts / yt-dlp 同一口径"
    assert items[0]["uploader_mid"] == 1
    assert items[0]["source"] == "auto_refresh"
    assert up_list.get_part_probe(1)[BV_A]["pages"] == 5

    # pages 不再变化 → 不再入队。
    n = auto_refresh.refresh_once()
    assert n == 0
    assert len(batches) == 1


def test_downloaded_and_active_parts_are_skipped(monkeypatch):
    """已下载(p4)与活跃任务占用(p5)的分 P 都不重复入队。"""
    now = int(time.time())
    tasks = [
        _task(BV_A, page=1, created_at=100,
              status="downloading", source="manual"),
        _task(BV_A, page=5, created_at=1100,
              status="downloading", source="manual"),
    ]
    up_list.save_part_probe(1, {
        BV_A: {"pages": 3, "title": "", "checked_at": now - 5},
    })
    calls, batches = _patch(
        monkeypatch, tasks=tasks, views={BV_A: _view(5)},
        is_downloaded=lambda url: url.endswith("?p=4"))

    n = auto_refresh.refresh_once()

    assert calls == [BV_A], "抽查本身照常进行"
    assert batches == [], "p4 已下载、p5 有活跃任务 → 没有新分 P 可入队"
    assert n == 0
    assert up_list.get_part_probe(1)[BV_A]["pages"] == 5, \
        "即使没入队,基线也要推进到新 pages,避免每轮重复检查"


def test_enqueue_failure_keeps_old_baseline_and_retries(monkeypatch):
    """start_batch 抛错时不得推进基线,否则新分 P 永久丢失。"""
    now = int(time.time())
    up_list.save_part_probe(1, {
        BV_A: {"pages": 3, "title": "", "checked_at": now - 5},
    })
    _, batches = _patch(monkeypatch, tasks=[_task(BV_A)], views={BV_A: _view(5)})

    def boom(items, label, max_concurrent=None):
        raise RuntimeError("任务落盘失败")

    monkeypatch.setattr(downloader, "start_batch", boom)

    assert auto_refresh.refresh_once() == 0, "单 UP 入队失败不带走整轮"
    assert up_list.get_part_probe(1)[BV_A]["pages"] == 3, \
        "入队失败时保留旧 pages,下一轮重新发现 p4/p5"
    assert up_list.get_part_probe(1)[BV_A]["checked_at"] == now - 5

    # 下一轮恢复正常:重新发现并只入队 p4/p5。
    monkeypatch.setattr(
        downloader, "start_batch",
        lambda items, label, max_concurrent=None: (
            batches.append(list(items)) or [f"t{i}" for i in range(len(items))]))
    assert auto_refresh.refresh_once() == 2
    assert [(it["page"]) for it in batches[0]] == [4, 5]


# ---------- 失败语义 ----------

def test_view_failure_keeps_checked_at_and_other_results_unaffected(monkeypatch):
    """view 失败不更新 checked_at(下一轮同一稿件仍优先),同 UP 其它结果照常。"""
    now = int(time.time())
    up_list.save_part_probe(1, {
        BV_A: {"pages": 2, "title": "", "checked_at": now - 100},
    })
    fresh = {"bvid": "BV1fresh0000", "title": "新稿", "uploader": "UP",
             "thumbnail": "", "view_at": 500,
             "url": "https://www.bilibili.com/video/BV1fresh0000"}
    calls, batches = _patch(
        monkeypatch, tasks=[_task(BV_A)], views={BV_A: None})
    monkeypatch.setattr(auto_refresh.bapi, "fetch_up_videos",
                        lambda mid, ps=10, pn=1: [fresh] if int(mid) == 1 else [])

    n = auto_refresh.refresh_once()

    assert calls == [BV_A]
    assert n == 1 and batches and batches[0][0]["bvid"] == "BV1fresh0000", \
        "抽查失败不得影响该 UP 本轮的新稿入队"
    assert up_list.get_part_probe(1)[BV_A]["checked_at"] == now - 100, \
        "失败不更新 checked_at,下一轮仍会被 LRU 选中重试"
    assert up_list.get_part_probe(1)[BV_A]["pages"] == 2


def test_rate_limit_error_short_circuits_round(monkeypatch):
    """412/429 不在抽查里被吞:交给 refresh_once 的账号级风控短路。

    auto_refresh 的既有语义是「轮次级短路」而不是向调用方上抛 —— 抽查必须
    让异常走到那个 except 分支,而不是当成普通失败 log 完继续打下一个 UP。
    """
    calls, _ = _patch(
        monkeypatch, ups=(1, 2),
        tasks=[_task(BV_A, mid=1), _task(BV_B, mid=2)],
        views={BV_A: _view(2), BV_B: _view(2)})

    def boom(bvid, *, context=None):
        calls.append(bvid)
        raise UpstreamRateLimitError("风控", status_code=412, retry_after=60)

    monkeypatch.setattr(auto_refresh.bapi, "fetch_video_view", boom)

    assert auto_refresh.refresh_once() == 0
    assert calls == [BV_A], "风控后剩余 UP 必须短路,不能再打 view"
    assert up_list.get_part_probe(1) == {}, "风控失败不得写任何抽查记录"
    assert auto_refresh.get_status()["last_rate_limited"] is True


def test_fetch_video_view_reraises_rate_limit(monkeypatch):
    """bilibili_api.fetch_video_view 对风控上抛,普通失败仍返回 None。"""
    import bilibili_api as bapi

    monkeypatch.setattr(bapi, "_auth_session",
                        lambda context=None: (None, object()))

    def boom(*args, **kwargs):
        raise UpstreamRateLimitError("风控", status_code=412)

    monkeypatch.setattr(bapi, "_get", boom)
    with pytest.raises(UpstreamRateLimitError):
        bapi.fetch_video_view(BV_A)


def _auth_switch(context=None):
    import bilibili_auth
    raise bilibili_auth.AuthContextChangedError("登录状态正在切换，请稍后重试")


def test_fetch_video_view_reraises_auth_switch(monkeypatch):
    """账号切换中不是「这次没拿到」:必须上抛 409,不能吞成 None 让调用方带着
    失效上下文匿名回落 yt-dlp(INV-AUTH-02,2026-12-07 审查)。"""
    import bilibili_api as bapi
    import bilibili_auth

    monkeypatch.setattr(bapi, "_auth_session", _auth_switch)
    with pytest.raises(bilibili_auth.AuthContextChangedError):
        bapi.fetch_video_view(BV_A)


def test_fetch_playurl_reraises_auth_switch(monkeypatch):
    """playurl 两个阶段都上抛:建会话期、取流成功后校验上下文期。"""
    import bilibili_api as bapi
    import bilibili_auth

    monkeypatch.setattr(bapi, "_auth_session", _auth_switch)
    with pytest.raises(bilibili_auth.AuthContextChangedError):
        bapi.fetch_playurl(BV_A, 1)

    class _Resp:
        url = ""

        @staticmethod
        def json():
            return {"code": 0, "data": {"dash": {}}}

    monkeypatch.setattr(bapi, "_auth_session",
                        lambda context=None: ({"stale": 1}, object()))
    monkeypatch.setattr(bapi, "_get", lambda *a, **k: _Resp())
    monkeypatch.setattr(bapi, "_ensure_context_current", _auth_switch)
    with pytest.raises(bilibili_auth.AuthContextChangedError):
        bapi.fetch_playurl(BV_A, 1)


# ---------- 游标与状态兼容 ----------

def test_probe_never_touches_committed_cursor(monkeypatch):
    """抽查只写 part_probe:committed 游标(bvid/ts/same_ts_bvids/scan)前后不变。"""
    up_list.mark_seen(1, "BVold", 1000, "旧稿", fetched_at=999)
    before = up_list.get_last_seen(1)
    _patch(monkeypatch, tasks=[_task(BV_A, created_at=2000)],
           views={BV_A: _view(2)})

    auto_refresh.refresh_once()

    after = up_list.get_last_seen(1)
    assert after["bvid"] == before["bvid"] == "BVold"
    assert after["ts"] == before["ts"] == 1000
    assert after["same_ts_bvids"] == before["same_ts_bvids"]
    assert "scan" not in after, "抽查不得伪造续扫状态"
    assert after["part_probe"][BV_A]["pages"] == 2


def test_mark_seen_preserves_part_probe():
    """游标提交(mark_seen)是 read-modify-write,必须原样保留 part_probe。"""
    up_list.save_part_probe(1, {
        BV_A: {"pages": 3, "title": "t", "checked_at": 5},
    })
    up_list.mark_seen(1, "BVnew", 2000, "新稿")

    probe = up_list.get_part_probe(1)
    assert probe[BV_A]["pages"] == 3
    assert probe[BV_A]["checked_at"] == 5
