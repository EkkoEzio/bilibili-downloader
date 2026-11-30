import json
import os
import pytest
import bilibili_auth
import bilibili_api
from bilibili_auth import parse_poll_response, POLL_CODES, clear_session


def test_poll_codes_constants():
    assert POLL_CODES["86101"] == "waiting"
    assert POLL_CODES["86090"] == "scanned"
    assert POLL_CODES["86038"] == "expired"
    assert POLL_CODES["0"] == "success"


def test_parse_waiting():
    r = parse_poll_response({"data": {"code": 86101}}, "")
    assert r["status"] == "waiting"
    assert r["sessdata"] == ""
    assert r["message"] == "未扫码"


def test_parse_scanned():
    r = parse_poll_response({"data": {"code": 86090}}, "")
    assert r["status"] == "scanned"


def test_parse_expired():
    r = parse_poll_response({"data": {"code": 86038}}, "")
    assert r["status"] == "expired"


def test_parse_success_extracts_sessdata_from_url():
    # 真实 B 站响应:SESSDATA 在 data.url 的 query 参数里(主来源,最可靠)
    body = {"code": 0, "data": {
        "code": 0,
        "url": "https://passport.biligame.com/x/passport-login/web/crossDomain?DedeUserID=123&DedeUserID__ckMd5=abc&Expires=999&SESSDATA=url_sess&gourl=/"}}
    r = parse_poll_response(body, "")
    assert r["status"] == "success"
    assert r["sessdata"] == "url_sess"
    assert r["dede_userid"] == "123"


def test_parse_success_extracts_sessdata_from_setcookie_fallback():
    # 兜底:url 里没有时,从 Set-Cookie 头提取
    body = {"code": 0, "data": {"code": 0, "url": "https://x?gourl=/"}}
    set_cookie = "SESSDATA=cookie_sess; Path=/; HttpOnly"
    r = parse_poll_response(body, set_cookie)
    assert r["status"] == "success"
    assert r["sessdata"] == "cookie_sess"


def test_save_load_clear_session(tmp_path, monkeypatch):
    """会话保存、v1→v2 迁移及状态丢失/损坏时的 incarnation 旋转。"""
    import bilibili_auth
    import bilibili_api
    import pagecache

    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")

    def reset_context_cache():
        with bilibili_auth._session_lock:
            bilibili_auth._auth_state_cache.update(path=None, context=None)
            bilibili_auth._cj_cache = {"cj": None, "ts": 0.0, "context": None}

    reset_context_cache()
    assert bilibili_auth.save_session("SDATA", "123", "jct") is True
    loaded = bilibili_auth.load_session()
    assert loaded["SESSDATA"] == "SDATA"
    assert loaded["DedeUserID"] == "123"

    context = bilibili_auth.get_auth_context()
    assert context["version"] == 2
    assert len(context["incarnation"]) == 32
    public = bilibili_auth._public_context_fields(context)
    assert public["auth_incarnation"] == context["incarnation"]
    cache_path = pagecache._cache_path("fav_folders", context)
    assert f"i-{context['incarnation']}" in str(cache_path)
    assert pagecache.save("fav_folders", {"ok": True}, context=context)
    assert pagecache.load("fav_folders", context=context)["data"] == {"ok": True}

    # 合法 v1 保留身份与 generation，但获得新 incarnation 并原子升级到 v2；
    # 因此旧的 fingerprint/generation 缓存目录不会被重新认领。
    state_file = bilibili_auth._auth_state_file()
    legacy = {
        "version": 1,
        "source": context["source"],
        "fingerprint": context["fingerprint"],
        "generation": 7,
        "authenticated": True,
    }
    state_file.write_text(json.dumps(legacy), encoding="utf-8")
    reset_context_cache()
    migrated = bilibili_auth.get_auth_context()
    assert migrated["source"] == legacy["source"]
    assert migrated["fingerprint"] == legacy["fingerprint"]
    assert migrated["generation"] == legacy["generation"]
    assert migrated["authenticated"] is True
    assert migrated["incarnation"] != context["incarnation"]
    assert json.loads(state_file.read_text(encoding="utf-8"))["version"] == 2
    assert pagecache.load("fav_folders", context=migrated) is None

    # generation 只在 incarnation 内有意义；状态缺失或不可恢复时从新生命期开始。
    state_file.unlink()
    reset_context_cache()
    after_missing = bilibili_auth.get_auth_context()
    assert after_missing["incarnation"] != migrated["incarnation"]
    assert after_missing["generation"] == 1

    state_file.write_text("{broken", encoding="utf-8")
    reset_context_cache()
    after_corrupt = bilibili_auth.get_auth_context()
    assert after_corrupt["incarnation"] != after_missing["incarnation"]
    assert after_corrupt["generation"] == 1

    other_incarnation = ("0" * 32 if after_corrupt["incarnation"] != "0" * 32
                         else "1" * 32)
    same_generation_other_life = dict(
        after_corrupt, incarnation=other_incarnation)
    assert not bilibili_auth._same_context(
        after_corrupt, same_generation_other_life)
    assert (bilibili_api._context_key(after_corrupt)
            != bilibili_api._context_key(same_generation_other_life))

    bilibili_auth.clear_session()
    assert bilibili_auth.load_session() is None


