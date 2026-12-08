"""路由层行为测试:UP 清单自动下载(2026-08-18 改版)与 /api/stats(C3)。

前端契约断言已迁到 tests/test_frontend.py(TECH-16,2026-12-01):
这一份只留路由/后端行为。共享的「读前端产物」helper 在
tests/_frontend_helpers.py,两个文件共用同一份实现。
"""
import inspect
import json
import threading
import time
from pathlib import Path

import pytest

from ._frontend_helpers import js_dir as _js_dir


@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def _vid(bvid, ts, title="视频"):
    return {"bvid": bvid, "title": title, "uploader": "UP", "thumbnail": "",
            "view_at": ts, "url": f"https://www.bilibili.com/video/{bvid}"}


# ---------- 访问日志脱敏 ----------

def test_werkzeug_access_log_redacts_login_secrets():
    """扫码密钥/播放 token 不得原样落访问日志。

    /api/login/qrcode/poll?key=…、/api/login/qrcode-image?url=…qrcode_key=…
    的查询串会原样进 werkzeug 访问日志(写入轮转 app.log);/online/stream/<token>
    的内存 token 同理。qr key 可换取 SESSDATA,泄漏 = 会话泄漏(2026-11-23 审查)。
    """
    import logging as _logging
    import app as app_module

    filt = None
    for f in _logging.getLogger("werkzeug").filters:
        if isinstance(f, app_module._SecretRedactFilter):
            filt = f
            break
    assert filt is not None, "werkzeug 访问日志必须挂脱敏过滤器"

    record = _logging.LogRecord("werkzeug", _logging.INFO, __file__, 0,
                                "%s - %s", ("%s",), None)
    record.args = (
        'GET /api/login/qrcode/poll?key=abc123_XYZ HTTP/1.1" 200',
        'GET /api/login/qrcode-image?url=https%3A%2F%2Faccount.bilibili.com%2Fh5-app%2Fpassport%2Flogin%2Fscan%3Fqrcode_key%3Dzz9 HTTP/1.1" 200',
    )
    assert filt.filter(record) is True
    text = record.getMessage()
    assert "abc123_XYZ" not in text and "zz9" not in text, \
        f"登录密钥不得出现在日志:{text}"
    assert "key=<redacted>" in text
    assert "qrcode_key%3D<redacted>" in text, "URL 编码形态也要脱敏"

    record2 = _logging.LogRecord("werkzeug", _logging.INFO, __file__, 0,
                                 "GET /online/stream/%s HTTP/1.1", ("tok-abc123xyz",), None)
    filt.filter(record2)
    assert "tok-abc123xyz" not in record2.getMessage()
    assert "/online/stream/<redacted>" in record2.getMessage()

    # 普通请求不受影响
    record3 = _logging.LogRecord("werkzeug", _logging.INFO, __file__, 0,
                                 'GET /api/tasks HTTP/1.1" 200', (), None)
    filt.filter(record3)
    assert record3.getMessage() == 'GET /api/tasks HTTP/1.1" 200'


# ---------- /api/up-list:清单读取 ----------

def test_up_list_includes_fetched_at_and_quality(client, monkeypatch, tmp_path):
    """/api/up-list 返回 fetched_at 与默认清晰度,管理面板渲染用。"""
    import up_list as up_list_module
    monkeypatch.setattr(up_list_module, "UP_LIST_FILE", tmp_path / "up_list.json")
    up_list_module.add_up(1, "UPA", "")
    up_list_module.set_quality(1, "720P")
    up_list_module.mark_seen(1, "BVx", 100, "标题", fetched_at=1234)
    r = client.get("/api/up-list").get_json()
    assert r["ups"][0]["fetched_at"] == 1234
    assert r["ups"][0]["quality"] == "1080"
    # 旧档位写入时归一到新最低档(720P60/720P/720→1080),与新档位并存有效
    up_list_module.set_quality(1, "720P60")
    assert client.get("/api/up-list").get_json()["ups"][0]["quality"] == "1080"
    up_list_module.set_quality(1, "音频")
    assert client.get("/api/up-list").get_json()["ups"][0]["quality"] == "音频"


def test_resolve_quality_label_prefers_framerate_then_downgrades():
    """订阅档位是纯分辨率:同分辨率默认最高帧率,没有所选档自动降档到以下最高。

    2026-11-17 档位改版:去掉 60 帧独立档,只选分辨率。同高度里 classify_formats
    已把 P60 排在前,取第一项即默认最高帧率(144/60 由 B 站档位编号天然保证);
    所选高度缺失时降档到所选以下最高;''(最高)= 全场最高;旧精确标签原样透传。

    2026-11-22:720 档退役,订阅档位最低 1080;源最高不足 1080 时按所选以下
    最高兜底。存量 720 旧值在 up_list._norm_quality 归一成 1080,不会到这里。
    """
    from quality import resolve_quality_label
    options = [
        {"format_id": "30280", "kind": "audio", "label": "音频", "height": None, "tbr": 88},
        {"format_id": "v2160", "kind": "video", "label": "2160P", "height": 2160, "tbr": 900},
        {"format_id": "v1080_60", "kind": "video", "label": "1080P60", "height": 1080, "tbr": 600},
        {"format_id": "v1080", "kind": "video", "label": "1080P", "height": 1080, "tbr": 500},
        {"format_id": "v720", "kind": "video", "label": "720P", "height": 720, "tbr": 300},
        {"format_id": "v480", "kind": "video", "label": "480P", "height": 480, "tbr": 200},
    ]
    # 同高度取最高帧率(1080P60 在 1080P 之前)
    assert resolve_quality_label(options, "1080") == "1080P60"
    # 所选高度(2K=1440)没有:降到所选以下最高(1080,同样取 60 帧档)
    assert resolve_quality_label(options, "2K") == "1080P60"
    # ''(最高)= 全场最高;只有更高档位、以下什么都没有:理论边缘,取全场最高
    assert resolve_quality_label(options, "") == "2160P"
    assert resolve_quality_label(options[:2], "1080") == "2160P"
    # 视频最高画质不足 1080(退役 720 后的最低档):按小于 1080 里的最高画质下载
    below_1080 = [
        {"format_id": "v720", "kind": "video", "label": "720P", "height": 720, "tbr": 300},
        {"format_id": "v480", "kind": "video", "label": "480P", "height": 480, "tbr": 200},
    ]
    assert resolve_quality_label(below_1080, "1080") == "720P"
    # 旧精确标签不是分辨率档位,原样透传走既有精确匹配路径
    assert resolve_quality_label(options, "1080P60") == "1080P60"
    assert resolve_quality_label(options, "1080P") == "1080P"
    assert resolve_quality_label(options, "音频") == "音频"


def test_downloader_resolves_tier_before_choice():
    """订阅档位(纯分辨率)必须在挑流前先解析成实际标签。"""
    import inspect
    import downloader as dl
    src = inspect.getsource(dl._run_download)
    assert "resolve_quality_label(formats, label)" in src, \
        "best_video_audio_choice 之前要先过 resolve_quality_label"


# ---------- /api/up-list/add:名称解析 + 只追「加入之后」的新投稿 ----------

def test_up_list_add_uses_user_card(client, monkeypatch, tmp_path):
    """添加 UP 时优先走用户卡片接口拿名称+头像(mid 人记不住,必须显示名称)。"""
    import up_list as up_list_module
    monkeypatch.setattr(up_list_module, "UP_LIST_FILE", tmp_path / "up_list.json")
    monkeypatch.setattr("app.bapi.fetch_up_card",
                        lambda mid: {"uname": "远古野", "face": "https://x/face.jpg"})
    monkeypatch.setattr("app.bapi.fetch_up_videos",
                        lambda mid, ps=10, pn=1: [])
    r = client.post("/api/up-list/add", json={"input": "46817116"})
    body = r.get_json()
    assert body["ok"]
    assert body["up"]["uname"] == "远古野"
    assert body["up"]["face"] == "https://x/face.jpg"

    # 存量无名称记录:重新添加同一个 mid 会补上名称
    up_list_module.UP_LIST_FILE.write_text(
        json.dumps({"ups": [{"mid": 46817116, "uname": "", "face": "", "added_at": 1}],
                    "last_seen": {}}), encoding="utf-8")
    r2 = client.post("/api/up-list/add", json={"input": "46817116"})
    assert r2.get_json()["up"]["uname"] == "远古野"


def test_up_list_add_baselines_last_seen(client, monkeypatch, tmp_path):
    """加入清单时以当前最新投稿为基线:只自动下载「加入之后」的新投稿,
    不会把 UP 的历史存货一口气全下回来。"""
    import up_list as up_list_module
    monkeypatch.setattr(up_list_module, "UP_LIST_FILE", tmp_path / "up_list.json")
    monkeypatch.setattr("app.bapi.fetch_up_card", lambda mid: None)
    monkeypatch.setattr("app.bapi.fetch_up_videos",
                        lambda mid, ps=10, pn=1: [_vid("BVold", 100)])
    r = client.post("/api/up-list/add", json={"input": "https://space.bilibili.com/42"})
    assert r.get_json()["ok"]
    last = up_list_module.get_last_seen(42)
    assert last["bvid"] == "BVold" and last["ts"] == 100
    assert last["fetched_at"], "基线要带拉取时间(自适应页大小用)"


def test_up_list_add_baseline_falls_back_to_now(client, monkeypatch, tmp_path):
    """拿不到最新投稿(限流/私密)时用当前时刻兜底,同样不回补历史存货。"""
    import up_list as up_list_module
    monkeypatch.setattr(up_list_module, "UP_LIST_FILE", tmp_path / "up_list.json")
    monkeypatch.setattr("app.bapi.fetch_up_card", lambda mid: None)
    monkeypatch.setattr("app.bapi.fetch_up_videos", lambda mid, ps=10, pn=1: [])
    before = int(time.time())
    r = client.post("/api/up-list/add", json={"input": "42"})
    assert r.get_json()["ok"]
    last = up_list_module.get_last_seen(42)
    assert last["ts"] >= before, "无投稿数据时以当前时刻为基线"


# ---------- /api/up-list/check:手动触发一轮检查 ----------

def test_up_list_check_runs_refresh_in_background(client, monkeypatch):
    """手动检查与后台自动下载同一逻辑(auto_refresh.refresh_once),异步执行。"""
    import app as app_module
    done = threading.Event()
    calls = []

    def fake_refresh():
        calls.append(1)
        done.set()

    monkeypatch.setattr(app_module.auto_refresh, "refresh_once", fake_refresh)
    r = client.post("/api/up-list/check")
    assert r.get_json()["ok"]
    assert done.wait(2), "检查应在后台线程执行"
    assert calls == [1]


def _stub_auto_refresh_round(monkeypatch):
    """给 auto_refresh 的一轮检查彻底断网,并给「打 B 站接口」的入口装计数桩。

    返回 fetch 调用记录。清单里放了 1 个 UP,所以 refresh_once 真跑起来时
    `fetch_up_videos` 必然被调至少一次 —— 「记录为空」就是「本次未发起任何
    B 站请求」的证据(2.9),而不是「反正也没什么可请求的」。

    桩同时起断网作用:未修复代码那个排队线程在测试释放锁后会真的跑一轮,
    不打桩就会去打真实的 arc/search。
    """
    import auto_refresh
    fetch_calls = []

    def fake_fetch(mid, ps=10, pn=1):
        fetch_calls.append((int(mid), ps, pn))
        return []          # 空页 = 限流形态:不入队、不推进 last_seen,一轮秒结束

    monkeypatch.setattr(auto_refresh.up_list, "list_ups",
                        lambda: [{"mid": 1, "uname": "UP"}])
    monkeypatch.setattr(auto_refresh.up_list, "get_last_seen_all", lambda: {})
    monkeypatch.setattr(auto_refresh.bapi, "fetch_up_videos", fake_fetch)
    monkeypatch.setattr(auto_refresh.time, "sleep", lambda s: None)
    return fetch_calls


def _join_manual_check_threads(timeout=5.0):
    """等路由起的后台检查线程收尾(线程名 bd-manual-check,daemon)。

    未修复代码无条件 start() 一个,它会阻塞排队在 `auto_refresh._lock` 上。
    不等它跑完就退出测试,monkeypatch 撤桩后它会去打真实 B 站接口;
    「零调用」这类断言也会变成竞态。调用前必须已经释放锁,否则是死等。
    """
    for th in threading.enumerate():
        if th.name == "bd-manual-check":
            th.join(timeout=timeout)


def test_up_list_check_never_concurrent(client, monkeypatch):
    """检查进行中再触发一次:路由必须如实回报 started=False,且零 B 站请求。

    Property 4: Bug Condition —— 后来者跳过而非排队。
    对应 isBugCondition_B4:已有一轮 refresh 正在运行。

    改写自旧版:旧版 docstring 写着「refresh_once 内部有锁,手动+后台不会叠着打
    B 站接口(这里只验路由不炸)」,却 monkeypatch 了 `refresh_once → lambda: 0`
    —— 把唯一会碰锁的那段整个换掉了,锁的行为压根没进入断言范围,修复前后都绿。
    这是 B4 躲过 183 个用例的原因之一。

    新版不 patch `refresh_once`,改成主线程真的持住 `auto_refresh._lock` 来模拟
    「一轮正在跑」,再走完整路由:

      未修复:路由无条件 `threading.Thread(...).start()` + `return jsonify({"ok": True})`
              → 响应里根本没有 started 字段;那个后台线程阻塞排队在锁上,
                主线程一释放它就完整再跑一轮(每个 UP 一次 arc/search、UP 间隔 5 秒)。
      修复后:`auto_refresh.is_running()` 为真 → 直接返回 started=False,不起线程。

    Validates: Requirements 2.9, 2.10
    """
    import auto_refresh
    fetch_calls = _stub_auto_refresh_round(monkeypatch)

    lock = auto_refresh._lock
    assert lock.acquire(timeout=5), "取不到 auto_refresh._lock(疑有用例泄漏了锁)"
    try:
        body = client.post("/api/up-list/check").get_json()
        assert body["ok"] is True, "「已有检查在进行中」不是错误,ok 仍应为 True"
        assert body.get("started") is False, (
            "一轮正在跑时路由必须如实回报 started=False(2.10);"
            f"实际响应 {body} —— 未修复代码无条件 return {{'ok': True}},"
            "前端无从区分,只能固定禁用按钮 30 秒装样子")
        assert fetch_calls == [], (
            f"本次触发不得发起任何 B 站请求(2.9),实际 {fetch_calls}")
    finally:
        # 先释放锁、再等排队线程收尾:顺序反了就是死等(它正卡在这把锁上)
        lock.release()
        _join_manual_check_threads()


def test_up_list_check_reports_already_running(client, monkeypatch):
    """已有一轮在跑时:路由如实回报 started=False,且压根不起后台线程。

    Property 4: Bug Condition —— 后来者跳过而非排队。

    与上一条的分工:上一条用**真实锁**跑通「路由 + auto_refresh」整链;这一条把
    原子预约换成失败桩,单独锁住**路由自己的分支** —— 它必须先成功预约
    才能起线程，不能用 is_running() 的“先检查、后启动”制造 TOCTOU 窗口。

    Validates: Requirements 2.10
    """
    import app as app_module
    calls = []
    monkeypatch.setattr(app_module.auto_refresh, "try_reserve_refresh", lambda: None)
    monkeypatch.setattr(app_module.auto_refresh, "refresh_once",
                        lambda: calls.append(1) or 0)

    body = client.post("/api/up-list/check").get_json()
    # 未修复代码会起一个 bd-manual-check 线程;先等它收尾,计数断言才不是竞态
    _join_manual_check_threads()

    assert body["ok"] is True, "「已有检查在进行中」不是错误,ok 仍应为 True"
    assert body.get("started") is False, (
        f"已有一轮在跑时必须回报 started=False(2.10),实际响应 {body}")
    assert "已有检查在进行中" in (body.get("message") or ""), (
        f"响应要如实说明本次未启动新一轮,实际 message={body.get('message')!r}")
    assert calls == [], (
        "预约失败时路由不该起后台线程、更不该调 refresh_once;"
        f"实际调用 {len(calls)} 次")


def test_up_list_check_double_click_runs_one_round(client, monkeypatch):
    """连点两次「立即检查新视频」:只跑一轮,B 站请求数等于一轮的量而不是两轮。

    Property 4: Bug Condition —— 后来者跳过而非排队(端到端)。
    对应 isBugCondition_B4:已有一轮 refresh 正在运行。

    这是 B4 的核心承诺——「连点 N 次不再叠加 N 轮」——唯一一条从 HTTP 入口
    量到实际请求次数的用例。前两条各自验的是半条链:一条持真实锁走路由,一条把
    is_running 换成谓词桩;都没有让**两次真实请求**先后打进同一个进程,也都没有
    数过 arc/search 到底被调了几次。这条数。

    确定性从哪来(这是本用例唯一的设计难点):路由是异步起线程的,如果只是
    「连发两次 POST 然后断言第二次 started is False」,第一次那个 bd-manual-check
    线程可能还没抢到 `_lock`,第二次请求就已经读到 is_running() == False ——
    断言变成拼调度的竞态,时绿时红。

    这里用一个闸门把竞态消掉:`fetch_up_videos` 桩在**第一次**被调用时 set
    `entered` 再 `release.wait(...)` 卡住。被调到就意味着第一轮已经进了锁里
    (acquire → list_ups → fetch_new → fetch),所以主线程 `entered.wait()` 返回
    之后,「已有一轮在跑」是既成事实而不是期望。此时再发第二次请求,started
    必然是 False。放行后 join,再数总调用次数。

      未修复:第二次请求那个线程阻塞排队在 `with _lock:` 上,第一轮释放后它完整
              补跑一轮 → 总调用 2×len(UPS)(30 个 UP 的清单就是 60 次 arc/search、
              两段各两分半的连续请求),且响应里根本没有 started 字段。
      修复后:`is_running()` 为真 → 直接回 started=False、不起线程;
              即便撞上那个极窄窗口起了线程,`_lock.acquire(blocking=False)` 也会
              让它立即 return 0 —— 无论走哪条路,总调用都是一轮的量。

    不挂死的保证:所有等待都带 timeout(`entered.wait(5)` / `release.wait(5)` /
    `join(5)`),`finally` 里无条件放行闸门并 join,最后兜底收锁。就算路由退化成
    同步执行,最坏也是 5 秒后干净地断言失败,不会把测试套件挂住。

    Validates: Requirements 2.9, 2.10
    """
    import auto_refresh
    UPS = [{"mid": 1, "uname": "UP1"}, {"mid": 2, "uname": "UP2"},
           {"mid": 3, "uname": "UP3"}]
    ONE_ROUND = len(UPS)      # 空页 → fetch_new 首页就 break → 每个 UP 恰好 1 次

    fetch_calls = []
    entered, release = threading.Event(), threading.Event()

    def gated_fetch(mid, ps=10, pn=1):
        """第一轮的第一次调用卡在这里,把「一轮正在跑」变成既成事实。"""
        first = not fetch_calls
        fetch_calls.append((int(mid), pn))
        if first:
            entered.set()
            release.wait(5)   # 有上限:路由若变同步,本条秒级变红而不是挂死
        return []             # 空页 = 限流形态:不入队、不推进 last_seen

    monkeypatch.setattr(auto_refresh.up_list, "list_ups", lambda: UPS)
    monkeypatch.setattr(auto_refresh.up_list, "get_last_seen_all", lambda: {})
    monkeypatch.setattr(auto_refresh.bapi, "fetch_up_videos", gated_fetch)
    monkeypatch.setattr(auto_refresh.time, "sleep", lambda s: None)

    assert auto_refresh.is_running() is False, \
        "起点必须是「没人在跑」(疑有用例泄漏了 auto_refresh._lock)"
    try:
        first = client.post("/api/up-list/check").get_json()
        assert first["ok"] is True
        assert first.get("started") is True, (
            f"没人在跑时第一次触发应真的启动一轮,实际响应 {first}")

        assert entered.wait(5), (
            "第一轮应已进入锁内并打到 arc/search 桩 —— 没进来说明路由没起线程"
            "或 refresh_once 没拿到锁")

        second = client.post("/api/up-list/check").get_json()
        assert second["ok"] is True, "「已有检查在进行中」不是错误,ok 仍应为 True"
        assert second.get("started") is False, (
            "第一轮确凿在跑时,第二次触发必须如实回报 started=False(2.10);"
            f"实际响应 {second}")
        assert "已有检查在进行中" in (second.get("message") or ""), (
            f"第二次响应要说明本次未启动新一轮,实际 message={second.get('message')!r}")
        assert len(fetch_calls) == 1, (
            "第二次触发不得立刻发起任何 B 站请求(2.9);此刻只该有第一轮卡住的"
            f"那一次,实际 {fetch_calls}")
    finally:
        # 先放行闸门、再等线程收尾:顺序反了就是死等(它正卡在 release 上)。
        # 桩还在,所以补跑的部分全程离线且瞬间结束,不会打真实接口。
        release.set()
        _join_manual_check_threads()
        if auto_refresh._lock.locked():   # 兜底,避免拖垮后续碰锁的用例
            auto_refresh._lock.release()

    assert len(fetch_calls) == ONE_ROUND, (
        f"连点两次只应跑一轮:arc/search 总调用应为 {ONE_ROUND} 次(UP 数),"
        f"两轮是 {2 * ONE_ROUND} 次;实际 {len(fetch_calls)} 次 {fetch_calls}")
    assert [mid for mid, _ in fetch_calls] == [1, 2, 3], (
        f"一轮里每个 UP 恰好被拉一次、顺序不乱,实际 {fetch_calls}")


