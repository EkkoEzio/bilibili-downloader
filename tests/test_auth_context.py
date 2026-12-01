"""TECH-15 认证上下文一致性(2026-12-01)。

三条改动各自的失效形态(这里逐条钉住):

1. **follow.flush 的在途响应污染** —— 旧实现只有注释声称「账号已切换时请求是
   旧账号发的,结果也绝不入缓存」,代码里**没有任何账号代际判断**。
   在途响应返回后仍会把旧账号的关注态写回 statusByMid 与 DOM 胶囊:
   A 账号已关注 / B 账号未关注的 UP,在 B 登录后显示「已关注」,点一下就把
   取关发给 B。
   行为级断言在 tests/js_runner/auth_context_test.mjs(Node 最小 DOM 桩,
   零 npm 依赖),由本文件以 node 子进程驱动。

2. **下载任务不绑定创建时的认证上下文** —— 任务排队期间切账号,会用**新
   账号的凭据**执行旧任务(偏离 INV-AUTH-02)。修法:任务记录里存创建时的
   认证上下文**键**(只存键,不存凭据),执行时校验;不匹配则任务 failed
   并提示「登录状态已变化,请重新下载」。**旧任务(没有该字段的)必须继续
   能下载**——「上下文未知」不等于「上下文已变」。

3. **online.resolve 吞掉 AuthContextChangedError** —— 旧实现把它吞成
   context=None,结果以「anon」键进缓存:旧账号的结果进了不带身份标记的
   缓存槽。修法:不吞,让它按 INV-AUTH-02 抛出去(路由翻成 409);
   缓存键也不再产生无身份的项。

注意:tests/test_app.py 是单写者文件(其它工作包也在改),所以本包的行为
驱动写在这里,不去碰 test_app.py。
"""
import os

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(BASE, "tests", "js_runner", "auth_context_test.mjs")


# ---------- 公共桩 ----------

_CTX_A = {
    "version": 2, "source": "qr", "fingerprint": "a" * 64,
    "incarnation": "1" * 32, "generation": 1, "authenticated": True,
}
_CTX_B = {
    "version": 2, "source": "qr", "fingerprint": "b" * 64,
    "incarnation": "1" * 32, "generation": 2, "authenticated": True,
}


def _key(context: dict) -> str:
    import bilibili_auth
    return bilibili_auth.context_account_key(context)


@pytest.fixture()
def auth_context_switcher(monkeypatch):
    """把当前认证上下文换成一个可切换的假上下文。

    返回一个 setter:``setter(ctx)`` 之后,``bilibili_auth.get_auth_context``
    与 ``context_identity_key`` 都按这个上下文走。
    """
    import bilibili_auth

    current = {"ctx": dict(_CTX_A)}
    monkeypatch.setattr(bilibili_auth, "get_auth_context",
                        lambda: dict(current["ctx"]))
    return current


# ---------- 1. follow.flush:在途响应不落地 ----------

def test_follow_flush_discards_stale_auth_response(node_driver_factory):
    """切账号后在途的关注状态响应**不落地**(不进 statusByMid、不改 DOM)。

    行为级断言:Node 最小 DOM 桩真实执行 follow.js(零 npm 依赖),
    退出码 0 = 全部通过。
    """
    assert os.path.isfile(DRIVER), "行为驱动脚本要存在"
    proc = node_driver_factory(DRIVER, timeout=120)
    assert proc.returncode == 0, (
        f"关注态在途响应归属断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "stale_response_discarded",
    "normal_response_lands",
    "discarded_batch_requeued",
])
def test_follow_flush_case_ran(node_driver_factory, case_name):
    """每个场景都要真的跑到(防止脚本被改成空跑也报 ALL PASS)。"""
    proc = node_driver_factory(DRIVER, timeout=120)
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    marker = f"[case] {case_name} -> PASS"
    assert marker in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


def test_follow_js_guards_in_flight_responses():
    """静态契约:flush 必须核对认证版本,丢弃时不得写缓存、不得改 DOM。"""
    follow_js = open(os.path.join(BASE, "static", "js", "follow.js"),
                     encoding="utf-8").read()
    assert "auth:changed" in follow_js, "必须挂 auth:changed 监听"
    assert "const requestVersion = authVersion" in follow_js, \
        "请求发起时必须记下认证版本"
    assert "if (authVersion !== requestVersion)" in follow_js, \
        "响应回来时必须核对认证版本,不一致就丢弃"
    # 丢弃必须发生在写缓存之前
    assert follow_js.index("authVersion !== requestVersion") \
        < follow_js.index("if (payloadOk) statusByMid.set"), \
        "代际检查必须早于写缓存,否则旧账号的状态仍会进缓存"