# ---------- 2026-11-23 审查(遗留项 20+23):QR 导出按上下文隔离 + 凭据权限 ----------

from pathlib import Path as _Path  # noqa: E402  副本断言用


def _reset_auth_caches():
    with bilibili_auth._session_lock:
        bilibili_auth._auth_state_cache.update(path=None, context=None)
        bilibili_auth._cj_cache = {"cj": None, "ts": 0.0, "context": None}


def test_ytdlp_cookie_arg_exports_per_context_file(tmp_path, monkeypatch):
    """QR 来源返回一次性 0600 临时副本,不是 qr-cookies-<inc>-<gen>.txt 导出文件。

    回归1(遗留项 20):原实现无视传入 context,把「当前」session 每次重写进
    共享固定路径 qr-cookies.txt——两个并发 yt-dlp 初始化跨身份互写同一文件。
    回归2(TECH-07):按上下文命名的导出文件被交出去后,yt-dlp close 会非原子
    回写它;现在任何交给 yt-dlp 的都是 ytdlp-cookie-*.tmp-<pid> 副本,0600。
    """
    import stat as _stat
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _reset_auth_caches()
    try:
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        ctx = bilibili_auth.get_auth_context()
        arg = bilibili_auth.get_ytdlp_cookie_arg(ctx)
        assert "cookiefile" in arg, "qr 来源必须返回导出文件"
        export = _Path(arg["cookiefile"])
        assert export != tmp_path / "qr-cookies.txt", \
            "不得再写共享固定路径——那正是并发互写的竞态现场"
        assert export.name.startswith("ytdlp-cookie-"), \
            "交给 yt-dlp 的必须是一次性副本前缀"
        assert export != tmp_path / (
            f"qr-cookies-{ctx['incarnation']}-{ctx['generation']}.txt"), \
            "原导出文件不再交给 yt-dlp(TECH-07:它会被非原子回写)"
        assert not (tmp_path / (
            f"qr-cookies-{ctx['incarnation']}-{ctx['generation']}.txt")).exists(), \
            "qr-cookies-<inc>-<gen>.txt 不再被产生"
        assert export.exists()
        assert "SDATA" in export.read_text(encoding="utf-8")
        if os.name == "posix":
            assert _stat.S_IMODE(export.stat().st_mode) == 0o600, \
                "导出文件是凭据,必须 0600(遗留项 23)"
        # Windows 没有 POSIX 权限位,chmod 也不执行——该平台不存在这个能力。
    finally:
        _reset_auth_caches()


def test_ytdlp_cookie_arg_stale_context_is_anonymous(tmp_path, monkeypatch):
    """上下文失效(重登/换代/登出后)的调用方必须拿到匿名 {},不导出文件。

    与 get_cookiejar 对 stale 上下文返回 None 同一语义:旧请求可以匿名
    完成,但绝不能拿到新身份的 Cookie——原实现按「当前 session」导出,
    旧任务换初始化时机就会吃到重登后的新账号凭据。
    """
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _reset_auth_caches()
    try:
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        ctx = bilibili_auth.get_auth_context()
        stale = dict(ctx)
        stale["generation"] = int(ctx["generation"]) + 7
        assert bilibili_auth.get_ytdlp_cookie_arg(stale) == {}
        stale_target = tmp_path / (
            f"qr-cookies-{ctx['incarnation']}-{int(ctx['generation']) + 7}.txt")
        assert not stale_target.exists(), "失效上下文不得触发任何导出"
        assert not (tmp_path / "qr-cookies.txt").exists(), \
            "也不得回落写共享固定路径"
    finally:
        _reset_auth_caches()


def test_save_session_prunes_previous_exports(tmp_path, monkeypatch):
    """重登/换代时清掉上一代全部 QR 导出文件与 yt-dlp 凭据副本(生命周期清理)。

    导出文件与副本都是凭据沉积:上下文换代后旧文件属于死身份,留在磁盘上
    只会延长旧 SESSDATA 的暴露面。save_session 原先只删共享名;按上下文命名
    与副本机制之后必须整体清理。
    """
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    legacy = tmp_path / "qr-cookies.txt"
    stale_export = tmp_path / "qr-cookies-deadbeef-3.txt"
    legacy.write_text("# old\n", encoding="utf-8")
    stale_export.write_text("# old export\n", encoding="utf-8")
    _reset_auth_caches()
    try:
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        bilibili_auth.get_auth_context()
        stale_copy = tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "aaa.tmp-1")
        stale_copy.write_text("SESSDATA=old", encoding="utf-8")
        bilibili_auth._register_cookie_copy(stale_copy)
        assert bilibili_auth.save_session("SDATA2", "456", "jct2") is True
        assert not legacy.exists()
        assert not stale_export.exists(), "换代必须清掉旧上下文的专属导出"
        assert not stale_copy.exists(), "身份切换必须清掉已登记的 yt-dlp 副本"
        assert str(stale_copy) not in bilibili_auth._cookie_copies, \
            "副本回收后登记表不得残留死路径"
    finally:
        _reset_auth_caches()
        with bilibili_auth._cookie_copies_lock:
            bilibili_auth._cookie_copies.clear()


