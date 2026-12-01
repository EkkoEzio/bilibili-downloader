"""PROD-04 播放器快捷键补全(2026-12-01)。

本次在 player.js 的**同一个** document keydown 监听里补齐键位:

    m 静音 / f 全屏 / ↑↓ 音量 ±5% / j,l 后退·前进 10 秒 /
    0-9 跳百分比 / , . 暂停态逐帧 / ? 说明弹窗

本文件锁两类东西:
- 静态契约:每个键位在 handler 里有分支;修饰键与输入框守卫在动作之前;
  ? 弹窗用原生 <dialog> 且关闭后归还焦点;键盘监听仍只有一个。
- 行为:tests/js_runner/player_shortcuts_test.mjs(Node 最小 DOM 桩真实执行
  player.js,零 npm 依赖)由 pytest 以 node 子进程驱动,退出码 0 = 全部通过。

静态断言只锁结构,语义由 mjs 那一侧保证。不碰 tests/test_app.py(其它
工作包也在改它),契约写在本文件。
"""
import os
import re

import pytest

from ._frontend_helpers import js_func_body, js_listener_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "player_shortcuts_test.mjs")

KEYDOWN_MARKER = "document.addEventListener('keydown', (event) =>"


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "快捷键行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


def _player_js() -> str:
    with open(os.path.join(JS_DIR, "player.js"), encoding="utf-8") as handle:
        return handle.read()


def _code_only(src: str) -> str:
    """去掉块注释与整行注释:注释里解释「为什么不用某写法」不是真实引用。"""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"^\s*//.*$", "", src, flags=re.M)


def _keydown_body() -> str:
    """截出播放器键盘 handler 的源码(匿名处理器)。"""
    return js_listener_body(_player_js(), KEYDOWN_MARKER)


