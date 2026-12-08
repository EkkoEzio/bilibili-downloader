"""TECH-06 解析链路的回归测试：批量轻路径、并发闸、结果复用。

三条改动各自的失效形态（这里逐条钉住）：
1. 批量轻路径 —— 轻路径退回 yt-dlp，100 个链接又变 4–5 分钟；
   超限检查退回「解析完才判」，用户先等 4 分钟再看到「超了」。
2. 并发闸 —— 没有闸门时并发提取把同进程其它接口拖死（2026-11-17 实测
   搜索被堵 23s）；没有超时时请求无限排队，前端只看到「一直转圈」。
3. 结果复用 —— /api/parse 解析过一次，/api/download 再解析一遍，
   白烧一次 2.5s 的进程级 CPU。

测试全程离线：B 站接口打桩，yt-dlp 用一个假的 YoutubeDL 顶替——
但**真实的 _extract_info 照跑**（governor 等待 + 并发闸 + 提取都在里面，
桩掉它就把要测的东西一起桩掉了）。
"""
import threading
import time

import pytest


# ---------- 公共桩 ----------

def _bv(tag: str) -> str:
    """构造合法 BV 号（BV + 10 位，共 12 字符）。

    长度必须正好 12：轻路径的正则要求 BV 后跟 10 位 [0-9A-Za-z]，
    少一位就匹配不上，会静默回落 yt-dlp（测试里表现为真联网）。
    不足 10 位时补 'x'，超长直接断言失败（宁可测试红，不要悄悄改语义）。
    """
    padded = tag + "x" * (10 - len(tag))
    bvid = "BV" + padded
    assert len(bvid) == 12, f"BV 号必须是 12 字符(BV+10): {bvid!r}"
    return bvid


def _view(bvid="BV1lightTst", *, pages=None, title="示例视频",
          duration=120, pic="https://i0.hdslb.com/cover.jpg",
          owner=None, mid=12345):
    """bilibili_api.fetch_video_view 的真实返回形状。"""
    if pages is None:
        pages = [{"page": 1, "cid": 111, "part": "", "duration": duration}]
    return {
        "bvid": bvid,
        "aid": 999,
        "cid": 111,
        "title": title,
        "duration": duration,
        "pic": pic,
        "owner": owner if owner is not None else {"mid": mid, "name": "示例UP"},
        "pages": pages,
    }


class _FakeYoutubeDL:
    """假的 yt_dlp.YoutubeDL：只保留上下文管理器 + extract_info 形状。

    on_extract 允许用例注入自己的提取行为(计数、并发观测)。
    """

    def __init__(self, opts, on_extract=None):
        self.opts = opts
        self.on_extract = on_extract

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        if self.on_extract is not None:
            return self.on_extract(url)
        return {"formats": [], "title": "t", "duration": 1, "thumbnail": ""}


@pytest.fixture()
def fake_ytdlp(monkeypatch):
    """让真实的 _extract_info 跑起来（governor + 并发闸都生效）。

    只换掉 yt-dlp 本身与 opts 构造（后者会去读凭据文件）。
    """
    import parsing
    import yt_dlp

    monkeypatch.setattr(parsing, "_ydl_opts",
                        lambda extra=None, context=None: dict(extra or {}))
    monkeypatch.setattr(parsing, "governor", type(
        "G", (), {"wait": staticmethod(lambda *a, **k: None)})())
    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeYoutubeDL)
    return parsing


@pytest.fixture(autouse=True)
def _isolate_parse_cache(monkeypatch):
    """每个用例隔离解析缓存与认证上下文，避免用例之间串味。

    缓存键含认证上下文；生产里 /api/parse 用「请求绑定的上下文」，
    /api/download 用「环境当前上下文」——两者在同一个账号状态下是同一个
    context。这里把两边都钉成同一个固定上下文,让缓存能真实命中;
    同时把 get_login_status 桩掉（它会真打 nav 接口）。
    """
    import app as app_module
    import bilibili_auth
    import parsing

    fixed = {"source": "qr", "fingerprint": "a" * 64,
             "incarnation": "b" * 32, "generation": 1, "authenticated": True}
    monkeypatch.setattr(parsing, "get_auth_context", lambda: dict(fixed))
    monkeypatch.setattr(bilibili_auth, "get_auth_snapshot",
                        lambda: (dict(fixed), None))
    monkeypatch.setattr(app_module.auth, "get_login_status",
                        lambda: {"logged_in": True})
    parsing.cache_clear()
    yield
    parsing.cache_clear()