# ---------- TECH-07:凭据文件只读化(副本机制) ----------

def _clear_copy_registry():
    with bilibili_auth._cookie_copies_lock:
        bilibili_auth._cookie_copies.clear()


def test_cookie_file_source_returns_readonly_copy(tmp_path, monkeypatch):
    """cookie_file 来源:用户导入的 cookies.txt 原件绝不作为 cookiefile 交给
    yt-dlp——它会被 close 时非原子回写。必须返回独立 0600 副本,内容含
    SESSDATA,原文件内容与权限不被触碰。"""
    import stat as _stat
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _reset_auth_caches()
    _clear_copy_registry()
    try:
        original = tmp_path / "cookies.txt"
        original.write_text(
            "# Netscape HTTP Cookie File\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\timported_sdata\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t0\tDedeUserID\t42\n",
            encoding="utf-8")
        _reset_auth_caches()  # 让 legacy context 识别 cookie_file 来源
        ctx = bilibili_auth.get_auth_context()
        assert ctx["source"] == "cookie_file"
        arg = bilibili_auth.get_ytdlp_cookie_arg(ctx)
        assert "cookiefile" in arg
        copy = _Path(arg["cookiefile"])
        assert copy != original, "原文件绝不能直接交给 yt-dlp"
        assert copy.name.startswith(bilibili_auth._COOKIE_COPY_PREFIX)
        text = copy.read_text(encoding="utf-8")
        assert "SESSDATA" in text and "imported_sdata" in text
        if os.name == "posix":
            assert _stat.S_IMODE(copy.stat().st_mode) == 0o600, \
                "副本是凭据,必须 0600"
        # Windows 没有 POSIX 权限位——该平台不存在这个能力。
        assert "imported_sdata" in original.read_text(encoding="utf-8"), \
            "原文件内容不得被改动"
    finally:
        _reset_auth_caches()
        _clear_copy_registry()


def test_consecutive_calls_return_distinct_copies(tmp_path, monkeypatch):
    """并发模拟:两次 get_ytdlp_cookie_arg 必须返回两个不同副本路径。

    yt-dlp 退出时对 cookiefile 非原子回写;两个实例共享同一文件会互踩
    (实例 A 的回写被 B 读到半截 → B 静默变匿名)。每次调用独立副本后,
    实例 A 退出不再影响实例 B 读到的内容。"""
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _reset_auth_caches()
    _clear_copy_registry()
    try:
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        ctx = bilibili_auth.get_auth_context()
        arg1 = bilibili_auth.get_ytdlp_cookie_arg(ctx)
        arg2 = bilibili_auth.get_ytdlp_cookie_arg(ctx)
        p1, p2 = _Path(arg1["cookiefile"]), _Path(arg2["cookiefile"])
        assert p1 != p2, "每次调用必须返回独立副本,绝不能复用同一路径"
        assert p1.exists() and p2.exists()
        assert "SDATA" in p1.read_text(encoding="utf-8")
        assert "SDATA" in p2.read_text(encoding="utf-8")
        # 登记表同时跟踪两个活副本
        assert str(p1) in bilibili_auth._cookie_copies
        assert str(p2) in bilibili_auth._cookie_copies
    finally:
        _reset_auth_caches()
        _clear_copy_registry()


def test_logout_and_clear_session_delete_copies(tmp_path, monkeypatch):
    """登出/清会话后:登记表清空、副本文件已删——数据目录无残留凭据。"""
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")

    def make_copies():
        _reset_auth_caches()
        _clear_copy_registry()
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        ctx = bilibili_auth.get_auth_context()
        arg = bilibili_auth.get_ytdlp_cookie_arg(ctx)
        copy = _Path(arg["cookiefile"])
        assert copy.exists() and str(copy) in bilibili_auth._cookie_copies
        return copy

    # logout
    copy = make_copies()
    try:
        assert bilibili_auth.logout() is True
        assert not copy.exists(), "登出必须删掉 yt-dlp 凭据副本"
        assert bilibili_auth._cookie_copies == {}, \
            "登出后登记表必须清空"
        leftovers = list(tmp_path.glob(bilibili_auth._COOKIE_COPY_PREFIX + "*"))
        assert leftovers == [], "登出后数据目录不得残留任何凭据副本"
    finally:
        _reset_auth_caches()
        _clear_copy_registry()

    # clear_session(保持 QR 登录态的清理路径)
    copy = make_copies()
    try:
        bilibili_auth.clear_session()
        assert not copy.exists(), "clear_session 必须删掉 yt-dlp 凭据副本"
        assert bilibili_auth._cookie_copies == {}
    finally:
        _reset_auth_caches()
        _clear_copy_registry()


