"""PROD-05 在线播放续播(2026-12-01)。

本文件锁四件事:

1. **数据口径**——本机进度按账号安全键分桶(``context_account_key``),
   300 条 LRU 上限;服务端进度只从现有 playurl 响应的 ``last_play_time``
   (毫秒)读取,**不新增上游调用**;
2. **起播位置**——服务端与本机取 ``updated_at`` 较新者,不足 1% / 超过 95%
   从头;任何一边缺失或出错都静默降级,不影响播放;
3. **路由契约**——``/api/online/qualities`` 搭带 ``resume`` 字段;
   ``POST /api/online/progress`` 落盘失败也回 200 + 结构化字段;
4. **前端行为**——Node 最小 DOM 桩真实执行 player.js
   (``tests/js_runner/player_resume_test.mjs``):metadata 后经 ``seekTo``
   续播、用户拖动后不抢、≥5 秒节流保存、暂停/关闭保存、本地播放不受影响。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以本包的断言
写在这里,不去碰 test_app.py。
"""
import json
import os
import time

import pytest

from ._frontend_helpers import js_func_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "player_resume_test.mjs")

URL = "https://www.bilibili.com/video/BV1xx411c7mD"
URL_P2 = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"

ACCOUNT_A = {"source": "qr", "fingerprint": "a" * 64,
             "incarnation": "b" * 32, "generation": 1, "authenticated": True}
ACCOUNT_B = {"source": "qr", "fingerprint": "c" * 64,
             "incarnation": "d" * 32, "generation": 1, "authenticated": True}


@pytest.fixture()
def progress_file(tmp_path, monkeypatch):
    """把本机进度文件重定向到 tmp,测试绝不读写真实 data/。"""
    import online
    path = tmp_path / "play-progress.json"
    monkeypatch.setattr(online, "PROGRESS_FILE", path)
    return path


@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "续播行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


def _player_js() -> str:
    with open(os.path.join(JS_DIR, "player.js"), encoding="utf-8") as handle:
        return handle.read()


def _source(name: str) -> str:
    with open(os.path.join(BASE, name), encoding="utf-8") as handle:
        return handle.read()


def _seed_store(path, context, records, observed=None):
    """直接写一份进度表(测试控制 updated_at 用)。"""
    from bilibili_auth import context_account_key
    store = {"version": 2,
             "accounts": {context_account_key(context): {
                 "items": records, "server": observed or {}}}}
    path.write_text(json.dumps(store), encoding="utf-8")


def _read_accounts(path):
    return json.loads(path.read_text(encoding="utf-8"))["accounts"]


# ---------- 1. Node 行为驱动 ----------