def test_up_list_check_returns_without_waiting_for_refresh(client, monkeypatch):
    """没人在跑时:路由起后台线程并**立即**返回,不等这一轮跑完。

    Property 10: Preservation —— 单轮检查的执行语义(路由侧)。

    与 `test_up_list_check_runs_refresh_in_background` 的分工:那条只证明
    「refresh_once 被调到了」,它的桩瞬间返回 —— 路由改成同步调用也照样绿,
    所以「立即返回、不阻塞前端」这半句其实没有任何用例守着。一轮检查是
    30 个 UP × (一次 arc/search + 5 秒间隔) ≈ 数分钟,同步化就是把前端挂死。

    这里把 refresh_once 换成「进门后卡住」的桩:响应能在它还没返回时就拿到,
    就是异步的证据。桩用带超时的 wait 而不是无限阻塞 —— 万一路由真变成同步,
    这条会在几秒后干净地失败,不会挂死测试套件。

    Validates: Requirements 3.16
    """
    import app as app_module
    entered, release, returned = (threading.Event(), threading.Event(),
                                  threading.Event())
    calls = []

    def blocking_refresh():
        calls.append(threading.current_thread().name)
        entered.set()
        release.wait(5)      # 有上限:同步化时本条秒级变红,而不是挂住
        returned.set()
        return 0

    monkeypatch.setattr(app_module.auto_refresh, "refresh_once", blocking_refresh)
    try:
        t0 = time.monotonic()
        body = client.post("/api/up-list/check").get_json()
        elapsed = time.monotonic() - t0

        assert body["ok"] is True
        assert entered.wait(2), "refresh_once 应当被后台线程调起"
        assert app_module.auto_refresh.is_running() is True, (
            "路由返回 started=True 时预约必须仍覆盖整个 worker 生命周期")
        assert app_module.auto_refresh.run_refresh_with_status("scheduled") == 0, (
            "手动 worker 已预约时，定时触发必须立即跳过而不是抢跑")
        assert calls == ["bd-manual-check"], (
            "并发定时包装器不得再次调用 monkeypatch 的零参数 refresh_once")
        assert not returned.is_set(), (
            "响应必须在这一轮还没跑完时就返回 —— 路由同步执行 refresh_once 会把"
            "前端挂住整轮(30 个 UP 约数分钟)")
        assert elapsed < 1.0, f"路由应毫秒级返回,实际耗时 {elapsed:.2f}s"
    finally:
        # 先放行、再等线程收尾:撤桩后它若还在跑就会去打真实 B 站接口
        release.set()
        _join_manual_check_threads()


# ---------- /api/up-list/set-quality ----------

def test_up_list_set_quality_route(client, monkeypatch):
    """POST /api/up-list/set-quality {mid, quality} 落到数据层。"""
    calls = []
    monkeypatch.setattr("app.up_list.set_quality",
                        lambda mid, q: calls.append((int(mid), q)) or True)
    r = client.post("/api/up-list/set-quality", json={"mid": 42, "quality": "1080P"})
    assert r.get_json()["ok"]
    assert calls == [(42, "1080P")]
    # 缺参数报 400
    assert client.post("/api/up-list/set-quality", json={}).status_code == 400


# ---------- /api/task/<id>/reveal:在 Finder 中定位文件 ----------

def test_task_reveal_opens_file(client, monkeypatch):
    """找到文件时定位并选中该文件(按 UP 归档时也能定位)。

    具体平台命令归 files.reveal_path(见 test_filename_alignment),
    这里只验路由把正确的路径交给它。
    """
    from pathlib import Path
    revealed = []
    monkeypatch.setattr("app.downloader.find_task_files",
                        lambda tid: [Path("/dl/UP/视频.mp4")])
    monkeypatch.setattr("app.downloader.reveal_path",
                        lambda p: revealed.append(str(p)) or True)
    r = client.post("/api/task/abc/reveal").get_json()
    assert r["ok"] and r["found"] is True
    # 期望值也走 Path:Windows 上 str(Path("/dl/...")) 是反斜杠,
    # 拿 POSIX 字面量比会在 Windows CI 上必红(2026-12-01 实测)。
    assert revealed == [str(Path("/dl/UP/视频.mp4"))]


def test_task_reveal_falls_back_to_download_dir(client, monkeypatch):
    """找不到文件时退回打开下载目录,并如实回报 found=False。"""
    from pathlib import Path
    opened = []
    monkeypatch.setattr("app.downloader.find_task_files", lambda tid: [])
    monkeypatch.setattr("app.downloader.get_task", lambda tid: {"title": "x"})
    monkeypatch.setattr("app.downloader.open_dir",
                        lambda p: opened.append(str(p)) or True)
    import app as app_module
    monkeypatch.setattr(app_module.config, "DOWNLOAD_DIR", Path("/dl"))
    r = client.post("/api/task/abc/reveal").get_json()
    assert r["ok"] and r["found"] is False
    assert opened == [str(Path("/dl"))]


def test_task_reveal_reports_failure_when_no_file_manager(client, monkeypatch):
    """唤不起文件管理器(服务器模式的容器里没有桌面会话):如实回 ok:false。

    此前 reveal_path 的返回值被忽略、照回 ok:true——用户点了按钮什么都没
    发生,也没有任何提示(2026-12-07 审查)。
    """
    from pathlib import Path
    monkeypatch.setattr("app.downloader.find_task_files",
                        lambda tid: [Path("/dl/UP/视频.mp4")])
    monkeypatch.setattr("app.downloader.reveal_path", lambda p: False)
    r = client.post("/api/task/abc/reveal").get_json()
    assert r["ok"] is False and r["found"] is True
    assert "打不开文件管理器" in r["error"]


def test_task_reveal_reports_failure_when_download_dir_closed(client,
                                                               monkeypatch):
    from pathlib import Path
    import app as app_module
    monkeypatch.setattr("app.downloader.find_task_files", lambda tid: [])
    monkeypatch.setattr("app.downloader.open_dir", lambda p: False)
    monkeypatch.setattr(app_module.config, "DOWNLOAD_DIR", Path("/dl"))
    r = client.post("/api/task/abc/reveal").get_json()
    assert r["ok"] is False and r["found"] is False
    assert "打不开下载目录" in r["error"]


# ---------- 我追的合集(2026-08-18) ----------

def test_fav_seasons_route(client, monkeypatch):
    monkeypatch.setattr("app.bapi.fetch_collected_seasons",
                        lambda: [{"id": 1761108, "title": "数理小品",
                                  "media_count": 30, "cover": "https://x/c.jpg"}])
    r = client.get("/api/fav-seasons").get_json()
    assert r["ok"] and r["seasons"][0]["id"] == 1761108


def test_routes_do_not_pollute_real_cache(client, monkeypatch):
    """路由测试不得把 mock 数据写进真实 data/cache。
    曾因 test_fav_seasons_route 未隔离 CACHE_DIR,每跑一次测试就把用户端
    追更合集缓存覆写成单条 mock——下次打开页面与真实数据对比必不一致,
    「查看最新」提示每次重启后必弹一次。"""
    from pathlib import Path
    real = Path(__file__).resolve().parent.parent / "data" / "cache" / "fav_seasons.json"
    snapshot = real.read_text(encoding="utf-8") if real.exists() else None
    monkeypatch.setattr("app.bapi.fetch_collected_seasons", lambda: [{"id": 999}])
    assert client.get("/api/fav-seasons").get_json()["ok"]
    after = real.read_text(encoding="utf-8") if real.exists() else None
    assert after == snapshot, "测试把 mock 数据写进了真实 data/cache"


def test_season_content_route(client, monkeypatch):
    monkeypatch.setattr("app.bapi.fetch_season_content",
                        lambda sid: [{"bvid": "BV1", "title": "t", "url": "u"}])
    r = client.get("/api/season-content?season_id=1761108").get_json()
    assert r["ok"] and r["items"][0]["bvid"] == "BV1"
    assert client.get("/api/season-content").status_code == 400


def test_tasks_clean_invalid_route(client, monkeypatch):
    monkeypatch.setattr("app.downloader.clean_invalid_records",
                        lambda: {"failed": 2, "invalid": 3, "removed": 5})
    r = client.post("/api/tasks/clean-invalid").get_json()
    assert r["ok"] and r["failed"] == 2 and r["invalid"] == 3 and r["removed"] == 5


# ---------- 扫码登录 ----------

def test_qrcode_image_uses_passed_url_not_new_key(client, monkeypatch):
    """/api/login/qrcode-image 必须用传入的 ?url= 画码。
    重新 qrcode_generate() 会产生新 key,图与前端轮询的 key 不一致,
    扫码确认了也没人认(一直「未扫码」直到过期)——回归 2026-08-19 评审。"""
    import bilibili_auth

    def _boom():
        raise AssertionError("image 接口不得重新 generate(会换 key)")

    monkeypatch.setattr(bilibili_auth, "qrcode_generate", _boom)
    r = client.get("/api/login/qrcode-image"
                   "?url=https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=x")
    assert r.status_code == 200 and r.mimetype == "image/png"
    # 无 url / 非 B 站域名(防钓鱼二维码)一律拒绝
    assert client.get("/api/login/qrcode-image").status_code == 400
    assert client.get("/api/login/qrcode-image?url=https://evil.com/phish").status_code == 400
    # 相似域名不能蒙混过关(必须真的落在 bilibili.com 下)
    assert client.get("/api/login/qrcode-image?url=https://evilbilibili.com/x").status_code == 400
    assert client.get("/api/login/qrcode-image?url=https://bilibili.com.evil.com/x").status_code == 400
    # 上游 2026-11 把扫码地址换成了 account.bilibili.com:白名单写死旧域名
    # 会让图片接口 400,登录框里直接是一张裂图(2026-11-22 用户报障)
    r2 = client.get("/api/login/qrcode-image"
                    "?url=https://account.bilibili.com/h5/account-h5/auth/scan-web?qrcode_key=x")
    assert r2.status_code == 200 and r2.mimetype == "image/png"
    # 真实上游 URL 的形态也要能画出来
    r3 = client.get(
        "/api/login/qrcode-image"
        "?url=https://account.bilibili.com/h5/account-h5/auth/scan-web"
        "?navhide=1&callback=close&qrcode_key=5833acee1ea94d3723326bf76e9f7fdd&from=")
    assert r3.status_code == 200 and r3.mimetype == "image/png"




# ---------- 页面缓存:缓存优先 + 后台拉新(2026-08-18(e)) ----------

def test_cache_roundtrip_and_whitelist(client, tmp_path, monkeypatch):
    """save 写的缓存 /api/cache 读得到;不在白名单的键拒绝。"""
    import pagecache
    monkeypatch.setattr(pagecache, "CACHE_DIR", tmp_path)
    pagecache.save("follow_updates", {"ok": True, "items": [{"bvid": "BVx"}]})
    r = client.get("/api/cache/follow_updates").get_json()
    assert r["ok"] and r["data"]["items"][0]["bvid"] == "BVx"
    assert r["saved_at"] > 0
    assert client.get("/api/cache/evil_key").get_json()["ok"] is False


def test_follow_updates_writes_cache(client, monkeypatch, tmp_path):
    """数据端点成功返回时把结果写入缓存,前端下次打开秒显。"""
    import pagecache
    monkeypatch.setattr(pagecache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr("app.bapi.fetch_follow_updates",
                        lambda force=False: [{"bvid": "BV1", "title": "t"}])
    r = client.get("/api/follow-updates").get_json()
    assert r["ok"]
    cached = client.get("/api/cache/follow_updates").get_json()
    assert cached["ok"] and cached["data"]["items"][0]["bvid"] == "BV1"


def test_cache_empty_when_never_fetched(client, tmp_path, monkeypatch):
    import pagecache
    monkeypatch.setattr(pagecache, "CACHE_DIR", tmp_path)
    assert client.get("/api/cache/watchlater").get_json()["ok"] is False


# ---------- 7 天静默换新(2026-08-19:重启后首开不再必弹「查看最新」) ----------

def test_pagecache_purge_stale_discards_30d(client, tmp_path, monkeypatch):
    """启动清理:超 30 天没更新的缓存文件删除,其余保留。"""
    import os as _os
    import time as _time
    import pagecache
    monkeypatch.setattr(pagecache, "CACHE_DIR", tmp_path)
    fresh_f = tmp_path / "watchlater.json"
    fresh_f.write_text('{"saved_at": 1, "data": {}}', encoding="utf-8")
    old_f = tmp_path / "fav_seasons.json"
    old_f.write_text('{"saved_at": 1, "data": {}}', encoding="utf-8")
    old_ts = _time.time() - 31 * 86400
    _os.utime(old_f, (old_ts, old_ts))
    pagecache.purge_stale()
    assert not old_f.exists(), "超 30 天的缓存文件应被清理"
    assert fresh_f.exists(), "近期缓存文件不得误删"




# ---------- /api/stats ----------

def test_stats_month_is_calendar_month(client, monkeypatch, tmp_path):
    """「本月」按自然月算,而不是近 30 天:上月末完成的任务不算本月(需求 3.25)。

    顺带锁住需求 3.26:今天完成的任务必须计入「今日」。

    样本时间刻意以**自然日 / 自然月起点**为基准构造,而不是「当前时刻往前推」。
    旧写法用 `int(time.time()) - 3600` 表示「今天」,B6 把「今日」从滚动 24 小时
    改成自然日 00:00 之后,该时间戳在本地 00:00–01:00 之间跑会落到昨天
    (`< day_start`)→ `day_count` 变 0 → `assert r["day_count"] == 1` 挂掉,
    也就是一条只在凌晨复现的 flake。改用 `day_start + 60` 后期望值不再随运行
    时刻漂移:它在 00:00–00:01 之间跑是「未来 1 分钟」,但 `compute_stats` 只做
    `finished >= day_start` 比较、不校验未来,结果恒定。

    已知残余竞态(记录在案,不做代码改造):本测试算 `date.today()` 与
    `compute_stats` 算 `date.today()` 之间若正好跨过零点(微秒级窗口),两边
    `day_start` 相差一天,理论上仍可 flake。**不为此给 `compute_stats` 注入统一
    时钟** —— 那等于在 `taskstore` 里为测试开一道时钟接缝,是 design.md 明确
    否掉的方案;真要消除只能在测试侧 monkeypatch `taskstore.datetime.date` 把
    `today()` 固定住。
    (实测补充:`datetime.date.today()` 会跟随被 monkeypatch 的 `time.time`,
    即测试侧的 `time.time()` 与 `compute_stats` 侧的 `date.today()` 本就是同一个
    时钟 —— 正因如此,把样本锚到自然日起点而非「当前时刻往前推」才是消除凌晨
    flake 的正确做法。)

    另一条**既有**不稳定窗口(与本次改造无关,改造前后表现一致,B6 修完即消失):
    滚动 24 小时的旧口径下,每月 1 日 00:00–11:59 运行时 `day_start` 落在上月最后
    一天,上月末样本(`month_start - 43200`,即上月末 12:00)会被算进「今日」→
    `day_count == 2`;其中 00:00–00:59 还会让旧的 `now - 3600` 样本落到上月 →
    `month_count == 0`。自然日口径下 `day_start` 恒为今天 00:00,上月末样本永远
    早于它,这个窗口随 B6 修复自动消失。

    覆盖需求 3.25(本月自然月)与 3.26(今天完成的计入今日)。
    """
    import datetime
    today = datetime.date.today()
    day_start = int(time.mktime(today.timetuple()))                    # 本地自然日 00:00
    month_start = int(time.mktime(today.replace(day=1).timetuple()))   # 本地自然月 1 日 00:00
    monkeypatch.setattr("taskstore.list_tasks", lambda: [
        {"status": "done", "downloaded_bytes": 100, "finished_at": day_start + 60},        # 今天 00:01
        {"status": "done", "downloaded_bytes": 100, "finished_at": month_start - 43200},   # 上月末 12:00
    ])
    monkeypatch.setattr("app.config.DOWNLOAD_DIR", tmp_path)
    r = client.get("/api/stats").get_json()
    assert r["ok"]
    assert r["total_count"] == 2
    assert r["day_count"] == 1
    assert r["month_count"] == 1, "上月末完成的任务不属于本月(自然月口径)"


def test_stats_day_is_calendar_day(client, monkeypatch, tmp_path):
    """「今日」按本地自然日 00:00 算,而不是滚动 24 小时(缺陷 B6)。

    口径矛盾:同一份统计里「本月」走 `datetime.date(y, m, 1) → time.mktime`
    (自然月),而「今日」走 `now - 86400`(滚动 24 小时)。后者让昨晚 23:00
    完成的任务在今早 08:00 仍被算进「今日」——用户看到的「今日 3」里有 2 条
    是昨天的,而同一个面板的「本月」却严格不含上月末的任务。

    样本刻意以**自然日起点**为基准构造(`day_start + 60` / `day_start - 60`),
    而不是「当前时刻往前推」:后者在凌晨会翻到昨天,让期望值随运行时刻变化。

    不断言 `month_count`:「昨天 23:59」这条样本在每月 1 日 00:00–00:59 运行时
    属于上月,`month_count` 的期望值会随运行时刻变化。day 与 month 的断言拆到
    两条独立测试里(month 见 `test_stats_month_is_calendar_month`),各自的样本
    集才恒定。

    已知残余竞态:本测试算 `date.today()` 与 `compute_stats` 算 `date.today()`
    之间若正好跨过零点(微秒级窗口),两个样本都会落在「今天」之前 →
    `day_count == 0` 而 flake。不为此给 `compute_stats` 注入统一时钟(那等于在
    `taskstore` 里为测试开时钟接缝),这是 design.md 的决定;真要消除得靠
    monkeypatch `taskstore.datetime.date` 固定 `today()`。
    """
    import datetime
    day_start = int(time.mktime(datetime.date.today().timetuple()))  # 本地自然日 00:00
    monkeypatch.setattr("taskstore.list_tasks", lambda: [
        {"status": "done", "downloaded_bytes": 100, "finished_at": day_start + 60},  # 今天 00:01
        {"status": "done", "downloaded_bytes": 100, "finished_at": day_start - 60},  # 昨天 23:59
    ])
    monkeypatch.setattr("app.config.DOWNLOAD_DIR", tmp_path)
    r = client.get("/api/stats").get_json()
    assert r["ok"]
    assert r["total_count"] == 2, "两条 done 样本都应被统计到,否则 day_count 的断言会空过"
    assert r["day_count"] == 1, "昨天 23:59 完成的任务不属于今日(自然日口径)"


def test_stats_totals_count_only_done(client, monkeypatch, tmp_path):
    """总量与周期计数只统计 `done` 任务(需求 3.27 前半 + 3.15 的统计侧对应)。

    B6 只改 `day_start` 的算法,`if t.get("status") != "done": continue` 这道
    闸门必须逐位不变。既有的 month / day 用例样本全是 `done`,`total_count == 2`
    在「非 done 也被计入」的实现下同样成立 —— 也就是说这条不变量此前没有任何
    用例守着,补上。

    非 done 样本刻意都带 `downloaded_bytes: 999` 且 `finished_at` 落在今天,
    一旦闸门失效,`total_count` / `total_bytes` / `month_count` / `day_count`
    四个字段会同时穿帮。
    """
    import datetime
    day_start = int(time.mktime(datetime.date.today().timetuple()))
    monkeypatch.setattr("taskstore.list_tasks", lambda: [
        {"status": "done", "downloaded_bytes": 100, "finished_at": day_start + 60},
        {"status": "queued", "downloaded_bytes": 999, "finished_at": day_start + 60},
        {"status": "downloading", "downloaded_bytes": 999, "finished_at": day_start + 60},
        {"status": "failed", "downloaded_bytes": 999, "finished_at": day_start + 60},
        {"status": "cancelled", "downloaded_bytes": 999, "finished_at": day_start + 60},
        {"status": "interrupted", "downloaded_bytes": 999, "finished_at": day_start + 60},
    ])
    monkeypatch.setattr("app.config.DOWNLOAD_DIR", tmp_path)  # 空目录 → disk_bytes 0,不干扰兜底
    r = client.get("/api/stats").get_json()
    assert r["ok"]
    assert r["total_count"] == 1, "只有 done 计入总下载数"
    assert r["total_bytes"] == 100, "非 done 的 downloaded_bytes 不得累加"
    assert r["month_count"] == 1, "非 done 不计入本月"
    assert r["day_count"] == 1, "非 done 不计入今日"


def test_stats_total_bytes_falls_back_to_disk(client, monkeypatch, tmp_path):
    """`done` 任务缺 `downloaded_bytes` 时,总字节用下载目录**递归**磁盘实测值兜底。

    覆盖需求 3.27 后半,即 `total_bytes if total_bytes else disk_bytes` 这个表达式。
    `tests/test_downloader.py::test_disk_bytes_counts_subdirs` 只断言了
    `disk_bytes` 字段本身,没断言 `total_bytes` 会取它兜底,故补这一条。

    两条样本分别覆盖「字段缺失」与「字段显式为 0」——后者同样落在 `else` 分支
    (`0` 是假值),是历史记录里真实出现过的形态。
    """
    import datetime
    day_start = int(time.mktime(datetime.date.today().timetuple()))
    (tmp_path / "顶层.mp4").write_bytes(b"a" * 100)
    up_dir = tmp_path / "某UP主"
    up_dir.mkdir()
    (up_dir / "归档.mp4").write_bytes(b"b" * 250)  # 子目录也要算进去
    monkeypatch.setattr("taskstore.list_tasks", lambda: [
        {"status": "done", "finished_at": day_start + 60},                        # 无该字段
        {"status": "done", "downloaded_bytes": 0, "finished_at": day_start + 60},  # 显式 0
    ])
    monkeypatch.setattr("app.config.DOWNLOAD_DIR", tmp_path)
    r = client.get("/api/stats").get_json()
    assert r["ok"]
    assert r["total_count"] == 2
    assert r["disk_bytes"] == 350, "磁盘用量递归统计,子目录文件也算"
    assert r["total_bytes"] == 350, "任务侧字节为 0 时用磁盘实测值兜底"


def test_app_annotations_resolve():
    """模块注解应完整可解析(曾缺 `from typing import Optional`)。"""
    import typing
    import app as app_module
    typing.get_type_hints(app_module._parse_mid_from_input)


# ---------- 前端结构(沿用仓库惯例:对模板做内容断言) ----------



def test_frontend_split_into_static_files():
    """前端三分离:index.html 不再内嵌 <style>/<script>(可缓存/可单测)。"""
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent
    html = (base / "templates" / "index.html").read_text(encoding="utf-8")
    assert "<style>" not in html and "<script>" not in html, \
        "样式/脚本应走 static/,index.html 只留结构"
    assert 'href="/static/css/main.css' in html
    assert 'src="/static/js/app.js' in html
    assert 'type="module"' in html, "脚本应以 ES module 入口加载"
    js = "\n".join(p.read_text(encoding="utf-8")
                   for p in sorted((base / "static" / "js").rglob("*.js")))
    assert "cachedLoad" in js, "脚本应完整迁移"
    assert "{{" not in js and "{%" not in js, "静态 JS 里不该有 Jinja 语法"


# ---------- window 桥完整性 ----------
# 拆 ES modules 后,内联 onclick 依赖 app.js 把函数挂到 window。这条链有两个
# 断点,且都躲得过「对拼接文本做子串断言」——名字在两个文件里都出现,缺的只是
# 一个 export 关键字 / 一行桥条目:
#   1. 模块忘了 export → 命名空间对象上取到 undefined → window.fn 是 undefined
#      → 内联 onclick 直接 TypeError(v2.1 重构时 newdl.batchDownload 真踩了,
#        「批量下载」按钮点了没反应,161 个测试全绿)
#   2. 新增内联 onclick 但忘了挂桥 → ReferenceError
# 下面两条测试分别锁住这两个方向。





















































def test_launcher_reports_port_conflict_and_only_cleans_own_child():
    """端口冲突:同源旧实例 INT→TERM→KILL 递进优雅停止,未知进程只报告;
    ready helper 受单调 deadline 且无 PID 能力。"""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "启动.command").read_text(encoding="utf-8")
    assert 'PORT="${BD_PORT:-5050}"' in src
    assert 'lsof -nP -iTCP:"$PORT" -sTCP:LISTEN' in src
    assert "kill -9" not in src, "不得以 -9 拼写强制终止进程"
    assert "CHILD_PID" not in src and "PID_FILE" not in src and "$!" not in src
    assert "pidfile" not in src.lower()
    assert "wait_for_owned_child" not in src and "trap cleanup" not in src
    # 发信号的前置条件是归属判定:工作目录为本目录且命令行在运行 app.py。
    assert '[[ "$pid_cwd" == "$SCRIPT_DIR" && "$pid_cmd" == *app.py* ]]' in src, \
        "接管旧实例前必须现查进程归属"
    assert "被非本项目进程占用。启动器不会终止未知进程。" in src
    assert src.count('pid_cwd="$(lsof -a -p "$pid" -d cwd -Fn') == 2, \
        "归属判定现查两次:接管前一次,SIGKILL 前对每个 PID 再核验一次"
    assert src.count("kill -") == 3, "全脚本只允许 INT/TERM/KILL 三处信号"
    assert 'kill -INT ${OWN_PIDS[@]+"${OWN_PIDS[@]}"}' in src
    assert 'kill -TERM ${OWN_PIDS[@]+"${OWN_PIDS[@]}"}' in src
    assert 'kill -KILL "$pid"' in src, "SIGKILL 只发给逐个再核验过的存活 PID"
    assert src.index('kill -KILL "$pid"') \
        > src.rindex('pid_cwd="$(lsof -a -p "$pid" -d cwd -Fn'), \
        "SIGKILL 必须发生在第二次归属核验之后"
    assert 'exec "$PYTHON" app.py' in src, \
        "launcher 必须由 app.py 原位替换，让终端信号和退出码直接属于 Python"
    assert '"$PYTHON" app.py &' not in src, "服务本身不得作为裸 PID 后台 child 启动"
    assert "for _ in $(seq 1 60)" not in src, "固定次数不能证明 60 秒墙钟上限"
    assert "deadline = time.monotonic() + 60.0" in src
    assert src.count("remaining = deadline - time.monotonic()") >= 3
    assert "timeout=min(1.0, remaining)" in src
    assert "time.sleep(min(1.0, remaining))" in src
    assert '["open", base_url]' in src and "timeout=remaining" in src
    assert "辅助进程不会停止服务" in src
    assert src.index('status_url = base_url + "/api/config"') \
        < src.index('["open", base_url]') < src.index('exec "$PYTHON" app.py')
    assert src.rstrip().endswith('exec "$PYTHON" app.py')
    assert 'PYTHON="$SCRIPT_DIR/.venv/bin/python"' in src







