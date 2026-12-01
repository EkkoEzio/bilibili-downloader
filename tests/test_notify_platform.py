"""PROD-17:下载完成通知的平台分派与失败隔离。

本机是 macOS,无法实测 Windows 的 Shell_NotifyIcon;这里用桩替换
``sys.platform`` 与托盘图标,锁住四条产品约束:

1. macOS 仍走 terminal-notifier(pync 发行包),不能被换成托盘通知;
2. Windows / 其他平台复用桌面壳的常驻托盘(pystray 的 ``Icon.notify``),
   Windows 后端即 ``Shell_NotifyIcon`` 的气泡/通知;
3. 没有托盘、后端不支持、notify 抛异常时,一律安静跳过,任务状态不变;
4. 设置关闭(``config.NOTIFY``)时任何通道都不调用。

打包态的入口脚本是 desktop.py(以 ``__main__`` 身份执行),因此通知入口
必须先解析 ``__main__``——这一条单独锁住,否则打包版会拿到另一份
``desktop`` 模块、看不到 main() 登记的托盘图标。
"""
import logging
import sys
import types

import pytest

import desktop
import downloader


class _FakeIcon:
    """pystray.Icon 的最小替身:只关心 notify 的入参与调用次数。"""

    HAS_NOTIFICATION = True

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def notify(self, message, title=None):
        if self.error is not None:
            raise self.error
        self.calls.append((message, title))


class _NoNotifyIcon:
    HAS_NOTIFICATION = False

    def notify(self, message, title=None):  # pragma: no cover - 不该被调用
        raise AssertionError("HAS_NOTIFICATION=False 时不得调用 notify")


@pytest.fixture(autouse=True)
def _isolate_notify(monkeypatch):
    """每个用例从「通知开启 + 没有托盘登记」开始。

    ``__main__`` 换成空模块:测试进程的 __main__ 是 pytest 入口,不受产品
    控制;空掉它之后 downloader 会确定地回落到 ``import desktop``,托盘
    登记与断言都落在同一个模块实例上。
    """
    monkeypatch.setattr(downloader.config, "NOTIFY", True)
    monkeypatch.setattr(desktop, "_tray_icon", None)
    monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))


# ---------------------------------------------------------------------------
# 1. macOS:terminal-notifier 行为不变
# ---------------------------------------------------------------------------

def test_macos_uses_terminal_notifier_with_finder_action(monkeypatch):
    monkeypatch.setattr(downloader.sys, "platform", "darwin")
    monkeypatch.setattr(downloader, "_terminal_notifier_path",
                        lambda: "/opt/terminal-notifier")
    monkeypatch.setattr(downloader, "_finder_click_action",
                        lambda file_path: "finder-action")
    monkeypatch.setattr(
        desktop, "notify",
        lambda *a, **k: pytest.fail("macOS 必须走 terminal-notifier,不能换成托盘通知"))

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)

    downloader._notify_done("mac1", "某个视频", "/tmp/a.mp4")

    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[0] == "/opt/terminal-notifier"
    assert argv[argv.index("-title") + 1] == downloader.NOTIFICATION_TITLE
    assert argv[argv.index("-message") + 1] == "《某个视频》下载完成"
    assert argv[argv.index("-subtitle") + 1] == "点击在 Finder 中显示"
    assert argv[argv.index("-execute") + 1] == "finder-action"
    assert argv[argv.index("-group") + 1] == "bilibili-download-mac1"
    assert kwargs["timeout"] == 5


