"""PROD-07 画中画(2026-12-01)。

本文件锁四件事:

1. **前端行为**——Node 最小 DOM 桩真实执行 player.js
   (``tests/js_runner/player_pip_test.mjs``):标准通道 / WebKit 回退 /
   两通道都不可用、状态只认事件、调用失败静默、关闭与连播先退出浮窗、
   在线独立音轨不被暂停、全屏互斥、WebKit 通道等 metadata 再判定;
2. **能力探测口径**——不能只认 ``document.pictureInPictureEnabled``:
   macOS WKWebView(pywebview 默认配置)实测它返回 true,但
   ``webkitSupportsPresentationMode('picture-in-picture')`` 返回 false,
   真正能不能弹浮窗由后者回答;
3. **控件形态**——按钮动态创建在播放器控制条上(模板里没有),复用
   ``.pl-ic`` 圆形图标键,插在全屏键左边,不新增 CSS;
4. **生命周期**——关闭播放器 / 连播换下一张 / 进全屏之前都先退出画中画。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以本包的断言
写在这里,不去碰 test_app.py。
"""
import os

import pytest

from ._frontend_helpers import js_func_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "player_pip_test.mjs")
TEMPLATE = os.path.join(BASE, "templates", "index.html")
CSS = os.path.join(BASE, "static", "css", "main.css")


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "画中画行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=120)


def _player_js() -> str:
    with open(os.path.join(JS_DIR, "player.js"), encoding="utf-8") as handle:
        return handle.read()