# ---------- 标准列表渲染:勾选下标必须是 state.items 的原始下标(缺陷 B1) ----------




# ---------- 勾选与批量操作:B1 修复必须逐位保持的既有正确行为 ----------
# 下面这批断言锁的是**当前已经正确**的部分,不是待修的缺陷:
# 缺陷 B1 只错在 renderDefaultList() 构造 pairs 时把「第几个命中」当原始下标,
# 消费方(renderLibList / delSelected / libDownload / toggleLibCheck /
# libToggleAll / updateLibCount)与两处勾选守卫(cachedLoad 的快源无感替换、
# downloads 的推迟重拉)语义一直是对的。修 pairs 构造时它们一字都不该动 ——
# 所以在未修复代码上先把基线钉死,修完重跑必须全绿。















# ---------- 已下载判定的键规则:前后端必须是同一条(缺陷 B3) ----------



# ---------- B3 端到端:合集下完 P1 后,其余分 P 必须真的能入队(缺陷 B3) ----------

def test_batch_download_enqueues_remaining_parts_end_to_end(client, monkeypatch, tmp_path):
    """1.7 的真实现场跑通一遍:多 P 合集已下载 P1,提交 P2–P5 必须 4 条全入队。

    Property 3: Bug Condition —— 已下载判定的粒度是 (bvid, page)。

    上面几条测试各自只锁一段:`is_downloaded` 的判定粒度(test_downloader.py)、
    前后端键规则一致(test_frontend_download_key_shared_rule)。它们全绿也不等于
    用户那条路走得通 —— 1.7 的后果是「一条都不入队 + 提示『所选项均已下载过』」,
    而这个提示是**过滤 + 提交**两段串起来的结果。这条把整条链一次跑完:

        POST /api/batch/parse
          → resolve_playlist 产出 `?p=N` 形态的条目(多 P 视频的真实输出)
          → 用 is_downloaded 过滤(前端 lib.isUrlDownloaded 的后端同构面)
          → POST /api/batch/download
          → start_batch 建任务 + 起线程
          → 断言 count == 4、分 P 分布恰好是 {2,3,4,5}

    未修复时链条在第二段就断:`is_downloaded` 只比 BV 号,P1 的 done 任务让
    P2–P5 全部命中 → 过滤后 items 为空 → 前端 `toast('所选项均已下载过')`,
    请求压根发不出去,count 恒为 0。

    两处打桩,都只为断网,不改被测逻辑:
      - `resolve_playlist` 会真的调 yt-dlp 抓 B 站;桩掉后返回 flat 模式对多 P
        视频的真实形态(`?p=N` 的 url + 「第 N 集」兜底标题,**没有 page 字段**
        —— page 由 newdl.batchDownload 从 `?p=` 现算,这里照同一规则算)。
      - `_run_download` 会真的下载;桩成 no-op 记账。`start_batch` 本身不联网
        (不像 start_download 会先 parse),所以桩掉它就足够全程离线。
    落盘走 conftest 已重定向的 TASKS_FILE,下载目录另指 tmp_path,真实 data/ 与
    真实下载目录全程不碰。

    Validates: Requirements 2.6, 2.7
    """
    import downloader
    import extras
    import taskstore

    bv = "BV1xx411c7mD"
    base = f"https://www.bilibili.com/video/{bv}"
    label = "1080P"

    monkeypatch.setattr("app.config.DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)

    # ---- 打桩 1:resolve_playlist(断网),形态照 parsing.resolve_playlist 的真实产出
    monkeypatch.setattr("app.downloader.resolve_playlist", lambda url, context=None: {
        "kind": "list", "title": "某合集",
        "items": [{"title": f"第 {n} 集", "url": f"{base}?p={n}", "duration": 60}
                  for n in range(1, 6)]})

    # ---- 打桩 2:_run_download(断网)。批量线程只调它,桩成 no-op 记账
    dispatched = []
    all_dispatched = threading.Event()

    def fake_run_download(task_id, url, label_, formats, page):
        dispatched.append((task_id, url, page))
        if len(dispatched) >= 4:
            all_dispatched.set()

    monkeypatch.setattr(downloader, "_run_download", fake_run_download)

    before = set(taskstore._tasks)
    try:
        # ---- 第 1 段:/api/batch/parse 产出 5 个 ?p=N 条目
        parsed = client.post("/api/batch/parse", json={"url": base}).get_json()
        assert parsed["ok"]
        items = parsed["items"]
        assert [it["url"] for it in items] == [f"{base}?p={n}" for n in range(1, 6)], \
            "多 P 视频的条目 URL 必须带 ?p=N —— 这是 B3 判定拿到分 P 的唯一途径"

        # ---- 第 2 段:P1 已下载完成
        taskstore._tasks["e2e_done_p1"] = {
            "task_id": "e2e_done_p1", "status": "done", "url": f"{base}?p=1",
            "label": label, "page": 1, "title": "第 1 集",
            "progress": 100, "error": "", "cancel": False,
        }

        # 过滤:前端 newdl.batchDownload 的 `items.filter(it => !isUrlDownloaded(it.url))`,
        # 后端同构面就是 is_downloaded。P1 命中被跳过,P2–P5 必须全部留下
        skipped = [it for it in items if downloader.is_downloaded(it["url"])]
        todo = [it for it in items if not downloader.is_downloaded(it["url"])]
        assert [it["url"] for it in skipped] == [f"{base}?p=1"], \
            "只有已完成的 P1 该被跳过(3.13)"
        assert len(todo) == 4, (
            "P2–P5 必须全部留下;未修复时这里是 0 条 → 前端弹「所选项均已下载过」,"
            "一条都不入队(1.7)")

        # ---- 第 3 段:提交。page 照 newdl.batchDownload 从 ?p= 现算(与后端同规则)
        payload = [{"url": it["url"], "title": it["title"],
                    "page": extras.page_from_url(it["url"]), "duration": it["duration"]}
                   for it in todo]
        assert [it["page"] for it in payload] == [2, 3, 4, 5]

        body = client.post("/api/batch/download",
                           json={"items": payload, "label": label}).get_json()

        # ---- 第 4 段:count 就是 1.7 的验收点
        assert body["ok"]
        assert body["count"] == 4, (
            f"提交 4 个未下载分 P 应全部入队,实际 count={body['count']}")
        assert len(body["task_ids"]) == 4

        # start_batch 的去重(`find_active_by_url(url, label) and page == 1`)不得吃掉它们:
        # 左操作数只认活跃态,P1 那条是 done;而且 page != 1 时右操作数恒假,
        # 多 P 条目压根走不到 continue。两条都点名断言,免得将来把 `and page == 1` 去掉
        # 后静默退化成「同 URL 只准有一个任务」。
        for it in payload:
            assert taskstore.find_active_by_url(it["url"], label) is None, \
                "P1 是 done(非活跃态),不该拦住任何分 P"
            assert it["page"] != 1, "多 P 条目 page > 1,去重条件的 `page == 1` 恒假"

        # 新建任务的分 P 分布恰好是 {2,3,4,5} —— 「入队了 4 条」不等于「入队的是对的 4 条」
        new_tasks = [taskstore._tasks[tid] for tid in body["task_ids"]]
        assert sorted(t["page"] for t in new_tasks) == [2, 3, 4, 5]
        assert {t["url"] for t in new_tasks} == {f"{base}?p={n}" for n in range(2, 6)}
        assert all(t["status"] == "queued" for t in new_tasks)

        # 4 条都真的被派给了下载执行体(不是只记了任务不跑)
        assert all_dispatched.wait(5), \
            f"应有 4 条派发到 _run_download,实际 {len(dispatched)} 条"
        assert sorted(p for _, _, p in dispatched) == [2, 3, 4, 5]
    finally:
        for tid in set(taskstore._tasks) - before:
            taskstore._tasks.pop(tid, None)


# ---------- 已下载判定的消费链保持基线(缺陷 B3 · Property 9) ----------



# ---------- 提交下载时的 page 维度:两个批量入口都不许丢(缺陷 C2 / C3) ----------







# ---------- 手动检查按钮:删掉 30 秒假禁用窗口,按 started 给反馈(缺陷 B4) ----------



# ---------- B5 端到端:interrupted 任务在三处路由上一致地被当作已结束(缺陷 B5) ----------

def test_interrupted_task_consistent_across_routes_end_to_end(client, monkeypatch):
    """一条 `interrupted` 任务走完 2.12 的三处判断:取消被拒 → 不拦新下载 → 记录可清。

    Property 5: Bug Condition —— 终态任务不可被拉回活跃态。

    tests/test_downloader.py 那批测的是 `cancel_download` / `find_active_by_url` /
    `clear_tasks` 三个函数各自的返回值;这条把它们**串在同一条任务记录上**跑一遍
    HTTP 路由,因为 2.12 要的不是「三个函数分别正确」,而是「三处对终态的判断完全
    一致」—— 而用户实际踩到的是这条链:

        POST /api/cancel/<id>        → 未修复时返回 {"ok": true},状态 interrupted → cancelling
        POST /api/download 同 URL     → cancelling ∈ ACTIVE → find_active_by_url 命中
                                      → 409「该视频相同清晰度正在下载中」,这个视频从此下不了(1.12)
        POST /api/tasks/clear        → cancelling ∈ _ACTIVE → 当活跃任务跳过
                                      → count 为 0,「清除全部记录」永远清不掉这条僵尸(1.12)

    未修复时第一步就反了(`ok` 为 `true`),后面两步是它的下游效应。修复后
    `cancel_download` 走 `taskstore.TERMINAL` 唯一来源,链条从源头就不成立。

    一处打桩,只为断网,不改被测逻辑:`/api/download` 在过了 409 拦截之后会调
    `downloader.start_download`,那会真的 `parse_part(url, page)` 去抓 B 站。桩成
    「记账 + 返回假 task_id」,这样第 3 步断言的是**纯粹的「没被 409 拦住」**:
    状态码不是 409、且请求真的落到了 start_download(参数逐位相同)。桩故意不往
    任务表里塞记录 —— 让第 4 步的 `count == 1` 只可能来自那条 interrupted 记录。

    落盘安全:`clear_tasks` 会 `_persist()`。conftest 的 autouse fixture 已把
    `taskstore.TASKS_FILE` 重定向到 tmp_path 并给出干净任务表,真实 data/tasks.json
    全程不碰;`delete_file=False` 也不会走 `_task_files`,不碰下载目录。

    Validates: Requirements 2.11, 2.12
    """
    import taskstore

    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    label, page = "1080P 高码率", 2

    # ---- 打桩:start_download(断网)。签名照 app.download() 的调用方式
    started = []

    def fake_start_download(url_, label_, page_=1, uploader_mid=0):
        started.append((url_, label_, page_, uploader_mid))
        return "fake_tid_e2e"

    monkeypatch.setattr("app.downloader.start_download", fake_start_download)

    taskstore._tasks["e2e_intr"] = {
        "task_id": "e2e_intr", "status": "interrupted", "url": url,
        "label": label, "page": page, "title": "中断的视频",
        "progress": 42, "speed": 0, "eta": 0,
        "error": "服务重启,任务中断", "cancel": False,
    }
    try:
        # 前提:任务表只有这一条 —— 第 4 步的 count == 1 据此才是精确的
        assert set(taskstore._tasks) == {"e2e_intr"}, \
            "conftest 应给出干净任务表;表里有别的记录会让 clear 的 count 失真"

        # ---- 第 1 步:取消必须被拒(2.11)
        r = client.post("/api/cancel/e2e_intr")
        assert r.status_code == 200
        assert r.get_json() == {"ok": False}, (
            "interrupted 已是终态,/api/cancel 必须回 ok=false;"
            "未修复时回 ok=true 并把它改成 cancelling —— 无人收尾的永久僵尸态")

        # ---- 第 2 步:状态一字不变
        t = taskstore._tasks["e2e_intr"]
        assert t["status"] == "interrupted", (
            f"状态被改成 {t['status']!r};未修复时是 cancelling(活跃态)")
        assert t["cancel"] is False, "终态任务不该被置 cancel 标志"

        # ---- 第 3 步:同 URL + 清晰度 + 分 P 的新下载不得被 409 拦住(2.12)
        r2 = client.post("/api/download",
                         json={"url": url, "label": label, "page": page})
        assert r2.status_code != 409, (
            "interrupted 已终结,同 URL 新下载不该被「正在下载中」拦截(1.12);"
            f"实际 {r2.status_code} {r2.get_json()}")
        assert r2.get_json() == {"ok": True, "task_id": "fake_tid_e2e"}
        assert started == [(url, label, page, 0)], (
            "请求必须真的落到 start_download(参数逐位相同),"
            "才能证明是「放行」而不是在别处提前返回了 200")

        # ---- 第 4 步:「清除全部记录」能清掉这条(2.12)
        r3 = client.post("/api/tasks/clear", json={"delete_file": False})
        assert r3.status_code == 200
        assert r3.get_json() == {"ok": True, "count": 1}, (
            "interrupted 不属于活跃态,清除全部记录必须把它清掉;"
            "未修复时它已被改成 cancelling → count 为 0,记录永远删不掉(1.12)")
        assert "e2e_intr" not in taskstore._tasks, "记录应已从任务表移除"
    finally:
        taskstore._tasks.pop("e2e_intr", None)


# ---------- /api/home-feed:首页推荐流 ----------

class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.url = "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd"

    def json(self):
        return self._payload


class _FakeWbiIE:
    """WBI 签名器桩:接口与自实现的 _WbiSigner 对齐(TECH-05 起)。

    旧实现调 yt-dlp 的私有 ``_sign_wbi``;现在 bilibili_api 用自有
    ``_WbiSigner``,接口是 ``sign(params)`` / ``refresh_and_sign(params)``。
    桩保持返回值可预测(w_rid/wts 固定),断言只看参数是否送达。
    """

    def sign(self, params, *, wts=None):
        return {**params, "w_rid": "fake", "wts": 1}

    def refresh_and_sign(self, params):
        return {**params, "w_rid": "fake-refreshed", "wts": 1}


def _rcmd_item(bvid="BV1xx411c7mD", goto="av", ad=False, stock=0):
    return {
        "bvid": bvid, "goto": goto, "title": f"标题{bvid}",
        "pic": "http://i0.hdslb.com/bfs/x.jpg", "duration": 300,
        "pubdate": 1793000000,
        "owner": {"mid": 42, "name": "某UP"},
        "stat": {"view": 234500, "like": 12345},
        "rcmd_reason": {"reason_type": 3, "content": "2万点赞"},
        "is_ad_loc": ad, "is_stock": stock,
    }


def _setup_home_feed(monkeypatch, payload):
    import bilibili_api as bapi
    monkeypatch.setattr(bapi, "get_auth_context", lambda: {"authenticated": True}, raising=False)
    monkeypatch.setattr(bapi, "_auth_session", lambda context=None: (None, object()))
    monkeypatch.setattr(bapi, "_ensure_context_current", lambda ctx: None)
    monkeypatch.setattr(bapi, "_get_wbi_ie", lambda context=None: _FakeWbiIE())
    monkeypatch.setattr(bapi, "_get",
                        lambda url, **kw: _FakeResp(payload))


def test_home_feed_filters_ads_and_normalizes(client, monkeypatch):
    """推荐流只保留普通视频:广告位/直播/推广被过滤,字段归一化。"""
    payload = {
        "code": 0, "message": "0", "ttl": 1,
        "data": {"item": [
            _rcmd_item("BV1aaaaaaaa1"),
            _rcmd_item("BV1bbbbbbbb2", ad=True),
            _rcmd_item("BV1cccccccc3", goto="live"),
            _rcmd_item("BV1dddddddd4", stock=1),
            {"goto": "av", "title": "无bvid", "owner": {}},
        ]},
    }
    _setup_home_feed(monkeypatch, payload)
    resp = client.get("/api/home-feed?fresh_idx=1")
    body = resp.get_json()
    assert resp.status_code == 200 and body["ok"] is True
    items = body["items"]
    assert [it["bvid"] for it in items] == ["BV1aaaaaaaa1"]
    it = items[0]
    assert it["url"] == "https://www.bilibili.com/video/BV1aaaaaaaa1"
    assert it["uploader"] == "某UP" and it["uploader_mid"] == 42
    assert it["thumbnail"].startswith("https://")
    assert it["rcmd_reason"] == "2万点赞"
    assert it["stat_view"] == "23.4万" and it["stat_like"] == "1.2万"
    assert it["duration"] == 300 and it["view_at"] == 1793000000


def test_home_feed_followed_reason(client, monkeypatch):
    """reason_type=1(已关注)映射为「已关注」文案。"""
    item = _rcmd_item()
    item["rcmd_reason"] = {"reason_type": 1, "content": ""}
    _setup_home_feed(monkeypatch,
                     {"code": 0, "data": {"item": [item]}})
    body = client.get("/api/home-feed?fresh_idx=2").get_json()
    assert body["items"][0]["rcmd_reason"] == "已关注"


def test_home_feed_upstream_error_passthrough(client, monkeypatch):
    """B 站返回非 0 code 时透出错误信息,不静默给空列表。"""
    _setup_home_feed(monkeypatch, {"code": -403, "message": "访问权限不足"})
    resp = client.get("/api/home-feed")
    assert resp.status_code // 100 != 2 or resp.get_json().get("ok") is False


def test_home_feed_fresh_idx_validation(client, monkeypatch):
    """fresh_idx 非法值按 400/错误处理,不发起请求。"""
    calls = []
    import bilibili_api as bapi
    monkeypatch.setattr(bapi, "fetch_home_feed",
                        lambda idx, **kw: calls.append(idx) or [])
    resp = client.get("/api/home-feed?fresh_idx=abc")
    assert resp.status_code == 400
    assert not calls


def test_home_feed_ps_passthrough(client, monkeypatch):
    """ps 原样透传给 fetch_home_feed:前端靠它首屏一次要够铺满整页的条数。"""
    calls = []
    import bilibili_api as bapi
    monkeypatch.setattr(bapi, "fetch_home_feed",
                        lambda idx, ps=12, **kw: calls.append((idx, ps)) or [])
    body = client.get("/api/home-feed?fresh_idx=1&ps=24").get_json()
    assert body["ok"] is True and calls == [(1, 24)]
    calls.clear()
    client.get("/api/home-feed?fresh_idx=3")
    assert calls == [(3, 12)], "省略 ps 时按 web 端惯用值 12"


def test_home_feed_ps_validation(client, monkeypatch):
    """ps 越界或非整数按 400,不发请求(接口上限 30)。"""
    calls = []
    import bilibili_api as bapi
    monkeypatch.setattr(bapi, "fetch_home_feed",
                        lambda idx, ps=12, **kw: calls.append((idx, ps)) or [])
    for bad in ("31", "0", "abc"):
        resp = client.get(f"/api/home-feed?fresh_idx=1&ps={bad}")
        assert resp.status_code == 400, bad
    assert not calls


def test_home_feed_first_page_saves_cache(client, monkeypatch):
    """fresh_idx=1 且非空的结果落缓存,且 /api/cache/home_feed 能读回——
    前端靠它「打开先出上次内容再后台刷新」。"""
    import pagecache
    payload = {"code": 0, "data": {"item": [_rcmd_item("BV1aaaaaaaa1")]}}
    _setup_home_feed(monkeypatch, payload)
    body = client.get("/api/home-feed?fresh_idx=1").get_json()
    assert body["ok"] is True
    cached = client.get("/api/cache/home_feed").get_json()
    assert cached["ok"] is True and cached["data"]["ok"] is True
    assert [it["bvid"] for it in cached["data"]["items"]] == ["BV1aaaaaaaa1"]
    assert pagecache.load("home_feed") is not None


def test_home_feed_empty_result_and_pagination_skip_cache(client, monkeypatch):
    """空结果(风控典型表现)不覆盖已有缓存;翻页(fresh_idx>1)不写缓存。"""
    _setup_home_feed(monkeypatch,
                     {"code": 0, "data": {"item": [_rcmd_item("BV1aaaaaaaa1")]}})
    client.get("/api/home-feed?fresh_idx=1")
    _setup_home_feed(monkeypatch, {"code": 0, "data": {"item": []}})
    client.get("/api/home-feed?fresh_idx=1")
    cached = client.get("/api/cache/home_feed").get_json()
    assert cached["ok"] is True, "空结果不得覆盖缓存"
    assert cached["data"]["items"][0]["bvid"] == "BV1aaaaaaaa1"
    _setup_home_feed(monkeypatch,
                     {"code": 0, "data": {"item": [_rcmd_item("BV1bbbbbbbb2")]}})
    client.get("/api/home-feed?fresh_idx=2")
    cached = client.get("/api/cache/home_feed").get_json()
    assert cached["data"]["items"][0]["bvid"] == "BV1aaaaaaaa1", "翻页不写缓存"


# ---------- /api/relation/modify:关注/取关 ----------

def test_relation_modify_dispatches_to_bapi(client, monkeypatch):
    """取关/回关路由把 (mid, action) 原样交给 bapi.modify_relation。"""
    calls = []
    import app as app_module
    monkeypatch.setattr(app_module.bapi, "modify_relation",
                        lambda mid, action, **kw: calls.append((mid, action)))
    r = client.post("/api/relation/modify",
                    json={"mid": 12345, "action": "unfollow"})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is True
    assert calls == [(12345, "unfollow")]


def test_relation_modify_rejects_unknown_action(client):
    """非法 action 按 400 拒绝,不触发任何上游调用。"""
    r = client.post("/api/relation/modify",
                    json={"mid": 12345, "action": "block"})
    assert r.status_code == 400
    assert r.get_json()["error"]


def test_relation_modify_requires_mid(client):
    r = client.post("/api/relation/modify", json={"action": "follow"})
    assert r.status_code == 400


def test_followings_keep_mtime_and_sign(monkeypatch):
    """关注列表解析保留关注时间与个性签名。

    回归:解析时只留 mid/uname/face,卡片上的「关注于」和个性签名拿不到,
    而要补这两项就得为每个 UP 额外打一次接口。
    """
    import bilibili_api as bapi
    monkeypatch.setattr(bapi, "_auth_session",
                        lambda context=None: (None, object()))
    monkeypatch.setattr(bapi, "_ensure_context_current", lambda ctx: None)
    captured = {}

    def fake_paged_get(url, base_params, *, what, max_pages, ps, gap,
                       mid_param, parse, context, cookiejar):
        items, _has_more = parse({"total": 2, "list": [
            {"mid": 1, "uname": "A", "face": "http://x/a.jpg",
             "mtime": 1700000000, "sign": "签名 A"},
            {"mid": 2, "uname": "B", "face": "http://x/b.jpg", "sign": None},
            {"mid": 3, "uname": "C", "face": "http://x/c.jpg",
             "mtime": "not-a-number", "sign": 0},
        ]}, 0)
        captured["items"] = items
        return items

    monkeypatch.setattr(bapi, "_paged_get", fake_paged_get)
    bapi.fetch_followings_all(force=True)
    items = captured["items"]
    assert items[0]["mtime"] == 1700000000 and items[0]["sign"] == "签名 A"
    assert items[1]["sign"] == "", "缺失签名字段应为空串,不能是 None"
    # 脏数据不得打断整页解析:非数值 mtime 归 0,空/零签名归空串
    assert items[2]["mtime"] == 0 and items[2]["sign"] == ""


def test_followings_response_includes_local_ups(client, monkeypatch):
    """关注列表响应带 local_ups(自动下载清单详情),供合并视图渲染。"""
    import app as app_module
    monkeypatch.setattr(app_module.bapi, "fetch_followings_all",
                        lambda **kw: {"items": [{"mid": 1, "uname": "A",
                                                 "face": "http://x/a.jpg"}],
                                      "total": 1})
    monkeypatch.setattr(app_module.up_list, "list_ups",
                        lambda: [{"mid": 2, "uname": "B", "face": "https://x/b.jpg",
                                  "quality": "1080P", "added_at": 1700000000},
                                 {"mid": 1, "uname": "A", "face": "http://x/a.jpg",
                                  "quality": ""}])
    monkeypatch.setattr(app_module.up_list, "get_last_seen_all",
                        lambda: {"2": {"ts": 1793000000}})
    r = client.get("/api/followings")
    body = r.get_json()
    assert body["ok"] is True
    local = {u["mid"]: u for u in body["local_ups"]}
    assert set(local) == {1, 2}
    assert local[2]["quality"] == "1080P"
    assert local[2]["face"].startswith("https://")
    # 卡片的时间行靠这两个字段:加入清单时间与最近投稿时间
    assert local[2]["added_at"] == 1700000000
    assert local[2]["last_pub_at"] == 1793000000
    assert local[1]["added_at"] == 0, "老记录没有 added_at 时按 0 兜底"
    assert local[1]["last_pub_at"] == 0
    assert "local_mids" not in body, "旧字段应被 local_ups 取代"


# ---------- 取关交互与操作条位置 ----------







# ---------- 合集/收藏夹自动下载订阅 ----------

def test_collection_add_baselines_existing_items(client, monkeypatch):
    """订阅合集时以当前全部条目为基线,之后只下新增的(不能把历史全下一遍)。"""
    import app as app_module
    captured = {}

    def fake_fetch(cid, **kw):
        captured["cid"] = cid
        return [{"bvid": "BV1", "title": "旧1", "url": "https://www.bilibili.com/video/BV1"},
                {"bvid": "BV2", "title": "旧2", "url": "https://www.bilibili.com/video/BV2"}]

    monkeypatch.setattr(app_module.bapi, "fetch_season_content", fake_fetch)
    monkeypatch.setattr(app_module.up_list, "add_collection",
                        lambda kind, cid, **kw: (captured.update(kw) or
                                                 {"kind": kind, "id": cid,
                                                  "quality": kw.get("quality", "")}))
    r = client.post("/api/collection/add",
                    json={"kind": "season", "id": 123, "title": "合集",
                          "quality": "1080P"})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is True
    assert body["baseline_count"] == 2, "基线应包含现有 2 条"
    assert captured["seen_bvids"] == ["BV1", "BV2"]
    assert captured["quality"] == "1080P"


def test_collection_add_fails_when_baseline_unreadable(client, monkeypatch):
    """读不到基线时明确失败:没有基线的订阅会把整个合集一次性下完。"""
    import app as app_module

    def boom(cid, **kw):
        raise RuntimeError("接口失败")

    monkeypatch.setattr(app_module.bapi, "fetch_fav_content", boom)
    r = client.post("/api/collection/add", json={"kind": "fav", "id": 456})
    assert r.status_code >= 400
    assert "未建立订阅" in (r.get_json() or {}).get("error", "")


def test_collection_routes_validate_kind(client):
    """kind 只接受 season/fav。"""
    r = client.post("/api/collection/add", json={"kind": "up", "id": 1})
    assert r.status_code == 400
    r = client.post("/api/collection/remove", json={"kind": "season"})
    assert r.status_code == 400


def test_up_list_returns_collections_without_seen_payload(client, monkeypatch):
    """订阅列表下发合集信息,但不下发可能几百条的 seen_bvids。"""
    import app as app_module
    monkeypatch.setattr(app_module.up_list, "list_ups", lambda: [])
    monkeypatch.setattr(app_module.up_list, "list_collections", lambda: [
        {"kind": "season", "id": 1, "title": "合集", "quality": "",
         "seen_bvids": ["BV1", "BV2", "BV3"]}])
    body = client.get("/api/up-list").get_json()
    assert body["collections"][0]["seen_count"] == 3
    assert "seen_bvids" not in body["collections"][0]




# ---------- 前端模块图完整性(防「测试全绿但页面白屏」) ----------









































# ---------- 复查补充:跨页状态与元素 id 一致性 ----------









# ---------- 复查第三轮:交互与错误处理 ----------



















def test_collection_baseline_over_limit_fails_loudly():
    """基线超限必须明确失败,不能静默截断。

    回归:add_collection 曾静默截断到上限,被裁掉的旧条目在后续检查里会被
    当成新增重复下载;而轮询侧同样超限是报错的,两侧行为不一致。
    """
    import up_list
    import pytest as _pytest
    with _pytest.raises(up_list.UpListCapacityError):
        up_list.add_collection(
            "fav", 42,
            seen_bvids=[f"BV{i}" for i in range(up_list.COLLECTION_SEEN_MAX + 1)])


def test_collection_reset_seen_route(client, monkeypatch):
    """合集基线可重置(超限或想重新对齐时用)。"""
    import app as app_module
    monkeypatch.setattr(app_module.up_list, "reset_collection_seen",
                        lambda kind, cid: True)
    r = client.post("/api/collection/reset-seen",
                    json={"kind": "season", "id": 123})
    assert r.status_code == 200 and r.get_json()["ok"] is True


# ---------- 2026-11-11 第三轮复查:显示层、反馈通道与数据口径 ----------



















def test_duration_seconds_parses_bilibili_length_string():
    """时长归一:数值 duration 优先,只有 length 时间串时解析它。

    回归:关注动态走 space 投稿 vlist,条目只有 length("MM:SS"),_video_item 只读
    duration → 整页没有时长角标(首页有、关注动态全没有)。
    """
    import bilibili_api as bapi
    assert bapi._duration_seconds({"duration": 300}) == 300
    assert bapi._duration_seconds({"duration": "300"}) == 300
    assert bapi._duration_seconds({"length": "12:34"}) == 754
    assert bapi._duration_seconds({"length": "1:02:03"}) == 3723
    assert bapi._duration_seconds({"length": 300}) == 300
    assert bapi._duration_seconds({"length": ""}) == 0
    assert bapi._duration_seconds({}) == 0
    assert "_duration_seconds(it)" in __import__("inspect").getsource(bapi._video_item), \
        "_video_item 的时长必须走统一归一"


# ---------- 本轮走查修复(2026-11-01):force 参数 / 二维码容量 / 空基线 / 401 ----------

def test_followings_accepts_force_1(client, monkeypatch):
    """订阅页刷新按钮发 ?force=1:_boolean 必须认 1/0,不能 400。

    回归:_boolean 只认 true/false,前端 force=1 直接 400 invalid_field,
    强制刷新失效且用户只看到「force 必须是 true 或 false」。
    """
    import app as app_module
    monkeypatch.setattr(app_module.bapi, "fetch_followings_all",
                        lambda **kw: {"items": [], "total": 0})
    r = client.get("/api/followings?force=1")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert client.get("/api/followings?force=0").status_code == 200


def test_qrcode_image_rejects_oversized_url(client):
    """合法护照域名但超出二维码编码容量:必须 400,不能落成 500。

    qrcode 库对超长输入抛 ValueError,此前未被接住,走 api_errors 兜底
    变成 internal_error + 异常日志。
    """
    long_url = "https://passport.bilibili.com/" + "a" * 3000
    r = client.get("/api/login/qrcode-image?url=" + long_url)
    assert r.status_code == 400
    assert r.get_json()["code"] == "invalid_url"


def test_collection_add_rejects_empty_baseline(client, monkeypatch):
    """订阅当时为空的合集必须拒绝:空基线会让之后新增的条目被当基线吞掉,
    追更静默失效且用户没有任何自救路径。"""
    import app as app_module
    monkeypatch.setattr(app_module.bapi, "fetch_season_content",
                        lambda cid, **kw: [])
    r = client.post("/api/collection/add",
                    json={"kind": "season", "id": 123, "title": "空合集"})
    body = r.get_json()
    assert r.status_code == 400 and body["code"] == "empty_collection"
    assert "未建立订阅" in body["error"] or "无法建立基线" in body["error"]


def test_not_logged_in_maps_to_401(client, monkeypatch):
    """未登录是预期态:401 auth_required,不是 500 internal_error。

    此前 RuntimeError("未登录…") 落进兜底 except Exception,前端提示
    「服务器处理失败,请查看应用日志」,离「请先登录」差很远。
    """
    import app as app_module

    def boom(**kw):
        raise app_module.bapi.NotLoggedInError("未登录,无法获取关注列表")

    monkeypatch.setattr(app_module.bapi, "fetch_followings_all", boom)
    r = client.get("/api/followings")
    assert r.status_code == 401
    body = r.get_json()
    assert body["code"] == "auth_required"
    assert "未登录" in body["error"]


# ---------- 上游/解析失败的统一翻译(2026-12-07 复盘) ----------

def _stub_parse(monkeypatch, boom):
    import app as app_module
    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(app_module.downloader, "parse_video", boom)


def test_upstream_error_maps_to_502_with_original_text(client, monkeypatch,
                                                        caplog):
    """上游/解析侧的预期失败:502 + 原文,不是 500 + traceback。

    此前 bilibili_api / parsing 抛裸 RuntimeError,落进兜底 except Exception:
    前端只能显示「服务器处理失败,请查看应用日志」,B 站的原话(「对方把你
    拉黑了」/「稿件已失效」)丢了,日志里还多一段堆栈。
    """
    import logging
    import request_governor

    def blocked(url, context=None):
        raise request_governor.UpstreamError("对方把你拉黑了")

    _stub_parse(monkeypatch, blocked)
    with caplog.at_level(logging.INFO):
        r = client.post("/api/parse", json={
            "url": "https://www.bilibili.com/video/BV1blocked7x"})
    assert r.status_code == 502
    body = r.get_json()
    assert body["code"] == "upstream_error"
    assert "拉黑" in body["error"]
    assert not any(rec.exc_info for rec in caplog.records), \
        "预期失败只记 warning,不该带堆栈"


def test_upstream_error_message_is_capped(client, monkeypatch):
    """原文回显但截到 300 字:上游偶发回整页 HTML 时不把它整段塞进错误体。"""
    import request_governor

    def huge(url, context=None):
        raise request_governor.UpstreamError("x" * 5000)

    _stub_parse(monkeypatch, huge)
    body = client.post("/api/parse", json={
        "url": "https://www.bilibili.com/video/BV1hugeTst1x"}).get_json()
    assert body["code"] == "upstream_error"
    assert len(body["error"]) == 300


def test_unexpected_runtime_error_stays_500(client, monkeypatch, caplog):
    """只翻译 UpstreamError:别的 RuntimeError 仍是 500 + 异常日志——
    把裸 RuntimeError 一律改映射会把真正的服务端故障伪装成上游问题。"""
    import logging

    def bug(url, context=None):
        raise RuntimeError("Unexpected")

    _stub_parse(monkeypatch, bug)
    with caplog.at_level(logging.INFO):
        r = client.post("/api/parse", json={
            "url": "https://www.bilibili.com/video/BV1bugTst01x"})
    assert r.status_code == 500
    assert r.get_json()["code"] == "internal_error"
    assert any(rec.exc_info for rec in caplog.records), "未知异常必须留堆栈"


def test_search_rate_limit_keeps_retry_after_header(client, monkeypatch):
    """搜索被风控:统一出口回 429 + Retry-After(前端分批退避靠它)。

    此前路由本地 except UpstreamRateLimitError 回的 JSON 不带 Retry-After,
    同一类失败在搜索和其它路由上表现不一致(2026-12-07 审查)。
    """
    import bilibili_api as bapi
    import app as app_module

    def limited(q, page=1, **kw):
        raise bapi.UpstreamRateLimitError("搜索过于频繁", retry_after=7.0)

    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(bapi, "search_videos", limited)
    r = client.get("/api/search?type=video&q=x")
    assert r.status_code == 429
    assert r.get_json()["code"] == "upstream_rate_limited"
    assert r.headers["Retry-After"] == "7"


def test_search_plain_upstream_error_is_502_with_text(client, monkeypatch):
    import bilibili_api as bapi
    import app as app_module

    def blocked(q, page=1, **kw):
        raise bapi.UpstreamError("帖子聚合受限")

    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(bapi, "search_users", blocked)
    r = client.get("/api/search?type=user&q=x")
    assert r.status_code == 502
    assert r.get_json()["code"] == "upstream_error"
    assert "帖子聚合受限" in r.get_json()["error"]


def test_relation_status_auth_switch_is_409_not_502(client, monkeypatch):
    """查询途中切换账号:409 auth_context_changed,不折叠成「暂时查不到」。"""
    import bilibili_api as bapi
    import bilibili_auth
    import app as app_module

    def switched(**kw):
        raise bilibili_auth.AuthContextChangedError("登录状态已变化，请重试")

    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(bapi, "fetch_followings_all", switched)
    r = client.get("/api/relation/status?mids=111")
    assert r.status_code == 409
    assert r.get_json()["code"] == "auth_context_changed"


def test_relation_status_other_failure_still_502(client, monkeypatch):
    """普通失败仍是 relation_unavailable(原有语义不变)。"""
    import bilibili_api as bapi
    import app as app_module

    def down(**kw):
        raise ConnectionError("ECONNRESET")

    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(bapi, "fetch_followings_all", down)
    r = client.get("/api/relation/status?mids=111")
    assert r.status_code == 502
    assert r.get_json()["code"] == "relation_unavailable"


def test_batch_parse_auth_switch_fails_whole_batch(client, monkeypatch):
    """批量解析途中切换账号:整批 409。

    不能把剩余链接按失效上下文匿名解析完,还不告诉用户;也不能降级成一条
    「解析失败」条目继续跑(INV-AUTH-02)。
    """
    import bilibili_auth
    import app as app_module
    resolved = []

    def switched(url, context=None):
        resolved.append(url)
        raise bilibili_auth.AuthContextChangedError("登录状态已变化，请重试")

    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(app_module.downloader, "resolve_playlist", switched)
    r = client.post("/api/batch/parse", json={"urls": [
        "https://www.bilibili.com/video/BV1firstTst1x",
        "https://www.bilibili.com/video/BV1secondTstx"]})
    assert r.status_code == 409
    assert r.get_json()["code"] == "auth_context_changed"
    assert len(resolved) == 1, "账号已切换,剩余链接不得继续解析"


def test_batch_parse_plain_failure_still_becomes_failed_item(client, monkeypatch):
    """多链接路径:普通解析失败仍降级成一条「解析失败」条目(原有语义不变),
    只有账号切换/排队超时才整批失败。"""
    import app as app_module

    def broken(url, context=None):
        raise RuntimeError("稿件已失效")

    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(app_module.downloader, "resolve_playlist", broken)
    r = client.post("/api/batch/parse", json={"urls": [
        "https://www.bilibili.com/video/BV1goneTst1x",
        "https://www.bilibili.com/video/BV1secondTstx"]})
    assert r.status_code == 200
    items = r.get_json()["items"]
    assert len(items) == 2
    assert all("解析失败" in item["title"] for item in items)


# ---------- 本地播放器:点标题就地播放 ----------

def _add_play_task(tmp_path, monkeypatch, *, suffix=".mp4", page=1,
                   bvid="BV1xx411c7mD", task_id="play-1"):
    """在沙盒下载根里放一个已完成任务,返回媒体文件路径。"""
    import config
    import taskstore
    monkeypatch.setattr(config, "DOWNLOAD_DIR", tmp_path)
    media = tmp_path / f"本地视频{page}{suffix}"
    media.write_bytes(b"0123456789")
    taskstore._tasks[task_id] = {
        "task_id": task_id, "status": "done", "title": "本地视频",
        "url": f"https://www.bilibili.com/video/{bvid}", "page": page,
        "actual_filename": str(media), "downloaded_bytes": 10,
    }
    return media


def test_play_resolve_points_at_stream_for_downloaded_url(client, tmp_path, monkeypatch):
    """/api/play/resolve 按 (BV, 分P) 找到本地产物,并给出流地址。"""
    _add_play_task(tmp_path, monkeypatch)
    r = client.get("/api/play/resolve?url=https://www.bilibili.com/video/BV1xx411c7mD")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["stream"] == "/api/stream/play-1"
    assert body["task_id"] == "play-1"
    assert body["browser_playable"] is True


def test_play_resolve_is_not_downloaded_for_other_page(client, tmp_path, monkeypatch):
    """合集里只下了 P1 时,P2 不能被当成「已有本地文件」。"""
    _add_play_task(tmp_path, monkeypatch, page=1)
    r = client.get("/api/play/resolve?url=https://www.bilibili.com/video/BV1xx411c7mD?p=2")
    assert r.status_code == 404
    assert r.get_json()["code"] == "not_downloaded"


def test_stream_serves_range_for_seeking(client, tmp_path, monkeypatch):
    """播放流必须支持 Range/206,否则大文件拖不动进度条。"""
    _add_play_task(tmp_path, monkeypatch)
    r = client.get("/api/stream/play-1", headers={"Range": "bytes=2-5"})
    assert r.status_code == 206
    assert r.data == b"2345"
    assert r.headers["Accept-Ranges"] == "bytes"


def test_stream_404s_when_file_gone(client, tmp_path, monkeypatch):
    media = _add_play_task(tmp_path, monkeypatch)
    media.unlink()
    r = client.get("/api/stream/play-1")
    assert r.status_code == 404
    assert r.get_json()["code"] == "media_not_found"













# ---------- 在线播放:登录态直链 ----------

def test_online_qualities_requires_bilibili_url(client):
    """只接受 B 站链接:这个接口会代发请求,不能让别处借它当任意代理。"""
    r = client.get("/api/online/qualities?url=https://example.com/video/1")
    assert r.status_code == 400
    assert r.get_json()["code"] == "invalid_field"


def test_online_qualities_returns_tokens_not_urls(client, monkeypatch):
    """前端只该拿到 token,拿不到也构造不出 CDN 地址。"""
    import online

    def fake_resolve(url):
        return {"ok": True, "duration": 60, "title": "示例",
                "qualities": [{"label": "1080P", "height": 1080, "token": "tok-hd"}],
                "audio": "tok-audio"}

    monkeypatch.setattr(online, "resolve", fake_resolve)
    r = client.get("/api/online/qualities?url=https://www.bilibili.com/video/BV1xx411c7mD")
    assert r.status_code == 200
    body = r.get_json()
    assert body["qualities"][0]["token"] == "tok-hd"
    assert "bilivideo" not in r.get_data(as_text=True), "响应里不能出现真实 CDN 地址"


def test_online_stream_forwards_range_and_referer(client, monkeypatch):
    """代理必须把 Range 透传上去,并固定补 Referer(缺了视频轨 403)。"""
    import online

    seen = {}

    class FakeUpstream:
        status_code = 206
        headers = {"Content-Type": "video/mp4", "Content-Range": "bytes 0-9/100",
                   "Content-Length": "10", "Accept-Ranges": "bytes"}

        def iter_content(self, chunk_size=1):
            yield b"0123456789"

        def close(self):
            seen["closed"] = True

    def fake_open(token, range_header):
        seen["token"] = token
        seen["range"] = range_header
        return FakeUpstream(), None

    monkeypatch.setattr(online, "open_upstream", fake_open)
    r = client.get("/online/stream/tok-hd", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206
    assert r.data == b"0123456789"
    assert seen["range"] == "bytes=0-9"
    assert r.headers["Content-Range"] == "bytes 0-9/100"
    assert r.headers["Accept-Ranges"] == "bytes"


def test_online_stream_expired_token_is_404(client, monkeypatch):
    import online

    monkeypatch.setattr(online, "open_upstream",
                        lambda token, range_header: (None, ("过期", "token_expired")))
    r = client.get("/online/stream/gone")
    assert r.status_code == 404
    assert r.get_json()["code"] == "token_expired"


def test_online_resolve_keeps_logged_in_qualities(monkeypatch):
    """登录态解析出来的档位要全保留,同高度只留码率最高的一条。"""
    import online

    formats = [
        {"format_id": "30280", "kind": "audio", "label": "音频", "tbr": 88},
        {"format_id": "30112", "kind": "video", "label": "1080P", "height": 1080, "tbr": 5512},
        {"format_id": "30080", "kind": "video", "label": "1080P", "height": 1080, "tbr": 3000},
        {"format_id": "30064", "kind": "video", "label": "720P", "height": 720, "tbr": 622},
    ]
    picked = online._pick_video_quality(formats)
    assert [(label, item["format_id"]) for label, item in picked] == [
        ("1080P", "30112"), ("720P", "30064")], \
        "同高度要留码率最高的那条,并按高度从高到低排"
    assert online._pick_audio(formats)["format_id"] == "30280"


def test_online_resolve_fast_path_direct_api(monkeypatch):
    """直连 view+playurl 快速路径:不跑 yt-dlp,产出与旧路径同构的 token payload。"""
    import json as _json

    import online
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: {
        "bvid": bvid, "cid": 111, "title": "示例视频", "duration": 120,
        "pages": [{"page": 1, "cid": 111, "duration": 120}],
    })
    monkeypatch.setattr(bapi, "fetch_playurl", lambda bvid, cid, *, context=None: {
        "accept_quality": [116, 112, 80, 64, 32, 16],
        "dash": {
            "video": [
                {"id": 80, "height": 1080, "bandwidth": 2000000,
                 "baseUrl": "https://upos-cd.bilivideo.com/v80.m4s"},
                {"id": 116, "height": 1080, "bandwidth": 3000000,
                 "baseUrl": "https://upos-cd.bilivideo.com/v116.m4s"},
                {"id": 112, "height": 1080, "bandwidth": 2500000,
                 "baseUrl": "https://upos-cd.bilivideo.com/v112.m4s"},
                {"id": 64, "height": 720, "bandwidth": 800000,
                 "baseUrl": "https://upos-cd.bilivideo.com/v64.m4s"},
            ],
            "audio": [
                {"id": 30216, "bandwidth": 64000, "baseUrl": "https://upos-cd.bilivideo.com/a16.m4s"},
                {"id": 30280, "bandwidth": 320000, "baseUrl": "https://upos-cd.bilivideo.com/a80.m4s"},
            ],
        },
    })

    def no_ytdlp(url):
        raise AssertionError("快速路径命中时不得回落 yt-dlp")

    monkeypatch.setattr(parsing, "parse_video_with_info", no_ytdlp)
    payload = online.resolve("https://www.bilibili.com/video/BV1fast1xTst")
    assert payload["ok"] is True
    assert payload["title"] == "示例视频"
    assert payload["duration"] == 120
    assert [q["label"] for q in payload["qualities"]] == ["1080P60", "1080P", "720P"], \
        "116 独立成 1080P60 档;112/80 同高度只留码率最高的 112;按高度降序"
    assert payload["audio"]
    assert "upos-cd" not in _json.dumps(payload), "token 化后不得泄漏 CDN 地址"


def test_online_resolve_falls_back_to_ytdlp_when_api_unavailable(monkeypatch):
    """view/playurl 失败(番剧/风控/未登录)时回落 yt-dlp,行为与旧版一致。"""
    import online
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid: None)

    summary = {"title": "yt-dlp 解析", "duration": 60, "formats": [
        {"kind": "video", "label": "720P", "format_id": "30064",
         "height": 720, "tbr": 600},
        {"kind": "audio", "label": "音频", "format_id": "30216", "tbr": 60},
    ]}
    info = {"duration": 60, "formats": [
        {"format_id": "30064", "url": "https://upos-fb.bilivideo.com/v64.m4s", "height": 720,
         "http_headers": {"Referer": "https://www.bilibili.com"}},
        {"format_id": "30216", "url": "https://upos-fb.bilivideo.com/a16.m4s", "http_headers": {}},
    ]}
    monkeypatch.setattr(parsing, "parse_video_with_info", lambda url: (summary, info))
    payload = online.resolve("https://www.bilibili.com/video/BV1fbck1xTst")
    assert [q["label"] for q in payload["qualities"]] == ["720P"]
    assert payload["audio"]