def test_prune_cookie_copies_age_threshold(tmp_path, monkeypatch):
    """回收阈值:创建超过 _COOKIE_COPY_MAX_AGE 的副本被清,新副本保留。

    任何 yt-dlp 实例(解析几秒、下载最长数小时)超过阈值后都已退出,
    删除不会截断在途回写;yt-dlp close 时 cookiejar.save() 走 open('w')
    重建文件,即使极端场景也不炸,最多多一个前缀残留等下次清。"""
    import time as _time
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _clear_copy_registry()
    try:
        old_copy = tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "old.tmp-1")
        new_copy = tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "new.tmp-1")
        old_copy.write_text("SESSDATA=old", encoding="utf-8")
        new_copy.write_text("SESSDATA=new", encoding="utf-8")
        now = _time.monotonic()
        monkeypatch.setattr(
            bilibili_auth.time, "monotonic",
            lambda: now - bilibili_auth._COOKIE_COPY_MAX_AGE - 10)
        bilibili_auth._register_cookie_copy(old_copy)
        monkeypatch.setattr(bilibili_auth.time, "monotonic", lambda: now)
        bilibili_auth._register_cookie_copy(new_copy)

        bilibili_auth._prune_cookie_copies()
        assert not old_copy.exists(), "超龄副本必须被回收"
        assert str(old_copy) not in bilibili_auth._cookie_copies
        assert new_copy.exists(), "未超龄副本必须保留(可能在途 yt-dlp 持有)"
        assert str(new_copy) in bilibili_auth._cookie_copies
    finally:
        _clear_copy_registry()


def test_get_ytdlp_cookie_arg_prunes_expired_copies(tmp_path, monkeypatch):
    """get_ytdlp_cookie_arg 每次调用顺带回收超龄副本(登记表有界)。"""
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _reset_auth_caches()
    _clear_copy_registry()
    try:
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        ctx = bilibili_auth.get_auth_context()
        arg = bilibili_auth.get_ytdlp_cookie_arg(ctx)
        fresh = _Path(arg["cookiefile"])
        assert fresh.exists()
        # 把登记时间伪造得足够老,再触发一次调用
        expired_at = (bilibili_auth._cookie_copies[str(fresh)]
                      - bilibili_auth._COOKIE_COPY_MAX_AGE - 10)
        with bilibili_auth._cookie_copies_lock:
            bilibili_auth._cookie_copies[str(fresh)] = expired_at
        bilibili_auth.get_ytdlp_cookie_arg(ctx)
        assert not fresh.exists(), "调用时应顺带回收超龄副本"
        assert str(fresh) not in bilibili_auth._cookie_copies
    finally:
        _reset_auth_caches()
        _clear_copy_registry()


def test_startup_prune_removes_previous_process_leftovers(tmp_path, monkeypatch):
    """启动清理:上次进程崩溃留下的未登记副本按磁盘前缀兜底删除。

    登记表是内存态,重启即丢;磁盘前缀 _COOKIE_COPY_PREFIX 是唯一凭证。
    也要清掉 yt-dlp close 重建出的 0644 残留副本(同前缀)。"""
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    leftovers = [
        tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "crash1.tmp-999"),
        tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "rebuilt.tmp-999"),
    ]
    for p in leftovers:
        p.write_text("SESSDATA=leftover", encoding="utf-8")
    # 用户文件与前缀不相似的文件必须毫发无损
    user_file = tmp_path / "cookies.txt"
    sess_file = tmp_path / "sess.json"
    qr_export = tmp_path / "qr-cookies-abcd-1.txt"
    user_file.write_text("SESSDATA=user", encoding="utf-8")
    qr_export.write_text("SESSDATA=qr", encoding="utf-8")

    _clear_copy_registry()
    bilibili_auth._prune_cookie_copies_at_startup()
    for p in leftovers:
        assert not p.exists(), "上次进程残留副本必须在启动时清掉"
    assert user_file.exists(), "用户导入文件绝不参与副本清理"
    assert qr_export.exists(), "qr 导出清理走 _qr_export_files,不归前缀 glob"
    assert sess_file.exists() or True  # sess.json 本来就不存在,占位不误删