@pytest.fixture()
def no_ytdlp(monkeypatch):
    """把 yt-dlp 提取桩成「一调用就炸」并计数。

    桩计数是本文件最关键的断言手段：轻路径命中时提取次数必须为 0。
    """
    calls = []

    def _boom(url, opts, prefix):
        calls.append(url)
        raise AssertionError(
            f"轻路径命中时不得触发 yt-dlp 提取,但被调用了:{url}")

    import parsing
    monkeypatch.setattr(parsing, "_extract_info", _boom)
    return calls


# ---------- 1. 批量轻路径 ----------

def test_batch_parse_100_pure_video_links_skips_ytdlp(monkeypatch, no_ytdlp):
    """100 个纯视频链接的批量解析不得触发 yt-dlp 提取（桩计数为 0）。

    这是 TECH-06 的核心验收点：旧实现每个 URL 一次完整提取（约 2.5s），
    100 个就是 4–5 分钟，并且占住请求线程拖慢同进程其它接口。
    """
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid))
    urls = [f"https://www.bilibili.com/video/BV{index:010d}"
            for index in range(100)]

    items = []
    for url in urls:
        result = parsing.resolve_playlist(url)
        items.extend(result["items"])

    assert no_ytdlp == [], (
        f"纯视频链接走了 yt-dlp 提取 {len(no_ytdlp)} 次:"
        "批量解析必须走 view 轻路径")
    assert len(items) == 100
    assert items[0]["title"] == "示例视频"


def test_batch_route_100_links_does_not_extract(monkeypatch, no_ytdlp):
    """路由层同样:100 个链接一次请求,yt-dlp 提取次数为 0。"""
    import app as app_module
    import bilibili_api as bapi

    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid))
    urls = [f"https://www.bilibili.com/video/BV{index:010d}"
            for index in range(100)]

    client = app_module.app.test_client()
    resp = client.post("/api/batch/parse", json={"urls": urls})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["ok"] is True
    assert len(body["items"]) == 100
    assert no_ytdlp == [], (
        f"路由走了 yt-dlp 提取 {len(no_ytdlp)} 次:批量解析必须走轻路径")


def test_light_path_normalizes_to_ytdlp_shape(monkeypatch):
    """轻路径的字段必须归一到 yt-dlp 的同一形状。

    view 接口给的是 pic / owner.name / owner.mid / pages[].part；
    前端 newdl.js 按 yt-dlp 的 thumbnail / uploader / uploader_mid 读，
    形状不对会让批量列表丢掉封面与 UP 名。
    """
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid))
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{_bv('1shapeTst')}")
    item = result["items"][0]

    # yt-dlp 路径产出的必备键
    assert set(["title", "url", "duration"]).issubset(item)
    # 归一后的键名
    assert item["thumbnail"] == "https://i0.hdslb.com/cover.jpg"
    assert item["uploader"] == "示例UP"
    assert item["uploader_mid"] == "12345"
    assert item["duration"] == 120
    assert item["bvid"] == _bv("1shapeTst")


def test_light_path_expands_multipart_from_pages(monkeypatch, no_ytdlp):
    """多 P 由 view 的 pages 展开，不逐 P 提取。"""
    import bilibili_api as bapi
    import parsing

    pages = [
        {"page": 1, "cid": 11, "part": "第一集", "duration": 100},
        {"page": 2, "cid": 22, "part": "第二集", "duration": 200},
        {"page": 3, "cid": 33, "part": "第三集", "duration": 300},
    ]
    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid, pages=pages))
    bvid = _bv("1multiTst")
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{bvid}")
    items = result["items"]

    assert no_ytdlp == [], "多 P 展开不得逐 P 提取"
    assert len(items) == 3
    assert [it["url"] for it in items] == [
        f"https://www.bilibili.com/video/{bvid}?p=1",
        f"https://www.bilibili.com/video/{bvid}?p=2",
        f"https://www.bilibili.com/video/{bvid}?p=3",
    ]
    # 标题口径与 yt-dlp 路径一致(2026-11-30 真网对比:yt-dlp 对多 P 视频
    # 给出「视频标题 pNN 分P名」)。口径不一致的话,同一个视频在两条路径下
    # 批量列表的标题会跳变,用户能直接看出来。
    assert [it["title"] for it in items] == [
        f"示例视频 p01 第一集",
        f"示例视频 p02 第二集",
        f"示例视频 p03 第三集",
    ]
    assert [it["duration"] for it in items] == [100, 200, 300]


