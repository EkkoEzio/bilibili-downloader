"""PROD-06 连续播放(2026-12-01)。

本文件锁两件事:

1. **前端行为**——Node 最小 DOM 桩真实执行 player.js
   (``tests/js_runner/player_autonext_test.mjs``):默认关、开关记忆、
   在线/本地两条连播路径、列表末尾停手、下一项打不开不重试、全屏容器
   不退出、列表快照在播放开始时定格;
2. **结构与边界**——开关只在播放器控制条里(不进模板/设置抽屉),
   复用既有胶囊样式,打开下一张走既有 open* 路径,不关闭播放器、
   不新增定时器。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以本包的断言
写在这里,不去碰 test_app.py。
"""
import os

import pytest

from ._frontend_helpers import js_func_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "player_autonext_test.mjs")
TEMPLATE = os.path.join(BASE, "templates", "index.html")
SETTINGS_JS = os.path.join(JS_DIR, "settings.js")


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "连播行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


def _player_js() -> str:
    with open(os.path.join(JS_DIR, "player.js"), encoding="utf-8") as handle:
        return handle.read()


def _source(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# ---------- 1. Node 行为驱动 ----------

def test_player_autonext_behavior(driver_run):
    """前端连播行为:Node 最小 DOM 桩真实执行 player.js。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"连播行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "default_off",
    "toggle_persists",
    "online_next",
    "local_next",
    "cross_mode",
    "online_to_local_cleanup",
    "queue_end",
    "next_open_fails",
    "fullscreen_kept",
    "snapshot_frozen",
])
def test_player_autonext_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 开关:默认关、本机记忆、只活在播放器里 ----------

def test_autonext_switch_defaults_off_and_persists_locally():
    src = _player_js()
    assert "const AUTONEXT_KEY = 'bd_play_autonext';" in src, \
        "本机记忆键固定为 bd_play_autonext"
    body = js_func_body(src, "isAutonextOn", where="player.js")
    assert "localStorage.getItem(AUTONEXT_KEY) === '1'" in body, \
        "缺省(未写过)必须是关;只有显式 '1' 才算开"
    store = js_func_body(src, "setAutonext", where="player.js")
    assert "localStorage.setItem(AUTONEXT_KEY" in store, \
        "点击开关要写本机记忆"


def test_autonext_switch_lives_only_in_player():
    """开关只在播放器控制条里:模板与设置抽屉都不许出现。"""
    template = _source(TEMPLATE)
    assert "pl-autonext" not in template, \
        "开关由 player.js 动态建在控制条上,不写进模板(标题后也不放胶囊)"
    assert "bd_play_autonext" not in _source(SETTINGS_JS), \
        "不进设置抽屉"
    build = js_func_body(_player_js(), "buildAutonextToggle", where="player.js")
    assert "pl-local-controls" in build, "开关挂在播放器控制条上"
    assert ".pl-seg" in build or "'pl-seg'" in build, \
        "复用既有胶囊样式(.pl-seg),不新造浮层/控件"


# ---------- 3. 列表快照与下一张的打开路径 ----------

def test_autonext_snapshots_current_list_at_play_start():
    """「当前列表顺序」= 播放开始时所在列表里按 DOM 顺序排好的可播放卡。"""
    src = _player_js()
    capture = js_func_body(src, "capturePlayQueue", where="player.js")
    assert "'.video-item'" in capture, "按当前列表的卡片顺序抓快照"
    assert "parentElement" in capture, "以点击卡所在的列表容器为范围"
    assert "querySelectorAll" in capture, "快照顺序就是用户看到的顺序"
    assert "beginPlayQueue" in src, "打开播放器时决定用哪份快照"
    assert "options" in js_func_body(src, "openOnlinePlayer", where="player.js"), \
        "openOnlinePlayer 要接收快照/连播延续参数"
    assert "options" in js_func_body(src, "openLocalPlayer", where="player.js"), \
        "openLocalPlayer 同样接收"


def test_autonext_next_item_reuses_existing_open_paths():
    """下一张的打开方式与用户点那张卡一致:本地走 task_id,在线走 openOnlinePlayer。"""
    src = _player_js()
    body = js_func_body(src, "playNextFromQueue", where="player.js")
    assert "openLocalPlayer(next.taskId" in body, \
        "已完成本地卡复用 openLocalPlayer(/api/stream + 本地续播)"
    assert "openOnlinePlayer(next.online" in body, \
        "在线卡复用 openOnlinePlayer(DASH 解析 + 续播)"
    assert "queueMode: QUEUE_KEEP" in body, \
        "连播沿用播放开始时抓下的快照,不重抓新列表"
    # 不是复制一套渲染:标题/UP/时长/档位全部由 open* 里的 setHeader/Segs 更新
    open_local = js_func_body(src, "openLocalPlayer", where="player.js")
    open_online = js_func_body(src, "openOnlinePlayer", where="player.js")
    for open_body in (open_local, open_online):
        assert "setHeader(meta)" in open_body, "标题/UP/时长走既有 setHeader"
    assert "setMode('local')" in open_local and "setMode('online')" in open_online


def test_autonext_stops_at_list_end_without_looping():
    body = js_func_body(_player_js(), "playNextFromQueue", where="player.js")
    assert "已是最后一个" in body, "列表末尾要如实提示"
    assert "playQueueIndex + 1" in body, "只按快照顺序前进"
    assert "while" not in body and "for (" not in body, \
        "不循环:走完就停"


def test_autonext_stops_when_next_item_fails():
    """打不开就停手并如实提示;清空快照,下一次 ended 不再重试。"""
    src = _player_js()
    body = js_func_body(src, "playNextFromQueue", where="player.js")
    assert "下一个视频打不开" in body, "打不开要有明确提示"
    assert "playQueue = null" in body, "失败后清空快照,杜绝循环重试"
    assert "catch" in body, "打开异常也要兜住并停手"


def test_autonext_does_not_add_timers():
    src = _player_js()
    body = js_func_body(src, "playNextFromQueue", where="player.js")
    assert "setTimeout" not in body and "setInterval" not in body, \
        "连播由 ended 事件驱动,不新增定时器"
    assert "setInterval" not in src, "整个播放器都不该有轮询定时器"


# ---------- 4. 全屏与续播语义 ----------

def test_autonext_keeps_player_and_fullscreen_container():
    """连播不关闭播放器、不退出全屏:同一个 .pl-box / 同一个 <video>。"""
    src = _player_js()
    body = js_func_body(src, "playNextFromQueue", where="player.js")
    assert "closeLocalPlayer" not in body, \
        "不能关掉再重开:那会退出全屏并把全屏容器换掉"
    assert "exitFullscreen" not in body, "连播不主动退出全屏"
    wire = js_func_body(src, "wireVideoEvents", where="player.js")
    assert "v.onended" in wire and "isAutonextOn()" in wire, \
        "播完入口挂在既有 wireVideoEvents 的 <video> 上"


def test_autonext_does_not_bypass_resume_state():
    """下一张照常应用它自己的续播;连播不绕过 onlineUserSeeked 语义。"""
    src = _player_js()
    open_body = js_func_body(src, "openOnlinePlayer", where="player.js")
    assert "onlineResumeApplied = false" in open_body
    assert "onlineUserSeeked = false" in open_body, \
        "每次打开(包括连播)都重新起算这次会话的续播状态"
    assert "onlineResumeAt = resumeSeconds(payload)" in open_body


def test_autonext_detaches_pending_metadata_handlers():
    """连播跨片/跨模式时,上一片还没等到 metadata 的监听必须先摘。"""
    src = _player_js()
    local_open = js_func_body(src, "openLocalPlayer", where="player.js")
    assert "detachOnlineReadyHandler()" in local_open, \
        "在线还没 metadata 就切到本地时,旧监听会在本地片上跑"
    assert "detachLocalReadyHandler()" in local_open, \
        "上一张本地卡的续播监听不能落到下一张"
    online_open = js_func_body(src, "openOnlinePlayer", where="player.js")
    assert "detachLocalReadyHandler()" in online_open, \
        "本地还没 metadata 就切到在线时,本地续播监听不能落到在线流上"
    assert "detachLocalErrorHandler()" in online_open, \
        "本地 error 监听不能把在线断流提示盖成 mkv 文案"
    close_body = js_func_body(src, "closeLocalPlayer", where="player.js")
    for name in ("detachLocalReadyHandler()", "detachOnlineReadyHandler()"):
        assert name in close_body, f"关闭时要摘掉挂起的 metadata 监听({name})"
