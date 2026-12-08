"""服务器模式(BD_HOST / BD_TRUSTED_HOSTS / BD_ACCESS_TOKEN)与守卫白名单。

桌面默认行为必须保持不变:回环监听、无口令、来源只认回环三名。
服务器模式是非回环监听时的显式 opt-in(Docker/NAS 远程访问):

1. BD_HOST 非回环时,validate_server_mode 强制要求口令 + 白名单,缺一拒绝启动;
2. 守卫在回环三名之外放行白名单主机(Host/Origin/Referer 走同一套判定);
3. 设置 BD_ACCESS_TOKEN 后所有请求须持 Authorization: Bearer 或 bd_access
   cookie;GET / 支持用 ?token= 一次性换取 HttpOnly cookie(书签可用),
   其余路径不收查询串口令,避免口令进日志与 Referer。
"""
from pathlib import Path

import pytest

import config
import app as app_module


@pytest.fixture()
def client():
    return app_module.app.test_client()


# ---------------------------------------------------------------------------
# 1. 配置解析
# ---------------------------------------------------------------------------

def test_parse_trusted_hosts_normalizes_ip_and_hostname():
    assert config._parse_trusted_hosts(
        "192.168.1.10, NAS.local , 2001:DB8::1") == (
        "192.168.1.10", "nas.local", "2001:db8::1")


def test_parse_trusted_hosts_dedupes_and_drops_invalid():
    assert config._parse_trusted_hosts(
        "192.168.1.10,192.168.1.10,a:5050,http://x.com,evil path,..") == (
        "192.168.1.10",)


def test_parse_trusted_hosts_empty_is_empty():
    assert config._parse_trusted_hosts("") == ()
    assert config._parse_trusted_hosts(None) == ()


def test_parse_bind_host_accepts_ips_and_falls_back():
    assert config._parse_bind_host("0.0.0.0") == "0.0.0.0"
    assert config._parse_bind_host(" ::1 ") == "::1"
    assert config._parse_bind_host("localhost") == "127.0.0.1"
    assert config._parse_bind_host("not-an-ip") == "127.0.0.1"
    assert config._parse_bind_host("") == "127.0.0.1"


def test_default_download_dir_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("BD_DOWNLOAD_DIR", str(tmp_path))
    assert config._default_download_dir() == Path(tmp_path)
    monkeypatch.delenv("BD_DOWNLOAD_DIR", raising=False)
    assert config._default_download_dir() == Path.home() / "Downloads" / "bilibili"


# ---------------------------------------------------------------------------
# 2. 启动校验:非回环监听缺口令/白名单必须拒绝
# ---------------------------------------------------------------------------

def _set_server_env(monkeypatch, host, token, hosts, *, trust_proxy=False):
    monkeypatch.setattr(config, "BIND_HOST", host)
    monkeypatch.setattr(config, "ACCESS_TOKEN", token)
    monkeypatch.setattr(config, "TRUSTED_HOSTS", hosts)
    monkeypatch.setattr(config, "TRUST_PROXY", trust_proxy)


def test_validate_server_mode_desktop_default_passes(monkeypatch):
    _set_server_env(monkeypatch, "127.0.0.1", "", ())
    assert config.validate_server_mode() is None


def test_validate_server_mode_requires_both(monkeypatch):
    _set_server_env(monkeypatch, "0.0.0.0", "", ())
    with pytest.raises(SystemExit) as exc:
        config.validate_server_mode()
    message = str(exc.value)
    assert "BD_ACCESS_TOKEN" in message and "BD_TRUSTED_HOSTS" in message


def test_validate_server_mode_token_without_whitelist_still_blocks(monkeypatch):
    _set_server_env(monkeypatch, "0.0.0.0", "secret", ())
    with pytest.raises(SystemExit) as exc:
        config.validate_server_mode()
    message = str(exc.value)
    assert "BD_TRUSTED_HOSTS" in message
    assert "BD_ACCESS_TOKEN" not in message


def test_validate_server_mode_ready(monkeypatch):
    _set_server_env(monkeypatch, "0.0.0.0", "secret", ("192.168.1.10",))
    assert config.validate_server_mode() is None


# ---------------------------------------------------------------------------
# 3. 守卫:Host 白名单(默认行为不变)
# ---------------------------------------------------------------------------

def test_host_allowed_loopback_and_whitelist(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ("nas.local", "2001:db8::1"))
    assert app_module._host_allowed("127.0.0.1")
    assert app_module._host_allowed("localhost")
    assert app_module._host_allowed("::1")
    assert app_module._host_allowed("nas.local")
    assert app_module._host_allowed("2001:db8::1")
    assert not app_module._host_allowed("other.local")
    assert not app_module._host_allowed("192.168.5.5")