def test_light_path_honors_explicit_page_param(monkeypatch, no_ytdlp):
    """URL 带 ?p=N 时只给这一 P（用户明说要哪一 P）。"""
    import bilibili_api as bapi
    import parsing

    pages = [
        {"page": 1, "cid": 11, "part": "第一集", "duration": 100},
        {"page": 2, "cid": 22, "part": "第二集", "duration": 200},
    ]
    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid, pages=pages))
    bvid = _bv("1multiTst")
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{bvid}?p=2")
    items = result["items"]

    assert len(items) == 1
    assert items[0]["url"].endswith("?p=2")
    assert items[0]["duration"] == 200
    assert no_ytdlp == []


def test_light_path_shape_matches_ytdlp_fallback(monkeypatch):
    """轻路径与 yt-dlp 回落路径必须产出**同一形状**的条目。

    前端 newdl.js 的批量列表按 yt-dlp 的字段名读（thumbnail / uploader /
    uploader_mid）；两条路径形状不同会让「有封面」的条目在轻路径下丢封面，
    而这不会报错,只会安静地少一张图。
    """
    import bilibili_api as bapi
    import parsing

    url = f"https://www.bilibili.com/video/{_bv('1shapeTxst')}"
    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid))

    light = parsing.resolve_playlist(url)["items"][0]

    def fake_extract(u, opts, prefix):
        return {"title": "示例视频", "duration": 120,
                "thumbnail": "https://i0.hdslb.com/cover.jpg",
                "uploader": "示例UP", "uploader_id": "12345", "formats": []}

    monkeypatch.setattr(parsing, "_extract_info", fake_extract)
    fallback = parsing.resolve_playlist(url)["items"][0]

    assert set(light.keys()) == set(fallback.keys()), (
        f"两条路径的条目字段不一致:轻路径 {sorted(light.keys())} vs "
        f"回落 {sorted(fallback.keys())}")
    assert light["thumbnail"] == fallback["thumbnail"]
    assert light["uploader"] == fallback["uploader"]
    assert light["uploader_mid"] == fallback["uploader_mid"]
    assert light["duration"] == fallback["duration"]


def test_light_path_page_param_after_other_query_params(monkeypatch, no_ytdlp):
    """URL 带 `&p=N`（spm_id_from 在前）时同样识别出分 P。

    用户从地址栏/分享按钮复制出来的链接普遍在 p 之前带 spm_id_from，
    只认 `?p=` 会漏掉这一 P（前端 pageFromUrl 用的是 `[?&]p=`）。
    """
    import bilibili_api as bapi
    import parsing

    pages = [
        {"page": 1, "cid": 11, "part": "P1内容", "duration": 100},
        {"page": 2, "cid": 22, "part": "P2内容", "duration": 200},
    ]
    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid, pages=pages))
    bvid = _bv("1multiTxst")
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{bvid}?spm_id_from=333.999&p=2")
    items = result["items"]

    assert len(items) == 1
    assert items[0]["url"].endswith("?p=2")
    assert items[0]["duration"] == 200
    assert no_ytdlp == []