# ---------- 2. 下载任务绑定创建时的认证上下文 ----------

def _mk_task(downloader, task_id, **kw):
    task = {
        "task_id": task_id, "status": "queued", "progress": 0,
        "speed": 0, "eta": 0, "title": "测试视频",
        "url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "label": "", "page": 1, "error": "", "cancel": False,
    }
    task.update(kw)
    downloader._tasks[task_id] = task
    return task


def test_download_task_binds_creation_auth_context(monkeypatch, auth_context_switcher):
    """新建任务要绑定创建时的认证上下文键(只存键,不存凭据)。"""
    import downloader

    auth_context_switcher["ctx"] = dict(_CTX_A)
    task = downloader._new_task(
        "https://www.bilibili.com/video/BV1xx411c7mD", "", 1,
        title="示例", auth_context_key=downloader._current_auth_context_key())

    assert task.get("auth_context_key") == _key(_CTX_A), \
        "任务必须绑定创建时的认证上下文键"
    # 键里绝不能出现凭据
    blob = repr(task)
    for secret in ("SESSDATA", "bili_jct", "Cookie"):
        assert secret not in blob, f"任务记录里不得出现凭据字段:{secret}"


def test_download_task_context_mismatch_fails_with_clear_message(
        monkeypatch, auth_context_switcher):
    """排队期间切了账号:任务必须 failed,并给出明确文案。"""
    import downloader

    auth_context_switcher["ctx"] = dict(_CTX_A)
    task = _mk_task(downloader, "ctxm1",
                     auth_context_key=_key(_CTX_A))
    # 排队期间切到账号 B
    auth_context_switcher["ctx"] = dict(_CTX_B)

    # 不该真的去解析:上下文不匹配必须在解析之前就判死。
    def boom(*args, **kwargs):
        raise AssertionError("上下文不匹配时不得发起解析")

    monkeypatch.setattr(downloader, "parse_video", boom)
    monkeypatch.setattr(downloader, "parse_part", boom)

    downloader._run_download("ctxm1", task["url"], "", [], 1)

    assert task["status"] == "failed", \
        f"上下文不匹配应判 failed,实际 {task['status']}"
    assert "登录状态已变化" in task.get("error", ""), \
        f"失败文案要明确说明登录状态变了,实际:{task.get('error')!r}"
    assert "请重新下载" in task.get("error", ""), \
        f"失败文案要提示重新下载,实际:{task.get('error')!r}"


def test_download_task_same_account_new_generation_still_downloads(
        monkeypatch, auth_context_switcher):
    """同一账号**重新登录**(代际推进)不得让排队中的任务失败。

    代际在来源/账号变化、指纹升级时都会推进( INV-AUTH-03)。重新扫码登录
    同一个账号时,代际变了但账号没变——用新拿到的同一账号凭据下载完全正常。
    绑定键因此不能含代际。
    """
    import downloader
    import yt_dlp

    auth_context_switcher["ctx"] = dict(_CTX_A)
    task = _mk_task(downloader, "regen1", status="downloading",
                     auth_context_key=_key(_CTX_A))
    # 同一账号重新登录:generation 推进,fingerprint 不变
    auth_context_switcher["ctx"] = dict(_CTX_A, generation=9)

    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", "/tmp/bd-tech15")
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))
    # 本用例测的是「认证上下文不匹配才失败」,与 ffmpeg 无关:显式声明
    # 本用例假设 ffmpeg 可用,免得在没装 ffmpeg 的 CI 上被下载前置检查拦下
    # (2026-12-01 CI 首轮实测:ubuntu/macos runner 都没有 ffmpeg)。
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: True)

    class _YDL:
        def __init__(self, opts):
            self._opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            return "ok"

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _YDL)

    downloader._run_download("regen1", task["url"], "",
                             [{"kind": "video", "label": "720P",
                               "format_id": "30064", "height": 720, "tbr": 600},
                              {"kind": "audio", "label": "音频",
                               "format_id": "30216", "tbr": 60}], 1)

    assert task["status"] != "failed", \
        f"同一账号重新登录不应让任务失败:error={task.get('error')!r}"


