"""TECH-12:桌面壳的可观测性、自检与通知配套(TECH-12)。

本文件覆盖 desktop.py 里**纯逻辑**的部分:

1. 端口选择:``start_server_on_free_port`` 在默认端口被占时往后找;
2. ``instance.json`` 的读写:``write_instance_info`` / ``read_instance_port``;
3. ``wait_ready`` 的截止时间计算:``ready_deadline``(不真的等 60 秒);
4. ``make_closing_handler`` 的「关窗口 = 收起来而不是退出」语义;
5. ``quit.request`` 的清理逻辑:``clear_stale_quit_request``;
6. 自检探测:``probe_url`` / ``run_selftest_probes``;
7. 版本号解析:``app_version``;
8. 全局异常钩子:``install_excepthooks`` 装上之后,主线程与后台线程的
   未捕获异常都会留下日志(不再静默消失)。

**导入 desktop 不会拉起 app**:desktop.py 只在函数体里 ``import app``,
模块级不碰它——所以这里直接 ``import desktop`` 是安全的,不会撞单实例锁。
"""
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pytest

import desktop

BASE = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. 端口选择
# ---------------------------------------------------------------------------

def test_candidate_ports_starts_at_preferred():
    """候选端口从 preferred 开始,连续往后。"""
    assert desktop.candidate_ports(5050, 3) == [5050, 5051, 5052]


def test_candidate_ports_stops_at_65535():
    """超过 65535 的端口不合法,不能拿去绑。"""
    assert desktop.candidate_ports(65534, 10) == [65534, 65535]


def test_candidate_ports_never_returns_empty():
    """attempts 至少为 1:否则一个候选都没有,调用方无从判断。"""
    assert desktop.candidate_ports(5050, 0) == [5050]
    assert desktop.candidate_ports(5050, -5) == [5050]


def test_start_server_on_free_port_moves_past_a_taken_port(monkeypatch):
    """默认端口被占时要往后找一个能绑的,而不是直接失败。

    2026-11-22 实测:用户双击打包版起不来,原因就是源码版占着 5050
    (打包版默认也用 5050)。
    """
    tried = []

    def fake_is_free(port):
        tried.append(port)
        return port >= 5052

    started = {}

    def fake_start_server(app_module, port):
        started["port"] = port
        return ("server", "loop")

    monkeypatch.setattr(desktop, "_port_is_free", fake_is_free)
    monkeypatch.setattr(desktop, "start_server", fake_start_server)

    port, server, loop = desktop.start_server_on_free_port(object(), 5050)

    assert port == 5052, "应跳到第一个空闲端口"
    assert tried == [5050, 5051, 5052]
    assert started["port"] == 5052
    assert (server, loop) == ("server", "loop")


def test_start_server_on_free_port_survives_systemexit(monkeypatch):
    """werkzeug 绑定失败走的是 sys.exit(1)(SystemExit)。

    只接 OSError 会漏掉它 → 整个应用静默退出(2026-11-22 实测)。
    """
    def fake_is_free(port):
        return True

    calls = []

    def fake_start_server(app_module, port):
        calls.append(port)
        if port < 5053:
            raise SystemExit(1)
        return ("server", "loop")

    monkeypatch.setattr(desktop, "_port_is_free", fake_is_free)
    monkeypatch.setattr(desktop, "start_server", fake_start_server)

    port, _server, _loop = desktop.start_server_on_free_port(object(), 5050)
    assert port == 5053
    assert calls == [5050, 5051, 5052, 5053]


def test_start_server_on_free_port_raises_when_every_port_is_taken(monkeypatch):
    """全被占完要抛错,不能静默返回一个不存在的端口。"""
    monkeypatch.setattr(desktop, "_port_is_free", lambda port: False)

    with pytest.raises(OSError):
        desktop.start_server_on_free_port(object(), 5050, attempts=3)


def test_start_server_on_free_port_raises_when_bind_keeps_failing(monkeypatch):
    """探端口说空闲、但真绑一直失败(权限/TIME_WAIT):也要往后试,不能放弃。"""
    monkeypatch.setattr(desktop, "_port_is_free", lambda port: True)

    def fake_start_server(app_module, port):
        raise OSError("permission denied")

    monkeypatch.setattr(desktop, "start_server", fake_start_server)

    with pytest.raises(OSError):
        desktop.start_server_on_free_port(object(), 5050, attempts=2)