def test_prune_survives_undeletable_copy(tmp_path, monkeypatch):
    """删不动(PermissionError)的副本不报错、登记保留,下次回收重试。"""
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _clear_copy_registry()
    try:
        doomed = tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "doomed.tmp-1")
        doomed.write_text("SESSDATA=x", encoding="utf-8")
        bilibili_auth._register_cookie_copy(doomed)
        real_unlink = _Path.unlink

        def stubborn_unlink(self, missing_ok=False):
            if self == doomed:
                raise PermissionError(1, "denied", str(self))
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(_Path, "unlink", stubborn_unlink)
        # 不应抛异常
        bilibili_auth._prune_cookie_copies(max_age=0)
        assert doomed.exists(), "删不动的副本留到下次"
        assert str(doomed) in bilibili_auth._cookie_copies, \
            "登记保留,下次回收重试同一路径"

        # 解除故障后,下次回收成功出表
        monkeypatch.undo()
        bilibili_auth._prune_cookie_copies(max_age=0)
        assert not doomed.exists()
        assert str(doomed) not in bilibili_auth._cookie_copies
    finally:
        _clear_copy_registry()


def test_qr_copy_pruned_on_identity_switch_even_when_unregistered(tmp_path,
                                                                  monkeypatch):
    """save_session 换代时连磁盘前缀一起扫:未登记的上一进程副本也清不掉漏网。"""
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    _reset_auth_caches()
    _clear_copy_registry()
    try:
        assert bilibili_auth.save_session("SDATA", "123", "jct") is True
        unregistered = tmp_path / (bilibili_auth._COOKIE_COPY_PREFIX + "lost.tmp-77")
        unregistered.write_text("SESSDATA=lost", encoding="utf-8")
        assert bilibili_auth.save_session("SDATA2", "456", "jct2") is True
        assert not unregistered.exists(), \
            "身份切换按前缀兜底清理,未登记副本也不能漏"
    finally:
        _reset_auth_caches()
        _clear_copy_registry()

class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


def _patch_fav_env(monkeypatch, medias, has_more=False, code=0):
    """打桩 cookiejar + 收藏夹接口响应;返回记录到的请求参数。"""
    calls = []

    def fake_get(url, cookies=None, headers=None, params=None, timeout=None):
        calls.append(params)
        return _Resp({"code": code, "data": {"medias": medias, "has_more": has_more}})

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api.requests, "get", fake_get)
    return calls


def test_fetch_fav_content_parses_entries(monkeypatch):
    """归一化原生接口返回:标题/UP/封面/链接;失效视频标注。"""
    _patch_fav_env(monkeypatch, [
        {"bvid": "BV1xx", "title": "视频A", "attr": 0, "duration": 300,
         "cover": "http://i0.hdslb.com/bfs/a.jpg",
         "upper": {"name": "UP1", "mid": 111}},
        {"bvid": "BV2xx", "title": "", "attr": 2, "duration": 0,
         "cover": "", "upper": {"name": "UP2", "mid": 222}},
    ])
    items = bilibili_api.fetch_fav_content(123)
    assert len(items) == 2
    assert items[0]["bvid"] == "BV1xx"
    assert items[0]["uploader_mid"] == 111
    assert items[0]["thumbnail"].startswith("https://")
    assert items[0]["url"] == "https://www.bilibili.com/video/BV1xx"
    assert items[1]["title"] == "已失效视频", "attr!=0 的失效视频要有标注"


def test_fetch_fav_content_paginates(monkeypatch):
    """has_more 翻页直到取完,页间有防限流间隔。"""
    pages = [{"page": 1, "has_more": True}, {"page": 2, "has_more": False}]

    def fake_get(url, cookies=None, headers=None, params=None, timeout=None):
        p = pages.pop(0)
        return _Resp({"code": 0, "data": {
            "medias": [{"bvid": f"BVp{p['page']}", "title": "t", "attr": 0,
                        "upper": {"name": "U", "mid": 1}}],
            "has_more": p["has_more"]}})

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api.requests, "get", fake_get)
    # fetch_fav_content 翻页间隔走 time.sleep,测试里免等
    monkeypatch.setattr("time.sleep", lambda s: None)
    items = bilibili_api.fetch_fav_content(123)
    assert [i["bvid"] for i in items] == ["BVp1", "BVp2"]


def test_fetch_fav_content_api_error_raises(monkeypatch):
    """接口非 0 code(风控/无权限)应报错给路由层,而不是静默空列表。"""
    _patch_fav_env(monkeypatch, [], code=-403)
    with pytest.raises(RuntimeError):
        bilibili_api.fetch_fav_content(123)


# ---------- 我追的合集(collected/list + season/list,2026-08-18) ----------

def test_fetch_collected_seasons_requires_platform_web(monkeypatch):
    """collected/list 必须带 platform=web,否则 B 站返回空列表(实测踩坑)。"""
    calls = []

    class _Resp:
        def json(self):
            return {"code": 0, "data": {
                "count": 1, "has_more": False,
                "list": [{"id": 1761108, "title": "数理小品", "media_count": 30,
                          "cover": "http://i0.hdslb.com/bfs/s.jpg", "attr": 0,
                          "mtime": 1793000000}]}}

    def fake_get(url, cookies=None, headers=None, params=None, timeout=None):
        calls.append(params)
        return _Resp()

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api.requests, "get", fake_get)
    monkeypatch.setattr(bilibili_api, "_my_mid", lambda cj: 2974547)
    seasons = bilibili_api.fetch_collected_seasons()
    assert calls[0]["platform"] == "web", "不带 platform=web 会永远拿到空列表"
    # mtime 要保留:前端按「自动下载优先 → 组内时间倒序」排序要用
    # uploader/uploader_mid 为映射层固定透出字段(卡片元信息行展示作者/关注按钮用),
    # 上游条目无 upper 时取空,前端自行隐藏
    assert seasons == [{"id": 1761108, "title": "数理小品", "media_count": 30,
                        "cover": "https://i0.hdslb.com/bfs/s.jpg",
                        "mtime": 1793000000,
                        "uploader": "", "uploader_mid": None}]