def test_player_shortcut_behavior(driver_run):
    """行为断言:Node 最小 DOM 桩真实执行 player.js 的键盘路径。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"快捷键行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "mute_toggle",
    "jump_back_ten_seconds",
    "digit_seeks_to_percent",
    "input_target_not_hijacked",
    "command_modifier_ignored",
    "page_shortcuts_untouched",
    "fullscreen_only_when_open",
    "frame_step_only_when_paused",
    "seek_during_scrub_finishes_it",
    "help_dialog",
    "help_dialog_when_closed",
])
def test_player_shortcut_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


def test_player_shortcut_keys_have_branches():
    """每个新键位都要在同一个 keydown handler 里有分支。

    新键位加进既有 handler,而不是再挂一个 document 监听器——两个监听器
    会让同一次按键执行两遍动作。
    """
    body = _keydown_body()
    for literal in (
        "key === 'm'", "key === 'M'",
        "key === 'f'", "key === 'F'",
        "key === 'j'", "key === 'J'",
        "key === 'l'", "key === 'L'",
        "key === 'ArrowUp'", "key === 'ArrowDown'",
        "key === ','", "key === '.'",
        "key === '?'",
        "key >= '0' && key <= '9'",
    ):
        assert literal in body, f"键盘 handler 缺少分支:{literal}"

    # 既有键位不能被改坏
    for literal in ("'Escape'", "'Tab'", "'ArrowLeft'", "'ArrowRight'", "' '"):
        assert literal in body, f"既有键位丢失:{literal}"


def test_player_shortcuts_use_existing_actions():
    """新键位复用既有动作入口,不另造一套音量 / 全屏 / seek 实现。"""
    src = _player_js()
    body = _keydown_body()
    assert "setMuted(!isMuted())" in body, "m 必须复用 setMuted 路径"
    assert "toggleFullscreen()" in body, "f 必须复用全屏逻辑"
    assert "nudgeVolume(" in body, "↑/↓ 必须走音量写入辅助函数"
    assert "seekBy(-SEEK_JUMP_SECONDS)" in body, "j 走既有 seek 路径"
    assert "seekBy(SEEK_JUMP_SECONDS)" in body, "l 走既有 seek 路径"
    assert "seekToPercent(key)" in body, "数字键走 seek 路径"

    assert "SEEK_STEP_SECONDS = 5" in src, "←/→ 的 5 秒要有明确常量"
    assert "SEEK_JUMP_SECONDS = 10" in src, "J/L 的 10 秒要有明确常量"
    assert "VOLUME_STEP = 0.05" in src, "音量步长 5% 要有明确常量"

    volume = js_func_body(src, "nudgeVolume", where="player.js")
    assert "applyVolume(next)" in volume, "音量写入必须复用 applyVolume(滑条/记忆同一条路径)"
    assert "setMuted(false)" in volume and "setMuted(true)" in volume, \
        "调到 0 静音、调回来取消静音,与音量滑条手感一致"

    full = js_func_body(src, "toggleFullscreen", where="player.js")
    assert "document.exitFullscreen()" in full and "box.requestFullscreen" in full, \
        "全屏切换要复用既有按钮同一套实现"
    assert "pl-stage" in full and "pl-box" in full, \
        "全屏对象仍是整个播放器盒子(只全屏舞台会把控制条留在外面)"

    percent = js_func_body(src, "seekToPercent", where="player.js")
    assert "v.duration * (Number(digit) / 10)" in percent, "0-9 映射到 0%-90%"

    seek_to = js_func_body(src, "seekTo", where="player.js")
    assert "if (scrubbing) finishScrub();" in seek_to, \
        "拖动进度条期间按键必须先收尾拖动守卫,否则滑块不再回写"
    seek_by = js_func_body(src, "seekBy", where="player.js")
    assert "seekTo(" in seek_by, "seekBy 必须走 seekTo 这一条绝对位置入口"


def test_player_shortcut_modifier_guard_comes_first():
    """带 Cmd/Ctrl/Alt 的按键不做任何播放器动作,且守卫在动作之前。"""
    src = _player_js()
    body = _keydown_body()
    guard = "if (hasCommandModifier(event)) return;"
    assert guard in body, "handler 要有修饰键早退守卫"
    guard_at = body.index(guard)
    for action in ("event.key === 'Escape'", "seekBy(", "setMuted(!isMuted())",
                   "toggleFullscreen()", "seekToPercent("):
        assert guard_at < body.index(action), f"修饰键守卫必须先于 {action}"

    helper = js_func_body(src, "hasCommandModifier", where="player.js")
    for modifier in ("event.metaKey", "event.ctrlKey", "event.altKey"):
        assert modifier in helper, f"修饰键守卫要覆盖 {modifier}"
    assert "shiftKey" not in helper, \
        "Shift 不算修饰键:? / J / K 本来就要按住 Shift"


def test_player_shortcut_input_and_dialog_guard():
    """输入框聚焦或事件来自打开的 <dialog> 时,键位原样交给控件。"""
    src = _player_js()
    body = _keydown_body()
    assert "event.isComposing" in body, "输入法组合中的按键不是快捷键"
    assert "isEditableTarget(event.target)" in body, "要有输入框守卫"
    assert "isInsideDialog(event.target)" in body, "要有弹窗内守卫"

    editable = js_func_body(src, "isEditableTarget", where="player.js")
    assert "closest(EDITABLE_SELECTOR)" in editable
    assert "input, textarea, select" in src, "守卫要覆盖 input / textarea / select"
    assert "[contenteditable]" in src, "守卫要覆盖 contenteditable"

    inside = js_func_body(src, "isInsideDialog", where="player.js")
    assert "dialog[open]" in inside, "只认打开的 <dialog>,播放器自己的 div 弹层不算"

    # 输入框/弹窗守卫要在动作分支之前
    blocked_at = body.index("const blocked = isEditableTarget")
    assert blocked_at < body.index("seekBy("), "输入框守卫必须先于 seek"
    assert blocked_at < body.index("setMuted(!isMuted())"), "输入框守卫必须先于静音"


def test_player_shortcuts_only_when_player_open():
    """播放器没打开时,除 ? 之外不响应。"""
    body = _keydown_body()
    open_at = body.index("if (!isOpen()) {")
    closed_block = body[open_at:open_at + 500]
    assert "event.key === '?'" in closed_block, "关闭态只留 ?"
    assert "openShortcutsDialog()" in closed_block, "关闭态按 ? 打开说明"
    assert "key === 'm'" not in closed_block, "关闭态不能响应 m"
    assert open_at < body.index("key === 'm'"), "关闭态早退必须在所有动作之前"


def test_player_frame_step_contract():
    """, / . 只在暂停态逐帧,步长 1001/30000 秒。"""
    src = _player_js()
    body = _keydown_body()
    assert "FRAME_STEP_SECONDS = 1001 / 30000" in src, "逐帧步长要是明确常量"
    assert "if (!v || !v.paused) return;" in body, "逐帧只在暂停态生效"
    assert "seekBy(key === ',' ? -FRAME_STEP_SECONDS : FRAME_STEP_SECONDS)" in body, \
        ", 后退一帧、. 前进一帧,走同一条 seek 路径"
    # 注释里解释「为什么不用 rVFC」不算命中,只看代码
    assert "requestVideoFrameCallback" not in _code_only(src), \
        "不用 rVFC:它不能反向 seek,系统 WebView 也不支持"


def test_player_help_dialog_contract():
    """? 说明弹窗:原生 <dialog>、键位齐全、焦点圈定与归还。"""
    src = _player_js()
    body = _keydown_body()
    assert "openShortcutsDialog()" in body and "closeShortcutsDialog()" in body

    assert "const SHORTCUT_ROWS = [" in src, "键位表要显式列出"
    for label in ("'空格 / K'", "'← / →'", "'J / L'", r"'↑ / \u2193'", "'M'", "'F'",
                  "'0 - 9'", "', / .'", "'Esc'", "'Tab / Shift+Tab'", "'?'"):
        assert label in src, f"说明弹窗缺少键位:{label}"

    build = js_func_body(src, "buildShortcutsDialog", where="player.js")
    assert "document.createElement('dialog')" in build, "说明弹窗用原生 <dialog>"
    assert "dialog.className = 'confirm-dialog'" in build, \
        "复用 .confirm-dialog 的既有样式(不改 CSS)"
    assert "aria-labelledby" in build, "弹窗要有可访问名称"
    assert "document.createElement('dl')" in build, "键位表用 dl/dd,无需新 CSS"
    assert "event.key !== 'Tab'" in build and "close.focus()" in build, \
        "Tab 要圈定在弹窗内"
    assert "dialog.addEventListener('close'" in build, "关闭时归还焦点"
    assert "shortcutReturnFocus" in build, "关闭后焦点回到打开前的元素"

    open_fn = js_func_body(src, "openShortcutsDialog", where="player.js")
    assert "showModal()" in open_fn, "模态打开,背景自动 inert"
    assert "shortcutReturnFocus = document.activeElement" in open_fn, \
        "打开前先记下焦点来源"

    close_fn = js_func_body(src, "closeShortcutsDialog", where="player.js")
    assert "shortcutDialog.close()" in close_fn, "关闭走原生 close()"


def test_player_single_document_keydown_listener():
    """键盘监听仍然只有一处:新键位加进同一个 handler,不新挂监听器。"""
    src = _player_js()
    assert src.count(KEYDOWN_MARKER) == 1, \
        "document keydown 监听重复挂载会让每个键位执行两遍"


def test_player_shortcuts_are_documented_in_help():
    """说明弹窗里要列出既有键位(空格/K、←/→、Esc、Tab)与新增键位。"""
    src = _player_js()
    for text in ("播放 / 暂停", "后退 / 前进 5 秒", "后退 / 前进 10 秒",
                 "音量加 5% / 减 5%", "静音切换", "全屏切换", "跳到 0% - 90%",
                 "暂停时逐帧后退 / 前进", "关闭播放器", "在播放器内移动焦点",
                 "打开 / 关闭本说明"):
        assert text in src, f"说明弹窗缺少文案:{text}"