def test_guard_still_blocks_unknown_host_by_default(client, monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ())
    resp = client.get("/", headers={"Host": "nas.example.com:5050"})
    assert resp.status_code == 403
    assert resp.get_json()["code"] == "local_only"


def test_guard_allows_whitelisted_host_and_origin(client, monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ("192.168.1.10", "nas.local"))
    assert client.get("/", headers={"Host": "192.168.1.10:5050"}).status_code == 200
    assert client.get("/", headers={
        "Host": "nas.local:5050",
        "Origin": "http://nas.local:5050",
    }).status_code == 200
    assert client.get("/", headers={"Host": "10.9.9.9:5050"}).status_code == 403


def test_guard_allows_whitelisted_ipv6_host(client, monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ("2001:db8::1",))
    assert client.get("/", headers={"Host": "[2001:db8::1]:5050"}).status_code == 200


# ---------------------------------------------------------------------------
# 4. 访问口令:默认不启用;启用后 Bearer / cookie / ?token= 换取
# ---------------------------------------------------------------------------

TOKEN = "test-token-12345"


def _enable_token(monkeypatch):
    monkeypatch.setattr(config, "ACCESS_TOKEN", TOKEN)


def test_default_desktop_behavior_unchanged(client, monkeypatch):
    monkeypatch.setattr(config, "ACCESS_TOKEN", "")
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ())
    assert client.get("/").status_code == 200


def test_token_required_blocks_page_and_api(client, monkeypatch):
    _enable_token(monkeypatch)
    assert client.get("/").status_code == 401
    api = client.get("/api/stats")
    assert api.status_code == 401
    assert api.get_json()["code"] == "access_token_required"


def test_token_query_exchanges_httponly_cookie(client, monkeypatch):
    _enable_token(monkeypatch)
    resp = client.get("/?token=" + TOKEN)
    assert resp.status_code == 302
    cookie = "; ".join(resp.headers.getlist("Set-Cookie"))
    assert "bd_access=" in cookie
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert client.get("/").status_code == 200


def test_token_query_wrong_token_rejected(client, monkeypatch):
    _enable_token(monkeypatch)
    assert client.get("/?token=wrong").status_code == 401


def test_bearer_header_grants_api(client, monkeypatch):
    _enable_token(monkeypatch)
    ok = client.get("/api/stats", headers={"Authorization": "Bearer " + TOKEN})
    assert ok.status_code == 200
    assert client.get("/api/stats",
                      headers={"Authorization": "Bearer nope"}).status_code == 401


def test_token_query_only_on_index(client, monkeypatch):
    _enable_token(monkeypatch)
    assert client.get("/api/stats?token=" + TOKEN).status_code == 401


# ---------------------------------------------------------------------------
# 5. 启动校验补充:口令字符集;反向代理信任只属于服务器模式
# ---------------------------------------------------------------------------

def test_token_problem_accepts_printable_ascii_only():
    """口令只能是可打印 ASCII:请求头按 latin-1 传输,中文口令的 Bearer 通道
    永远对不上(服务端按 UTF-8 比对),容器健康检查拼这个头还会直接崩。"""
    assert config._token_problem("") is None
    assert config._token_problem("secret") is None
    assert config._token_problem("aZ09!@#$%^&*()-_=+[]{};:',.<>/?~`|") is None
    assert config._token_problem("口令123") is not None
    assert config._token_problem("abc def") is not None
    assert config._token_problem("tab\there") is not None
    assert config._token_problem("abc\u00a0") is not None  # 不间断空格


def test_token_problem_names_the_offending_character():
    message = config._token_problem("口令")
    assert "BD_ACCESS_TOKEN" in message and "'口'" in message


def test_validate_server_mode_rejects_non_ascii_token_even_on_loopback(monkeypatch):
    """口令格式与监听地址无关:桌面进程误配中文口令同样拒绝启动。"""
    _set_server_env(monkeypatch, "127.0.0.1", "口令123", ())
    with pytest.raises(SystemExit) as exc:
        config.validate_server_mode()
    assert "BD_ACCESS_TOKEN" in str(exc.value)


def test_validate_server_mode_rejects_trust_proxy_on_loopback(monkeypatch):
    """BD_TRUST_PROXY + 回环监听:桌面进程不该信任任何 X-Forwarded-* 头。

    否则本机任何页面只要带一个 X-Forwarded-Host 就能把守卫的白名单判定
    引到任意主机名上。
    """
    _set_server_env(monkeypatch, "127.0.0.1", TOKEN, (), trust_proxy=True)
    with pytest.raises(SystemExit) as exc:
        config.validate_server_mode()
    assert "BD_TRUST_PROXY" in str(exc.value)