# ---------------------------------------------------------------------------
# 2. instance.json 的读写
# ---------------------------------------------------------------------------

@pytest.fixture()
def sandbox_data_dir(tmp_path, monkeypatch):
    """把 runtime_paths.data_dir() 指到临时目录。"""
    import runtime_paths

    monkeypatch.setattr(runtime_paths, "data_dir", lambda: tmp_path)
    return tmp_path


def test_write_instance_info_records_pid_and_port(sandbox_data_dir):
    """记录自己的端口:再双击一次时,第二个实例靠它连上来。"""
    desktop.write_instance_info(5151)

    payload = json.loads((sandbox_data_dir / "instance.json").read_text(
        encoding="utf-8"))
    assert payload["port"] == 5151
    assert payload["pid"] == os.getpid()


def test_read_instance_port_returns_recorded_port(sandbox_data_dir):
    """读回刚写的端口。"""
    desktop.write_instance_info(5152)
    assert desktop.read_instance_port() == 5152


def test_read_instance_port_falls_back_to_default(sandbox_data_dir):
    """没有 instance.json(第一个实例)时用默认端口。"""
    assert desktop.read_instance_port(5050) == 5050
    assert desktop.read_instance_port(6000) == 6000


def test_read_instance_port_ignores_a_corrupt_file(sandbox_data_dir):
    """文件损坏时回退默认端口,不能抛——客户端窗口要能开。"""
    (sandbox_data_dir / "instance.json").write_text("{ 不是 json",
                                                   encoding="utf-8")
    assert desktop.read_instance_port(5050) == 5050


def test_read_instance_port_rejects_out_of_range_port(sandbox_data_dir):
    """非法端口号(0 或超过 65535)不能拿去连。"""
    for bad in (0, -1, 70000, "abc", None):
        (sandbox_data_dir / "instance.json").write_text(
            json.dumps({"pid": 1, "port": bad}), encoding="utf-8")
        assert desktop.read_instance_port(5050) == 5050, \
            f"端口 {bad!r} 不该被接受"


def test_write_instance_info_survives_unwritable_dir(tmp_path, monkeypatch):
    """写不进去不能抛(影响的是「再双击一次」,不该让本次启动失败)。"""
    import runtime_paths

    monkeypatch.setattr(runtime_paths, "data_dir",
                        lambda: tmp_path / "no-such-dir" / "nested")

    # 目录不存在 → 写会抛 OSError,这里断言「不抛」。
    desktop.write_instance_info(5050)


# ---------------------------------------------------------------------------
# 3. wait_ready 的截止时间计算
# ---------------------------------------------------------------------------

def test_ready_deadline_is_now_plus_timeout():
    """截止时刻 = 现在 + 超时(而不是「现在」)。"""
    before = time.monotonic()
    deadline = desktop.ready_deadline(30)
    after = time.monotonic()
    assert before + 30 <= deadline <= after + 30


def test_ready_deadline_uses_monotonic_clock():
    """必须用 monotonic:墙上时钟被改(NTP 校正、用户改时间)会让等待
    变成死循环或立刻超时。"""
    source = Path(desktop.__file__).read_text(encoding="utf-8")
    assert "time.monotonic()" in source
    assert "time.time()" not in source.split("def ready_deadline")[1].split(
        "def wait_ready")[0]


def test_ready_deadline_clamps_negative_timeout():
    """负超时不能让截止时刻跑到过去(那会让 while 循环根本不执行)。"""
    before = time.monotonic()
    deadline = desktop.ready_deadline(-100)
    assert deadline >= before


def test_wait_ready_returns_true_when_service_answers(monkeypatch):
    """服务在超时前就绪 → True。"""
    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(desktop.urllib.request, "urlopen",
                        lambda url, timeout=1.0: _Response())
    monkeypatch.setattr(desktop.time, "sleep", lambda _s: None)

    assert desktop.wait_ready(5050, timeout=1.0) is True


def test_wait_ready_returns_false_on_timeout(monkeypatch):
    """服务一直起不来 → 到点返回 False(不能死等)。"""
    def boom(url, timeout=1.0):
        raise desktop.urllib.error.URLError("connection refused")

    monkeypatch.setattr(desktop.urllib.request, "urlopen", boom)
    monkeypatch.setattr(desktop.time, "sleep", lambda _s: None)

    assert desktop.wait_ready(5050, timeout=0.01) is False