def test_player_resume_behavior(driver_run):
    """前端续播/保存行为:Node 最小 DOM 桩真实执行 player.js。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"续播行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "resume_seeks_after_metadata",
    "resume_does_not_fight_user_seek",
    "resume_applied_only_once",
    "resume_thresholds",
    "old_server_progress_used",
    "progress_throttled",
    "progress_saved_on_pause",
    "progress_saved_on_close",
    "local_playback_no_online_post",
])
def test_player_resume_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 服务端字段(0 额外上游请求) ----------

def test_watch_progress_reads_existing_playurl_fields():
    """服务端进度来自 playurl 已有的 last_play_time/last_play_cid。

    探针实测(2026-12-01):last_play_time=18000 对应观看历史的 18 秒,
    单位是毫秒;不匹配当前分 P 的进度必须忽略。
    """
    import online

    watch = online._watch_from_playurl(
        {"last_play_time": 18000, "last_play_cid": 42}, 42)
    assert watch["position"] == 18.0
    assert watch["cid"] == 42

    assert online._watch_from_playurl(
        {"last_play_time": 18000, "last_play_cid": 7}, 42) is None, \
        "别的分 P 的进度不能套到当前分 P"
    assert online._watch_from_playurl({"last_play_time": 0}, 42) is None
    assert online._watch_from_playurl({"last_play_time": -5}, 42) is None
    assert online._watch_from_playurl({}, 42) is None
    assert online._watch_from_playurl({"last_play_time": True}, 42) is None, \
        "布尔不是进度值"
    # 第 2 P 缺 last_play_cid 时无法判断归属,宁可不续播
    assert online._watch_from_playurl({"last_play_time": 18000}, 42, 2) is None
    assert online._watch_from_playurl(
        {"last_play_time": 18000}, 42, 1)["position"] == 18.0


def test_fast_path_payload_carries_watch_without_extra_calls(monkeypatch):
    """直连快速路径把 watch 搭在既有响应里,调用次数仍是 view + playurl。"""
    import bilibili_api as bapi
    import online

    calls = {"view": 0, "playurl": 0}

    def fake_view(bvid, *, context=None):
        calls["view"] += 1
        return {"bvid": bvid, "cid": 111, "title": "示例", "duration": 120,
                "pages": [{"page": 1, "cid": 111, "duration": 120}]}

    def fake_playurl(bvid, cid, *, context=None):
        calls["playurl"] += 1
        return {
            "last_play_time": 18000, "last_play_cid": 111,
            "dash": {
                "video": [{"id": 80, "height": 1080, "bandwidth": 1,
                           "baseUrl": "https://upos-cd.bilivideo.com/v.m4s"}],
                "audio": [],
            },
        }

    monkeypatch.setattr(bapi, "fetch_video_view", fake_view)
    monkeypatch.setattr(bapi, "fetch_playurl", fake_playurl)

    payload = online._resolve_via_api_with_context(URL, None)
    assert payload["watch"]["position"] == 18.0
    assert payload["watch"]["cid"] == 111
    assert calls == {"view": 1, "playurl": 1}, \
        "续播不许新增上游请求:仍只有 view + playurl 各一次"


def test_fast_path_omits_watch_when_cid_mismatches(monkeypatch):
    """上次看的是别的分 P 时响应里不带 watch(静默降级)。"""
    import bilibili_api as bapi
    import online

    monkeypatch.setattr(bapi, "fetch_video_view", lambda bvid, *, context=None: {
        "bvid": bvid, "cid": 222, "title": "多P", "duration": 300,
        "pages": [{"page": 1, "cid": 111, "duration": 100},
                  {"page": 2, "cid": 222, "duration": 200}],
    })
    monkeypatch.setattr(bapi, "fetch_playurl", lambda bvid, cid, *, context=None: {
        "last_play_time": 60000, "last_play_cid": 111,
        "dash": {"video": [{"id": 80, "height": 1080, "bandwidth": 1,
                            "baseUrl": "https://upos-cd.bilivideo.com/v.m4s"}],
                 "audio": []},
    })
    payload = online._resolve_via_api_with_context(URL + "?p=2", None)
    assert "watch" not in payload


# ---------- 3. 本机存储:账号分桶 + 容量 ----------

def test_progress_store_keyed_by_account_context(progress_file, monkeypatch):
    """分桶键必须来自 bilibili_auth 的 account key,而不是 fingerprint 原文。"""
    import bilibili_auth
    import online

    monkeypatch.setattr(bilibili_auth, "context_account_key",
                        lambda context: "acct:" + str(context.get("source")))
    assert online.save_progress(URL, 100, 600, context={"source": "qr"})["saved"]
    assert online.save_progress(URL, 200, 600, context={"source": "browser"})["saved"]

    assert set(_read_accounts(progress_file)) == {"acct:qr", "acct:browser"}
    assert online.resume_info(URL, {"duration": 600},
                              context={"source": "qr"})["position"] == 100
    assert online.resume_info(URL, {"duration": 600},
                              context={"source": "browser"})["position"] == 200


def test_progress_is_not_shared_between_accounts(progress_file):
    """真实 account key:两个账号的同一视频互不影响。"""
    import online

    assert online.save_progress(URL, 120, 600, context=ACCOUNT_A)["saved"]
    assert online.resume_info(URL, {"duration": 600},
                              context=ACCOUNT_B)["position"] == 0, \
        "A 账号的进度不能出现在 B 账号下"
    assert online.resume_info(URL, {"duration": 600},
                              context=ACCOUNT_A)["position"] == 120


def test_progress_lru_trims_to_capacity(progress_file):
    """每个账号桶最多 300 条,按 updated_at 从旧到新丢弃。"""
    import bilibili_auth
    import online

    records = {f"BV{k:010d}": {"position": 1.0, "duration": 10.0,
                               "updated_at": k}
               for k in range(1, 306)}
    _seed_store(progress_file, ACCOUNT_A, records)
    assert online.save_progress(URL, 30, 600, context=ACCOUNT_A)["saved"]

    bucket = _read_accounts(progress_file)[
        bilibili_auth.context_account_key(ACCOUNT_A)]["items"]
    assert len(bucket) == online.PROGRESS_MAX_ENTRIES == 300
    assert "BV0000000001" not in bucket, "最旧的 6 条应被丢弃"
    assert "BV0000000006" not in bucket
    assert "BV0000000007" in bucket, "第 7 旧的要保留"
    assert "BV1xx411c7mD" in bucket, "刚保存的条目必须在"


def test_multi_part_progress_kept_separate(progress_file):
    """多 P 视频按分 P 分开记录,不互相覆盖。"""
    import online

    online.save_progress(URL, 100, 600, context=ACCOUNT_A)
    online.save_progress(URL_P2, 40, 200, context=ACCOUNT_A)
    assert online.resume_info(URL, {"duration": 600},
                              context=ACCOUNT_A)["position"] == 100
    assert online.resume_info(URL_P2, {"duration": 200},
                              context=ACCOUNT_A)["position"] == 40


# ---------- 4. 起播位置:较新者 + 阈值 + 降级 ----------

def test_resume_prefers_newer_local_over_stale_server(progress_file):
    import online

    now = int(time.time())
    _seed_store(progress_file, ACCOUNT_A, {
        "BV1xx411c7mD": {"position": 120.0, "duration": 600.0,
                         "updated_at": now}})
    stale = {"position": 300.0, "fetched_at": now - 60}
    result = online.resume_info(URL, {"duration": 600, "watch": stale},
                                context=ACCOUNT_A)
    assert result["position"] == 120
    assert result["source"] == "local"


def test_resume_prefers_newer_server_over_local(progress_file):
    import online

    now = int(time.time())
    _seed_store(progress_file, ACCOUNT_A, {
        "BV1xx411c7mD": {"position": 120.0, "duration": 600.0,
                         "updated_at": now - 60}})
    fresh = {"position": 300.0, "fetched_at": now}
    result = online.resume_info(URL, {"duration": 600, "watch": fresh},
                                context=ACCOUNT_A)
    assert result["position"] == 300
    assert result["source"] == "server"


def test_reobserved_unchanged_server_progress_does_not_beat_local(progress_file):
    """服务端位置没变时,重新解析不能把它刷成「刚更新」。

    B 站进度没有时间戳;应用内播放不回写 B 站,所以重新打开时服务端
    还是几分钟前(甚至更早)的网页位置。验收要求「应用内看到 8:00 关闭
    再打开从 8:00」——即使解析缓存已过期、重新拿到同一份服务端位置,
    也不能压过本机 8:00。
    """
    import online

    now = int(time.time())
    _seed_store(progress_file, ACCOUNT_A, {
        "BV1xx411c7mD": {"position": 480.0, "duration": 600.0,
                         "updated_at": now}},          # 应用内看到 8:00
        observed={"BV1xx411c7mD": {"position": 180.0,
                                   "updated_at": now - 300}})   # 3:00 首次观测
    unchanged = {"position": 180.0, "fetched_at": now + 10}
    result = online.resume_info(URL, {"duration": 600, "watch": unchanged},
                                context=ACCOUNT_A)
    assert result["position"] == 480
    assert result["source"] == "local"

    # 网页端又看到 9:00:值变了,这次观测才算「上游更新」
    changed = {"position": 540.0, "fetched_at": now + 20}
    result = online.resume_info(URL, {"duration": 600, "watch": changed},
                                context=ACCOUNT_A)
    assert result["position"] == 540
    assert result["source"] == "server"


def test_server_observation_is_persisted(progress_file):
    """首次观测到服务端位置要落盘,重启后仍能判断「值没变」。"""
    import bilibili_auth
    import online

    now = int(time.time())
    watch = {"position": 300.0, "fetched_at": now}
    online.resume_info(URL, {"duration": 600, "watch": watch},
                       context=ACCOUNT_A)
    observed = _read_accounts(progress_file)[
        bilibili_auth.context_account_key(ACCOUNT_A)]["server"]["BV1xx411c7mD"]
    assert observed["position"] == 300.0
    assert observed["updated_at"] == now


@pytest.mark.parametrize("position,expected", [
    (3, 0),      # 0.5%:刚打开就关掉,不值得跳
    (580, 0),    # 96.7%:看到片尾,下次从头
    (60, 60),    # 10%:正常续播
])
def test_resume_thresholds(progress_file, position, expected):
    import online

    watch = {"position": float(position), "fetched_at": int(time.time())}
    result = online.resume_info(URL, {"duration": 600, "watch": watch},
                                context=ACCOUNT_A)
    assert result["position"] == expected


def test_resume_without_any_source_is_zero(progress_file):
    import online

    result = online.resume_info(URL, {"duration": 600}, context=ACCOUNT_A)
    assert result == {"position": 0.0, "duration": 600.0,
                      "updated_at": 0, "source": ""}


def test_resume_expires_stale_server_progress(progress_file):
    """解析缓存复用来的服务端进度超过 10 分钟就不再采信。"""
    import online

    watch = {"position": 300.0,
             "fetched_at": int(time.time()) - online.PARSE_TTL_SECONDS - 60}
    assert online.resume_info(URL, {"duration": 600, "watch": watch},
                              context=ACCOUNT_A)["position"] == 0


def test_resume_never_raises_on_broken_store(progress_file, monkeypatch):
    """存储读坏了也只回 0,不能把正常播放弄失败。"""
    import online

    def boom():
        raise RuntimeError("store broken")

    monkeypatch.setattr(online, "_read_progress_store", boom)
    assert online.resume_info(URL, {"duration": 600},
                              context=ACCOUNT_A)["position"] == 0
    assert online.save_progress(URL, 100, 600, context=ACCOUNT_A)["saved"] is False


def test_resume_skips_non_video_url(progress_file):
    import online

    assert online.resume_info("https://www.bilibili.com/bangumi/play/ep1", {},
                              context=ACCOUNT_A)["position"] == 0


# ---------- 5. 路由契约 ----------

def test_qualities_response_carries_resume(progress_file, client, monkeypatch):
    """/api/online/qualities 在既有响应里搭 resume,不新增前端请求。"""
    import bilibili_auth
    import online

    context = bilibili_auth.get_auth_context()
    _seed_store(progress_file, context, {
        "BV1xx411c7mD": {"position": 50.0, "duration": 600.0,
                         "updated_at": int(time.time()) - 60}})
    payload = {
        "ok": True, "duration": 600, "title": "示例",
        "qualities": [{"label": "1080P", "height": 1080, "token": "tok"}],
        "audio": "",
        "watch": {"position": 300.0, "fetched_at": int(time.time())},
    }
    monkeypatch.setattr(online, "resolve", lambda url: payload)
    response = client.get("/api/online/qualities?url=" + URL)
    body = response.get_json()
    assert response.status_code == 200
    assert body["qualities"][0]["token"] == "tok", "既有字段不能丢"
    assert body["resume"]["position"] == 300
    assert body["resume"]["source"] == "server"
    assert "watch" not in body, "内部字段 watch 不进对外响应,对外只有 resume"


def test_qualities_resume_failure_is_silent(progress_file, client, monkeypatch):
    """续播计算炸了也只回 position=0,解析本身照常 200。"""
    import online

    def boom(url, payload=None, *, context=None):
        raise RuntimeError("resume broken")

    monkeypatch.setattr(online, "resume_info", boom)
    monkeypatch.setattr(online, "resolve", lambda url: {
        "ok": True, "duration": 600, "title": "示例",
        "qualities": [{"label": "1080P", "height": 1080, "token": "tok"}],
        "audio": ""})
    response = client.get("/api/online/qualities?url=" + URL)
    assert response.status_code == 200
    body = response.get_json()
    assert body["resume"] == {"position": 0.0, "duration": 0.0,
                              "updated_at": 0, "source": ""}


def test_progress_route_saves_and_returns_200(progress_file, client):
    import bilibili_auth
    import online

    response = client.post("/api/online/progress", json={
        "url": URL, "position": 123.4, "duration": 600})
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True and body["saved"] is True

    records = next(iter(_read_accounts(progress_file).values()))["items"]
    assert records["BV1xx411c7mD"]["position"] == 123.4
    assert records["BV1xx411c7mD"]["duration"] == 600.0

    # 再算一次起播位置:同一条记录能读回来
    context = bilibili_auth.get_auth_context()
    assert online.resume_info(URL, {"duration": 600},
                              context=context)["position"] == 123.4


def test_progress_route_storage_failure_returns_200(progress_file, client,
                                                    monkeypatch):
    """落盘失败也回 200 + saved=false:进度是旁路,不能让播放报错。"""
    import online

    monkeypatch.setattr(online.storage, "write_json", lambda *args, **kwargs: False)
    response = client.post("/api/online/progress", json={
        "url": URL, "position": 12, "duration": 600})
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True and body["saved"] is False


def test_progress_route_exception_returns_200(progress_file, client, monkeypatch):
    import online

    def boom(*args, **kwargs):
        raise RuntimeError("save broken")

    monkeypatch.setattr(online, "save_progress", boom)
    response = client.post("/api/online/progress", json={
        "url": URL, "position": 12, "duration": 600})
    assert response.status_code == 200
    assert response.get_json()["saved"] is False


def test_progress_route_validates_input(client):
    response = client.post("/api/online/progress", json={
        "url": "https://example.com/video/1", "position": 12})
    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_field"

    response = client.post("/api/online/progress", json={
        "url": URL, "position": -1})
    assert response.status_code == 400

    response = client.post("/api/online/progress", json={"position": 1})
    assert response.status_code == 400


# ---------- 6. 静态契约:不新增上游请求 / 不回写 B 站 ----------

def test_no_new_upstream_endpoint_for_resume():
    """续播复用 playurl 的既有字段;探针里的 wbi/v2 候选不落地成新端点。"""
    source = _source("online.py")
    assert "last_play_time" in source and "last_play_cid" in source
    assert "/x/player/wbi/v2" not in source, "不新增候选端点(0 额外请求)"
    # 只读 playurl 字段,绝不向 B 站回写/发心跳
    assert "heartbeat" not in source.lower()
    assert "requests.post" not in source


def test_progress_route_is_a_single_post_endpoint():
    source = _source("app.py")
    assert '@app.route("/api/online/progress", methods=["POST"])' in source
    assert 'body["resume"] = resume' in source, \
        "resume 必须搭在既有 qualities 响应里,而不是新开一个查询接口"
    assert "/api/online/resume" not in source, "不新增进度查询路由"


# ---------- 7. 前端静态契约(行为由 Node 驱动覆盖) ----------

def test_frontend_resume_uses_shared_seek_path():
    src = _player_js()
    assert "ONLINE_SAVE_MIN_SECONDS = 1" in src

    apply_body = js_func_body(src, "openOnlinePlayer", where="player.js")
    assert "onlineResumeAt = resumeSeconds(payload)" in apply_body
    assert "onlineUserSeeked = false" in apply_body

    play_body = js_func_body(src, "playOnlineAt", where="player.js")
    assert "seekTo(onlineResumeAt)" in play_body, \
        "续播必须走既有的绝对位置入口 seekTo(与快捷键/拖动同一条路径)"
    assert "!onlineResumeApplied && !onlineUserSeeked" in play_body, \
        "只应用一次,且用户自己定位后不再抢"
    assert "onlineResumeApplied = true" in play_body

    resume_body = js_func_body(src, "resumeSeconds", where="player.js")
    assert "ratio < 0.01 || ratio > 0.95" in resume_body, \
        "前端再校验一次 1%/95% 阈值(预热缓存里的旧响应)"
    assert "updated_at" not in resume_body, \
        "服务端进度没有时间戳:不要在前端按 updated_at 判定过期"


def test_frontend_saves_progress_without_new_timer():
    src = _player_js()
    save_body = js_func_body(src, "saveOnlineProgress", where="player.js")
    assert "'/api/online/progress'" in save_body
    assert "keepalive" in save_body
    assert "setTimeout" not in save_body and "setInterval" not in save_body, \
        "进度保存不新增定时器(节流挂在既有 timeupdate 上)"
    assert "setInterval" not in src, "整个 player.js 都不该有轮询定时器"

    assert "else if (currentMode === 'online') saveOnlineProgress();" in src, \
        "播放中沿用 SAVE_INTERVAL_MS 的 5 秒节流"
    pause_body = js_func_body(src, "wireVideoEvents", where="player.js")
    assert "if (currentMode === 'online') saveOnlineProgress();" in pause_body, \
        "暂停要立即保存一次"
    close_body = js_func_body(src, "closeLocalPlayer", where="player.js")
    assert "saveOnlineProgress({ keepalive: true })" in close_body, \
        "关闭播放器要 keepalive 保存"
    assert "prefetched.delete(onlineUrl)" in close_body, \
        "关闭后丢掉该视频的预热条目,下次打开才能拿到最新续播位置"


def test_local_resume_logic_untouched():
    """本地视频按 task_id 的既有续播逻辑保持不动。"""
    src = _player_js()
    open_body = js_func_body(src, "openLocalPlayer", where="player.js")
    assert "const resumeAt = readPosition(id);" in open_body
    assert "RESUME_MIN_SECONDS" in open_body
    assert "savePosition(currentId, v.currentTime)" in src
    assert "const POS_PREFIX = 'bd_play_pos:'" in src