def test_online_resolve_api_path_honors_page_param(monkeypatch):
    """多 P 链接按 ?p=N 取对应分 P 的 cid 与时长。"""
    import online
    import bilibili_api as bapi
    import parsing

    picked = {}
    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: {
        "bvid": bvid, "cid": 1, "title": "多P", "duration": 300,
        "pages": [
            {"page": 1, "cid": 11, "duration": 100},
            {"page": 2, "cid": 22, "duration": 200},
        ],
    })

    def fake_playurl(bvid, cid, *, context=None):
        picked["cid"] = cid
        return {"dash": {"video": [{"id": 80, "height": 1080, "bandwidth": 1,
                                    "baseUrl": "https://upos-pg.bilivideo.com/v.m4s"}],
                         "audio": []}}

    monkeypatch.setattr(bapi, "fetch_playurl", fake_playurl)
    monkeypatch.setattr(
        parsing, "parse_video_with_info",
        lambda url: (_ for _ in ()).throw(AssertionError("不应回落 yt-dlp")))
    payload = online.resolve("https://www.bilibili.com/video/BV1page2xTst?p=2")
    assert picked["cid"] == 22, "?p=2 必须取第 2 分 P 的 cid"
    assert payload["duration"] == 200


def test_online_resolve_cache_isolated_by_auth_context(monkeypatch):
    """在线解析缓存必须按认证上下文隔离,token 也要记录归属。

    回归:A 账号解析后切到 B(或登出),旧实现按 URL 命中缓存,B 在 TTL 内
    直接拿到 A 的档位与 token;旧 token 最长可续 105 分钟(2026-11-23 审查)。
    """
    import online

    ctx_a = {"authenticated": True, "source": "qr",
             "fingerprint": "a" * 64, "incarnation": "9" * 32, "generation": 1}
    ctx_b = {"authenticated": True, "source": "qr",
             "fingerprint": "b" * 64, "incarnation": "9" * 32, "generation": 2}

    current = {"ctx": ctx_a}
    monkeypatch.setattr(online, "_parse_cache", {})
    monkeypatch.setattr(online, "_tokens", {})
    monkeypatch.setattr(online.bilibili_auth, "get_auth_snapshot",
                        lambda: (dict(current["ctx"]), object()))
    monkeypatch.setattr(online.bilibili_auth, "get_auth_context",
                        lambda: dict(current["ctx"]))
    monkeypatch.setattr(online.bilibili_api, "_ensure_context_current",
                        lambda ctx: None)

    resolve_calls = []

    def fake_api(url):
        resolve_calls.append(url)
        return None

    monkeypatch.setattr(online, "_resolve_via_api", fake_api)

    def fake_ytdlp(url, context=None):
        return {"ok": True, "title": f"t{len(resolve_calls)}", "duration": 1,
                "qualities": [{"label": "720P", "height": 720, "token": "tk"}],
                "audio": ""}

    monkeypatch.setattr(online, "_resolve_via_ytdlp", fake_ytdlp)

    first = online.resolve("https://www.bilibili.com/video/BV1ctx1xTst")
    assert first["title"] == "t1"
    # 同账号第二次命中缓存,不再解析
    online.resolve("https://www.bilibili.com/video/BV1ctx1xTst")
    assert len(resolve_calls) == 1, "同账号同 URL 应命中缓存"

    # 切到账号 B:缓存键不同,必须重新解析
    current["ctx"] = ctx_b
    second = online.resolve("https://www.bilibili.com/video/BV1ctx1xTst")
    assert len(resolve_calls) == 2, "换账号后不得复用 A 的解析缓存"
    assert second["title"] == "t2"

    # _register 的 token 记录了归属上下文;切账号后 _cleanup 淘汰旧 token
    monkeypatch.setattr(online, "_resolve_via_ytdlp", fake_ytdlp)
    with online._lock:
        online._tokens["orphan"] = {"url": "u", "headers": {}, "created": 0,
                                    "expires": time.time() + 999,
                                    "context": online._context_key_of(ctx_a)}
    online._cleanup(time.time())
    assert "orphan" not in online._tokens, \
        "属于旧账号的 token 在切换后必须被淘汰"