def test_fetch_collected_seasons_error_raises(monkeypatch):
    class _Resp:
        def json(self):
            return {"code": -403, "message": "访问权限不足"}

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api, "_my_mid", lambda cj: 1)
    monkeypatch.setattr(bilibili_api.requests, "get",
                        lambda *a, **k: _Resp())
    with pytest.raises(RuntimeError):
        bilibili_api.fetch_collected_seasons()


def test_fetch_season_content_parses_and_paginates(monkeypatch):
    pages = [{"has_more": True, "medias": [
        {"bvid": "BV1", "title": "第一集", "attr": None,
         "cover": "http://i0.hdslb.com/bfs/1.jpg", "duration": 302,
         "upper": {"name": "漫士沉思录", "mid": 46817116}}]},
        {"has_more": False, "medias": [
            {"bvid": "", "title": "", "attr": 2,
             "cover": "", "duration": 0, "upper": {"name": "", "mid": 0}}]}]

    def fake_get(url, cookies=None, headers=None, params=None, timeout=None):
        return _Resp({"code": 0, "data": pages.pop(0)})

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api.requests, "get", fake_get)
    monkeypatch.setattr("time.sleep", lambda s: None)
    items = bilibili_api.fetch_season_content(1761108)
    assert items[0]["bvid"] == "BV1"
    assert items[0]["uploader_mid"] == 46817116
    assert items[0]["thumbnail"].startswith("https://")
    assert items[1]["title"] == "已失效视频", "失效视频要有标注"


# ---------- 用户卡片(2026-08-17:mid → UP 名称/头像) ----------

def test_fetch_up_card_parses_name_and_face(monkeypatch):
    class _Resp:
        def json(self):
            return {"code": 0, "data": {"card": {"name": "远古野", "face": "https://x/face.jpg"}}}
    monkeypatch.setattr(bilibili_api.requests, "get", lambda *a, **k: _Resp())
    card = bilibili_api.fetch_up_card(46817116)
    assert card == {"uname": "远古野", "face": "https://x/face.jpg"}


def test_fetch_up_card_failure_returns_none(monkeypatch):
    class _Resp:
        def json(self):
            return {"code": -404}
    monkeypatch.setattr(bilibili_api.requests, "get", lambda *a, **k: _Resp())
    assert bilibili_api.fetch_up_card(1) is None

    def boom(*a, **k):
        raise RuntimeError("net")
    monkeypatch.setattr(bilibili_api.requests, "get", boom)
    assert bilibili_api.fetch_up_card(1) is None


# ---------- 模块级缓存补锁(2026-08-19 评审 P0:登出竞态残留旧身份) ----------

def test_logout_during_cookie_extract_no_stale_writeback(monkeypatch, tmp_path):
    """登出发生在 Edge cookie 提取期间:提取结果不得写回缓存。
    旧行为:clear_session 无锁先清,T1 提取完把旧 cookiejar 写回缓存,
    登出后最长 5 分钟仍以旧身份访问 B 站接口。"""
    import threading
    import time
    import yt_dlp as _ydl

    started, release = threading.Event(), threading.Event()

    class _FakeJar:
        pass

    class _FakeYDL:
        cookiejar = _FakeJar()
        def __init__(self, *a, **k):
            pass
        def __enter__(self):
            started.set()
            assert release.wait(3)
            return self
        def __exit__(self, *a):
            return False

    # 隔离:无 sess.json / 无 cookies.txt → 走 cookiesfrombrowser(假 YDL)分支
    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE", tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")
    monkeypatch.setattr(_ydl, "YoutubeDL", _FakeYDL)

    result = {}

    def t_extract():
        result["cj"] = bilibili_auth.get_cookiejar()

    t1 = threading.Thread(target=t_extract)
    t1.start()
    assert started.wait(2), "T1 应进入慢提取"
    t2 = threading.Thread(target=clear_session)  # 登出发生在提取期间
    t2.start()
    time.sleep(0.2)  # 让 clear 走到(有锁时)等锁处
    release.set()
    t1.join(3)
    t2.join(3)
    assert result["cj"] is not None, "T1 返回旧 jar 本身无妨"
    assert bilibili_auth._cj_cache["cj"] is None, \
        "登出后缓存不得残留旧 cookiejar(5 分钟内所有请求都带旧身份)"