def _source(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# ---------- 1. Node 行为驱动 ----------

def test_player_pip_behavior(driver_run):
    """前端画中画行为:Node 最小 DOM 桩真实执行 player.js。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"画中画行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "standard_supported",
    "webkit_fallback",
    "webkit_embedder_disabled",
    "no_channel",
    "call_throws_silent",
    "not_supported_removes_button",
    "not_allowed_keeps_button",
    "close_exits_pip",
    "autonext_exits_pip",
    "online_audio_keeps_playing",
    "fullscreen_mutual",
    "webkit_deferred",
])
def test_player_pip_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 双通道与能力探测 ----------

def test_pip_detects_standard_and_webkit_channels():
    """标准 API 与 WebKit 回退都要有;WebKit 探测优先于标准开关。"""
    src = _player_js()
    channel = js_func_body(src, "pipChannel", where="player.js")
    assert "document.pictureInPictureEnabled" in channel, "标准通道以 pictureInPictureEnabled 为准"
    assert "requestPictureInPicture" in channel, "标准通道要有 requestPictureInPicture"
    assert "webkitSetPresentationMode" in channel, "WebKit 回退通道要在"
    assert "webkitSupportsPresentationMode" in channel, \
        "WebKit 引擎必须先问它真正支不支持(标准开关在 WKWebView 里是假阳性)"
    assert "readyState" in channel, \
        "WebKit 在媒体未就绪时一律答 false,要等 metadata 后再判定"

    toggle = js_func_body(src, "togglePip", where="player.js")
    assert "requestPictureInPicture" in toggle, "标准通道进入用标准 API"
    assert "webkitSetPresentationMode('picture-in-picture')" in toggle, \
        "WebKit 回退进入用 presentation mode"

    exit_body = js_func_body(src, "exitPip", where="player.js")
    assert "document.exitPictureInPicture" in exit_body, "标准通道退出用 document.exitPictureInPicture"
    assert "webkitSetPresentationMode('inline')" in exit_body, \
        "WebKit 回退退出用 webkitSetPresentationMode('inline')"


def test_pip_webkit_probe_guards_standard_false_positive():
    """macOS WKWebView 的假阳性:标准开关 true 但探测 false → 不可用。

    探针(2026-12-01,本机 macOS WKWebView / pywebview 6.2.1,媒体已就绪
    readyState=4)实测:pictureInPictureEnabled=true、
    requestPictureInPicture 存在、webkitSupportsPresentationMode(
    'picture-in-picture')=false;设置 WKPreferences 私有开关
    `_setAllowsPictureInPictureMediaPlayback` 后同一探测才变成 true。
    所以 pipChannel 必须先看 WebKit 探测结果再回落到标准开关。
    """
    channel = js_func_body(_player_js(), "pipChannel", where="player.js")
    probe_at = channel.find("webkitSupportsPresentationMode")
    standard_at = channel.find("document.pictureInPictureEnabled")
    assert probe_at >= 0 and standard_at >= 0
    assert probe_at < standard_at, \
        "WebKit 探测必须排在标准开关之前,否则会把桌面壳的假阳性当成可用"


def test_pip_hides_button_when_no_channel():
    """两通道都不可用 → 不生成按钮(不是置灰假按钮)。"""
    build = js_func_body(_player_js(), "buildPipToggle", where="player.js")
    assert "pipChannel(v)" in build, "建按钮前先问通道"
    assert "return null" in build, "通道不可用时不创建按钮"


# ---------- 3. 按钮形态与状态同步 ----------

def test_pip_button_is_dynamic_and_reuses_existing_icon_button():
    """按钮动态建在控制条里,复用 .pl-ic,插在全屏键左边;模板不动。"""
    template = _source(TEMPLATE)
    assert "pl-pip" not in template, \
        "画中画键由 player.js 动态创建(与自动连播一致),不写进模板"
    css = _source(CSS)
    assert "pl-pip" not in css, \
        "复用既有 .pl-ic 圆形图标键,不为它新增样式"

    build = js_func_body(_player_js(), "buildPipToggle", where="player.js")
    assert "pl-local-controls" in build, "按钮挂在播放器控制条上"
    assert "'pl-ic'" in build or '"pl-ic"' in build, "复用既有图标键样式"
    assert "pl-full" in build, "插在全屏键左边(同一类窗口形态操作)"
    assert "aria-pressed" in build, "按钮要有开关语义"


def test_pip_state_follows_actual_events_only():
    """状态只认实际事件,点击后不乐观翻状态。"""
    src = _player_js()
    wire = js_func_body(src, "wireVideoEvents", where="player.js")
    for event in ("enterpictureinpicture", "leavepictureinpicture",
                  "webkitpresentationmodechanged"):
        assert event in wire, f"要监听 {event} 同步按钮状态"
    assert "markPipToggle(v.webkitPresentationMode === 'picture-in-picture')" in wire, \
        "WebKit 回退按 webkitPresentationMode 判状态"

    toggle = js_func_body(src, "togglePip", where="player.js")
    assert "markPipToggle" not in toggle, \
        "togglePip 不许写按钮状态——状态只由事件更新,不做乐观猜测"

    mark = js_func_body(src, "markPipToggle", where="player.js")
    assert "aria-pressed" in mark and "aria-label" in mark, "按钮要同步 aria 状态"
    assert "退出画中画" in mark and "进入画中画" in mark, "进入/退出可切换"


def test_pip_calls_fail_silently():
    """调用失败静默:不弹提示、不抛给页面;NotSupportedError 才收起按钮。"""
    toggle = js_func_body(_player_js(), "togglePip", where="player.js")
    assert "try" in toggle and "catch" in toggle, "同步异常要兜住"
    assert "catch" in toggle and ".catch" in toggle, "异步拒绝也要兜住"
    assert "setTip" not in toggle, "失败不许弹提示"
    assert "alert" not in toggle
    assert "throw" not in toggle, "失败不许抛给调用方"
    assert "NotSupportedError" in toggle and "removePipToggle" in toggle, \
        "引擎明确说不支持时收起按钮,其余失败保留按钮供重试"


# ---------- 4. 生命周期:关闭 / 连播 / 全屏 ----------

def test_pip_exits_before_teardown_and_switch():
    """关闭、换台、连播与进全屏之前都先退出画中画。"""
    src = _player_js()
    close_body = js_func_body(src, "closeLocalPlayer", where="player.js")
    assert "exitPip()" in close_body, "关闭播放器要先退出画中画"
    assert close_body.index("exitPip()") < close_body.index("v.pause()"), \
        "退出画中画必须排在暂停/拆流之前"

    for name in ("openLocalPlayer", "openOnlinePlayer"):
        body = js_func_body(src, name, where="player.js")
        assert "exitPip()" in body, f"{name} 换台/连播前要先退出上一张的浮窗"

    fullscreen = js_func_body(src, "toggleFullscreen", where="player.js")
    assert "exitPip()" in fullscreen, "进全屏前要先退出画中画(互斥)"
    assert fullscreen.index("exitPip()") < fullscreen.index("requestFullscreen"), \
        "退出画中画要排在全屏请求之前"

    toggle = js_func_body(src, "togglePip", where="player.js")
    assert "exitBrowserFullscreen" in toggle, "进画中画前要先退出浏览器全屏"


def test_pip_adds_no_timers_or_dependencies():
    """不新增定时器、不新增依赖。"""
    src = _player_js()
    for name in ("buildPipToggle", "refreshPipAvailability", "togglePip", "exitPip"):
        body = js_func_body(src, name, where="player.js")
        assert "setTimeout" not in body and "setInterval" not in body, \
            f"{name} 不许引入定时器"
    assert "setInterval" not in src, "播放器整体不引入轮询定时器"
    import_lines = [line for line in src.splitlines() if line.startswith("import ")]
    assert import_lines == ["import { formatBytes, formatDuration, bvFromUrl, pageFromUrl } from './util.js';"], \
        "不新增依赖:import 仍只有 util.js"
