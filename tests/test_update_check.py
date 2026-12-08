"""TECH-17:检查更新(GitHub 出站目标)。

四组断言,对应任务书的四个风险点:

1. **版本比较**:按语义化版本逐段比数字,不是字符串比大小;
   预发布版不提示升级;非法版本号不崩。
2. **路由**:`/api/app/update-check` 返回结构化结果;失败也是 200 +
   ``{"ok": false, "reason": ...}``,**不是 500**。
3. **请求卫生**:URL 主机必须是 ``api.github.com``;请求头里没有
   Cookie / Authorization / 账号标识 / 本机路径;超时确实会中止。
4. **冷却隔离**:调用检查更新**不改变** ``request_governor.governor``
   的冷却状态,GitHub 的 429 也**打不开** B 站的冷却。

另外覆盖缓存:1 小时内第二次调用不再发请求(用桩计数断言)。

不真的访问 GitHub:所有出网都走 ``update_check._http_get``,测试里
用桩替换它。测试**不得**依赖外网。
"""
import json

import pytest
import requests

import request_governor
import update_check


# ---------------------------------------------------------------------------
# 桩
# ---------------------------------------------------------------------------

class _FakeResponse:
    """最小响应对象:只提供本模块用到的那几个属性。"""

    def __init__(self, status_code=200, payload=None, headers=None, text=None):
        self.status_code = status_code
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is None:
            self.text = ""
        else:
            self.text = json.dumps(payload)


class _Recorder:
    """记录每一次出网调用的桩;``handler`` 可换成抛异常的版本。"""

    def __init__(self, response=None, handler=None):
        self.calls = []
        self._response = response or _FakeResponse(
            payload={"tag_name": "v2.13.0",
                     "html_url": "https://github.com/EkkoEzio/bilibili-downloader/releases/tag/v2.13.0"})
        self._handler = handler

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, "kwargs": kwargs})
        if self._handler is not None:
            return self._handler(url, **kwargs)
        return self._response

    @property
    def count(self):
        return len(self.calls)


@pytest.fixture(autouse=True)
def _clear_cache():
    """每个用例前后都清缓存(模块级缓存会跨用例串味)。"""
    update_check.clear_cache()
    yield
    update_check.clear_cache()


@pytest.fixture()
def recorder(monkeypatch):
    """装上出网桩;用例自己改 ``_response`` / ``_handler``。"""
    rec = _Recorder()
    monkeypatch.setattr(update_check, "_http_get", rec)
    return rec


# ---------------------------------------------------------------------------
# 1. 版本比较
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("remote,local,expected", [
    ("v2.14.0", "2.13.0", 1),        # 有新版
    ("2.13.0", "2.13.0", 0),         # 已是最新
    ("v2.13.1", "2.13.0", 1),        # patch 也要提示
    ("v2.13.0", "2.14.0", -1),       # 远端更旧(本地是开发版)→ 不提示
    ("v2.9.0", "2.13.0", -1),        # 字符串比大小会判错: '9' > '1'
    ("v2.14.0", "2.9.0", 1),
])
def test_compare_versions_semantic(remote, local, expected):
    assert update_check.compare_versions(remote, local) == expected


def test_compare_versions_invalid_returns_none():
    """非法版本号 → None(不是异常)。"""
    for bad in ("", "abc", "v1.2", "1.2.3.4", "latest", None, "v"):
        assert update_check.compare_versions(bad, "2.13.0") is None
        assert update_check.compare_versions("2.13.0", bad) is None


def test_compare_versions_prerelease_ordering():
    """预发布版低于同核心版本的正式版,彼此按标识符比。"""
    assert update_check.compare_versions("v2.14.0-beta.1", "v2.14.0") == -1
    assert update_check.compare_versions("v2.14.0", "v2.14.0-beta.1") == 1
    assert update_check.compare_versions("v2.14.0-beta.1", "v2.14.0-beta.2") == -1
    assert update_check.compare_versions("v2.14.0-beta.2", "v2.14.0-beta.10") == -1
    assert update_check.compare_versions("v2.14.0-rc.1", "v2.14.0-beta.9") == 1