# ---------------------------------------------------------------------------
# 4. make_closing_handler:关窗口 = 收起来,不是退出
# ---------------------------------------------------------------------------

class _FakeWindow:
    """最小窗口桩:记录 minimize / hide / destroy 的调用。"""

    def __init__(self, minimize_fails=False, hide_fails=False):
        self.minimize_fails = minimize_fails
        self.hide_fails = hide_fails
        self.calls = []

    def minimize(self):
        self.calls.append("minimize")
        if self.minimize_fails:
            raise RuntimeError("minimize unsupported")

    def hide(self):
        self.calls.append("hide")
        if self.hide_fails:
            raise RuntimeError("hide unsupported")

    def destroy(self):
        self.calls.append("destroy")


def test_closing_hides_instead_of_exiting():
    """关窗口要最小化(留个能回来的入口),并返回 False 阻止退出。"""
    window = _FakeWindow()
    state = {"quitting": False}

    result = desktop.make_closing_handler(window, state)()

    assert result is False, "返回 False 表示「这次关闭不算数」"
    assert window.calls == ["minimize"]


def test_closing_falls_back_to_hide_when_minimize_fails():
    """最小化不可用时才回退到隐藏。"""
    window = _FakeWindow(minimize_fails=True)
    state = {"quitting": False}

    result = desktop.make_closing_handler(window, state)()

    assert result is False
    assert window.calls == ["minimize", "hide"]


def test_closing_returns_true_when_both_minimize_and_hide_fail():
    """两条路都不通 → 只能真退出(否则窗口关不掉,进程变僵尸)。"""
    window = _FakeWindow(minimize_fails=True, hide_fails=True)
    state = {"quitting": False}

    result = desktop.make_closing_handler(window, state)()

    assert result is True


def test_closing_does_nothing_when_already_quitting():
    """已经在退出流程里 → 放行关闭,不要再最小化。"""
    window = _FakeWindow()
    state = {"quitting": True}

    result = desktop.make_closing_handler(window, state)()

    assert result is True, "真退出时必须放行"
    assert window.calls == [], "退出流程里不该再最小化窗口"


def test_closing_uses_state_get_quitting():
    """判定必须走 ``state.get("quitting")``——契约测试锁死了这行。"""
    source = Path(desktop.__file__).read_text(encoding="utf-8")
    assert 'state.get("quitting")' in source


# ---------------------------------------------------------------------------
# 5. quit.request 的清理
# ---------------------------------------------------------------------------

def test_clear_stale_quit_request_removes_the_file(sandbox_data_dir):
    """上一次的退出请求残留要清掉,否则新实例一启动就自己退了。"""
    path = sandbox_data_dir / "quit.request"
    path.write_text("1234", encoding="utf-8")

    desktop.clear_stale_quit_request()

    assert not path.exists()


def test_clear_stale_quit_request_is_a_noop_when_absent(sandbox_data_dir):
    """没有残留文件时不该报错(正常启动路径)。"""
    desktop.clear_stale_quit_request()
    assert not (sandbox_data_dir / "quit.request").exists()


def test_quit_request_path_points_at_the_data_dir(sandbox_data_dir):
    """退出请求走数据目录里的 quit.request(界面写、桌面壳读)。"""
    assert desktop.quit_request_path() == sandbox_data_dir / "quit.request"


def test_watch_quit_request_fires_when_the_file_appears(sandbox_data_dir):
    """文件一出现就回调退出(不等下一轮轮询结束)。"""
    path = sandbox_data_dir / "quit.request"
    path.write_text("1234", encoding="utf-8")

    called = []
    desktop.watch_quit_request(lambda: called.append(1), poll_interval=0.01)

    assert called == [1]


def test_watch_quit_request_keeps_the_file(sandbox_data_dir):
    """退出请求文件不能被守护进程删掉。

    守护进程与窗口客户端都要看到它,谁先删谁就把信号吃掉了;
    残留由下次启动清理(见 clear_stale_quit_request)。
    """
    path = sandbox_data_dir / "quit.request"
    path.write_text("1234", encoding="utf-8")

    desktop.watch_quit_request(lambda: None, poll_interval=0.01)

    assert path.exists(), "退出请求文件不该被守护进程删掉"