# ---------- 在线播放加固(2026-11-23 用户报障:换网络出口后播不了) ----------

class _FakeUpstream:
    """open_upstream 用到的最小上游响应桩。"""

    def __init__(self, status=206):
        self.status_code = status
        self.headers = {"Content-Type": "video/mp4"}
        self.closed = False

    def close(self):
        self.closed = True


def _isolate_online_stores(monkeypatch):
    """token 表 / 解析缓存 / 重签缓存都用空表,不与其它用例串数据。"""
    import online

    monkeypatch.setattr(online, "_tokens", {})
    monkeypatch.setattr(online, "_parse_cache", {})
    monkeypatch.setattr(online, "_reissue_cache", {}, raising=False)


def _stub_cdn(monkeypatch, status_for_url):
    """按 URL 决定 CDN 回什么状态码;返回上游调用记录(URL 列表)。"""
    import online

    calls = []

    def fake_get(url, headers=None, stream=None, timeout=None):
        calls.append(url)
        return _FakeUpstream(status_for_url(url))

    monkeypatch.setattr(online.requests, "get", fake_get)
    return calls


def test_online_upstream_403_reissues_link_on_same_token(monkeypatch):
    """CDN 对旧直链回 403 时,按当前网络重新解析并把新直链换到同一个 token 上。

    回归(2026-11-23 用户报障「播放器没办法播放」):换网络出口后,解析缓存里的
    直链与取流出口 IP 对不上,每次取流都 403→502;前端断流自恢复再打解析接口,
    拿到的还是同一份缓存。现在取流撞 403 就重签一次:浏览器继续请求原 token URL,
    第二跳已经在用新直链,无感恢复。
    """
    import online

    source = "https://www.bilibili.com/video/BV1reissue1xT"
    old_url = "https://upos-old.bilivideo.com/v.m4s?e=old"
    new_url = "https://upos-new.bilivideo.com/v.m4s?e=new"
    _isolate_online_stores(monkeypatch)
    token = online._register(old_url, {}, source=source,
                             track={"kind": "video", "label": "1080P"})
    resolved = []

    def fake_resolve_uncached(url):
        resolved.append(url)
        fresh = online._register(new_url, {}, source=url,
                                 track={"kind": "video", "label": "1080P"})
        return {"ok": True, "title": "fresh", "duration": 1,
                "qualities": [{"label": "1080P", "height": 1080, "token": fresh}],
                "audio": ""}

    monkeypatch.setattr(online, "_resolve_uncached", fake_resolve_uncached)
    calls = _stub_cdn(monkeypatch, lambda url: 403 if url == old_url else 206)

    upstream, error = online.open_upstream(token, "bytes=0-1023")

    assert error is None, "重签后必须拿到上游响应"
    assert upstream.status_code == 206
    assert resolved == [source], "撞 403 必须按原视频链接重新解析一次"
    assert calls == [old_url, new_url], "恰好两跳:旧直链被拒,新直链成功"
    assert online.lookup(token)["url"] == new_url, "同一个 token 必须已指向新直链"


def test_online_upstream_403_without_matching_track_gives_up(monkeypatch):
    """重新解析后找不到同一档位时不乱换(换档会让 Range 对不上字节),照旧回 502。"""
    import online

    source = "https://www.bilibili.com/video/BV1nomatch1xT"
    old_url = "https://upos-old.bilivideo.com/v.m4s"
    _isolate_online_stores(monkeypatch)
    token = online._register(old_url, {}, source=source,
                             track={"kind": "video", "label": "1080P"})
    other = online._register("https://upos-other.bilivideo.com/720.m4s", {},
                             source=source, track={"kind": "video", "label": "720P"})
    monkeypatch.setattr(online, "_resolve_uncached", lambda url: {
        "ok": True, "qualities": [{"label": "720P", "height": 720, "token": other}],
        "audio": ""})
    calls = _stub_cdn(monkeypatch, lambda url: 403)

    upstream, error = online.open_upstream(token, None)

    assert upstream is None
    assert error == ("上游拒绝了这个播放地址", "upstream_rejected")
    assert calls == [old_url], "没有可换的直链就不再发第二跳"
    assert online.lookup(token)["url"] == old_url, "token 不得指向别的档位"


def test_online_upstream_403_after_reissue_stops_at_one_retry(monkeypatch):
    """重签后的新直链仍被拒就如实回 502,不无限重签。"""
    import online

    source = "https://www.bilibili.com/video/BV1retry1xTst"
    old_url = "https://upos-old.bilivideo.com/v.m4s"
    new_url = "https://upos-new.bilivideo.com/v.m4s"
    _isolate_online_stores(monkeypatch)
    token = online._register(old_url, {}, source=source,
                             track={"kind": "video", "label": "1080P"})
    resolved = []

    def fake_resolve_uncached(url):
        resolved.append(url)
        fresh = online._register(new_url, {}, source=url,
                                 track={"kind": "video", "label": "1080P"})
        return {"ok": True, "qualities": [{"label": "1080P", "height": 1080,
                                           "token": fresh}], "audio": ""}

    monkeypatch.setattr(online, "_resolve_uncached", fake_resolve_uncached)
    calls = _stub_cdn(monkeypatch, lambda url: 403)

    upstream, error = online.open_upstream(token, None)

    assert upstream is None
    assert error == ("上游拒绝了这个播放地址", "upstream_rejected")
    assert calls == [old_url, new_url], "只重试一跳"
    assert len(resolved) == 1, "只重新解析一次"


def test_online_upstream_403_reissues_video_and_audio_with_one_resolve(monkeypatch):
    """同一视频的音视频两轨同时撞 403 只重新解析一次(每次解析都是上游请求)。"""
    import online

    source = "https://www.bilibili.com/video/BV1bothtrk1xT"
    old_v = "https://upos-old.bilivideo.com/v.m4s"
    old_a = "https://upos-old.bilivideo.com/a.m4s"
    new_v = "https://upos-new.bilivideo.com/v.m4s"
    new_a = "https://upos-new.bilivideo.com/a.m4s"
    _isolate_online_stores(monkeypatch)
    v_tok = online._register(old_v, {}, source=source,
                             track={"kind": "video", "label": "1080P"})
    a_tok = online._register(old_a, {}, source=source, track={"kind": "audio"})
    resolved = []

    def fake_resolve_uncached(url):
        resolved.append(url)
        fresh_v = online._register(new_v, {}, source=url,
                                   track={"kind": "video", "label": "1080P"})
        fresh_a = online._register(new_a, {}, source=url, track={"kind": "audio"})
        return {"ok": True, "qualities": [{"label": "1080P", "height": 1080,
                                           "token": fresh_v}], "audio": fresh_a}

    monkeypatch.setattr(online, "_resolve_uncached", fake_resolve_uncached)
    rejected = {old_v, old_a}
    calls = _stub_cdn(monkeypatch, lambda url: 403 if url in rejected else 206)

    v_up, v_err = online.open_upstream(v_tok, None)
    a_up, a_err = online.open_upstream(a_tok, None)

    assert v_err is None and a_err is None
    assert len(resolved) == 1, "两轨共用一次重新解析"
    assert online.lookup(v_tok)["url"] == new_v
    assert online.lookup(a_tok)["url"] == new_a
    assert calls == [old_v, new_v, old_a, new_a]