def test_check_for_update_reports_new_version(recorder):
    """远端更新 → update_available=True,并给出 Release 链接。"""
    recorder._response = _FakeResponse(payload={
        "tag_name": "v2.14.0",
        "html_url": "https://github.com/EkkoEzio/bilibili-downloader/releases/tag/v2.14.0",
    })
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is True
    assert result["update_available"] is True
    assert result["latest_version"] == "v2.14.0"
    assert result["current_version"] == "2.13.0"
    assert result["release_url"].startswith("https://github.com/")
    assert "2.14.0" in result["message"]


def test_check_for_update_patch_level_counts(recorder):
    """patch 更新也要提示。"""
    recorder._response = _FakeResponse(payload={"tag_name": "v2.13.1"})
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is True
    assert result["update_available"] is True
    assert result["latest_version"] == "v2.13.1"


def test_check_for_update_same_version_is_latest(recorder):
    recorder._response = _FakeResponse(payload={"tag_name": "v2.13.0"})
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is True
    assert result["update_available"] is False
    assert result["latest_version"] == "v2.13.0"


def test_check_for_update_remote_older_does_not_prompt(recorder):
    """远端比本地旧(本地是开发版)→ 不提示升级。"""
    recorder._response = _FakeResponse(payload={"tag_name": "v2.13.0"})
    result = update_check.check_for_update(local_version="2.14.0")
    assert result["ok"] is True
    assert result["update_available"] is False
    assert result["latest_version"] == "v2.13.0"


def test_check_for_update_prerelease_not_prompted(recorder):
    """预发布版**不提示升级**,但要如实报告出来。

    理由:对外发布的安装包没有配套的预发布产物,引导普通用户装 beta
    是给自己添售后。远端是更新的预发布版时报「已是最新」,同时把
    预览版号带出去,前端可选择提示一句。
    """
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0-beta.1"})
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is True
    assert result["update_available"] is False
    assert result["latest_is_prerelease"] is True
    assert result["latest_version"] == "v2.14.0-beta.1"


def test_check_for_update_invalid_remote_version_does_not_crash(recorder):
    """远端版本号无法识别 → 结构化失败,不抛异常。"""
    recorder._response = _FakeResponse(payload={"tag_name": "nightly-build"})
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is False
    assert result["reason"] == "invalid_version"
    assert result["message"]


def test_check_for_update_invalid_local_version_does_not_crash(recorder):
    """本地版本号无法识别 → 结构化失败,不崩。"""
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    result = update_check.check_for_update(local_version="not-a-version")
    assert result["ok"] is False
    assert result["reason"] == "invalid_local_version"
    # 远端版本仍是有用的事实,一并带出去
    assert result["latest_version"] == "v2.14.0"
    assert result["release_url"].startswith("https://github.com/")


# ---------------------------------------------------------------------------
# 2. 路由
# ---------------------------------------------------------------------------

@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def test_route_returns_structured_result(client, recorder):
    # 样本用 v99.0.0 而不是「当前版本 + 1」:后者会与真实仓库版本耦合——
    # 发版时 VERSION 一变,「有新版」的断言就悄悄失效(2026-12-01 发版实测:
    # v2.14.0 发布后这条立刻红,把三个平台的出包全挡住了)。
    recorder._response = _FakeResponse(payload={"tag_name": "v99.0.0"})
    response = client.get("/api/app/update-check")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert body["update_available"] is True
    assert body["latest_version"] == "v99.0.0"
    assert body["current_version"]
    assert body["release_url"].startswith("https://github.com/")
    assert recorder.count == 1


def test_route_failure_is_200_not_500(client, recorder):
    """离线也回 200 + 结构化失败——用户不该看到「服务器处理失败」。"""
    def boom(url, **kwargs):
        raise requests.exceptions.ConnectionError("offline")

    recorder._handler = boom
    response = client.get("/api/app/update-check")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is False
    assert body["reason"] == "network_error"
    assert body["message"]
    assert body["update_available"] is False


