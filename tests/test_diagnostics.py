"""PROD-14 诊断快照 / PROD-16 检查更新(前端)。

五组断言,对应任务书的验收点:

1. **结构**:`/api/diagnostics` 的字段齐全、类型正确,是三个现成接口事实源的
   聚合(不重造采集逻辑)。
2. **零上游**:调用前后请求治理器计数不变;把 `requests.get` 换成会炸的桩,
   接口照常 200——诊断不得产生任何出站请求。
3. **脱敏**:导出 JSON 里没有 SESSDATA / bili_jct / DedeUserID、没有 64 位与
   32 位 hex(账号指纹、incarnation、任务 id)、没有家目录绝对路径;
   用 `packaging/scan_artifact.py` 的同一套关键词规则(动态取自 `data/`)
   扫描为零命中。
4. **降级**:ffmpeg 缺失时 `ffmpeg.ok=false` 且接口不崩;下载目录可写性与
   剩余空间是一份可用的快照。
5. **前端契约**:诊断区的按钮与文案分支存在,检查更新把 `reason` 翻成人话,
   「服务器处理失败」不得出现在诊断模块里。

不真的访问 GitHub / B 站:零上游由桩断言保证。
"""
import json
import re
import tempfile
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parent.parent

TOP_LEVEL_FIELDS = {
    "ok", "generated_at", "packaged", "app_version", "yt_dlp_version",
    "ffmpeg", "python_version", "notices", "auth", "governor",
    "auto_refresh", "tasks", "download_dir", "recent_errors",
}


@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


@pytest.fixture(autouse=True)
def _clean_notices():
    """启动自检是进程级内存状态:每个用例前后清空,避免跨用例串味。"""
    import storage
    storage.clear_startup_notices()
    yield
    storage.clear_startup_notices()


def _seed_task(task_id, *, status="failed", error="", finished_at=0,
               downloaded_bytes=0):
    """塞一条任务进 taskstore 的内存表(conftest 每个用例清空并还原)。"""
    import taskstore
    taskstore._tasks[task_id] = {
        "task_id": task_id,
        "status": status,
        "error": error,
        "finished_at": finished_at,
        "downloaded_bytes": downloaded_bytes,
        "url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "title": "测试视频",
        "label": "",
        "page": 1,
        "cancel": False,
    }


# ---------------------------------------------------------------------------
# 1. 结构
# ---------------------------------------------------------------------------

def test_diagnostics_shape(client):
    """/api/diagnostics 字段齐全、结构正确。"""
    response = client.get("/api/diagnostics")
    assert response.status_code == 200
    data = response.get_json()

    assert TOP_LEVEL_FIELDS.issubset(data), \
        f"缺少字段:{TOP_LEVEL_FIELDS - set(data)}"
    assert data["ok"] is True
    assert isinstance(data["generated_at"], int) and data["generated_at"] > 0
    assert isinstance(data["packaged"], bool)
    assert isinstance(data["app_version"], str)
    assert isinstance(data["yt_dlp_version"], str)
    assert isinstance(data["python_version"], str)

    assert set(data["ffmpeg"]) == {"ok", "version"}
    assert isinstance(data["ffmpeg"]["ok"], bool)

    assert isinstance(data["notices"], list)

    # 认证:来源 + 是否登录 + 昵称;不许出现指纹 / incarnation / generation。
    assert set(data["auth"]) == {"source", "logged_in", "nickname"}
    assert isinstance(data["auth"]["logged_in"], bool)

    assert set(data["governor"]) == {
        "cooldown_until", "cooldown_seconds", "in_flight",
        "total_requests", "rate_limit_events", "last_status"}
    for value in data["governor"].values():
        assert isinstance(value, int)

    assert isinstance(data["auto_refresh"], dict)
    assert "running" in data["auto_refresh"]
    assert "last_rate_limited" in data["auto_refresh"]
    assert "cooldown_until" in data["auto_refresh"]

    assert set(data["tasks"]) == {"total", "by_status", "total_bytes"}
    assert data["tasks"]["total"] == sum(data["tasks"]["by_status"].values())

    assert set(data["download_dir"]) == {
        "path", "exists", "writable", "free_bytes", "total_bytes"}
    assert isinstance(data["download_dir"]["exists"], bool)
    assert isinstance(data["download_dir"]["writable"], bool)
    assert data["download_dir"]["free_bytes"] >= 0

    assert isinstance(data["recent_errors"], list)
    for entry in data["recent_errors"]:
        assert set(entry) == {"at", "error"}