# ---------------------------------------------------------------------------
# 6. 自检探测
# ---------------------------------------------------------------------------

def test_probe_url_reports_ok_for_2xx(monkeypatch):
    """探测成功 → (True, 状态码)。"""
    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(desktop.urllib.request, "urlopen",
                        lambda url, timeout=1.0: _Response())

    ok, detail = desktop.probe_url(5050, "/")
    assert ok is True
    assert "200" in detail


def test_probe_url_reports_failure_without_raising(monkeypatch):
    """连不上要如实报告失败,不能抛(自检要继续跑完所有探测项)。"""
    def boom(url, timeout=1.0):
        raise desktop.urllib.error.URLError("connection refused")

    monkeypatch.setattr(desktop.urllib.request, "urlopen", boom)

    ok, detail = desktop.probe_url(5050, "/")
    assert ok is False
    assert detail


def test_run_selftest_probes_covers_the_three_claims(monkeypatch):
    """自检要覆盖 release.yml 注释声称验证的三件事:
    模板找得到、静态资源出得来、运行时信息读得到。"""
    seen = []

    def fake_probe(port, path, timeout=5.0):
        seen.append(path)
        return True, "HTTP 200"

    monkeypatch.setattr(desktop, "probe_url", fake_probe)

    results = desktop.run_selftest_probes(5050)

    assert seen == ["/", "/static/css/main.css", "/api/app/info"]
    assert all(item["ok"] for item in results)
    assert len(results) == 3


def test_run_selftest_probes_reports_a_failed_item(monkeypatch):
    """某一项探测失败要如实记下来(自检据此返回非 0 退出码)。"""
    def fake_probe(port, path, timeout=5.0):
        return (path != "/static/css/main.css", "HTTP 404")

    monkeypatch.setattr(desktop, "probe_url", fake_probe)

    results = desktop.run_selftest_probes(5050)
    failed = [item for item in results if not item["ok"]]

    assert len(failed) == 1
    assert failed[0]["path"] == "/static/css/main.css"


def test_selftest_probes_do_not_require_login(monkeypatch):
    """自检跑在打包产物里,那时没有登录态。

    探测项必须是「不需要登录就能通」的——所以不能出现需要鉴权的接口。
    """
    paths = [path for path, _label in desktop.SELFTEST_PATHS]
    assert "/" in paths
    assert "/static/css/main.css" in paths
    assert "/api/app/info" in paths
    for path in paths:
        assert "/api/parse" not in path
        assert "/api/login" not in path


# ---------------------------------------------------------------------------
# 7. 版本号
# ---------------------------------------------------------------------------

def test_app_version_reads_the_version_file(tmp_path, monkeypatch):
    """版本号来自 VERSION 文件,读不到返回空串(不猜、不硬编码)。"""
    import runtime_paths

    version_file = tmp_path / "VERSION"
    version_file.write_text("9.8.7\n", encoding="utf-8")
    monkeypatch.setattr(runtime_paths, "base_dir", lambda: tmp_path)

    assert desktop.app_version() == "9.8.7"


def test_app_version_is_empty_when_the_file_is_missing(tmp_path, monkeypatch):
    """读不到就返回空串——不能返回一个编造的版本号。"""
    import runtime_paths

    monkeypatch.setattr(runtime_paths, "base_dir", lambda: tmp_path)
    monkeypatch.setattr(desktop.Path, "resolve",
                        staticmethod(lambda: tmp_path / "desktop.py"))

    assert desktop.app_version() == ""


def test_module_level_app_version_matches_the_repository_version():
    """模块级常量要真的读到仓库根的 VERSION。"""
    expected = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    assert desktop.APP_VERSION == expected


# ---------------------------------------------------------------------------
# 8. 全局异常钩子
# ---------------------------------------------------------------------------

def test_install_excepthooks_writes_a_log_for_an_uncaught_error(
        monkeypatch, caplog):
    """主线程未捕获异常要留下日志(不能只在 stderr 打一行就消失)。"""
    desktop.install_excepthooks.__dict__.pop("_installed", None)

    shown = []
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, message: shown.append((title, message)))

    desktop.install_excepthooks()

    with caplog.at_level(logging.CRITICAL, logger="bd.desktop"):
        try:
            raise ValueError("炸了")
        except ValueError:
            sys.excepthook(*sys.exc_info())

    assert any("炸了" in record.getMessage() for record in caplog.records)
    assert shown, "要给用户一个可见提示(GUI 里没有终端可看)"