def test_route_rate_limited_is_200_not_500(client, recorder):
    recorder._response = _FakeResponse(status_code=429)
    response = client.get("/api/app/update-check")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is False
    assert body["reason"] == "rate_limited"


def test_route_timeout_is_200_not_500(client, recorder):
    def boom(url, **kwargs):
        raise requests.exceptions.ReadTimeout("timeout")

    recorder._handler = boom
    response = client.get("/api/app/update-check")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is False
    assert body["reason"] == "timeout"


def test_route_is_not_part_of_app_info(client, recorder):
    """检查更新不该挂在 /api/app/info 上(否则每次打开诊断都打外网)。"""
    update_check.clear_cache()
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    client.get("/api/app/info")
    assert recorder.count == 0, "打开诊断信息不应触发任何出站请求"


def test_route_degrades_gracefully_when_module_missing(client, monkeypatch):
    """打包漏收模块时 → 200 + reason=unavailable,不是 500。

    打包白名单是显式清单(scripts/build_local.sh 的暂存清单);漏收一个
    模块不该让整个应用起不来,也不该让用户看到「服务器处理失败」。
    """
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "update_check":
            raise ImportError("No module named 'update_check'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    response = client.get("/api/app/update-check")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is False
    assert body["reason"] == "unavailable"


# ---------------------------------------------------------------------------
# 3. 请求卫生
# ---------------------------------------------------------------------------

def test_request_targets_fixed_github_host(recorder):
    update_check.check_for_update(local_version="2.13.0")
    assert recorder.count == 1
    url = recorder.calls[0]["url"]
    assert url.startswith("https://api.github.com/")
    assert "api.github.com" in url
    # 仓库坐标写死在模块里,不含任何用户输入
    assert "EkkoEzio/bilibili-downloader" in url


def test_request_headers_carry_no_credentials_or_local_info(recorder):
    """请求头里不得有 Cookie / Authorization / 账号标识 / 本机路径。"""
    update_check.check_for_update(local_version="2.13.0")
    headers = recorder.calls[0]["kwargs"]["headers"]
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    for banned in ("cookie", "authorization", "x-api-key", "bili_jct",
                   "sessdata", "referer", "origin", "host"):
        assert banned not in lowered, f"请求头不得包含 {banned}"
    blob = json.dumps(lowered, ensure_ascii=False)
    assert "/Users/" not in blob
    assert "2.13.0" not in blob, "请求头不得夹带本地版本号"
    assert "b站视频下载" not in blob
    # 最小必要集合
    assert lowered["accept"] == "application/vnd.github+json"
    assert "user-agent" in lowered


def test_request_has_timeout_and_no_cross_host_redirect(recorder):
    """超时必须是 5 秒;重定向必须关闭(跨主机重定向要拒绝)。"""
    update_check.check_for_update(local_version="2.13.0")
    kwargs = recorder.calls[0]["kwargs"]
    assert kwargs["timeout"] == 5.0
    assert kwargs["allow_redirects"] is False
    # 不得夹带 Cookie 参数
    assert "cookies" not in kwargs
    assert "auth" not in kwargs


def test_cross_host_redirect_is_refused(monkeypatch):
    """GitHub 把我们指向别的站点 → 停下来报错,不继续请求。"""
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return _FakeResponse(status_code=302,
                              headers={"Location": "https://evil.example.com/x"})

    monkeypatch.setattr(update_check, "_http_get", fake_get)
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is False
    assert result["reason"] == "redirect_blocked"
    assert len(calls) == 1, "跨主机重定向不得被跟随"


def test_same_host_redirect_is_followed(monkeypatch):
    """同主机重定向可以跟(限定跳数)。"""
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return _FakeResponse(
                status_code=301,
                headers={"Location": "https://api.github.com/repos/x/y/releases/latest2"})
        return _FakeResponse(payload={"tag_name": "v2.14.0"})

    monkeypatch.setattr(update_check, "_http_get", fake_get)
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is True
    assert len(calls) == 2
    assert calls[1].startswith("https://api.github.com/")


def test_release_url_is_not_taken_from_untrusted_host(recorder):
    """上游给的 html_url 指向非 github.com → 不采信,改用常量拼的链接。"""
    recorder._response = _FakeResponse(payload={
        "tag_name": "v2.14.0",
        "html_url": "https://evil.example.com/fake-release",
    })
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is True
    assert result["release_url"].startswith("https://github.com/")
    assert "evil.example.com" not in result["release_url"]


# ---------------------------------------------------------------------------
# 4. 冷却隔离(B 站 governor 不受影响)
# ---------------------------------------------------------------------------

def test_check_does_not_touch_bilibili_cooldown(recorder):
    """检查更新不改变 B 站 governor 的冷却状态。"""
    governor = request_governor.governor
    before = governor.snapshot()
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    update_check.check_for_update(local_version="2.13.0")
    after = governor.snapshot()
    assert after.cooldown_until == before.cooldown_until
    assert after.cooldown_seconds == before.cooldown_seconds
    assert after.rate_limit_events == before.rate_limit_events


def test_github_429_does_not_trip_bilibili_cooldown(recorder):
    """GitHub 的 429 打不开 B 站的冷却(这正是不能走 governor 的原因)。"""
    governor = request_governor.governor
    before = governor.snapshot()
    recorder._response = _FakeResponse(status_code=429)
    result = update_check.check_for_update(local_version="2.13.0")
    assert result["ok"] is False
    assert result["reason"] == "rate_limited"
    after = governor.snapshot()
    assert after.cooldown_until == before.cooldown_until
    assert after.cooldown_seconds == 0
    assert after.rate_limit_events == before.rate_limit_events


def test_update_check_works_while_bilibili_is_in_cooldown(recorder):
    """B 站正在冷却时,检查更新仍然能完成(反过来的隔离)。"""
    governor = request_governor.governor
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    governor.trip(429, endpoint="https://api.bilibili.com/x")
    try:
        result = update_check.check_for_update(local_version="2.13.0")
        assert result["ok"] is True
        assert result["update_available"] is True
    finally:
        # trip 只延长不缩短,没有 reset;这里直接把内部状态清回去。
        with governor._lock:
            governor._cooldown_until_mono = 0.0
            governor._cooldown_until_wall = 0.0
            governor._rate_limit_events = 0
            governor._last_status = 0


def test_update_check_never_calls_governor():
    """结构性保证:模块**不 import** request_governor,也不调 governed_get。

    用 AST 判「有没有 import / 有没有调用」,而不是在源码文本里搜单词——
    模块 docstring 里写着「为什么不用 governor」,文本搜索会把说明当违规。
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(update_check))
    imported = set()
    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called.add(node.func.id)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            called.add(node.func.attr)
    assert "request_governor" not in imported
    assert "governed_get" not in called
    assert "governor" not in called

    # 模块命名空间里也不该挂着 governor 对象
    assert not [name for name in vars(update_check)
                if "governor" in name.lower()]


# ---------------------------------------------------------------------------
# 5. 缓存
# ---------------------------------------------------------------------------

def test_success_result_is_cached_for_one_hour(recorder):
    """成功结果缓存 1 小时:第二次调用不再发请求。"""
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    first = update_check.check_for_update(local_version="2.13.0")
    second = update_check.check_for_update(local_version="2.13.0")
    assert recorder.count == 1, "1 小时内不该重复出网"
    assert second["from_cache"] is True
    assert second["ok"] is True
    assert second["latest_version"] == first["latest_version"]
    assert update_check.CACHE_TTL_SECONDS == 3600
    assert 0 < second["retry_after_seconds"] <= 3600


def test_failure_result_is_cached_but_briefly(recorder):
    """失败结果也缓存,但只缓存一小会儿(5 分钟)。

    理由:失败多半是网络问题(离线/超时)——根本没到 GitHub,不消耗配额,
    所以缓存短一点让用户修好网络后能马上重试;但也要挡住狂点:
    5 分钟最多 12 次失败请求,离匿名 API 的 60 次/小时配额还远。
    """
    def boom(url, **kwargs):
        raise requests.exceptions.ConnectionError("offline")

    recorder._handler = boom
    first = update_check.check_for_update(local_version="2.13.0")
    second = update_check.check_for_update(local_version="2.13.0")
    assert recorder.count == 1
    assert second["from_cache"] is True
    assert second["ok"] is False
    assert first["reason"] == second["reason"]
    assert update_check.FAILURE_CACHE_TTL_SECONDS == 300
    assert 0 < second["retry_after_seconds"] <= 300


def test_cache_expires(recorder, monkeypatch):
    """缓存到期后重新发请求。"""
    now = {"t": 1000.0}
    monkeypatch.setattr(update_check.time, "time", lambda: now["t"])
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    update_check.check_for_update(local_version="2.13.0")
    assert recorder.count == 1
    now["t"] += 3599
    update_check.check_for_update(local_version="2.13.0")
    assert recorder.count == 1
    now["t"] += 2
    update_check.check_for_update(local_version="2.13.0")
    assert recorder.count == 2


def test_cache_is_keyed_by_local_version(recorder):
    """本地版本换了,缓存不串味。"""
    recorder._response = _FakeResponse(payload={"tag_name": "v2.14.0"})
    update_check.check_for_update(local_version="2.13.0")
    update_check.check_for_update(local_version="2.12.0")
    assert recorder.count == 2


# ---------------------------------------------------------------------------
# 6. 本地版本读取
# ---------------------------------------------------------------------------

def test_read_local_version_matches_version_file():
    """本地版本来自仓库根的 VERSION 文件(打包态同源)。"""
    from pathlib import Path
    version_file = Path(update_check.__file__).resolve().parent / "VERSION"
    expected = version_file.read_text(encoding="utf-8").strip()
    assert expected
    assert update_check.read_local_version() == expected


# ---------------------------------------------------------------------------
# 7. 请求卫生:netrc 凭据与代理环境
# ---------------------------------------------------------------------------

def test_http_get_never_sends_netrc_credentials(tmp_path, monkeypatch):
    """匿名检查更新不得带上 ~/.netrc 里 api.github.com 的 GitHub 凭据。

    requests 默认 trust_env:没给 auth 时会读 netrc,把匹配主机的账号拼成
    Basic Auth 发出去(2026-12-07 审查)。
    """
    import os

    netrc_file = tmp_path / "netrc"
    netrc_file.write_text(
        "machine api.github.com\nlogin someone\npassword ghp_secret\n",
        encoding="utf-8")
    os.chmod(netrc_file, 0o600)  # netrc 模块要求仅属主可读
    monkeypatch.setenv("NETRC", str(netrc_file))
    sent = []

    def capture(self, prepared, **kwargs):
        sent.append((prepared, kwargs))
        raise requests.exceptions.ConnectionError("offline")

    monkeypatch.setattr(requests.Session, "send", capture)
    url = "https://api.github.com/repos/x/y/releases/latest"

    # 对照:裸 requests.get 在同样的环境下确实会带 netrc 凭据(断言才有效)。
    with pytest.raises(requests.exceptions.ConnectionError):
        requests.get(url, timeout=3)
    assert sent[-1][0].headers.get("Authorization", "").startswith("Basic ")

    sent.clear()
    with pytest.raises(requests.exceptions.ConnectionError):
        update_check._http_get(url, timeout=3)
    assert "Authorization" not in sent[-1][0].headers


def test_http_get_keeps_proxy_environment(monkeypatch):
    """挡 netrc 不能靠 trust_env=False:那会连 HTTPS_PROXY 一起关掉,
    经代理访问 GitHub 的部署会直接断网。"""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    sent = []

    def capture(self, prepared, **kwargs):
        sent.append(kwargs.get("proxies") or {})
        raise requests.exceptions.ConnectionError("offline")

    monkeypatch.setattr(requests.Session, "send", capture)
    with pytest.raises(requests.exceptions.ConnectionError):
        update_check._http_get(
            "https://api.github.com/repos/x/y/releases/latest", timeout=3)
    assert sent[-1].get("https") == "http://127.0.0.1:9", sent[-1]