def test_light_path_falls_back_to_ytdlp(monkeypatch):
    """轻路径失败（view 返回 None）时确实回落 yt-dlp，行为与旧版一致。"""
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: None)
    extracted = []

    def fake_extract(url, opts, prefix):
        extracted.append(url)
        return {"_type": "playlist", "title": "合集", "entries": [
            {"url": "https://www.bilibili.com/video/BV1fbck1xTst",
             "title": "第一条"},
        ]}

    monkeypatch.setattr(parsing, "_extract_info", fake_extract)
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{_bv('1fbck1xTst')}")

    assert extracted == [f"https://www.bilibili.com/video/{_bv('1fbck1xTst')}"], \
        "轻路径失败必须回落 yt-dlp,不能直接失败"
    assert result["items"][0]["title"] == "第一条"


def test_light_path_exception_falls_back_to_ytdlp(monkeypatch):
    """view 接口抛异常时也要回落，而不是让整批解析炸掉。"""
    import bilibili_api as bapi
    import parsing

    def boom(bvid, *, context=None):
        raise ValueError("上游抽风")

    monkeypatch.setattr(bapi, "fetch_video_view", boom)
    extracted = []

    def fake_extract(url, opts, prefix):
        extracted.append(url)
        return {"_type": "playlist", "title": "合集", "entries": [
            {"url": url, "title": "条目"},
        ]}

    monkeypatch.setattr(parsing, "_extract_info", fake_extract)
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{_bv('1excTst1')}")

    assert extracted, "view 抛异常时必须回落 yt-dlp"
    assert result["items"][0]["title"] == "条目"


def test_light_path_auth_switch_does_not_fall_back(monkeypatch):
    """账号切换中:轻路径原样上抛 409,不带着失效上下文回落 yt-dlp 匿名解析。

    回落等于「旧账号的请求被匿名解析完且不报错」——结果属于谁都不对
    (INV-AUTH-02,2026-12-07 审查)。
    """
    import bilibili_api as bapi
    import bilibili_auth
    import parsing

    def switching(bvid, *, context=None):
        raise bilibili_auth.AuthContextChangedError("登录状态已变化，请重试")

    extracted = []
    monkeypatch.setattr(bapi, "fetch_video_view", switching)
    monkeypatch.setattr(parsing, "_extract_info",
                        lambda *a, **k: extracted.append(a))
    with pytest.raises(bilibili_auth.AuthContextChangedError):
        parsing.resolve_playlist(
            f"https://www.bilibili.com/video/{_bv('1authswTst')}")
    assert extracted == [], "账号已切换,不得回落 yt-dlp"


def test_non_video_url_skips_light_path(monkeypatch):
    """非纯视频链接（UP 主页/合集/番剧）不走轻路径，直接走 yt-dlp。"""
    import bilibili_api as bapi
    import parsing

    seen = []

    def fake_view(bvid, *, context=None):
        seen.append(bvid)
        return _view(bvid)

    monkeypatch.setattr(bapi, "fetch_video_view", fake_view)
    extracted = []

    def fake_extract(url, opts, prefix):
        extracted.append(url)
        return {"_type": "playlist", "title": "合集", "entries": [
            {"url": url, "title": "条目"},
        ]}

    monkeypatch.setattr(parsing, "_extract_info", fake_extract)
    parsing.resolve_playlist("https://space.bilibili.com/12345")

    assert seen == [], "非视频页 URL 不得走 view 轻路径"
    assert extracted, "非视频页 URL 必须走 yt-dlp"


# ---------- 1b. 超限在解析之前被拒 ----------

def test_batch_over_limit_rejected_before_parsing(monkeypatch, no_ytdlp):
    """输入超过上限时,在解析之前就 400 —— 桩一次都不能被调用。

    旧实现是先解析全部再判超限：用户要先等 4–5 分钟才看到「超了」。
    """
    import app as app_module

    urls = [f"https://www.bilibili.com/video/BV{index:010d}"
            for index in range(101)]
    client = app_module.app.test_client()
    resp = client.post("/api/batch/parse", json={"urls": urls})

    assert resp.status_code == 400, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["ok"] is False
    assert body["code"] == "too_many_items"
    assert no_ytdlp == [], (
        "超限必须在解析之前被拒:解析了才报超限等于先烧 4–5 分钟 CPU")