# ---------- 备用直链回落(2026-12-07:坏 CDN 节点只能干等 10 分钟缓存过期) ----------

_PCDN_PRIMARY = "https://xy211x154x245x82xy.mcdn.bilivideo.cn/v.m4s?e=p"
_MIRROR_BACKUP = "https://upos-sz-mirrorcos.bilivideo.com/v.m4s?e=p"


def _ssl_eof():
    import online

    return online.requests.exceptions.ConnectionError(
        "Max retries exceeded with url: /v.m4s?e=p (Caused by SSLError("
        "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')))")


def test_online_upstream_transport_failure_switches_to_backup_url(monkeypatch):
    """主直链所在节点连不上(SSL EOF / 超时)时切到备用直链,并把切换粘住。

    回归(2026-12-03 日志):同一个 PCDN 节点 107 秒内 SSL EOF 12 次——旧实现
    只在 403 时重签,传输层失败原样回 502,10 分钟解析缓存继续下发坏节点。
    playurl 每条轨都带 2 条备用直链(别的 CDN 主机上的同一份文件)。
    """
    import online

    _isolate_online_stores(monkeypatch)
    token = online._register(_PCDN_PRIMARY, {}, source="https://www.bilibili.com/video/BV1backup1xT",
                             track={"kind": "video", "label": "1080P"},
                             backups=[_MIRROR_BACKUP])
    calls = []

    def flaky_get(url, headers=None, stream=None, timeout=None):
        calls.append(url)
        if url == _PCDN_PRIMARY:
            raise _ssl_eof()
        return _FakeUpstream(206)

    monkeypatch.setattr(online.requests, "get", flaky_get)

    upstream, error = online.open_upstream(token, "bytes=0-1023")

    assert error is None and upstream.status_code == 206
    assert calls == [_PCDN_PRIMARY, _MIRROR_BACKUP], "主直链连不上就试备用直链"
    assert online.lookup(token)["url"] == _MIRROR_BACKUP, "切换必须粘住:token 改指好用的直链"

    calls.clear()
    online.open_upstream(token, "bytes=1024-2048")
    assert calls == [_MIRROR_BACKUP], "之后的 Range 请求不再先撞坏节点"


def test_online_upstream_node_error_status_also_rotates(monkeypatch):
    """节点回 5xx / 404 同样算节点级失败:换备用直链,而不是直接 502。"""
    import online

    _isolate_online_stores(monkeypatch)
    token = online._register(_PCDN_PRIMARY, {}, backups=[_MIRROR_BACKUP])
    calls = _stub_cdn(monkeypatch, lambda url: 503 if url == _PCDN_PRIMARY else 206)

    upstream, error = online.open_upstream(token, None)

    assert error is None and upstream.status_code == 206
    assert calls == [_PCDN_PRIMARY, _MIRROR_BACKUP]


def test_online_upstream_gives_up_when_every_backup_is_down(monkeypatch):
    """主直链与备用直链全都连不上:如实回 502,不改乱 token 的直链表。"""
    import online

    _isolate_online_stores(monkeypatch)
    token = online._register(_PCDN_PRIMARY, {}, backups=[_MIRROR_BACKUP])
    calls = []

    def all_down(url, headers=None, stream=None, timeout=None):
        calls.append(url)
        raise _ssl_eof()

    monkeypatch.setattr(online.requests, "get", all_down)

    upstream, error = online.open_upstream(token, None)

    assert upstream is None
    assert error == ("上游请求失败", "upstream_error")
    assert calls == [_PCDN_PRIMARY, _MIRROR_BACKUP], "每条候选只试一次"
    assert online.lookup(token)["url"] == _PCDN_PRIMARY, "全部失败时不粘:网络问题不该改乱直链表"


def test_online_upstream_403_reissues_instead_of_rotating_backups(monkeypatch):
    """403 是签名被拒:全部主机共用同一份签名,换主机没用,直接走重签。"""
    import online

    source = "https://www.bilibili.com/video/BV1backup2xT"
    fresh_url = "https://upos-new.bilivideo.com/v.m4s"
    _isolate_online_stores(monkeypatch)
    token = online._register(_PCDN_PRIMARY, {}, source=source,
                             track={"kind": "video", "label": "1080P"},
                             backups=[_MIRROR_BACKUP])
    fresh = online._register(fresh_url, {}, source=source,
                             track={"kind": "video", "label": "1080P"},
                             backups=["https://upos-new2.bilivideo.com/v.m4s"])
    monkeypatch.setattr(online, "_resolve_uncached", lambda url: {
        "ok": True, "qualities": [{"label": "1080P", "height": 1080, "token": fresh}],
        "audio": ""})
    calls = _stub_cdn(monkeypatch, lambda url: 403 if url != fresh_url else 206)

    upstream, error = online.open_upstream(token, None)

    assert error is None and upstream.status_code == 206
    assert calls == [_PCDN_PRIMARY, fresh_url], "403 不逐条试备用主机,重签后只多一跳"
    entry = online.lookup(token)
    assert entry["url"] == fresh_url
    assert entry["backups"] == ("https://upos-new2.bilivideo.com/v.m4s",), "重签后备用直链同步换新"


def test_online_backups_outside_whitelist_are_dropped(monkeypatch):
    """备用直链逐条过回源白名单:不能借「备用」把代理变成任意 URL 读回。"""
    import online

    _isolate_online_stores(monkeypatch)
    primary = "https://upos-sz-upos.bilivideo.com/v.m4s"
    token = online._register(primary, {}, backups=[
        "https://evil.com/v.m4s",                         # 白名单外
        "https://bilibili.com.evil.com/v.m4s",            # 后缀伪装
        primary,                                          # 与主直链重复
        _MIRROR_BACKUP, _MIRROR_BACKUP,                   # 重复
        "", None, 42,
    ])

    assert online.lookup(token)["backups"] == (_MIRROR_BACKUP,)


def test_online_resolve_registers_backup_urls_from_playurl(monkeypatch):
    """直连解析把 playurl 每条轨的备用直链(两种键名)一并登记。"""
    import online

    video_backup = "https://upos-sz-mirroralib.bilivideo.com/v.m4s"
    audio_primary = "https://upos-sz-estgcos.bilivideo.com/a.m4s"
    audio_backup = "https://upos-sz-mirrorcos.bilivideo.com/a.m4s"
    _isolate_online_stores(monkeypatch)
    monkeypatch.setattr(online.bilibili_api, "fetch_video_view",
                        lambda bvid, context=None: {"title": "t", "duration": 1, "cid": 7,
                                                    "pages": [{"cid": 7, "duration": 1}]})
    monkeypatch.setattr(online.bilibili_api, "fetch_playurl", lambda bvid, cid, *, context=None: {
        "dash": {"video": [{"id": 80, "height": 1080, "bandwidth": 1,
                            "baseUrl": "https://upos-sz-estgoss.bilivideo.com/v.m4s",
                            "backupUrl": [video_backup], "backup_url": [video_backup]}],
                 "audio": [{"bandwidth": 1, "base_url": audio_primary,
                            "backup_url": [audio_backup]}]}})

    payload = online._resolve_via_api_with_context(
        "https://www.bilibili.com/video/BV1backup3xT", None)

    assert payload["ok"] is True
    assert online.lookup(payload["qualities"][0]["token"])["backups"] == (video_backup,)
    assert online.lookup(payload["audio"])["backups"] == (audio_backup,)


def test_online_purge_reads_auth_context_before_taking_lock(monkeypatch):
    """清理时先在锁外读认证上下文:_lock 里不能等 bilibili_auth 的会话锁。

    浏览器来源下 cookie jar 每 300 秒重建一次(解密浏览器 Cookie 约 2 秒,
    期间会话锁被占);旧写法在 with _lock 里读上下文,取流热路径上每个
    Range 请求的 lookup() 都跟着卡(2026-12-07 实测阻塞 1 秒)。
    """
    import online

    events = []
    real_lock = online._lock

    class _TracingLock:
        def __enter__(self):
            events.append("lock")
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    monkeypatch.setattr(online, "_lock", _TracingLock())

    def slow_auth_context():
        events.append("auth")
        assert "lock" not in events or events.index("auth") < events.index("lock"), (
            "读认证上下文时不得持有 _lock")
        return {}

    monkeypatch.setattr(online.bilibili_auth, "get_auth_context", slow_auth_context)

    online._purge_stale(time.time())

    assert events[:2] == ["auth", "lock"]


def test_online_resolve_uncached_skips_stale_cache_and_refreshes_it(monkeypatch):
    """重签必须绕过 10 分钟解析缓存(缓存里就是作废的旧直链),并把缓存换成新结果:
    前端断流自恢复再打解析接口时才拿得到新直链。"""
    import online
    import bilibili_auth

    source = "https://www.bilibili.com/video/BV1uncached1xT"
    ctx = {"authenticated": True, "source": "qr", "fingerprint": "a" * 64,
           "incarnation": "9" * 32, "generation": 1}
    _isolate_online_stores(monkeypatch)
    stale = {"ok": True, "qualities": [{"label": "1080P", "token": "stale"}],
             "audio": ""}
    online._parse_cache[(online._context_key_of(ctx), source)] = {
        "payload": stale, "expires": time.time() + 999}
    monkeypatch.setattr(bilibili_auth, "get_auth_snapshot",
                        lambda: (dict(ctx), object()))
    seen = []

    def fake_api(url):
        seen.append(url)
        return {"ok": True, "title": "fresh",
                "qualities": [{"label": "1080P", "token": "fresh"}], "audio": ""}

    monkeypatch.setattr(online, "_resolve_via_api", fake_api)

    payload = online._resolve_uncached(source)

    assert seen == [source], "重签不得命中旧缓存"
    assert payload["qualities"][0]["token"] == "fresh"
    cached = online._parse_cache[(online._context_key_of(ctx), source)]
    assert cached["payload"]["qualities"][0]["token"] == "fresh", (
        "解析缓存必须同步换成新直链")


def test_online_upstream_failure_log_names_host_without_signed_query(monkeypatch, caplog):
    """上游失败日志要带 CDN 主机名(定位是哪族节点在拒),但不得把直链的签名与
    账号参数写进日志(日志随用户机器留存,不该落 mid/buvid)。"""
    import logging
    import online

    host = "upos-hz-mirrorakam.akamaized.net"
    signed = ("https://" + host + "/upgcxcode/v.m4s"
              "?e=ig8euxZM2rNc&oi=2260952409&mid=2974547&buvid=ABC-infoc")
    _isolate_online_stores(monkeypatch)
    token = online._register(signed, {})
    _stub_cdn(monkeypatch, lambda url: 403)

    with caplog.at_level(logging.WARNING, logger="bd.online"):
        online.open_upstream(token, None)

    assert host in caplog.text and "403" in caplog.text, "403 日志要写出主机名"
    assert ("mid=2974547" not in caplog.text and "buvid=" not in caplog.text
            and "e=ig8" not in caplog.text), "403 日志不得带直链查询串"

    caplog.clear()

    def boom(url, headers=None, stream=None, timeout=None):
        raise online.requests.exceptions.ConnectionError(
            "HTTPSConnectionPool(host='" + host + "', port=443): Max retries "
            "exceeded with url: /upgcxcode/v.m4s?e=ig8euxZM2rNc&oi=2260952409"
            "&mid=2974547&buvid=ABC-infoc (Caused by SSLError(SSLEOFError(8, "
            "'[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred'))")

    monkeypatch.setattr(online.requests, "get", boom)

    with caplog.at_level(logging.WARNING, logger="bd.online"):
        upstream, error = online.open_upstream(token, None)

    assert upstream is None
    assert error == ("上游请求失败", "upstream_error")
    assert host in caplog.text, "连接失败也要写出主机名"
    assert ("mid=2974547" not in caplog.text and "buvid=" not in caplog.text
            and "e=ig8" not in caplog.text), "连接失败日志不得带直链查询串"


def test_online_resolve_reports_unavailable_video_as_typed_error(monkeypatch):
    """已删除/地区限制的视频不再裸抛 RuntimeError(→500 + 整段 traceback),而是抛
    带明确含义的 VideoUnavailableError,由路由翻成友好提示。"""
    import online
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: None)

    def gone(url, context=None):
        raise RuntimeError(
            "解析失败:ERROR: [BiliBili] 1gone1xTst: This video may be deleted or "
            "geo-restricted. You might want to try a VPN or a proxy server "
            "(with --proxy)")

    monkeypatch.setattr(parsing, "parse_video_with_info", gone)
    with pytest.raises(online.VideoUnavailableError) as caught:
        online.resolve("https://www.bilibili.com/video/BV1gone1xTst")
    assert "地区" in str(caught.value), "提示要说清「失效或所在地区不可播放」"


def test_online_resolve_keeps_other_parse_errors_as_runtime_error(monkeypatch):
    """只归类「视频不可播」;网络/风控等其它解析失败仍按原样抛,不混为一谈。"""
    import online
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: None)

    def broken(url, context=None):
        raise RuntimeError("解析失败:ERROR: [BiliBili] 1broken1xTst: Unable to "
                           "download webpage")

    monkeypatch.setattr(parsing, "parse_video_with_info", broken)
    with pytest.raises(RuntimeError) as caught:
        online.resolve("https://www.bilibili.com/video/BV1broken1xTst")
    assert not isinstance(caught.value, online.VideoUnavailableError)


def test_online_resolve_reports_missing_video_as_typed_error(monkeypatch):
    """BV 号本身不存在(稿件被删后卡片还在列表里):yt-dlp 报的是提取器内部错误
    (caused by KeyError('bvid')),同属「视频不可播」,不得落成 500。"""
    import online
    import bilibili_api as bapi
    import parsing

    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: None)

    def missing(url, context=None):
        raise RuntimeError(
            "解析失败:ERROR: 1AAAAAAAAA: An extractor error has occurred. "
            "(caused by KeyError('bvid')); please report this issue on")

    monkeypatch.setattr(parsing, "parse_video_with_info", missing)
    with pytest.raises(online.VideoUnavailableError):
        online.resolve("https://www.bilibili.com/video/BV1AAAAAAAAA")


def test_online_qualities_unavailable_video_is_friendly_404(client, monkeypatch):
    """路由把「视频不可播」翻成 404 + video_unavailable,而不是 500 internal_error。"""
    import online

    def gone(url):
        raise online.VideoUnavailableError(
            "这个视频已失效,或在你当前网络所在的地区不可播放")

    monkeypatch.setattr(online, "resolve", gone)
    r = client.get("/api/online/qualities",
                   query_string={"url": "https://www.bilibili.com/video/BV1gone1xTst"})
    assert r.status_code == 404
    body = r.get_json()
    assert body["code"] == "video_unavailable"
    assert "地区" in body["error"]




def test_online_fast_path_token_survives_cdn_403_through_real_reissue(monkeypatch):
    """端到端(不打桩重签内部函数):直连快速路径签发的 token 被 CDN 拒绝后,
    走真实重签链路换到新直链;音轨复用同一份重签结果;解析缓存同步换新。"""
    import online
    import bilibili_api as bapi

    source = "https://www.bilibili.com/video/BV1e2e4031xTst"
    _isolate_online_stores(monkeypatch)
    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: {
        "bvid": bvid, "cid": 7, "title": "t", "duration": 10,
        "pages": [{"page": 1, "cid": 7, "duration": 10}]})
    playurl_calls = []

    def fake_playurl(bvid, cid, *, context=None):
        playurl_calls.append(cid)
        # 第一次解析给旧直链(已被 CDN 作废),重签给新直链
        host = "upos-old" if len(playurl_calls) == 1 else "upos-new"
        return {"dash": {
            "video": [
                {"id": 116, "height": 1080, "bandwidth": 3000000,
                 "baseUrl": "https://" + host + ".bilivideo.com/v116.m4s"},
                {"id": 80, "height": 1080, "bandwidth": 1000000,
                 "baseUrl": "https://" + host + ".bilivideo.com/v80.m4s"},
            ],
            "audio": [{"id": 30280, "bandwidth": 320000,
                       "baseUrl": "https://" + host + ".bilivideo.com/a.m4s"}]}}

    monkeypatch.setattr(bapi, "fetch_playurl", fake_playurl)
    _stub_cdn(monkeypatch, lambda url: 403 if "upos-old" in url else 206)

    payload = online.resolve(source)
    hd = payload["qualities"][0]
    assert hd["label"] == "1080P60"
    upstream, error = online.open_upstream(hd["token"], None)
    assert error is None and upstream.status_code == 206, "重签后应拿到新直链的响应"
    assert online.lookup(hd["token"])["url"] == "https://upos-new.bilivideo.com/v116.m4s", (
        "同一个 token 必须已指向重签出的同档位新直链")

    audio_up, audio_err = online.open_upstream(payload["audio"], None)
    assert audio_err is None
    assert online.lookup(payload["audio"])["url"] == "https://upos-new.bilivideo.com/a.m4s"
    assert len(playurl_calls) == 2, "首次解析一次 + 重签一次;音轨重签复用同一份结果"

    cached = next(iter(online._parse_cache.values()))["payload"]
    assert online.lookup(cached["qualities"][0]["token"])["url"].startswith(
        "https://upos-new."), "解析缓存必须同步换成新直链"




# ---------- 卡片封面布局 / 关注 / 滑条 ----------





def test_follow_chip_and_batch_status_endpoint(client, monkeypatch):
    """卡片要有「关注」按钮,状态由后端批量查(不逐个打 /x/relation)。"""
    lib_js = (_js_dir() / "lib.js").read_text(encoding="utf-8")
    assert 'class="vi-follow"' in lib_js, "元信息行要有关注按钮"
    assert "refreshFollowChips()" in lib_js, "渲染完要批量落关注状态"
    follow_js = (_js_dir() / "follow.js").read_text(encoding="utf-8")
    assert "/api/relation/status?mids=" in follow_js, "状态走批量接口"
    assert "/api/relation/modify" in follow_js, "点击走关注/取关写接口"
    assert "statusByMid" in follow_js, "同一UP 的状态要复用,别重复查"

    import bilibili_api as bapi
    # 批量关系接口已整体删除(2026-11-22 清理):生产唯一路径是关注列表本地匹配。
    assert not hasattr(bapi, "fetch_relation_statuses"), \
        "批量关系接口已删,不该回来(实测反复触发 412 全局冷却)"
    monkeypatch.setattr(bapi, "fetch_followings_all",
                        lambda **kw: {"items": [{"mid": 111}, {"mid": 333}], "total": 2})
    import app as app_module
    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    r = client.get("/api/relation/status?mids=111,222,333")
    assert r.status_code == 200
    body = r.get_json()
    assert body["statuses"] == {"111": True, "222": False, "333": True}


def test_relation_status_rejects_bad_mids(client):
    r = client.get("/api/relation/status?mids=abc,,")
    assert r.status_code == 400
    assert r.get_json()["code"] == "invalid_field"






def test_relation_status_uses_followings_cache(client, monkeypatch):
    """关注状态走关注列表缓存倒推。

    不用 /x/relation/relations 当主路径的原因写在 app.py 里:它对本会话反复 412,
    一 412 就触发全局冷却,连首页推荐与搜索一起停 10 分钟,代价大于收益。
    """
    import bilibili_api as bapi
    import app as app_module
    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(bapi, "fetch_followings_all",
                        lambda **kw: {"items": [{"mid": 111}, {"mid": 333}], "total": 2})
    # 批量关系接口已删除(2026-11-22):符号不存在即最强的「不再依赖」保证。
    assert not hasattr(bapi, "fetch_relation_statuses"), \
        "批量关系接口已删,不该回来(实测反复触发 412 全局冷却)"
    r = client.get("/api/relation/status?mids=111,222,333")
    assert r.status_code == 200
    body = r.get_json()
    assert body["source"] == "followings"
    assert body["statuses"] == {"111": True, "222": False, "333": True}


# ---------- 搜索栏:回车搜全站 ----------

def test_search_endpoint_validates_and_dispatches(client, monkeypatch):
    """搜索接口:只接受 video/user,并按类型分派。"""
    import bilibili_api as bapi
    import app as app_module
    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    monkeypatch.setattr(bapi, "search_videos",
                        lambda q, page=1, **kw: [{"bvid": "BV1xx411c7mD", "title": q}])
    monkeypatch.setattr(bapi, "search_users",
                        lambda q, page=1, **kw: [{"mid": 42, "uname": q}])

    r = client.get("/api/search?type=video&q=测试")
    assert r.status_code == 200 and r.get_json()["items"][0]["bvid"] == "BV1xx411c7mD"
    r = client.get("/api/search?type=user&q=测试")
    assert r.status_code == 200 and r.get_json()["items"][0]["mid"] == 42
    assert client.get("/api/search?type=album&q=x").status_code == 400
    assert client.get("/api/search?type=video&q=%20").status_code == 400