def test_diagnostics_reuses_app_info_facts(client, monkeypatch):
    """/api/app/info 与 /api/diagnostics 的版本字段必须同一口径。

    这是「聚合层,不重造采集逻辑」的行为断言:两条路由读同一批函数,
    任何一边换了事实源(比如自己读 VERSION / 自己探测 ffmpeg),这里就红。
    """
    info = client.get("/api/app/info").get_json()
    diag = client.get("/api/diagnostics").get_json()
    for key in ("app_version", "yt_dlp_version", "python_version", "packaged"):
        assert diag[key] == info[key], f"{key} 与 /api/app/info 不一致"
    assert diag["ffmpeg"] == info["ffmpeg"]


def test_diagnostics_task_stats(client):
    """任务统计:总数 / 各状态计数 / 已完成任务的总字节。"""
    _seed_task("a" * 32, status="done", downloaded_bytes=100)
    _seed_task("b" * 32, status="done", downloaded_bytes=250)
    _seed_task("c" * 32, status="failed", error="boom", finished_at=10)
    _seed_task("d" * 32, status="downloading")

    data = client.get("/api/diagnostics").get_json()["tasks"]
    assert data["total"] == 4
    assert data["by_status"] == {"done": 2, "downloading": 1, "failed": 1}
    assert data["total_bytes"] == 350, "只累加已完成任务,口径同 compute_stats"


# ---------------------------------------------------------------------------
# 2. 零上游调用
# ---------------------------------------------------------------------------

def test_diagnostics_makes_no_upstream_calls(client, monkeypatch):
    """整个请求零上游:治理器计数不变,且没有任何 requests 调用。"""
    import requests
    from request_governor import governor

    before = governor.snapshot().total_requests

    def _boom(*args, **kwargs):
        raise AssertionError("诊断接口不得发起任何出站请求")

    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setattr(requests.Session, "get", _boom)

    response = client.get("/api/diagnostics")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert governor.snapshot().total_requests == before, \
        "诊断接口不得让请求治理器发出任何上游请求"


def test_diagnostics_does_not_use_login_status_upstream(client, monkeypatch):
    """不得调用 get_login_status——它会打一次 nav 上游请求来取昵称。"""
    import bilibili_auth

    def _forbidden(*args, **kwargs):
        raise AssertionError("诊断接口不得调用 get_login_status(会打上游)")

    monkeypatch.setattr(bilibili_auth, "get_login_status", _forbidden)
    response = client.get("/api/diagnostics")
    assert response.status_code == 200
    assert response.get_json()["auth"]["nickname"] == ""


# ---------------------------------------------------------------------------
# 3. 脱敏
# ---------------------------------------------------------------------------