def test_install_excepthooks_is_idempotent(monkeypatch):
    """重复安装会把钩子套娃(钩子里再抛 → 无限递归)。"""
    desktop.install_excepthooks.__dict__.pop("_installed", None)
    desktop.install_excepthooks()
    first = sys.excepthook
    desktop.install_excepthooks()
    assert sys.excepthook is first, "第二次安装不该再包一层"


def test_threading_excepthook_writes_a_log(monkeypatch, caplog):
    """后台线程的未捕获异常也要有钩子。

    Python 3.8 起后台线程异常默认只打到 stderr——在 GUI 里等于消失
    (下载 worker、追更轮询、托盘线程都在后台)。

    注:pytest 自己会在 configure 时替换 ``threading.excepthook``(收集线程
    异常用),所以这里断言的是**处理逻辑**,钩子的接线由
    ``test_install_excepthooks_wires_both_hooks`` 覆盖。
    """
    shown = []
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, message: shown.append((title, message)))

    class _Args:
        exc_type = ValueError
        exc_value = ValueError("后台炸了")
        exc_traceback = None
        thread = None

    with caplog.at_level(logging.CRITICAL, logger="bd.desktop"):
        desktop._handle_uncaught(_Args.exc_type, _Args.exc_value,
                                 _Args.exc_traceback, where="后台线程")

    assert any("后台炸了" in record.getMessage() for record in caplog.records)
    assert shown, "后台线程炸了也要给用户提示"


def test_install_excepthooks_wires_both_hooks(monkeypatch):
    """主线程钩子与后台线程钩子都要装上。

    pytest 会替换 ``threading.excepthook``,所以这里只断言「钩子被换成
    了我们的包装」,不关心它最终是谁的下游。
    """
    desktop.install_excepthooks.__dict__.pop("_installed", None)
    before_main = sys.excepthook
    before_thread = threading.excepthook

    desktop.install_excepthooks()

    assert sys.excepthook is not before_main
    assert threading.excepthook is not before_thread


def test_threading_hook_logs_and_then_delegates(monkeypatch, caplog):
    """后台线程钩子:先记日志 + 提示用户,再交给原来的钩子。

    两步都要做——只调原来的钩子就等于没加这层防护(GUI 里还是静默);
    只记不调则丢掉了框架(比如 pytest)的异常收集。
    """
    desktop.install_excepthooks.__dict__.pop("_installed", None)

    delegated = []
    monkeypatch.setattr(threading, "excepthook",
                        lambda args: delegated.append(args))
    shown = []
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, message: shown.append((title, message)))

    desktop.install_excepthooks()

    class _Args:
        exc_type = ValueError
        exc_value = ValueError("后台炸了")
        exc_traceback = None
        thread = None

    with caplog.at_level(logging.CRITICAL, logger="bd.desktop"):
        threading.excepthook(_Args())

    assert any("后台炸了" in record.getMessage() for record in caplog.records)
    assert shown, "后台线程炸了也要给用户提示"
    assert delegated, "原来的钩子仍要被调用(保留框架的异常收集)"


def test_keyboard_interrupt_does_not_pop_up_an_error(monkeypatch, caplog):
    """Ctrl-C 是用户的正常操作,不该弹「发生错误」。"""
    shown = []
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, message: shown.append((title, message)))

    desktop._handle_uncaught(KeyboardInterrupt, KeyboardInterrupt(), None,
                             where="主线程")

    assert not shown


def test_notify_false_only_logs(monkeypatch, caplog):
    """自检跑在 CI 上(没有图形会话):只记日志,不弹窗。

    弹窗既没意义,也可能把构建挂住(osascript 在无 GUI 会话里会等)。
    """
    shown = []
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, message: shown.append((title, message)))

    with caplog.at_level(logging.CRITICAL, logger="bd.desktop"):
        desktop._handle_uncaught(ValueError, ValueError("炸了"), None,
                                 where="主线程", notify=False)

    assert any("炸了" in record.getMessage() for record in caplog.records)
    assert not shown, "notify=False 时不该弹窗"