def test_validate_server_mode_allows_trust_proxy_with_server_bind(monkeypatch):
    _set_server_env(monkeypatch, "0.0.0.0", TOKEN, ("nas.local",),
                    trust_proxy=True)
    assert config.validate_server_mode() is None


# ---------------------------------------------------------------------------
# 6. 反向代理:BD_TRUST_PROXY 开启后 https Origin 不再被判跨源
# ---------------------------------------------------------------------------

def test_trusted_proxy_wsgi_passthrough_when_disabled():
    """未开启时原样返回:桌面默认不读任何 X-Forwarded-* 头。"""
    def inner(environ, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    assert app_module.trusted_proxy_wsgi(inner) is inner
    assert app_module.trusted_proxy_wsgi(inner, False) is inner
    assert app_module.trusted_proxy_wsgi(inner, True) is not inner


def test_trusted_proxy_reads_only_proto_and_host():
    """开启后:scheme/host 取自 X-Forwarded-Proto / -Host(各一跳);
    REMOTE_ADDR 不动(不信任 X-Forwarded-For)。"""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    seen = {}

    def inner(environ, start_response):
        seen["scheme"] = environ.get("wsgi.url_scheme")
        seen["host"] = environ.get("HTTP_HOST")
        seen["remote"] = environ.get("REMOTE_ADDR")
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    client = Client(app_module.trusted_proxy_wsgi(inner, True), Response)
    client.get("/", headers={
        "Host": "127.0.0.1:5050",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "nas.local:8443",
        "X-Forwarded-For": "203.0.113.9",
    }, environ_overrides={"REMOTE_ADDR": "10.0.0.1"})
    assert seen == {"scheme": "https", "host": "nas.local:8443",
                    "remote": "10.0.0.1"}


def test_guard_behind_trusted_proxy_accepts_https_origin(monkeypatch):
    """反向代理终止 TLS:后端看到的是 http,浏览器 Origin 是 https。

    不信任转发头 → 守卫一律判 origin_mismatch:首页能打开,第一个 API 就
    403(2026-12-07 审查)。开启后 scheme/host 与 Origin 对上;伪造
    X-Forwarded-Host 指向白名单外的主机名仍然 403。
    """
    flask_app = app_module.app
    bare = flask_app.wsgi_app
    assert not config.TRUST_PROXY, "测试环境不应开启 BD_TRUST_PROXY"
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ("nas.local",))
    _enable_token(monkeypatch)
    headers = {"Host": "127.0.0.1:5050", "X-Forwarded-Proto": "https",
               "X-Forwarded-Host": "nas.local", "Origin": "https://nas.local",
               "Authorization": "Bearer " + TOKEN}

    denied = flask_app.test_client().get("/api/stats", headers=headers)
    assert denied.status_code == 403
    assert denied.get_json()["code"] == "origin_mismatch"

    monkeypatch.setattr(flask_app, "wsgi_app",
                        app_module.trusted_proxy_wsgi(bare, True))
    allowed = flask_app.test_client().get("/api/stats", headers=headers)
    assert allowed.status_code == 200, allowed.get_data(as_text=True)

    forged = dict(headers, **{"X-Forwarded-Host": "evil.example",
                             "Origin": "https://evil.example"})
    assert flask_app.test_client().get(
        "/api/stats", headers=forged).status_code == 403


def test_cookie_is_secure_only_over_https(monkeypatch):
    """口令 cookie:经 TLS 反代换取时带 Secure,纯 http 不带。"""
    flask_app = app_module.app
    monkeypatch.setattr(flask_app, "wsgi_app",
                        app_module.trusted_proxy_wsgi(flask_app.wsgi_app, True))
    monkeypatch.setattr(config, "TRUSTED_HOSTS", ("nas.local",))
    _enable_token(monkeypatch)

    https = flask_app.test_client().get(
        "/?token=" + TOKEN, headers={"Host": "127.0.0.1:5050",
                                     "X-Forwarded-Proto": "https",
                                     "X-Forwarded-Host": "nas.local"})
    cookie = "; ".join(https.headers.getlist("Set-Cookie"))
    assert https.status_code == 302 and "bd_access=" in cookie
    assert "Secure" in cookie, cookie

    http = flask_app.test_client().get("/?token=" + TOKEN)
    cookie = "; ".join(http.headers.getlist("Set-Cookie"))
    assert http.status_code == 302 and "bd_access=" in cookie
    assert "Secure" not in cookie, cookie