def test_batch_exactly_at_limit_is_accepted(monkeypatch):
    """正好 100 项必须放行（边界不是 99）。"""
    import app as app_module
    import bilibili_api as bapi

    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid))
    urls = [f"https://www.bilibili.com/video/BV{index:010d}"
            for index in range(100)]
    client = app_module.app.test_client()
    resp = client.post("/api/batch/parse", json={"urls": urls})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(resp.get_json()["items"]) == 100


# ---------- 2. 进程级解析并发闸 ----------

def test_parse_gate_limits_concurrent_extractions(fake_ytdlp, monkeypatch):
    """并发 N 个解析请求时，实际并发的提取数不超过闸门上限。

    闸门存在的理由：yt-dlp 提取是进程级 CPU 大户，并发提取会把同进程
    其它接口拖死（2026-11-17 实测搜索被堵 23s）。

    这里跑**真实的** _extract_info（只把 yt-dlp 换成假的），否则测的就
    不是闸门而是被桩掉的闸门。
    """
    import parsing
    import yt_dlp

    active = 0
    peak = 0
    lock = threading.Lock()

    def on_extract(url):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        # 模拟一次 2.5s 的提取（缩短到 0.05s，够让并发叠起来）
        time.sleep(0.05)
        with lock:
            active -= 1
        return {"formats": [], "title": "t", "duration": 1, "thumbnail": ""}

    monkeypatch.setattr(yt_dlp, "YoutubeDL",
                        lambda opts: _FakeYoutubeDL(opts, on_extract))

    threads = []
    for index in range(8):
        thread = threading.Thread(
            target=lambda i=index: parsing.parse_video(
                f"https://www.bilibili.com/video/BV{i:010d}"))
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "解析线程不该卡死"

    assert peak <= parsing.PARSE_CONCURRENCY, (
        f"并发提取数 {peak} 超过闸门上限 {parsing.PARSE_CONCURRENCY}")
    assert peak > 1, (
        f"闸门把并发压成了 {peak}:应当允许 {parsing.PARSE_CONCURRENCY} 条重叠,"
        "否则闸门只是把并发关了")


def test_parse_gate_timeout_returns_explicit_error(fake_ytdlp, monkeypatch):
    """闸门等待超阈值时返回明确错误（不是无限等）。"""
    import parsing

    # 占满全部槽位,让后面的请求只能排队
    held = []
    for _ in range(parsing.PARSE_CONCURRENCY):
        parsing._parse_gate.acquire()
        held.append(True)

    monkeypatch.setattr(parsing, "PARSE_QUEUE_TIMEOUT", 0.2)
    started = time.monotonic()
    try:
        with pytest.raises(parsing.ParseBusyError) as excinfo:
            parsing.parse_video(
                f"https://www.bilibili.com/video/{_bv('1busyTst1')}")
    finally:
        for _ in held:
            parsing._parse_gate.release()

    waited = time.monotonic() - started
    assert waited < 5, f"闸门等待不该无限拖下去,实际等了 {waited:.1f}s"
    assert "解析请求过多" in str(excinfo.value), (
        "超时错误必须带明确文案,前端要能显示「解析请求过多,请稍后」")


def test_parse_busy_maps_to_429(monkeypatch):
    """闸门超时在路由上翻成 429 + 稳定 code，不是 500。"""
    import app as app_module
    import parsing

    def busy(url, context=None):
        raise parsing.ParseBusyError("解析请求过多，请稍后重试")

    monkeypatch.setattr(app_module.downloader, "parse_video", busy)
    client = app_module.app.test_client()
    resp = client.post("/api/parse",
                       json={"url": f"https://www.bilibili.com/video/{_bv('1busyTst1')}"})

    assert resp.status_code == 429, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["ok"] is False
    assert body["code"] == "parse_busy"
    assert "解析请求过多" in body["error"]