def test_selftest_entry_never_installs_a_popup_hook(monkeypatch, caplog):
    """--selftest 入口:会弹窗的异常钩子不得先于自检装上。

    回归:旧入口先 install_excepthooks()(会弹窗)再判 --selftest;自检内部装的
    「只记日志」钩子因「只装一次」被跳过——CI 上没有图形会话,自检主线程一旦
    抛出未捕获异常,osascript 弹窗就把构建挂住(2026-12-07 审查)。
    """
    import threading

    import pytest

    desktop.install_excepthooks.__dict__.pop("_installed", None)
    saved = (sys.excepthook, threading.excepthook)
    # 从 Python 默认钩子起算:本文件前面的用例装过 notify=True 的钩子链。
    sys.excepthook, threading.excepthook = (sys.__excepthook__,
                                            threading.__excepthook__)
    shown = []
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, message: shown.append((title, message)))

    def fake_selftest():
        # 自检内部的真实动作:装「只记日志」钩子,再模拟主线程未捕获异常。
        desktop.install_excepthooks(notify=False)
        try:
            raise RuntimeError("自检主线程炸了")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
        return 5

    monkeypatch.setattr(desktop, "selftest", fake_selftest)
    monkeypatch.setattr(desktop, "main",
                        lambda: pytest.fail("--selftest 不该进桌面主程序"))
    try:
        with caplog.at_level(logging.CRITICAL, logger="bd.desktop"):
            assert desktop.entry(["BiliDownloader", "--selftest"]) == 5
    finally:
        desktop.install_excepthooks.__dict__.pop("_installed", None)
        sys.excepthook, threading.excepthook = saved

    assert any("自检主线程炸了" in record.getMessage()
               for record in caplog.records), "异常必须留日志"
    assert not shown, "自检路径不得弹窗"


def test_normal_entry_installs_hook_before_main(monkeypatch):
    """非自检入口顺序不变:先装钩子,再进桌面主程序。"""
    import threading

    desktop.install_excepthooks.__dict__.pop("_installed", None)
    saved = (sys.excepthook, threading.excepthook)
    calls = []
    monkeypatch.setattr(desktop, "install_excepthooks",
                        lambda notify=True: calls.append(("hooks", notify)))
    monkeypatch.setattr(desktop, "main",
                        lambda: calls.append(("main", None)) or 0)
    try:
        assert desktop.entry(["BiliDownloader"]) == 0
    finally:
        sys.excepthook, threading.excepthook = saved
    assert calls == [("hooks", True), ("main", None)]


# ---------------------------------------------------------------------------
# 9. ffmpeg 检测(桌面壳提供,app.py 只取结果)
# ---------------------------------------------------------------------------