def test_diagnostics_excludes_credentials(client):
    """失败原因里的凭据 / 长标识 / UID 不得原样出现在导出里。"""
    fingerprint = "f" * 64
    incarnation = "a" * 32
    _seed_task(
        "c" * 32,
        error=(
            "下载失败 https://upos-sz-mirror.example/x.mp4?sign=deadbeefcafe "
            "SESSDATA=abc123deadbeef bili_jct=xyz789 "
            "DedeUserID=123456789 uid=987654321"
        ),
        finished_at=1700000000,
    )
    # 裸标识(没有 `=` 前缀):账号指纹 / incarnation / 任务 id 这类长 hex。
    _seed_task(
        "d" * 32,
        error=f"下载失败 指纹 {fingerprint} 生命期 {incarnation} 任务 {'b' * 32}",
        finished_at=1700000001,
    )
    response = client.get("/api/diagnostics")
    body = response.get_data(as_text=True)
    lowered = body.lower()

    assert "sessdata" not in lowered, body
    assert "bili_jct" not in lowered, body
    assert "dedeuserid" not in lowered, body
    assert "fingerprint" not in lowered, body
    assert "incarnation" not in lowered, body
    assert fingerprint not in body, "64 位账号指纹不得出现在导出里"
    assert incarnation not in body, "32 位 incarnation 不得出现在导出里"

    # 唯一允许出现的 "cookie" 是登录来源枚举 cookie_file(它不是凭据)。
    assert lowered.count("cookie") == lowered.count("cookie_file")

    assert not re.search(r"(?i)(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", body), \
        "导出里不得出现 64 位 hex"
    # 32 位 hex:任务 id 是 32 位 hex,失败原因里也可能带,都不该出现。
    assert not re.search(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", body), \
        "导出里不得出现 32 位 hex(任务 id / incarnation)"

    # 失败原因仍然保留,只是被压成了脱敏片段(不是整段丢弃)。
    errors = response.get_json()["recent_errors"]
    assert [entry["at"] for entry in errors] == [1700000001, 1700000000]
    with_params, bare_ids = errors[1]["error"], errors[0]["error"]
    assert "<url>" in with_params, "直链应整体替换为 <url>"
    assert "<credential>" in with_params, "凭据参数应整体替换"
    assert "<n>" in with_params, "长数字(UID)应替换为 <n>"
    assert "<id>" in bare_ids, "裸长 hex 标识应替换为 <id>"


def test_diagnostics_recent_errors_sorted_and_capped(client):
    """最近失败原因:最多 10 条,新的在前。"""
    for index in range(1, 13):
        _seed_task(f"{index:032x}", error=f"失败 {index}", finished_at=index)

    errors = client.get("/api/diagnostics").get_json()["recent_errors"]
    assert len(errors) == 10
    stamps = [entry["at"] for entry in errors]
    assert stamps == sorted(stamps, reverse=True)
    assert stamps[0] == 12 and stamps[-1] == 3


def test_diagnostics_notices_drop_file_paths(client):
    """启动自检条目只留 kind/detail/at/count,file/backup 是绝对路径,去掉。"""
    import storage
    storage.record_startup_notice(
        "corrupt_backup", "tasks.json 内容损坏,已备份为 tasks.json.corrupt-1700000000",
        file=str(Path.home() / "data" / "tasks.json"),
        backup=str(Path.home() / "data" / "tasks.json.corrupt-1700000000"),
    )
    data = client.get("/api/diagnostics").get_json()

    assert len(data["notices"]) == 1
    notice = data["notices"][0]
    assert notice["kind"] == "corrupt_backup"
    assert "file" not in notice and "backup" not in notice
    assert str(Path.home()) not in json.dumps(data, ensure_ascii=False)


def test_diagnostics_download_dir_redacts_home(client, monkeypatch):
    """下载目录折叠家目录为 ~:导出里不出现系统用户名与绝对家目录。"""
    import config

    home = Path.home()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", home / "Downloads" / "bilibili")

    data = client.get("/api/diagnostics").get_json()["download_dir"]
    assert data["path"].startswith("~" + "/") or data["path"].startswith("~\\"), \
        f"家目录应折叠成 ~,实际 {data['path']!r}"
    assert str(home) not in data["path"]
    assert home.name not in data["path"]


def test_diagnostics_export_passes_artifact_privacy_scan(client, tmp_path, monkeypatch):
    """用 scan_artifact 的关键词规则(动态取自 data/)扫导出 JSON:零命中。

    扫描器就是打包脚本用的那一个:关键词包括本机家目录名、项目目录名,
    以及 data/ 里真实出现过的账号指纹与长数字标识。导出里只要带上它们,
    这里就会红——比「肉眼看看」可靠。
    """
    import config
    import storage

    # 下载目录用中立临时路径:tmp_path 里带本机用户名(pytest-of-<user>),
    # 用它会与打包扫描器的「家目录名」关键词产生与产品代码无关的假命中。
    neutral_dir = Path(tempfile.gettempdir()) / "bd-diagnostics-scan"
    monkeypatch.setattr(config, "DOWNLOAD_DIR", neutral_dir)

    _seed_task("c" * 32, error=(
        "下载失败 https://example.com/x.mp4?sign=deadbeef "
        "token=deadbeef-secret-value uid=123456789"), finished_at=1700000000)
    storage.record_startup_notice(
        "corrupt_backup", "config.json 内容损坏,已备份",
        file=str(Path.home() / "data" / "config.json"))
    payload = client.get("/api/diagnostics").get_json()

    scan = _load_scan_artifact()
    keywords = scan.collect_keywords([], BASE / "data", BASE)

    export_dir = tmp_path / "export"
    export_dir.mkdir()
    (export_dir / "diagnostics.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    problems = scan.scan_text(export_dir, keywords, scan.DEFAULT_ALLOW_PREFIXES)
    assert not problems, "导出的诊断 JSON 命中隐私关键词:\n" + "\n".join(problems)


def _load_scan_artifact():
    """按文件路径加载 packaging/scan_artifact.py(它不是可安装的包)。"""
    import importlib.util

    path = BASE / "packaging" / "scan_artifact.py"
    spec = importlib.util.spec_from_file_location("bd_scan_artifact", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 4. 降级:ffmpeg 缺失 / 下载目录
# ---------------------------------------------------------------------------

def test_diagnostics_ffmpeg_missing_does_not_crash(client, monkeypatch):
    """ffmpeg 缺失:ok=false、version 空,其它字段照常。"""
    import downloader

    monkeypatch.setattr(downloader, "ffmpeg_status",
                        lambda refresh=False: {"ok": False, "version": ""})
    response = client.get("/api/diagnostics")
    assert response.status_code == 200
    data = response.get_json()
    assert data["ffmpeg"] == {"ok": False, "version": ""}
    assert data["app_version"], "缺 ffmpeg 不影响其它字段"


def test_diagnostics_download_dir_missing_is_tolerated(client, monkeypatch, tmp_path):
    """下载目录被删掉:不崩,exists=false,仍能给盘上剩余空间。"""
    import config

    monkeypatch.setattr(config, "DOWNLOAD_DIR", tmp_path / "not-created" / "dl")
    data = client.get("/api/diagnostics").get_json()["download_dir"]
    assert data["exists"] is False
    assert data["writable"] is False
    assert data["free_bytes"] > 0, "目录不存在时应量父目录"


# ---------------------------------------------------------------------------
# 5. 前端契约(PROD-14 UI + PROD-16 检查更新)
# ---------------------------------------------------------------------------

def _read(path: str) -> str:
    return (BASE / path).read_text(encoding="utf-8")


def test_diagnostics_ui_present_in_account_drawer():
    """账号抽屉里、设置四组之后有诊断区:版本行 + 三个按钮 + 预览框。"""
    html = _read("templates/index.html")
    account = html[html.find('id="dpanel-account"'):]
    assert 'id="diag-block"' in account, "诊断区应在账号抽屉内"
    assert 'id="diag-versions"' in account, "缺版本行"
    for element_id in ("diag-copy-btn", "diag-export-btn", "diag-update-btn"):
        assert f'id="{element_id}"' in account, f"缺按钮 {element_id}"
    assert 'id="diag-copy-fallback"' in account, "剪贴板降级通道的 textarea 必须在抽屉里"
    assert 'id="diag-update-status"' in account, "检查更新的结果区必须在抽屉里"

    # 诊断区在「外观」组之后(设置四组全部在前)
    assert account.find("外观") < account.find('id="diag-block"'), \
        "诊断区应在设置四组之后"

    # 导出预览走原生 <dialog>
    assert 'id="diag-dialog"' in html
    assert 'id="diag-preview"' in html
    assert "<dialog" in html[html.find('id="diag-dialog"') - 200:html.find('id="diag-dialog"')]

    # 不再有内联 onclick(新代码一律 addEventListener)
    assert 'onclick="copyDiagnostics' not in html
    assert 'onclick="exportDiagnostics' not in html
    assert 'onclick="checkForUpdates' not in html


def test_diagnostics_ui_wired_in_settings_js():
    """settings.js:读 /api/diagnostics、写剪贴板、预览后下载、检查更新。"""
    source = _read("static/js/settings.js")

    assert "'/api/diagnostics'" in source
    assert "'/api/app/update-check'" in source
    assert "navigator.clipboard.writeText" in source, "复制走剪贴板 API"
    assert "showCopyFallback" in source, "剪贴板失败要有降级通道"
    assert "new Blob(" in source and "link.download" in source, "导出走 Blob + <a download>"
    assert "showModal" in source, "导出前用原生 <dialog> 预览"
    assert "safeHttpUrl(" in source, "Release 链接必须过 safeHttpUrl"
    assert "rel = 'noopener'" in source or 'rel="noopener"' in source
    assert "withPending([button], '检查中…'" in source, "检查期间按钮禁用 + 文案"
    assert "textContent" in source, "动态文本用 textContent 写入"
    # 静态资源即时生效、路由要重启才注册:升级未重启时给得出下一步
    assert "诊断接口不可用，重启应用后再试" in source

    # 三个按钮都在模块内绑定,不依赖 window 桥
    for element_id in ("diag-copy-btn", "diag-export-btn", "diag-update-btn"):
        assert f"'{element_id}'" in source, f"settings.js 应绑定 {element_id}"

    # 打开账号抽屉时刷新版本行
    assert "loadDiagnosticInfo()" in source


def test_check_update_reason_mapping_has_human_text():
    """检查更新的失败原因各有对应人话,且不出现「服务器处理失败」。"""
    source = _read("static/js/settings.js")

    for reason in ("timeout", "network_error", "rate_limited", "unavailable"):
        assert f"{reason}:" in source, f"缺 reason {reason} 的文案分支"
    for message in (
        "检查超时",
        "连不上 GitHub",
        "访问太频繁，请稍后再试",
        "组件缺失",
        "检查失败，请稍后重试",
    ):
        assert message in source, f"缺文案「{message}」"
    assert "服务器处理失败" not in source, "诊断模块不得透出服务端内部错误文案"

    # 三种成功状态:有新版本 / 已是最新 / 失败
    assert "有新版本 v" in source
    assert "已是最新版本（v" in source
    assert "查看更新" in source


def test_diagnostics_styles_use_tokens():
    """新增的样式只用令牌,不硬编码颜色。"""
    css = _read("static/css/main.css")
    for selector in (".set-desc.diag-warn{", ".diag-fallback{", ".diag-preview{"):
        assert selector in css, f"缺样式 {selector}"
    rule = css[css.find(".set-desc.diag-warn{"):]
    rule = rule[:rule.find("}")]
    assert "var(--amber)" in rule, "警示色必须用令牌"

    fallback = css[css.find(".diag-fallback{"):]
    fallback = fallback[:fallback.find("}")]
    assert "var(--line)" in fallback and "var(--bg)" in fallback, \
        "降级 textarea 的边框/底色必须用令牌"