def test_search_result_cache_avoids_repeat_upstream_calls(monkeypatch):
    """同词同页的站内搜索在 TTL 内复用缓存,不再打上游(2026-11-17 性能)。

    搜索是 sensitive 接口:重复查询要再付 1.5s 接口间隔 + 一次上游请求,
    实测同词复查 1.6s(其中约 1.1s 在等间隔)。缓存只存上游明确成功的
    结果;换词/换页/换类型是不同 key,412/429 异常不进缓存。
    """
    import bilibili_api as bapi
    calls = []

    def _fake_get(url, **kwargs):
        calls.append(str((kwargs.get("params") or {}).get("keyword", "")))
        return _FakeResp({"code": 0, "data": {"result": [
            {"bvid": "BV1cacheTest1", "title": "标题", "author": "UP"}]}})

    monkeypatch.setattr(bapi, "_auth_session", lambda context=None: (None, object()))
    monkeypatch.setattr(bapi, "_get_wbi_ie", lambda context=None: _FakeWbiIE())
    monkeypatch.setattr(bapi, "_get", _fake_get)
    monkeypatch.setattr(bapi, "_SEARCH_CACHE", {})

    first = bapi._search_raw("video", "傅立叶", 1)
    second = bapi._search_raw("video", "傅立叶", 1)
    other = bapi._search_raw("video", "傅里叶", 1)

    assert len(calls) == 2, "同词同页必须命中缓存,只有换词才再打上游"
    assert first is second, "命中缓存应返回同一份结果"
    assert other is not first, "换词是不同 key,必须走真实请求"

    import time as _time
    bapi._SEARCH_CACHE["video:过期:1"] = (_time.time() - 301, {"result": []})
    assert bapi._search_cache_get("video:过期:1") is None, "超 TTL 的缓存必须失效"


def test_search_cache_isolated_by_auth_context(monkeypatch):
    """搜索缓存必须按认证上下文隔离:生产调用链要真的把 context 传进来。

    回归:search_videos/search_users 此前调用 _search_raw 时不传 context,
    所有生产搜索都用 "anonymous:" 缓存键——A 账号搜过的词,B 账号在 TTL 内
    会直接拿到 A 的结果(2026-11-23 审查)。
    """
    import bilibili_api as bapi

    ctx_a = {"authenticated": True, "source": "qr",
             "fingerprint": "a" * 64, "incarnation": "i" * 32, "generation": 1}
    ctx_b = {"authenticated": True, "source": "qr",
             "fingerprint": "b" * 64, "incarnation": "i" * 32, "generation": 2}
    # _search_raw 本身:传入 context 时不得在内部重新取快照
    src = inspect.getsource(bapi._search_raw)
    assert "_auth_session()" in src  # 无 context 分支保留
    body = src[src.index("if context is not None"):]
    assert body.index("_ensure_context_current") < body.index("_get_wbi_ie"), \
        "传入 context 时必须先 CAS 校验,再用同一快照签名"

    calls = []

    def fake_raw(search_type, keyword, page, *, context=None):
        calls.append(context)
        return {"result": []}

    monkeypatch.setattr(bapi, "_search_raw", fake_raw)
    bapi.search_videos("同词", 1, context=ctx_a)
    bapi.search_users("同词", 1, context=ctx_b)
    assert calls == [ctx_a, ctx_b], \
        "search_videos/search_users 必须把 context 原样透传给 _search_raw"


def test_search_raw_rejects_commit_after_auth_switch(monkeypatch):
    """慢搜索期间账号切换:响应后 CAS 失败必须抛错,不得把旧账号结果写缓存。"""
    import bilibili_api as bapi
    import bilibili_auth
    from request_governor import UpstreamRateLimitError  # noqa: F401

    ctx_old = {"authenticated": True, "source": "qr",
               "fingerprint": "a" * 64, "incarnation": "i" * 32, "generation": 1}

    checks = {"n": 0}

    def fake_current(context):
        # 前两次(请求前)通过,第三次(响应后)失败:模拟慢请求期间切换
        checks["n"] += 1
        if checks["n"] >= 3:
            raise bilibili_auth.AuthContextChangedError("登录状态已变化")

    monkeypatch.setattr(bapi, "_ensure_context_current", fake_current)
    monkeypatch.setattr(bapi, "get_cookiejar", lambda ctx: object())
    monkeypatch.setattr(bapi, "_get_wbi_ie", lambda ctx=None: _FakeWbiIE())
    monkeypatch.setattr(bapi, "_get", lambda url, **kw: _FakeResp(
        {"code": 0, "data": {"result": [{"bvid": "BV1", "title": "t"}]}}))
    monkeypatch.setattr(bapi, "_SEARCH_CACHE", {})

    with pytest.raises(bilibili_auth.AuthContextChangedError):
        bapi._search_raw("video", "词", 1, context=ctx_old)
    assert bapi._SEARCH_CACHE == {}, \
        "账号已切换的慢请求结果不得写入缓存"








# ---------- 2026-11-22 全量审查的回归锁定 ----------













# ---------- 打包链路的不变量 ----------

def test_packaging_uses_single_whitelist_and_data_dir():
    """打包的两条地基不能被改坏:白名单不含运行数据、数据目录只有一个来源。

    2026-11-22 打包地基改造:路径规则必须只来自 runtime_paths,
    instance_lock.py 再自写一份 data/ 路径的话,打包后锁会与数据目录分叉。
    """
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))

    config_src = open(_os.path.join(base, "config.py"), encoding="utf-8").read()
    lock_src = open(_os.path.join(base, "instance_lock.py"), encoding="utf-8").read()
    paths_src = open(_os.path.join(base, "runtime_paths.py"), encoding="utf-8").read()
    assert "runtime_paths" in config_src, "config 要从 runtime_paths 取数据目录"
    assert "runtime_paths" in lock_src, "instance_lock 要从 runtime_paths 取锁路径"
    assert 'Path(__file__).resolve().parent / "data"' not in lock_src, \
        "instance_lock 不许再自写第二个数据目录来源"
    assert "is_frozen" in paths_src, "路径规则要认打包态(frozen)"
    assert "Application Support" in paths_src and "APPDATA" in paths_src, \
        "mac 与 windows 的用户数据目录都要有"
    assert "BD_DATA_DIR" in paths_src, "要能显式覆盖数据目录(便携版/自测)"


def test_packaging_spec_only_ships_runtime_files():
    """打包白名单:只有 templates/static 进包,运行数据与个人痕迹一律不进。"""
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    spec = open(_os.path.join(base, "packaging", "bilibili.spec"), encoding="utf-8").read()
    for forbidden in ('"data"', '"docs"', '"tests"', '"gui-test-screenshots"',
                      '"design-demos"', '".git"'):
        assert forbidden not in spec, f"打包白名单不得包含 {forbidden}"
    assert '"templates"' in spec and '"static"' in spec, \
        "模板与静态资源是运行必需,必须在白名单里"
    assert "block_cipher = None" in spec, "spec 要显式声明 block_cipher"


def test_artifact_scanner_exists_and_blocks_forbidden_paths():
    """产物扫描脚本必须在,且禁掉开发者的运行数据目录。"""
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    scan_path = _os.path.join(base, "packaging", "scan_artifact.py")
    assert _os.path.isfile(scan_path), "产物隐私扫描脚本要存在"
    scan = open(scan_path, encoding="utf-8").read()
    for forbidden in ("data", "docs", "tests", "gui-test-screenshots", ".DS_Store"):
        assert f'"{forbidden}"' in scan, f"扫描清单必须禁掉 {forbidden}"
    assert "rgba" not in scan or True  # 占位:扫描脚本不做像素级判断
    assert "HOME_PATH_PATTERNS" in scan, "要扫家目录路径(开发者用户名)"
    assert "data_dir" in scan, "要从构建机 data/ 动态提取真实指纹与 UID"
    # 关键词不能写死在仓库里:那等于把个人信息带进仓库。
    # 动态推导本机家目录名来断言(而不是把开发者用户名写进测试文件)——
    # 通用家目录名(runner / root / user 等)不算个人信息。
    import pathlib as _pl
    home_name = _pl.Path.home().name
    generic_home_names = {"runner", "runneradmin", "root", "user", "users",
                          "home", "administrator", "admin", "guest",
                          "ubuntu", "mac", "circleci", "docker"}
    if home_name and home_name.lower() not in generic_home_names:
        assert home_name not in scan, \
            "扫描脚本里不能写死开发者用户名"


def _load_scanner():
    """行为级加载 packaging/scan_artifact.py(非包模块,用 spec 加载)。"""
    import os as _os
    import importlib.util as _ilu
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    spec = _ilu.spec_from_file_location(
        "scan_artifact", _os.path.join(base, "packaging", "scan_artifact.py"))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_artifact_scanner_covers_internal_layout(tmp_path):
    """收窄 _internal 豁免后:我们自己的文本/二进制文件必须仍被扫描。

    回归(2026-11-23 审查,遗留项 18):PyInstaller≥6 onedir 把全部内容放进
    _internal/——BINARY_SKIP_MARKERS 按「_internal/ 位置」整体豁免后,扫描
    层对 bundle 主体是盲的:静态资源/数据文件里烧进的家目录路径与开发者
    关键词全部漏检。收窄为按「上游二进制特征」豁免后,自家文件照常过
    文本层与二进制层。
    """
    app_root = tmp_path / "BiliDownloader.app"
    internal = app_root / "Contents" / "MacOS" / "_internal"
    leak = internal / "static" / "leak.json"
    leak.parent.mkdir(parents=True)
    home_path = f"/Users/{Path.home().name}"
    leak.write_text(f'{{"p": "{home_path}/Desktop/secret"}}', encoding="utf-8")
    blob = internal / "static" / "blob"
    # 可打印占比要低于 is_probably_text 的 0.85 阈值,否则二进制层会把它当
    # 文本文件跳过(文本层覆盖)——测的就是二进制层,不能让它溜走。
    blob.write_bytes(b"\x00\xff" * 20
                     + f"path={home_path}/token".encode() + b"\x00" * 20)

    mod = _load_scanner()
    text_problems = mod.scan_text(app_root, [home_path], [])
    assert text_problems, \
        "_internal 下的自家文本文件必须被文本层扫描(家目录路径或关键词命中)"
    assert any("_internal" in p for p in text_problems)
    binary_problems = mod.scan_binary(app_root, [home_path])
    assert binary_problems, "_internal 下的无后缀二进制文件必须被二进制层扫描"


def test_artifact_scanner_keeps_upstream_binary_exempt(tmp_path):
    """上游二进制豁免不得回潮:运行时/ffmpeg/.so 仍豁免(防误报回潮)。

    2026-11-22 CI 死于误报:上游运行时嵌着上游构建机的家目录路径
    (python.org 发行版里就是 /Users/nad)。收窄 _internal 时必须保留
    这些豁免,否则 mac/win 构建再次全红。
    """
    app_root = tmp_path / "BiliDownloader.app"
    fw = app_root / "Contents" / "Frameworks" / "Python.framework" / "V" / "3.13"
    fw.mkdir(parents=True)
    (fw / "upstream.py").write_text("# co_filename /Users/nad/make/x", encoding="utf-8")
    internal = app_root / "Contents" / "MacOS" / "_internal"
    (internal / "bin").mkdir(parents=True)
    (internal / "bin" / "ffmpeg").write_bytes(
        b"\x00\xff--prefix=/home/builder/local\x00")
    (internal / "lib").mkdir(parents=True)
    (internal / "lib" / "x.so").write_bytes(b"\x00\xff/Users/nad\x00")

    mod = _load_scanner()
    assert mod.scan_text(app_root, ["/Users/nad"], []) == [], \
        "Python.framework 里的上游 .py 仍要豁免,不得重蹈 2026-11-22 误报"
    assert mod.scan_binary(app_root, ["/home/builder", "/Users/nad"], ) == [], \
        "内置 ffmpeg 与上游 .so 仍要豁免"


def test_upstream_binary_markers_no_longer_skip_internal_per_se():
    """is_upstream_binary 按「上游特征」判定,不再按 _internal 位置一刀切。

    同一份 _internal 路径:自家静态资源不豁免,上游二进制(ffmpeg/.so)
    仍豁免——这正是遗留项 18 收窄的语义。
    """
    mod = _load_scanner()
    assert not mod.is_upstream_binary("Contents/MacOS/_internal/static/app.css"), \
        "自家静态资源不得因 _internal 位置被整体漏扫"
    assert mod.is_upstream_binary("Contents/MacOS/_internal/bin/ffmpeg"), \
        "内置 ffmpeg 是上游二进制,保留豁免"
    assert mod.is_upstream_binary(
        "Contents/Frameworks/Python.framework/V/3.13/x.so"), \
        "运行时动态库保留豁免"


def test_artifact_scanner_exempts_onedir_python_runtime(tmp_path):
    """onedir 形态的 CPython 解释器副本(_internal/Python)必须豁免。

    回归(2026-11-23 发版实测):.app 形态的 Python.framework 早已豁免,于是
    mac-x86_64 扫 .app 通过;但 PyInstaller onedir 目录形态(构建脚本也扫它)
    里解释器副本在 _internal/Python,这条路径形态没被豁免,撞上 python.org
    发行版里烙死的 /Users/nad → 整个 mac 构建红。
    """
    onedir = tmp_path / "BiliDownloader"
    runtime = onedir / "_internal" / "Python"
    runtime.parent.mkdir(parents=True)
    runtime.write_bytes(b"\x00\xff" * 20 + b"build=/Users/nad/build/x" + b"\x00" * 20)

    mod = _load_scanner()
    assert mod.scan_binary(onedir, ["/Users/nad"]) == [], (
        "CPython 解释器副本属上游,必须豁免(否则 CI 上每个 mac 包都失败)")

    ours = onedir / "_internal" / "static" / "blob"
    ours.parent.mkdir(parents=True)
    home_path = f"/Users/{Path.home().name}"
    ours.write_bytes(b"\x00\xff" * 20
                     + f"path={home_path}/token".encode() + b"\x00" * 20)
    assert mod.scan_binary(onedir, [home_path]), (
        "自家二进制里的开发者家目录路径仍必须被拦")


def test_artifact_scanner_ignores_upstream_builder_home_path(tmp_path):
    """上游发行版烙死的构建者家目录(/Users/nad)不是开发者隐私,不算泄露。

    这条路径来自 CPython 官方 macOS 发行版本身,不可消除、也不含开发者
    信息;但规则本意是「拦开发者自己的家目录路径」。放过已知上游构建者,
    其他任何 /Users/xxx 仍照拦。
    """
    root = tmp_path / "BiliDownloader"
    target = root / "somefile"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"\x00\xff" * 20 + b"build=/Users/nad/build/x" + b"\x00" * 20)

    mod = _load_scanner()
    assert mod.scan_binary(root, []) == [], "上游构建者家目录路径不该算泄露"

    mine = root / "mine"
    home_path = f"/Users/{Path.home().name}"
    mine.write_bytes(b"\x00\xff" * 20
                     + f"path={home_path}/token".encode() + b"\x00" * 20)
    assert mod.scan_binary(root, []), "开发者家目录路径必须照拦"


def test_release_workflow_validates_tag_matches_version():
    """发版工作流必须在构建前校验 tag 与 VERSION 一致(遗留项 19)。

    回归:release.yml 对任意 v* tag 触发构建,VERSION 内容与触发标识从不
    对账——tag 打错(VERSION 已是 2.10.0 却打了 v2.9)时,整套构建会以
    错误版本号出包并发布到 Releases。新增第一道闸:不一致直接 fail-fast;
    workflow_dispatch 手动触发时显式给的 version 输入同样对账(该输入
    原先从未被读取)。
    """
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    src = open(_os.path.join(base, ".github", "workflows", "release.yml"),
               encoding="utf-8").read()
    assert "校验 tag 与 VERSION 一致" in src, "必须有 tag==VERSION 的对账步骤"
    assert "GITHUB_REF_NAME" in src, "tag 触发时用 GITHUB_REF_NAME 对账"
    assert "github.event.inputs.version" in src, \
        "手动触发的 version 输入必须参与对账(原先从未被读取)"
    assert "cat VERSION" in src, "对账基准是仓库根 VERSION 文件"
    assert "exit 1" in src, "不一致必须 fail-fast"






def test_pilot_deferred_session_behavior(node_driver):
    """试点单测:Node 最小 DOM 桩真实执行 player/search 模块(遗留项 27)。

    绑定遗留项 24(player 会话代号)与 25(搜索响应页面归属)的行为:
    静态断言锁结构,这里锁行为——延迟响应在会话已关闭/已换页时不得落地。
    驱动是 tests/js_runner/pilot_session_test.mjs(零 npm 依赖,Node 18+
    原生 ESM + 手写 DOM 桩),退出码 0 = 全部断言通过。修 search 跨页竞态
    时,正是这个试点抓到了静态断言漏掉的真漏洞:退出搜索态后迟到的结果
    会把搜索态重新打开。
    """
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    driver = _os.path.join(base, "tests", "js_runner", "pilot_session_test.mjs")
    assert _os.path.isfile(driver), "试点驱动要存在"
    # 统一入口:缺 node 时本地跳过、CI 上失败;输出按 utf-8 解码(Windows
    # 默认 cp1252 解码不了中文失败信息)(2026-11-30 TECH-02)。
    proc = node_driver(driver, timeout=60)
    assert proc.returncode == 0, \
        f"试点行为断言失败(exit={proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-800:]}"
    assert "RESULT: ALL PASS" in proc.stdout, "试点驱动必须显式报告全通过"






def test_relation_status_accepts_a_full_page_of_mids():
    """关注状态批量查询要能吃下整页卡片的 UP 列表。

    2026-11-22 实测:一页 30 张卡拼出的 mids 有 300+ 字符,超过通用文本
    上限 256 → 接口直接 400,关注按钮永远停在未知态(卡片一多就失效)。
    """
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    src = open(_os.path.join(base, "app.py"), encoding="utf-8").read()
    assert "_MAX_MIDS_TEXT" in src, "mids 要有专门的长度上限,不能沿用通用文本上限"
    assert "max_length=_MAX_MIDS_TEXT" in src, "mids 要用这个上限"
    import re
    match = re.search(r"_MAX_MIDS_TEXT = (\d+)", src)
    assert match and int(match.group(1)) >= 200 * 21, "上限要容得下 200 个 20 位 id"

    # 前端分批也要在 URL 长度内:100 个 id 约 2100 字符
    follow_js = open(_os.path.join(base, "static", "js", "follow.js"),
                    encoding="utf-8").read()
    assert "i += 100" in follow_js, "前端按 100 个一批分查"

    # 托盘必须真的打进包:pystray 的平台后端是动态导入的,不显式收集就会
    # 在打包产物里消失 → 托盘静默降级(窗口关掉后唤不回来、也没法优雅退出)。
    spec = open(_os.path.join(base, "packaging", "bilibili.spec"),
                encoding="utf-8").read()
    assert 'collect_submodules("pystray")' in spec, \
        "spec 要显式收集 pystray 及其平台后端"



def test_desktop_shell_picks_a_free_port_when_default_is_taken():
    """打包版双击启动时,默认端口被占不该就打不开。

    2026-11-22 实测:用户双击打包版起不来,原因是我留的源码版占着 5050
    (打包版默认也用 5050)。源码版/装好的副本/浏览器版都可能占着它。
    """
    import os as _os
    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    src = open(_os.path.join(base, "desktop.py"), encoding="utf-8").read()
    assert "def start_server_on_free_port(" in src, "端口被占时要往后找空闲端口,而不是直接失败"
    assert "except (OSError, SystemExit) as exc:" in src, \
        "werkzeug 绑定失败走的是 sys.exit(1)(SystemExit),只接 OSError 会让应用静默退出"
    assert "start_server_on_free_port(app_module" in src, "启动路径要走空闲端口查找"
    assert 'show_error("无法启动", f"端口 {port} 已被占用' not in src, \
        "不再因为端口被占就直接退出(改成往后找空闲端口)"
    assert 'collect_submodules("pystray")' in open(
        _os.path.join(base, "requirements-build.txt"), encoding="utf-8").read() \
        or "pystray" in open(_os.path.join(base, "requirements-build.txt"),
                            encoding="utf-8").read(), \
        "pystray 要在构建依赖里"


def test_parse_route_binds_request_auth_context(monkeypatch):
    """/api/parse 把请求绑定的认证上下文传给解析调用(遗留项 20)。

    回归:路由原先 downloader.parse_video(url) 不带 context,解析永远吃
    「环境当前」身份;传上下文后,认证切换期间进入的旧请求拿不到新账号
    Cookie(get_ytdlp_cookie_arg 对失效上下文返回匿名)。
    """
    import app as app_module

    captured = {}
    monkeypatch.setattr(app_module, "_request_auth_context",
                        lambda: {"source": "qr", "fingerprint": "f" * 64})
    monkeypatch.setattr(app_module.downloader, "parse_video",
                        lambda url, context=None: captured.update(
                            url=url, context=context)
                        or {"title": "t", "formats": [], "thumbnail": "",
                            "uploader": "", "uploader_mid": "", "duration": 1,
                            "best_label": "", "parts": []})
    monkeypatch.setattr(app_module.auth, "get_login_status",
                        lambda: {"logged_in": True})
    resp = app_module.app.test_client().post(
        "/api/parse", json={"url": "https://www.bilibili.com/video/BVx"})
    assert resp.status_code == 200
    assert captured["context"] == {"source": "qr", "fingerprint": "f" * 64}, \
        "解析调用必须收到请求绑定的上下文"