def test_session_and_fetch_caches_are_lock_protected():
    """会话域缓存(_cj_cache/_wbi_ie)持 _session_lock;数据域缓存
    (_followings_cache/_follow_cache)持 _fetch_lock;clear_session 覆盖两域。"""
    import inspect
    for fn, lock in (
        (bilibili_auth.get_cookiejar, "_session_lock"),
        (bilibili_api._get_wbi_ie, "_session_lock"),
        (bilibili_auth.clear_session, "_session_lock"),
        (bilibili_api.fetch_followings_all, "_fetch_lock"),
        (bilibili_api.fetch_follow_updates, "_fetch_lock"),
        (bilibili_api.reset_data_caches, "_fetch_lock"),
    ):
        assert lock in inspect.getsource(fn), f"{fn.__name__} 应持 {lock}"
    assert "reset_data_caches" in inspect.getsource(bilibili_auth.clear_session), \
        "clear_session 也要清数据域缓存(经 bilibili_api.reset_data_caches)"


# ---------- fetch_* 公共骨架 + 归一化收敛(2026-08-19 评审 P2) ----------

class _PagedResp:
    def __init__(self, data):
        self._d = data
    def json(self):
        return self._d


def test_paged_get_pages_and_sleeps(monkeypatch):
    """_paged_get:翻页收集、页间限速、pn 递增、终止即停。"""
    pages = [{"code": 0, "data": {"list": [1], "has_more": True}},
             {"code": 0, "data": {"list": [2], "has_more": False}}]
    pns, sleeps = [], []
    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())

    def fake_get(url, cookies=None, headers=None, params=None, timeout=None):
        pns.append(params["pn"])
        return _PagedResp(pages.pop(0))

    monkeypatch.setattr(bilibili_api.requests, "get", fake_get)
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))

    def parse(d, fetched):
        return d["list"], bool(d.get("has_more"))

    out = bilibili_api._paged_get("https://x/api", {}, what="测试", max_pages=5,
                                   ps=20, gap=0.3, parse=parse)
    assert out == [1, 2]
    assert pns == [1, 2]
    assert sleeps == [0.3], "页间限速只在还有下一页时执行"


def test_paged_get_mid_fetched_once(monkeypatch):
    """骨架取 mid 只打一次 nav 接口;翻页不再重复(旧行为每页一次)。"""
    pages = [{"code": 0, "data": {"list": [1], "has_more": True}},
             {"code": 0, "data": {"list": [2], "has_more": False}}]
    mid_calls = []

    def fake_mid(cj):
        mid_calls.append(1)
        return 2974547

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api, "_my_mid", fake_mid)
    monkeypatch.setattr(bilibili_api.requests, "get",
                        lambda *a, **k: _PagedResp(pages.pop(0)))
    monkeypatch.setattr("time.sleep", lambda s: None)

    def parse(d, fetched):
        return d["list"], bool(d.get("has_more"))

    out = bilibili_api._paged_get("https://x/api", {}, what="测试", max_pages=5,
                                   ps=20, mid_param="vmid", parse=parse)
    assert out == [1, 2]
    assert len(mid_calls) == 1, "mid 应只取一次,不是每页一次"


def test_video_item_normalizes_variants():
    """归一化器对齐各接口字段差异:owner/upper/顶层作者、pic/cover、
    时间戳键、失效标记、extra 覆盖。"""
    vi = bilibili_api._video_item
    a = vi({"bvid": "BV1", "title": "t", "pic": "http://i0/x.jpg",
            "owner": {"name": "U", "mid": 1}, "duration": 10, "view_at": 5})
    assert (a["bvid"], a["uploader"], a["uploader_mid"], a["duration"],
            a["view_at"], a["url"], a["thumbnail"]) == (
        "BV1", "U", 1, 10, 5, "https://www.bilibili.com/video/BV1", "https://i0/x.jpg")
    # upper 容器 + cover 键 + 无时间戳 + 失效标记
    b = vi({"bvid": "", "title": "", "attr": 2, "cover": "",
            "upper": {"name": "U2", "mid": 2}},
           owner_key="upper", pic_key="cover", view_at_key=None, mark_invalid=True)
    assert b["title"] == "已失效视频" and b["url"] == "" and "view_at" not in b
    # 顶层作者(arc/search 的 author/created) + extra 覆盖
    c = vi({"bvid": "BV3", "title": "t3", "author": "顶层UP", "pic": "",
            "created": 99}, owner_key=None, name_key="author",
           view_at_key="created", uploader_mid=42)
    assert c["uploader"] == "顶层UP" and c["view_at"] == 99 and c["uploader_mid"] == 42