def test_parse_gate_does_not_swallow_governor_cooldown(fake_ytdlp, monkeypatch):
    """顺序是「先等 governor 冷却，再抢闸门」—— 冷却语义不能被吃掉。

    governor 的 media 间隔/账号冷却是上游准入条件；闸门管的是本进程 CPU
    并发。反过来写（先抢闸门再等冷却）会让排队的线程提前占住闸门，
    把「等冷却」变成「占着闸门干等」。
    """
    import parsing
    import yt_dlp

    order = []
    monkeypatch.setattr(parsing, "governor", type(
        "G", (), {"wait": staticmethod(
            lambda kind, endpoint="": order.append("governor"))})())

    def on_extract(url):
        order.append("extract")
        return {"formats": [], "title": "t", "duration": 1, "thumbnail": ""}

    monkeypatch.setattr(yt_dlp, "YoutubeDL",
                        lambda opts: _FakeYoutubeDL(opts, on_extract))
    parsing._extract_info(
        f"https://www.bilibili.com/video/{_bv('1ordTst1')}", {}, "解析失败")

    assert order == ["governor", "extract"], (
        f"governor 等待必须发生在提取之前,实际顺序 {order}")


# ---------- 3. 解析结果短期复用 ----------

def test_download_reuses_parse_result(fake_ytdlp, monkeypatch):
    """/api/download 命中 /api/parse 的缓存时不再提取。"""
    import app as app_module
    import yt_dlp

    extracted = []

    def on_extract(url):
        extracted.append(url)
        return {"formats": [{"format_id": "1", "vcodec": "h264",
                             "acodec": "none", "height": 720, "tbr": 600}],
                "title": "示例视频", "duration": 60, "thumbnail": "t",
                "uploader": "UP", "uploader_id": "1"}

    monkeypatch.setattr(yt_dlp, "YoutubeDL",
                        lambda opts: _FakeYoutubeDL(opts, on_extract))

    client = app_module.app.test_client()
    url = f"https://www.bilibili.com/video/{_bv('1reuseTst')}"

    # 第 1 步:/api/parse 解析一次
    resp = client.post("/api/parse", json={"url": url})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(extracted) == 1, "首次解析必须真的提取"

    # 第 2 步:/api/download 复用缓存,不再提取
    resp = client.post("/api/download", json={"url": url, "label": "720P"})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(extracted) == 1, (
        f"/api/download 又提取了一次(共 {len(extracted)} 次):"
        "下载前解析应复用 /api/parse 的缓存结果")


def test_parse_cache_hit_avoids_extraction(fake_ytdlp, monkeypatch):
    """缓存命中时 parse_video 不再提取。"""
    import parsing
    import yt_dlp

    extracted = []

    def on_extract(url):
        extracted.append(url)
        return {"formats": [], "title": "t", "duration": 1, "thumbnail": ""}

    monkeypatch.setattr(yt_dlp, "YoutubeDL",
                        lambda opts: _FakeYoutubeDL(opts, on_extract))

    url = f"https://www.bilibili.com/video/{_bv('1cacheTst')}"
    parsing.parse_video(url)
    parsing.parse_video(url)
    assert len(extracted) == 1, "第二次解析应命中缓存"


def test_parse_cache_only_stores_success(fake_ytdlp, monkeypatch):
    """缓存只存成功结果：失败不写缓存，失败也不该被复用。"""
    import parsing
    import yt_dlp

    attempts = []

    def on_extract(url):
        attempts.append(url)
        raise RuntimeError("解析失败:稿件不存在")

    monkeypatch.setattr(yt_dlp, "YoutubeDL",
                        lambda opts: _FakeYoutubeDL(opts, on_extract))

    url = f"https://www.bilibili.com/video/{_bv('1failTst1')}"
    for _ in range(2):
        with pytest.raises(RuntimeError):
            parsing.parse_video(url)

    assert len(attempts) == 2, (
        "失败结果不该被缓存:第二次应真的再试一次,而不是复用失败")


def test_parse_cache_isolated_by_auth_context():
    """缓存按认证上下文隔离：A 账号的结果不会流到 B 账号。

    与 online 的解析缓存同一口径（2026-11-23 审查）：缓存不绑定认证时,
    A 账号解析后切到 B,B 在 TTL 内会直接拿到 A 的结果。
    """
    import bilibili_api as bapi
    import parsing

    context_a = {"source": "qr", "fingerprint": "a" * 64,
                 "incarnation": "b" * 32, "generation": 1, "authenticated": True}
    context_b = {"source": "qr", "fingerprint": "c" * 64,
                 "incarnation": "d" * 32, "generation": 1, "authenticated": True}
    assert bapi._context_key(context_a) != bapi._context_key(context_b)

    url = f"https://www.bilibili.com/video/{_bv('1ctxTst1')}"
    parsing.cache_put(url, {"title": "A 账号的结果"}, context_a)
    assert parsing.cache_get(url, context_b) is None, \
        "B 账号不得拿到 A 账号的解析结果"
    assert parsing.cache_get(url, context_a)["title"] == "A 账号的结果"