def test_detect_ffmpeg_reports_ok_and_version(monkeypatch):
    """检测到 ffmpeg 时给出 {ok, version}。"""
    class _Result:
        returncode = 0
        stdout = "ffmpeg version 6.1.1 Copyright (c) 2023\nbuilt with gcc\n"

    monkeypatch.setattr(desktop, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(desktop.subprocess, "run",
                        lambda *a, **k: _Result())
    monkeypatch.setattr(desktop, "_ffmpeg_cache", None)
    monkeypatch.setattr(desktop, "_ffmpeg_cached_at", 0.0)

    info = desktop.detect_ffmpeg()

    assert info == {"ok": True, "version": "6.1.1"}


def test_detect_ffmpeg_reports_missing(monkeypatch):
    """找不到 ffmpeg 时如实报告 ok=False(不能假装有)。"""
    monkeypatch.setattr(desktop, "find_ffmpeg", lambda: "")
    monkeypatch.setattr(desktop, "_ffmpeg_cache", None)
    monkeypatch.setattr(desktop, "_ffmpeg_cached_at", 0.0)

    assert desktop.detect_ffmpeg() == {"ok": False, "version": ""}


def test_detect_ffmpeg_result_hides_the_executable_path(monkeypatch):
    """结果里不能带可执行文件路径——那是本机信息,不该从接口出去。"""
    class _Result:
        returncode = 0
        stdout = "ffmpeg version 6.1.1\n"

    monkeypatch.setattr(desktop, "find_ffmpeg",
                        lambda: "/Users/someone/homebrew/bin/ffmpeg")
    monkeypatch.setattr(desktop.subprocess, "run", lambda *a, **k: _Result())
    monkeypatch.setattr(desktop, "_ffmpeg_cache", None)
    monkeypatch.setattr(desktop, "_ffmpeg_cached_at", 0.0)

    raw = json.dumps(desktop.detect_ffmpeg())
    assert "/Users/" not in raw
    assert "homebrew" not in raw


def test_detect_ffmpeg_caches_the_result(monkeypatch):
    """检测要起子进程,不能每个接口请求都跑一次。"""
    calls = []

    class _Result:
        returncode = 0
        stdout = "ffmpeg version 6.1.1\n"

    def fake_run(*a, **k):
        calls.append(1)
        return _Result()

    monkeypatch.setattr(desktop, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(desktop.subprocess, "run", fake_run)
    monkeypatch.setattr(desktop, "_ffmpeg_cache", None)
    monkeypatch.setattr(desktop, "_ffmpeg_cached_at", 0.0)

    desktop.detect_ffmpeg()
    desktop.detect_ffmpeg()

    assert len(calls) == 1, "第二次应该命中缓存"


# ---------------------------------------------------------------------------
# 10. /api/app/info 的字段
# ---------------------------------------------------------------------------

@pytest.fixture()
def app_client():
    """app 的测试客户端(本文件自带,不依赖 test_app.py 的定义)。"""
    import app as app_module

    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def test_app_info_exposes_the_diagnostic_fields(app_client):
    """/api/app/info 要给出诊断需要的全部事实。"""
    body = app_client.get("/api/app/info").get_json()

    assert body["ok"] is True
    assert isinstance(body["packaged"], bool)
    assert isinstance(body["app_version"], str)
    assert isinstance(body["yt_dlp_version"], str)
    assert isinstance(body["python_version"], str)
    assert set(body["ffmpeg"]) == {"ok", "version"}
    assert isinstance(body["ffmpeg"]["ok"], bool)
    assert isinstance(body["ffmpeg"]["version"], str)


def test_app_info_never_leaks_local_paths(app_client):
    """诊断信息会被前端展示与转发:不能含本机路径或凭据。"""
    raw = json.dumps(app_client.get("/api/app/info").get_json(),
                     ensure_ascii=False)
    for secret in ("/Users/", "/home/", "SESSDATA", "bili_jct", "Cookie:"):
        assert secret not in raw, f"/api/app/info 不得包含 {secret}"


def test_app_info_app_version_matches_the_repository_version(app_client):
    """版本号要与仓库根的 VERSION 一致(桌面壳算出来的那份)。"""
    expected = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    body = app_client.get("/api/app/info").get_json()
    assert body["app_version"] == expected


def test_health_route_reports_ffmpeg(app_client):
    """/api/health 也要给出 ffmpeg 检测结果(TECH-01 的提示靠它)。"""
    body = app_client.get("/api/health").get_json()
    assert set(body["ffmpeg"]) == {"ok", "version"}


# ---------------------------------------------------------------------------
# 11. 可观测性:桌面版没有终端,print 不算日志
# ---------------------------------------------------------------------------

def test_desktop_has_no_bare_print_calls():
    """GUI 形态没有终端:print 的内容用户根本看不到。

    桌面壳一律用 ``bd.desktop`` logger(日志由 app.py 配置文件 + 控制台)。
    """
    source = Path(desktop.__file__).read_text(encoding="utf-8")
    assert "print(" not in source, "桌面壳不该再用 print(GUI 里没人看得到)"


def test_desktop_uses_the_bd_desktop_logger():
    """日志走 ``bd.desktop``,与其它模块的 logger 命名一致。"""
    assert desktop.log.name == "bd.desktop"


def test_desktop_has_no_silent_except_pass():
    """吞掉的异常必须留痕:预期内的记 debug,不该发生的记 warning/exception。

    没有日志的 except:pass 让「应用闪退」无从查起(2026-11-30 审计)。
    """
    import ast

    tree = ast.parse(Path(desktop.__file__).read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        body = [n for n in node.body if not isinstance(n, ast.Expr)
                or not isinstance(n.value, ast.Constant)]
        if len(body) == 1 and isinstance(body[0], ast.Pass):
            offenders.append(node.lineno)
    assert not offenders, f"这些行的 except 直接 pass(没留痕):{offenders}"