def test_online_register_rejects_offsite_upstream():
    """_register 只放行 B 站 CDN 白名单内的回源 URL(遗留项 21)。

    回归:qualities 路由原先只用子串判断("bilibili.com" in url),挡不住
    https://evil.com/?x=bilibili.com 与 https://bilibili.com.evil.com/;
    yt-dlp generic 提取器又允许任意站点出 formats——token 化代理
    /online/stream/<token> 就退化成任意 URL 的读回代理(SSRF,可回源
    内网与 service 自身)。fail-loud:白名单外一律拒绝注册。
    """
    import online
    made = []
    try:
        with pytest.raises(ValueError):
            online._register("https://evil.com/?x=bilibili.com/v.m4s", {})
        with pytest.raises(ValueError):
            online._register("https://bilibili.com.evil.com/v.m4s", {})
        with pytest.raises(ValueError):
            online._register("ftp://upos.bilivideo.com/v.m4s", {})
        made.append(online._register("https://upos-sz-upos.bilivideo.com/v.m4s", {}))
        made.append(online._register("https://mcdn.bilivideo.cn:4483/v.m4s", {}))
        made.append(online._register(
            "https://upos-hz-mirrorakam.akamaized.net/v.m4s", {}))
    finally:
        with online._lock:
            for t in made:
                online._tokens.pop(t, None)


def test_online_stream_whitelist_covers_pcdn_families():
    """回源白名单必须覆盖 B 站实际下发的新 PCDN 节点域族(2026-11-28)。

    回归:B 站新增 mountaintoys.cn 节点(xy<ip>xy.edge.mountaintoys.cn),
    旧白名单不含它 → 直链注册被拒 → 直连路径白跑一次 yt-dlp 回落、
    yt-dlp 路径再撞同一堵墙 → 整次解析 500(2026-11-25/26 应用日志实测
    4 次 500,该视频完全播不了)。

    同时钉住另一件事:输入闸门不能跟着一起放宽。回源清单会随 B 站换
    CDN 供应商而增补,若输入闸门共用同一份,每补一个 CDN 域就等于对
    用户开放一个能被 yt-dlp generic 提取器解析的站点(SSRF 面变大)。
    """
    import online

    assert online.stream_url_allowed(
        "https://xy120x222x159x48xy.edge.mountaintoys.cn/v.m4s"), \
        "B 站 PCDN 节点域必须在回源白名单内"
    assert not online.input_url_allowed(
        "https://xy120x222x159x48xy.edge.mountaintoys.cn/v.m4s"), \
        "CDN 域不得作为用户输入"
    assert online.input_url_allowed("https://www.bilibili.com/video/BV1x")
    assert not online.input_url_allowed("https://upos-cd.bilivideo.com/v.m4s")


def test_online_register_track_skips_offsite_host_instead_of_crashing():
    """一条轨的主机族在白名单外时只跳过这一条,其余轨照常注册。

    回归(2026-11-28):_register 对白名单外主机抛 ValueError,直连路径的
    except Exception 把它吞掉、白跑一次 2.5s 的 yt-dlp 回落,yt-dlp
    路径再撞同一堵墙 → 整个视频 500。改成逐轨降级后:坏的跳过、好的留下。
    """
    import online

    made = []
    try:
        bad = online._register_track(
            "https://evil.com/v.m4s", {},
            source="https://www.bilibili.com/video/BV1x")
        assert bad == "", "白名单外的主机必须被跳过(返回空串)"
        good = online._register_track(
            "https://upos-cd.bilivideo.com/v.m4s", {},
            source="https://www.bilibili.com/video/BV1x")
        assert good, "白名单内的主机必须照常注册"
        made.append(good)
    finally:
        with online._lock:
            for t in made:
                online._tokens.pop(t, None)


def test_online_resolve_reports_whitelist_lag_instead_of_500(monkeypatch):
    """上游直链全落在回源白名单外时,如实报「白名单滞后」而不是 500。"""
    import online
    import bilibili_api as bapi
    import parsing

    bad_host = "https://xy120x222x159x48xy.edge.notbilibili-cdn.net"
    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: {
        "bvid": bvid, "cid": 111, "title": "白名单外节点", "duration": 60,
        "pages": [{"page": 1, "cid": 111, "duration": 60}],
    })
    monkeypatch.setattr(bapi, "fetch_playurl", lambda bvid, cid, *, context=None: {
        "dash": {
            "video": [{"id": 80, "height": 1080, "bandwidth": 2000000,
                       "baseUrl": bad_host + "/v80.m4s"}],
            "audio": [{"id": 30280, "bandwidth": 320000,
                       "baseUrl": bad_host + "/a80.m4s"}],
        },
    })
    summary = {"title": "白名单外节点", "duration": 60, "formats": [
        {"kind": "video", "label": "1080P", "format_id": "30080",
         "height": 1080, "tbr": 2000}]}
    info = {"duration": 60, "formats": [
        {"format_id": "30080", "url": bad_host + "/v80.m4s",
         "height": 1080, "http_headers": {}}]}
    monkeypatch.setattr(parsing, "parse_video_with_info",
                        lambda url: (summary, info))
    with pytest.raises(online.StreamHostNotAllowedError):
        online.resolve("https://www.bilibili.com/video/BV1wlLagTst")


def test_online_qualities_route_reports_whitelist_lag(monkeypatch):
    """路由把白名单滞后翻译成 502 + 稳定错误码,不再 500 + traceback。"""
    import app as app_module

    def boom(url):
        raise app_module.online.StreamHostNotAllowedError(
            "上游下发的播放地址不在允许的 CDN 域内，请稍后重试或改用下载")

    monkeypatch.setattr(app_module.online, "resolve", boom)
    client = app_module.app.test_client()
    r = client.get(
        "/api/online/qualities?url=https%3A%2F%2Fwww.bilibili.com%2Fvideo%2FBV1wl")
    assert r.status_code == 502, f"白名单滞后应回 502,实际 {r.status_code}"
    body = r.get_json()
    assert body.get("code") == "stream_host_not_allowed", body
    assert body.get("ok") is False


def test_online_qualities_route_rejects_cdn_host_as_input(monkeypatch):
    """CDN 主机族不能当用户输入的地址(输入闸门比回源闸门窄)。"""
    import app as app_module

    called = {}

    def fake_resolve(url):
        called["url"] = url
        return {"qualities": [{"label": "1080P", "token": "t"}], "audio": "a"}

    monkeypatch.setattr(app_module.online, "resolve", fake_resolve)
    client = app_module.app.test_client()
    r = client.get(
        "/api/online/qualities?url=https%3A%2F%2Fupos-cd.bilivideo.com%2Fv.m4s")
    assert r.status_code == 400, "CDN 主机族不是可解析的用户输入"
    assert called == {}, "被拒 URL 不得触发解析"


def test_task_redownload_recreates_failed_task(monkeypatch):
    """失败/中断/已取消的任务能一键重新下载:沿用原 URL 与原档位,新任务另起一条。

    回归(2026-11-28 新增):自动重试只有 2 次退避机会,耗尽之后或应用重启
    把活跃任务改标 interrupted 之后,用户手上只剩一条死记录,没有「再来
    一次」的路,只能把链接重新粘一遍。
    """
    import app as app_module

    tasks = {
        "task-failed": {"task_id": "task-failed", "status": "failed",
                        "url": "https://www.bilibili.com/video/BV1retryTst",
                        "label": "1080P", "page": 2, "uploader_mid": 123},
    }
    monkeypatch.setattr(app_module.downloader, "get_task",
                        lambda task_id: tasks.get(task_id))
    captured = {}

    def fake_start(url, label, page=1, uploader_mid=0):
        captured.update({"url": url, "label": label, "page": page,
                         "uploader_mid": uploader_mid})
        return "task-new"

    monkeypatch.setattr(app_module.downloader, "start_download", fake_start)
    client = app_module.app.test_client()
    r = client.post("/api/task/task-failed/redownload")
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body.get("ok") is True
    assert body.get("task_id") == "task-new"
    assert body.get("previous_task_id") == "task-failed"
    assert captured == {"url": "https://www.bilibili.com/video/BV1retryTst",
                        "label": "1080P", "page": 2, "uploader_mid": 123}, \
        "重新下载必须沿用原 URL、原档位与原分 P"


def test_task_redownload_rejects_non_terminal_task(monkeypatch):
    """进行中的任务不给「重新下载」:同 URL 同档位重复下载没有意义。"""
    import app as app_module

    monkeypatch.setattr(app_module.downloader, "get_task", lambda task_id: {
        "task_id": task_id, "status": "downloading",
        "url": "https://www.bilibili.com/video/BV1x",
        "label": "1080P", "page": 1})
    monkeypatch.setattr(
        app_module.downloader, "start_download",
        lambda *a, **k: pytest.fail("进行中的任务不得触发重新下载"))
    client = app_module.app.test_client()
    r = client.post("/api/task/task-active/redownload")
    assert r.status_code == 400, r.get_data(as_text=True)
    assert r.get_json().get("code") == "invalid_state"


def test_task_redownload_unknown_task_404(monkeypatch):
    """任务不存在时如实 404,不留 500。"""
    import app as app_module

    monkeypatch.setattr(app_module.downloader, "get_task", lambda task_id: None)
    client = app_module.app.test_client()
    r = client.post("/api/task/nope/redownload")
    assert r.status_code == 404, r.get_data(as_text=True)





def test_fetch_fav_folder_covers_reraises_rate_limit(monkeypatch):
    """单夹网络失败可以吞(单夹失败不影响其他夹),412/429 必须上抛(遗留项 22)。

    回归:fetch_fav_folder_covers 的单夹「except Exception: covers=[]」
    把风控一并吞掉——上游 412/429 时,空封面被路由当作「成功」写进
    10 分钟缓存,用户看到的是「收藏夹没有封面」而不是「稍后再试」,
    风控信号彻底消失。
    """
    import bilibili_api as bapi

    def fake_get(url, **kwargs):
        raise bapi.UpstreamRateLimitError("429 too fast")

    monkeypatch.setattr(bapi, "_get", fake_get)
    monkeypatch.setattr(bapi, "_auth_session",
                        lambda ctx=None: ({"source": "qr", "fingerprint": "f" * 64},
                                          object()))
    # 测试上下文不是真实登录态,身份终检桩掉——本用例只验限流的上抛路径。
    monkeypatch.setattr(bapi, "_ensure_context_current", lambda ctx: None)
    folders = [{"id": 1, "media_count": 3}, {"id": 2, "media_count": 0}]
    with pytest.raises(bapi.UpstreamRateLimitError):
        bapi.fetch_fav_folder_covers(folders)


def test_fav_folder_covers_failure_not_cached(monkeypatch):
    """/api/fav-folder-covers 失败必须如实 429,且不得写成功缓存(遗留项 22)。"""
    import app as app_module

    def boom(folders, context=None):
        raise app_module.bapi.UpstreamRateLimitError("429")

    monkeypatch.setattr(app_module.bapi, "fetch_fav_folders",
                        lambda context=None: [{"id": 1, "media_count": 3}])
    monkeypatch.setattr(app_module.bapi, "fetch_fav_folder_covers", boom)
    monkeypatch.setattr(app_module, "_request_auth_context", lambda: None)
    app_module._fav_folder_covers_cache.update({"at": 0.0, "payload": None})
    client = app_module.app.test_client()
    r = client.get("/api/fav-folder-covers")
    assert r.status_code == 429, \
        f"限流必须如实暴露(429),实际 {r.status_code}"
    assert app_module._fav_folder_covers_cache["payload"] is None, \
        "失败不得写成功缓存,否则风控期内 10 分钟都拿不到真实封面"


def test_online_qualities_route_rejects_offsite_url(monkeypatch):
    """qualities 路由必须用 hostname 白名单替换子串检查(遗留项 21)。"""
    import app as app_module

    called = {}

    def fake_resolve(url):
        called["url"] = url
        return {"qualities": [{"label": "1080P", "token": "t"}], "audio": "a"}

    monkeypatch.setattr(app_module.online, "resolve", fake_resolve)
    client = app_module.app.test_client()
    r = client.get(
        "/api/online/qualities?url=https%3A%2F%2Fevil.com%2F%3Fx%3Dbilibili.com")
    assert r.status_code == 400, \
        "evil 域名即使含 bilibili.com 子串也必须拒绝,不得进入解析"
    assert called == {}, "被拒 URL 不得触发解析"
    r2 = client.get(
        "/api/online/qualities?url=https%3A%2F%2Fwww.bilibili.com%2Fvideo%2FBVxx")
    assert r2.status_code == 200
    assert called.get("url") == "https://www.bilibili.com/video/BVxx"


# ---------- 2026-11-24 播放卡顿排查的回归锁定 ----------





def test_client_log_endpoint_validation():
    """/api/client-log 只收有界的事件数组:格式/条数越界都 400。"""
    import app as app_module
    client = app_module.app.test_client()

    r = client.post("/api/client-log", json={
        "events": [{"kind": "waiting", "mode": "online", "t": 12.3,
                    "ahead": 4.5, "drift": 0.31, "quality": "1080P"}]})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True

    r = client.post("/api/client-log", json={"events": []})
    assert r.status_code == 400, "空事件数组要拒绝"

    r = client.post("/api/client-log", json={"events": [
        {"kind": "waiting"}] * 9})
    assert r.status_code == 400, "单次至多 8 条,防刷屏"

    r = client.post("/api/client-log", json={"events": ["waiting"]})
    assert r.status_code == 400, "事件必须是对象"



# ---------- TECH-05:WBI 签名自实现(替代 yt-dlp 私有 _sign_wbi) ----------

def test_wbi_signer_matches_yt_dlp_algorithm(monkeypatch):
    """自实现签名与 yt-dlp BiliBiliIE._sign_wbi 逐字节一致(对拍)。

    旧实现依赖 yt-dlp 私有方法,key 过期后由 yt-dlp 内部自发 nav(不经
    governor)。改为自实现后必须保证算法不漂移——这里用同一 key、同一 wts
    对拍 md5 结果。
    """
    import yt_dlp
    from yt_dlp.extractor.bilibili import BiliBiliIE
    import bilibili_api as bapi

    key = "0123456789abcdef0123456789abcdef"
    params = {"mid": "42", "ps": "15", "pn": "1", "order": "pubdate"}
    ie = BiliBiliIE(yt_dlp.YoutubeDL({"quiet": True}))
    monkeypatch.setattr(ie, "_get_wbi_key", lambda video_id: key, raising=False)
    ref = ie._sign_wbi(dict(params), "42")
    # yt-dlp 的 _sign_wbi 会把所有参数(含 wts)统一字符串化,取回时转回 int
    ours = bapi._WbiSigner._sign_params(dict(params), key,
                                        wts=int(ref["wts"]))
    assert ours == ref, "WBI 签名与 yt-dlp 参考实现不一致"


def test_wbi_signer_filters_forbidden_chars_like_upstream(monkeypatch):
    """键值里的 !'()* 必须被过滤(上游 getMixinKey 同款口径)。"""
    import bilibili_api as bapi

    signed = bapi._WbiSigner._sign_params(
        {"keyword": "a!b'c(d)e*f", "page": "1"},
        "k" * 32, wts=1700000000)
    assert signed["keyword"] == "abcdef"
    assert signed["wts"] == "1700000000", "与 yt-dlp 一致:返回值统一字符串化"
    assert len(signed["w_rid"]) == 32


def test_wbi_dm_params_shape():
    """抗风控参数与 yt-dlp 同款取值:缺它们本身就是请求特征。"""
    import bilibili_api as bapi

    p = bapi._WbiSigner.dm_params()
    assert p["dm_img_list"] == "[]"
    for key in ("dm_img_str", "dm_cover_img_str", "dm_img_inter"):
        assert p.get(key), f"{key} 不得为空"
    inter = json.loads(p["dm_img_inter"])
    assert inter["ds"] == [] and len(inter["wh"]) == 3 and len(inter["of"]) == 3
    assert " " not in p["dm_img_inter"], "上游要求紧凑 JSON(无空格)"


def test_buvid3_cached_per_auth_context():
    """buvid3 按认证上下文缓存:同一账号稳定,换代重新生成,未登录不缓存。"""
    import bilibili_api as bapi

    ctx = {"authenticated": True, "source": "qr", "fingerprint": "a" * 64,
           "incarnation": "9" * 32, "generation": 1}
    bapi.reset_buvid_cache()
    first = bapi._buvid3_for(ctx)
    assert first == bapi._buvid3_for(ctx), "同一上下文必须复用同一 buvid3"
    assert first.endswith("infoc"), "格式与 yt-dlp 生成口径一致"
    second = bapi._buvid3_for(dict(ctx, generation=2))
    assert second != first, "换代必须重新生成"
    anon_a, anon_b = bapi._buvid3_for(None), bapi._buvid3_for(None)
    assert anon_a != anon_b, "未确认账号没有命名空间,不缓存"
    bapi.reset_buvid_cache()


def test_up_videos_resigns_once_on_wbi_key_mismatch(monkeypatch):
    """上游报 WBI key 失配:强刷 key 重签一次即恢复,不无限重试。"""
    import bilibili_api as bapi

    calls = []
    payloads = [
        {"code": -403, "message": "wbi 校验失败"},
        {"code": 0, "data": {"list": {"vlist": [
            {"bvid": "BV1", "title": "t", "author": "u", "created": 1}]}}},
    ]

    def fake_get(url, **kw):
        calls.append(kw.get("params") or {})
        return _FakeResp(payloads[len(calls) - 1])

    monkeypatch.setattr(bapi, "_auth_session", lambda context=None: (None, object()))
    monkeypatch.setattr(bapi, "_ensure_context_current", lambda ctx: None)
    monkeypatch.setattr(bapi, "_get_wbi_ie", lambda context=None: _FakeWbiIE())
    monkeypatch.setattr(bapi, "_get", fake_get)

    items = bapi.fetch_up_videos(42)
    assert len(calls) == 2, "失配只重签一次"
    assert calls[1]["w_rid"] == "fake-refreshed"
    assert items and items[0]["bvid"] == "BV1"


def test_up_videos_does_not_resign_on_permission_error(monkeypatch):
    """-403 但 message 是权限类:不得误判成签名失配反复重签。"""
    import bilibili_api as bapi

    calls = []

    def fake_get(url, **kw):
        calls.append(1)
        return _FakeResp({"code": -403, "message": "没有权限"})

    monkeypatch.setattr(bapi, "_auth_session", lambda context=None: (None, object()))
    monkeypatch.setattr(bapi, "_ensure_context_current", lambda ctx: None)
    monkeypatch.setattr(bapi, "_get_wbi_ie", lambda context=None: _FakeWbiIE())
    monkeypatch.setattr(bapi, "_get", fake_get)

    with pytest.raises(RuntimeError):
        bapi.fetch_up_videos(42)
    assert len(calls) == 1, "权限错误不得触发重签"


# ---------- 聚合 SSE:事件流行为(2026-12-08 复盘 B5) ----------
# 此前整条流(生成器体)在测试里零执行:只有一处前端字符串断言提到它的 URL。
# 流式响应在 test_client 上必须「首块即停」:生成器永续,完整读体会挂死;
# 关闭响应即释放槽(路由挂了 call_on_close + finally 双保险),泄漏表现为
# 累计 16 条后全部 503 sse_capacity_exceeded。


def test_sse_stream_first_frame_and_slot_release(client, monkeypatch):
    """首包是 snapshot 且带 revision;客户端断开必须归还 SSE 槽。"""
    import app as app_module

    tasks = [{"task_id": "t1", "status": "done"}]
    monkeypatch.setattr(app_module.downloader, "list_tasks", lambda: tasks)

    resp = client.get("/api/tasks/events")
    assert resp.status_code == 200
    assert resp.mimetype == "text/event-stream"
    first = next(iter(resp.response))
    body = first.decode("utf-8")
    assert body.startswith("event: snapshot\n"), "首事件必须是 snapshot"
    payload = json.loads(body.split("data: ", 1)[1].split("\n", 1)[0])
    assert payload["revision"] == 1
    assert [t["task_id"] for t in payload["tasks"]] == ["t1"]
    resp.response.close()

    sem = app_module._sse_slots
    # BoundedSemaphore 没有公开计数,借一次 acquire(0 超时)探测已归还;
    # 探测完原样放回(这里是归还验证,不是占用)。
    drained = 0
    while sem._value > 0:
        assert sem.acquire(blocking=False)
        drained += 1
    assert drained == app_module._MAX_SSE_CONNECTIONS, \
        "断开后 16 个槽必须全部归还(泄漏会表现为后续全部 503)"
    for _ in range(drained):
        sem.release()

    again = client.get("/api/tasks/events")
    assert again.status_code == 200, "槽未释放时再次连接会 503"
    next(iter(again.response))
    again.response.close()