def test_parse_cache_hit_is_deep_copied():
    """缓存命中返回的是副本：调用方就地改一下不会污染后续命中。

    start_download 会把 formats 列表传进下载队列;若缓存与返回值是
    同一个对象,一次就地修改就会让后面所有命中拿到被改过的档位。
    """
    import parsing

    url = f"https://www.bilibili.com/video/{_bv('1aliasTst')}"
    original = {"title": "t", "formats": [{"format_id": "1", "label": "720P"}]}
    parsing.cache_put(url, original, None, kind="video")

    first = parsing.cache_get(url, None, kind="video")
    first["formats"][0]["label"] = "被改坏了"
    first["title"] = "也被改坏了"

    second = parsing.cache_get(url, None, kind="video")
    assert second["title"] == "t", "缓存里的 title 被调用方就地改掉了"
    assert second["formats"][0]["label"] == "720P", \
        "缓存里的 formats 被调用方就地改掉了"
    assert original["title"] == "t", "写缓存时存的不是副本"


def test_parse_cache_part_and_video_do_not_collide():
    """整条视频的解析与「第 N 分 P」的解析是两份结果，不能互相覆盖。

    前端把 /api/parse 的结果当「多 P 摘要」用，把 /api/parse-part 的结果
    当「清晰度列表」用。共用一个键会互相污染。
    """
    import parsing

    url = f"https://www.bilibili.com/video/{_bv('1kindTst')}"
    parsing.cache_put(url, {"title": "整条", "formats": []}, None, kind="video")
    parsing.cache_put(f"{url}?p=1", {"title": "第一 P", "formats": ["x"]},
                      None, kind="part")

    assert parsing.cache_get(url, None, kind="video")["title"] == "整条"
    assert parsing.cache_get(f"{url}?p=1", None, kind="part")["title"] == "第一 P"


# ---------- INV-PARSE-01：第 101 项不得提交 ----------

def test_light_path_never_submits_more_than_limit(monkeypatch):
    """INV-PARSE-01：第 101 项不得提交给用户或任务队列。

    轻路径从 view 的 pages 展开,页面说有 150 P 时最多只能交出 100 项
    作为「确实超了」的证据,不能把 150 项全交出去。
    """
    import bilibili_api as bapi
    import parsing

    pages = [{"page": index, "cid": index, "part": f"P{index}",
              "duration": 10}
             for index in range(1, 151)]
    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid, pages=pages))
    result = parsing.resolve_playlist(
        f"https://www.bilibili.com/video/{_bv('1overTst')}")

    assert len(result["items"]) <= parsing.MAX_PLAYLIST_ITEMS + 1, (
        f"交出了 {len(result['items'])} 项,超过 "
        f"{parsing.MAX_PLAYLIST_ITEMS}+1 的上限")
    # 第 101 项确实存在(作为超限证据),但绝不会被提交
    assert len(result["items"]) == parsing.MAX_PLAYLIST_ITEMS + 1


def test_batch_route_rejects_over_limit_expansion(monkeypatch):
    """路由层：轻路径交出超量项时必须 400，不能把超量项交给前端。"""
    import app as app_module
    import bilibili_api as bapi

    pages = [{"page": index, "cid": index, "part": f"P{index}",
              "duration": 10}
             for index in range(1, 151)]
    monkeypatch.setattr(bapi, "fetch_video_view",
                        lambda bvid, *, context=None: _view(bvid, pages=pages))
    client = app_module.app.test_client()
    resp = client.post("/api/batch/parse", json={
        "urls": [f"https://www.bilibili.com/video/{_bv('1overTst')}"]})

    assert resp.status_code == 400, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["code"] == "too_many_items"
    assert "items" not in body, "超限时不得把超量项交给前端"