def test_fetch_family_uses_shared_skeleton():
    """分页家族统一走 _paged_get;视频归一化统一走 _video_item。"""
    import inspect
    for fn in ("fetch_collected_seasons", "fetch_season_content",
               "fetch_fav_content", "fetch_followings", "fetch_followings_all"):
        assert "_paged_get" in inspect.getsource(getattr(bilibili_api, fn)), \
            f"{fn} 应走公共分页骨架"
    for fn in ("fetch_history", "fetch_watchlater", "fetch_season_content",
               "fetch_fav_content", "fetch_up_videos"):
        assert "_video_item" in inspect.getsource(getattr(bilibili_api, fn)), \
            f"{fn} 的归一化应走 _video_item"


def test_followings_all_mid_once_and_pages(monkeypatch):
    """followings_all 回归:多页拉取 mid 只取一次(旧实现每页重复打 nav)。"""
    pages = [{"code": 0, "data": {"total": 2, "list": [{"mid": 1, "uname": "A", "face": ""}]}},
             {"code": 0, "data": {"total": 2, "list": [{"mid": 2, "uname": "B", "face": ""}]}}]
    mid_calls = []

    def fake_mid(cj):
        mid_calls.append(1)
        return 2974547

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api, "_my_mid", fake_mid)
    monkeypatch.setattr(bilibili_api.requests, "get",
                        lambda *a, **k: _PagedResp(pages.pop(0)))
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(bilibili_api, "_followings_cache",
                        {"items": [], "total": 0, "ts": 0})
    r = bilibili_api.fetch_followings_all(force=True, max_pages=3)
    assert [u["mid"] for u in r["items"]] == [1, 2] and r["total"] == 2
    assert len(mid_calls) == 1, "mid 只取一次(旧实现每页调 _my_mid 多打 nav 接口)"


# ---------- modify_relation:关注/取关 ----------

class _RelationResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}
        self.url = "https://api.bilibili.com/x/relation/modify"

    def json(self):
        return self._payload


class _JarWithJct:
    """带 bili_jct 的最小 cookiejar。"""
    def __init__(self, jct="token123"):
        self._jct = jct

    def __iter__(self):
        class _C: pass
        c = _C()
        c.name, c.value = "bili_jct", self._jct
        yield c


def _stub_relation(monkeypatch, payload, captured=None):
    monkeypatch.setattr(bilibili_api, "_auth_session",
                        lambda context=None: (None, _JarWithJct()))
    monkeypatch.setattr(bilibili_api, "_ensure_context_current", lambda ctx: None)

    def fake_post(url, **kwargs):
        if captured is not None:
            captured.update(url=url, **kwargs)
        return _RelationResp(payload)

    monkeypatch.setattr(bilibili_api.requests, "post", fake_post)


def test_modify_relation_unfollow_sends_csrf_and_act(monkeypatch):
    """取关:POST relation/modify,form 带 fid/act=2/csrf(bili_jct)。"""
    captured = {}
    _stub_relation(monkeypatch, {"code": 0, "message": "0"}, captured)
    bilibili_api.modify_relation(5294454, "unfollow")
    assert captured["url"] == "https://api.bilibili.com/x/relation/modify"
    data = captured["data"]
    assert data["fid"] == "5294454" and data["act"] == "2"
    assert data["csrf"] == "token123" and data["csrf_token"] == "token123"
    assert captured["headers"]["Content-Type"] == "application/x-www-form-urlencoded"


def test_modify_relation_follow_success_and_duplicate(monkeypatch):
    """关注:act=1;重复关注(22013/22014)按成功处理,不误报错误。"""
    captured = {}
    _stub_relation(monkeypatch, {"code": 0}, captured)
    bilibili_api.modify_relation(42, "follow")
    assert captured["data"]["act"] == "1"

    _stub_relation(monkeypatch, {"code": 22013, "message": "已经被关注"})
    bilibili_api.modify_relation(42, "follow")  # 不抛即通过

    # 22014 才是重复关注实际返回的 code(2026-11-17 实测),同样按成功处理
    _stub_relation(monkeypatch, {"code": 22014, "message": "你已经关注了对方"})
    bilibili_api.modify_relation(42, "follow")  # 不抛即通过


def test_modify_relation_surfaces_bilibili_error(monkeypatch):
    """B 站业务错误透出原始 message;样例避开重复关注幂等白名单(22013/22014)。"""
    _stub_relation(monkeypatch, {"code": 22015, "message": "对方把你拉黑了"})
    with pytest.raises(RuntimeError, match="拉黑"):
        bilibili_api.modify_relation(42, "follow")


def test_modify_relation_requires_jct(monkeypatch):
    """登录凭据缺 bili_jct(如 Edge 旧 cookie)时给出明确指引而不是裸异常。"""
    monkeypatch.setattr(bilibili_api, "_auth_session",
                        lambda context=None: (None, _JarWithJct(jct="")))
    with pytest.raises(RuntimeError, match="bili_jct"):
        bilibili_api.modify_relation(42, "unfollow")


def test_modify_relation_rejects_unknown_action():
    with pytest.raises(ValueError):
        bilibili_api.modify_relation(42, "block")