def test_download_task_different_account_fails(monkeypatch, auth_context_switcher):
    """换成**另一个账号**(指纹不同)必须失败。"""
    import downloader

    auth_context_switcher["ctx"] = dict(_CTX_A)
    task = _mk_task(downloader, "otheracct", auth_context_key=_key(_CTX_A))
    auth_context_switcher["ctx"] = dict(_CTX_B)

    def boom(*args, **kwargs):
        raise AssertionError("上下文不匹配时不得发起解析")

    monkeypatch.setattr(downloader, "parse_video", boom)
    monkeypatch.setattr(downloader, "parse_part", boom)

    downloader._run_download("otheracct", task["url"], "", [], 1)

    assert task["status"] == "failed"
    assert "登录状态已变化" in task.get("error", "")


def test_download_task_without_context_key_still_downloads(
        monkeypatch, auth_context_switcher):
    """**旧任务**(没有该字段的)必须继续能下载。

    「上下文未知」不能当成「上下文已变」:那会让所有历史任务在下一次
    升级后集体失败。
    """
    import downloader
    import yt_dlp

    auth_context_switcher["ctx"] = dict(_CTX_B)
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", "/tmp/bd-tech15")
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))

    class _YDL:
        def __init__(self, opts):
            self._opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            return "ok"

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _YDL)
    # 同上:本用例测「旧任务不被判失败」,与 ffmpeg 无关。
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: True)
    task = _mk_task(downloader, "legacy1", status="downloading")
    assert "auth_context_key" not in task, "旧任务本来就没有这个字段"

    downloader._run_download("legacy1", task["url"], "",
                             [{"kind": "video", "label": "720P",
                               "format_id": "30064", "height": 720, "tbr": 600},
                              {"kind": "audio", "label": "音频",
                               "format_id": "30216", "tbr": 60}], 1)

    assert task["status"] != "failed", \
        f"旧任务必须照常下载,不该因上下文未知被判失败:error={task.get('error')!r}"


def test_download_task_context_key_survives_persistence(tmp_path, monkeypatch):
    """绑定键要能落进 tasks.json 并在重启后读回来。

    实测确认:_normalise_loaded_task 只规范化特定字段,多余字段会保留
    (这里用真实写入 + 重新加载钉住,免得以后有人改 schema 时静默丢掉它)。
    """
    import downloader
    import taskstore

    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    task = downloader._new_task(
        "https://www.bilibili.com/video/BV1xx411c7mD", "", 1,
        title="示例", auth_context_key="qr|abc|def|7")
    created, _dup = taskstore.create_tasks_if_absent([task])
    assert created[0].get("auth_context_key") == "qr|abc|def|7"

    taskstore._tasks.clear()
    taskstore._load_persisted()
    loaded = taskstore.get_task(created[0]["task_id"])
    assert loaded.get("auth_context_key") == "qr|abc|def|7", \
        "绑定键必须能穿过持久化往返"


# ---------- 3. online.resolve 不吞 AuthContextChangedError ----------

def test_online_resolve_raises_on_auth_context_change(monkeypatch):
    """上下文变化时 resolve 必须抛 AuthContextChangedError,而不是静默缓存。"""
    import online
    import bilibili_auth

    monkeypatch.setattr(online, "_parse_cache", {})
    monkeypatch.setattr(online, "_tokens", {})

    def boom():
        raise bilibili_auth.AuthContextChangedError("登录状态已变化，请重试")

    monkeypatch.setattr(online.bilibili_auth, "get_auth_snapshot", boom)

    with pytest.raises(bilibili_auth.AuthContextChangedError):
        online.resolve("https://www.bilibili.com/video/BV1authctxTst")
    assert online._parse_cache == {}, \
        "上下文变化时不得往缓存里写任何东西"


def test_online_resolve_via_api_raises_on_auth_context_change(monkeypatch):
    """直连快速路径取快照时上下文变化,也要抛出去(不回落 yt-dlp)。"""
    import online
    import bilibili_auth

    def boom():
        raise bilibili_auth.AuthContextChangedError("登录状态已变化，请重试")

    monkeypatch.setattr(online.bilibili_auth, "get_auth_snapshot", boom)
    with pytest.raises(bilibili_auth.AuthContextChangedError):
        online._resolve_via_api("https://www.bilibili.com/video/BV1authctxTst")