def test_macos_notifier_binary_failure_is_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(downloader.sys, "platform", "darwin")
    monkeypatch.setattr(downloader, "_terminal_notifier_path", lambda: "/bin/tn")
    monkeypatch.setattr(downloader, "_finder_click_action", lambda _p: "x")

    def boom(*a, **k):
        raise OSError("找不到通知二进制")

    monkeypatch.setattr(downloader.subprocess, "run", boom)

    with caplog.at_level(logging.WARNING):
        downloader._notify_done("mac2", "标题", None)  # 不抛异常即通过

    assert any("发送下载完成通知失败" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 2. Windows / Linux:复用托盘的 notify
# ---------------------------------------------------------------------------

def test_windows_uses_tray_notify(monkeypatch):
    monkeypatch.setattr(downloader.sys, "platform", "win32")
    icon = _FakeIcon()
    desktop.register_tray(icon)
    monkeypatch.setattr(
        downloader, "_terminal_notifier_path",
        lambda: pytest.fail("Windows 不该再找 terminal-notifier"))

    downloader._notify_done("win1", "  多行\n标题  ", None)

    assert icon.calls == [("《多行 标题》下载完成", downloader.NOTIFICATION_TITLE)]


def test_linux_uses_tray_when_backend_supports_notify(monkeypatch):
    monkeypatch.setattr(downloader.sys, "platform", "linux")
    icon = _FakeIcon()
    desktop.register_tray(icon)

    downloader._notify_done("linux1", "标题", None)

    assert icon.calls == [("《标题》下载完成", downloader.NOTIFICATION_TITLE)]


def test_other_platform_without_tray_is_silent_noop(monkeypatch, caplog):
    monkeypatch.setattr(downloader.sys, "platform", "linux")

    with caplog.at_level(logging.DEBUG):
        downloader._notify_done("linux2", "标题", None)  # 不抛异常即通过

    assert desktop.notify(downloader.NOTIFICATION_TITLE, "m") is False


def test_notification_off_skips_every_channel(monkeypatch):
    monkeypatch.setattr(downloader.config, "NOTIFY", False)
    monkeypatch.setattr(downloader.sys, "platform", "win32")
    icon = _FakeIcon()
    desktop.register_tray(icon)

    touched = []
    monkeypatch.setattr(downloader, "_terminal_notifier_path",
                        lambda: touched.append("mac") or "/bin/tn")
    monkeypatch.setattr(downloader, "_desktop_notifier",
                        lambda: touched.append("desktop") or desktop.notify)

    downloader._notify_done("off1", "标题", None)

    assert touched == []
    assert icon.calls == []


# ---------------------------------------------------------------------------
# 3. 失败隔离:通知怎么坏都不影响任务
# ---------------------------------------------------------------------------

def test_tray_notify_exception_is_swallowed_and_task_state_unchanged(
        monkeypatch, caplog):
    monkeypatch.setattr(downloader.sys, "platform", "win32")
    icon = _FakeIcon(error=RuntimeError("Shell_NotifyIcon 拒绝"))
    desktop.register_tray(icon)

    task = {"task_id": "win2", "status": "done", "progress": 100,
            "title": "标题", "error": ""}
    downloader._tasks["win2"] = task
    try:
        with caplog.at_level(logging.WARNING):
            downloader._notify_download_done(
                "win2", "标题", "", [], dict(task))
        assert task["status"] == "done", "通知失败不得改写任务终态"
        assert task["progress"] == 100
        assert any("托盘通知发送失败" in r.getMessage() for r in caplog.records)
    finally:
        downloader._tasks.pop("win2", None)


def test_notifier_lookup_exception_does_not_escape(monkeypatch, caplog):
    """入口查找本身炸了(例如 desktop 导入失败)也只能记日志。"""
    monkeypatch.setattr(downloader.sys, "platform", "win32")

    def boom():
        raise ImportError("模拟桌面模块缺失")

    monkeypatch.setattr(downloader, "_desktop_notifier", boom)

    with caplog.at_level(logging.WARNING):
        downloader._notify_done("win3", "标题", None)

    assert any("发送下载完成通知失败" in r.getMessage() for r in caplog.records)


def test_tray_backend_without_notification_support_is_noop(monkeypatch):
    monkeypatch.setattr(downloader.sys, "platform", "linux")
    desktop.register_tray(_NoNotifyIcon())

    assert desktop.notify("t", "m") is False


def test_not_implemented_notify_is_noop(monkeypatch, caplog):
    icon = _FakeIcon(error=NotImplementedError())
    desktop.register_tray(icon)

    with caplog.at_level(logging.DEBUG):
        assert desktop.notify("t", "m") is False

    assert icon.calls == []


# ---------------------------------------------------------------------------
# 4. 托盘登记与打包态入口解析
# ---------------------------------------------------------------------------

def test_register_and_unregister_tray_controls_notify():
    icon = _FakeIcon()
    desktop.register_tray(icon)

    assert desktop.notify("标题", "消息") is True
    assert icon.calls == [("消息", "标题")]

    desktop.unregister_tray(icon)
    assert desktop.notify("标题", "消息") is False
    assert len(icon.calls) == 1


def test_unregister_other_icon_keeps_registered_one():
    current = _FakeIcon()
    stale = _FakeIcon()
    desktop.register_tray(current)
    desktop.unregister_tray(stale)

    assert desktop.notify("t", "m") is True
    assert current.calls == [("m", "t")]


def test_desktop_notifier_prefers_main_module(monkeypatch):
    """打包态入口是 __main__:必须在 import desktop 之前取到它。"""
    fake_main = types.ModuleType("__main__")

    def main_notify(title, message):
        return True

    fake_main.notify = main_notify
    monkeypatch.setitem(sys.modules, "__main__", fake_main)

    assert downloader._desktop_notifier() is main_notify


def test_desktop_notifier_falls_back_to_desktop_module(monkeypatch):
    """源码/测试态没有 __main__ 入口时,回落到 import desktop。"""
    assert downloader._desktop_notifier() is desktop.notify