def test_online_cache_key_has_no_identityless_slot(monkeypatch):
    """缓存键不再产生**无身份**的项。

    口径:只有「压根没有上下文」(None)才叫 anon;未确认身份的上下文
    (未登录 / 只有来源级指纹)仍要落在**带身份标记**的槽位上——那个标记
    含 incarnation 与 generation,不同代际不会共用一个槽。
    """
    import online

    monkeypatch.setattr(online, "_parse_cache", {})
    monkeypatch.setattr(online, "_tokens", {})

    anon = {"version": 2, "source": "none", "fingerprint": "0" * 64,
            "incarnation": "c" * 32, "generation": 3, "authenticated": False}
    monkeypatch.setattr(online.bilibili_auth, "get_auth_snapshot",
                        lambda: (dict(anon), object()))
    monkeypatch.setattr(online, "_resolve_via_api", lambda url: None)
    monkeypatch.setattr(online, "_resolve_via_ytdlp",
                        lambda url, context=None: {
                            "ok": True, "title": "t", "duration": 1,
                            "qualities": [{"label": "720P", "height": 720,
                                           "token": "tk"}], "audio": ""})

    online.resolve("https://www.bilibili.com/video/BV1anonctxTst")

    keys = [k for k in online._parse_cache]
    assert len(keys) == 1, f"解析结果应缓存一次,实际键:{keys}"
    cache_key = keys[0][0]
    assert cache_key != "anon", \
        "未确认身份的上下文也要有身份标记键,不能落进不带身份的裸 anon 槽"
    # 标记里必须带 incarnation 与 generation:否则两代匿名上下文共用一槽。
    assert anon["incarnation"] in cache_key, \
        f"缓存键要带 incarnation,实际 {cache_key!r}"
    assert str(anon["generation"]) in cache_key, \
        f"缓存键要带 generation,实际 {cache_key!r}"


def test_online_resolve_never_writes_bare_anon_slot(monkeypatch):
    """没有上下文(None)时不得往裸 "anon" 槽里写。

    裸 anon 槽无法区分账号:旧账号的解析结果会被下一个会话直接取用
    (INV-AUTH-02)。宁可每次重解析,也不共用一个不带身份的槽。
    """
    import online

    monkeypatch.setattr(online, "_parse_cache", {})
    monkeypatch.setattr(online, "_tokens", {})

    monkeypatch.setattr(online.bilibili_auth, "get_auth_snapshot",
                        lambda: (None, object()))
    monkeypatch.setattr(online, "_resolve_via_api", lambda url: None)
    monkeypatch.setattr(online, "_resolve_via_ytdlp",
                        lambda url, context=None: {
                            "ok": True, "title": "t", "duration": 1,
                            "qualities": [{"label": "720P", "height": 720,
                                           "token": "tk"}], "audio": ""})

    online.resolve("https://www.bilibili.com/video/BV1nonectxTst")

    assert online._parse_cache == {}, \
        f"没有上下文时不得写缓存,实际:{list(online._parse_cache)}"


def test_online_context_key_distinguishes_generations():
    """不同代际的匿名上下文必须落在不同的键上。"""
    import online

    gen1 = {"version": 2, "source": "none", "fingerprint": "0" * 64,
            "incarnation": "c" * 32, "generation": 1, "authenticated": False}
    gen2 = dict(gen1, generation=2)
    assert online._context_key_of(gen1) != online._context_key_of(gen2), \
        "两代匿名上下文不能共用一个缓存槽"


# ---------- 路由层:409 auth_context_changed ----------

def test_online_qualities_route_returns_409_on_auth_context_change(monkeypatch):
    """路由把 AuthContextChangedError 翻成 409 auth_context_changed。

    app.py 的 api_errors 已经映射了这个异常(既有能力),这里钉住「路由
    不再把旧账号的结果当成功返回」。
    """
    import app as app_module
    import online
    import bilibili_auth

    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()

    def boom(url):
        raise bilibili_auth.AuthContextChangedError("登录状态已变化，请重试")

    monkeypatch.setattr(online, "resolve", boom)
    r = client.get("/api/online/qualities?url=https://www.bilibili.com/video/BV1x")
    assert r.status_code == 409, f"应为 409,实际 {r.status_code}"
    body = r.get_json()
    assert body.get("ok") is False
    assert body.get("code") == "auth_context_changed", \
        f"错误码要稳定,实际 {body.get('code')!r}"
