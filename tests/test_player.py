"""TECH-10 播放器健壮性(2026-11-30)。

本文件覆盖 player.js 的六条行为改动:

1. 音轨 error 接入与画面相同的恢复入口(以前只盯 <video>);
2. 恢复预算加冷却(60 秒内最多 3 次),「起播即断」不再无限循环;
3. 关闭播放器时音轨也 load(),释放 /online/stream 连接;
4. 拖动进度条期间 timeupdate 不回写滑块;
5. 预热条目带时间戳,过期(20 分钟)重新预热;切页清空预热队列;
6. 本地播放的 error 监听改为打开时挂、关闭时摘,不再用 { once: true };
7. (2026-12-07 复盘)双轨同时出错只恢复一次;auth:changed 清预热;
   本地文件缺失(404)与封装不支持分开提示。

行为级断言在 tests/js_runner/player_robustness_test.mjs(Node 最小 DOM 桩,
零 npm 依赖),由本文件的 pytest 以 node 子进程驱动:退出码 0 = 全部通过。
静态断言只锁结构(常量、函数名、关键调用),语义由 mjs 那一侧保证。

注意:tests/test_app.py 是单写者文件(其它工作包也在改),所以本包的行为
驱动写在这里,不去碰 test_app.py。
"""
import os

import pytest

from ._frontend_helpers import js_func_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "player_robustness_test.mjs")


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享(别每个用例重跑一遍)。"""
    assert os.path.isfile(DRIVER), "行为驱动脚本要存在"
    return node_driver_factory(DRIVER, timeout=120)


def _player_js() -> str:
    with open(os.path.join(JS_DIR, "player.js"), encoding="utf-8") as handle:
        return handle.read()


def _js_func_body(src: str, name: str) -> str:
    """截出 JS 源码里 `function <name>(...) { ... }` 的函数体(含花括号)。

    整包子串断言看不出「谁在调用」——同一个字符串出现在别处不代表目标
    函数真的用它。这里按花括号配平把断言收窄到具体函数。
    """
    return js_func_body(src, name, where="player.js")


def _strip_js_comments(src: str) -> str:
    """去掉 JS 的行注释与块注释,只留代码。

    断言「某个写法不许再出现」时,注释里解释旧写法的那句话会误伤。
    """
    out = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def test_player_robustness_behavior(driver_run):
    """播放器健壮性行为断言:Node 最小 DOM 桩真实执行 player.js。

    覆盖 TECH-10 的六条:音轨 error 触发恢复、恢复冷却、关闭释放音轨、
    拖动不回写滑块、过期预热重预热 + 切页清队列、本地监听关闭即摘。

    驱动是 tests/js_runner/player_robustness_test.mjs(零 npm 依赖,Node 18+
    原生 ESM + 手写 DOM 桩),退出码 0 = 全部断言通过。
    """
    proc = driver_run
    assert proc.returncode == 0, (
        f"播放器健壮性行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "audio_error_triggers_recovery",
    "video_stall_pauses_audio",
    "startup_waiting_does_not_deadlock",
    "stall_edges_keep_user_intent",
    "audio_track_events_never_touch_video",
    "repeated_stalls_step_down_quality",
    "recovery_cooldown",
    "close_releases_audio_track",
    "scrubbing_does_not_write_seek_bar",
    "keyboard_scrub_eventually_resumes",
    "empty_src_error_is_not_stream_failure",
    "stale_prefetch_is_refreshed",
    "page_switch_cancels_warm_queue",
    "local_error_listener_detached",
    "dual_track_error_recovers_once",
    "auth_change_clears_prefetch",
    "local_missing_file_says_so",
])
def test_player_robustness_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止脚本被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    marker = f"[case] {case_name} -> PASS"
    assert marker in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


def test_player_audio_error_goes_through_recovery_entry():
    """音轨 error 必须走与画面同一个恢复入口(INV-FE-08 扩到音轨)。

    DASH 的音视频是两条独立流,断的常常不是同一条:音轨 token 过期时
    画面继续、声音没了。以前 <audio> 只有诊断用的 waiting 监听,error
    完全不响应——既不恢复也不提示。
    """
    src = _player_js()
    assert "function handleStreamError(" in src, "要有统一的轨道出错入口"
    body = _js_func_body(src, "handleStreamError")
    assert "recoverOnlineStream()" in body, \
        "在线模式的轨道出错必须走 recoverOnlineStream"
    assert "reportPlaybackEvent('error'" in body, \
        "轨道出错要进诊断埋点(补音轨的 error/stalled)"
    assert "isManagedStream(el)" in body, \
        "换源/清空 src 时的 error 不是断流,不能触发恢复"

    wire = _js_func_body(src, "wireVideoEvents")
    assert "handleStreamError(v, 'video')" in wire, \
        "画面出错也要走统一入口(行为等价,入口唯一)"
    assert "handleStreamError(a0, 'audio')" in wire, \
        "音轨出错必须接上恢复入口"
    assert "'stalled'" in wire, "音轨的 stalled 也要进诊断埋点"


def test_player_recovery_budget_has_cooldown():
    """恢复预算必须有冷却:窗口内超次数就停手。

    额度 2 次 + onplay 回满 = 无限恢复:流反复「起播即断」时每次起播
    都把额度回满,于是可以一直恢复下去。冷却窗口独立于额度回满。
    """
    src = _player_js()
    assert "RECOVER_WINDOW_MS = 60 * 1000" in src, "恢复冷却窗口要有明确常量"
    assert "RECOVER_MAX_IN_WINDOW = 3" in src, "窗口内恢复次数上限要显式"
    assert "RECOVER_BUDGET = 2" in src, "单次连续断流的恢复额度要有常量"

    body = _js_func_body(src, "recoverOnlineStream")
    assert "RECOVER_WINDOW_MS" in body, "恢复时要按冷却窗口裁剪历史记录"
    assert "RECOVER_MAX_IN_WINDOW" in body, "恢复前要判窗口内次数"
    assert "RECOVER_COOLDOWN_TIP" in body, "超限要给出明确提示"
    # 冷却判据在额度判据之前:先判冷却,再扣额度
    assert body.index("RECOVER_MAX_IN_WINDOW") < body.index("onlineRecoverLeft <= 0"), \
        "冷却必须先于额度判断,否则回满的额度会绕过冷却"

    wire = _js_func_body(src, "wireVideoEvents")
    assert "onlineRecoverLeft = RECOVER_BUDGET" in wire, \
        "onplay 回满的是额度常量,不是硬编码数字"
    assert "recoverTimestamps = []" in src, \
        "新会话要重置恢复冷却窗口"


def test_player_recovery_is_single_flight_per_session():
    """音视频两条轨同时出错只恢复一次(2026-12-07 复盘)。

    DASH 的音视频是两条独立流,token 一起过期时两条轨各报一次 error;以前会
    并发两次恢复——扣两次额度、发两次解析,第二次换源把第一次的续播打断。
    在途标志按会话序号记:旧会话挂着的恢复不挡新会话。
    """
    src = _player_js()
    body = _js_func_body(src, "recoverOnlineStream")
    guard = body.index("recoverInFlightSeq === onlineSessionSeq")
    # 在途判断必须先于冷却与额度:第二次 error 既不扣额度,也不该把
    # 「正在自动恢复」的提示改写成冷却/请重新打开。
    assert guard < body.index("RECOVER_MAX_IN_WINDOW") < body.index("RECOVER_COOLDOWN_TIP")
    assert "recoverInFlightSeq = seq;" in body, "发起恢复时要登记在途的会话"
    assert ".finally(" in body and "recoverInFlightSeq = -1" in body, \
        "恢复落地/失败后必须释放在途标志,否则之后再也恢复不了"
    assert "let recoverInFlightSeq = -1;" in src


def test_player_clears_prefetch_on_auth_change():
    """预热结果绑定「当时的登录态」:切号后必须清掉,不得跨账号复用。"""
    src = _player_js()
    start = src.index("document.addEventListener('auth:changed'")
    block = src[start:start + 200]
    assert "prefetched.clear();" in block, "auth:changed 要清空预热缓存"
    assert "cancelWarmQueue();" in block, "在途的静默预热队列也要作废"


def test_local_error_distinguishes_missing_file():
    """本地播放出错要先问后端文件还在不在:404 不归因到封装。"""
    src = _player_js()
    body = _js_func_body(src, "attachLocalErrorHandler")
    assert "method: 'HEAD'" in body, "出错后用 HEAD 探测 /api/stream/<id>(不带响应体)"
    assert "status === 404" in body and "LOCAL_FILE_GONE_TIP" in body
    assert "if (localErrorHandler !== handler) return;" in body, \
        "探测回来时播放器可能已换台/关闭,旧结果不得覆盖新提示"


def test_player_close_releases_audio_track():
    """关闭播放器时音轨也要 load(),把连接放掉。

    以前 video 做了 pause + removeAttribute('src') + load(),audio 少了
    load()——浏览器仍留着已缓冲的音频连接,/online/stream 的连接数不归零。
    """
    src = _player_js()
    body = _js_func_body(src, "closeLocalPlayer")
    audio_block = body[body.index("if (a) {"):]
    assert "a.load()" in audio_block, "关闭时音轨必须 load() 释放连接"
    assert "a.removeAttribute('src')" in audio_block, "关闭时音轨必须摘掉 src"
    assert "detachLocalErrorHandler()" in body, \
        "关闭时要摘掉本地播放的 error 监听"


def test_player_seek_scrubbing_guard():
    """拖动进度条期间 syncSeekBar 不得回写滑块。

    timeupdate 约 4Hz 一次,无条件回写会与用户抢滑块(进度条被拽回去)。
    """
    src = _player_js()
    assert "let scrubbing = false;" in src, "要有拖动标志"
    body = _js_func_body(src, "syncSeekBar")
    assert "if (scrubbing) return;" in body, "拖动中必须跳过回写"
    assert "setSeekPlayed" in src, "拖动中底色仍要跟着走"
    for event_name in ("pointerdown", "pointerup", "change"):
        assert f"'{event_name}'" in src, f"要有 {event_name} 监听来管拖动标志"
    assert "markScrubbing()" in src, "input/pointerdown 期间要置拖动标志"
    assert "endScrubbing()" in src, "松手后要清拖动标志"
    # 键盘改进度条没有 pointerup:必须有空闲兜底,否则滑块永远停在旧位置
    assert "SCRUB_IDLE_MS" in src, "要有空闲兜底(键盘改动 range 无 pointerup)"
    assert "scrubIdleTimer" in src, "空闲兜底要有定时器"


def test_player_prefetch_entries_expire_and_queue_clears_on_page_switch():
    """预热条目带时间戳、过期重预热;切页要清空预热队列。

    prefetched 原来只增不删:长会话里点到几十分钟前预热过的卡,先撞
    token 过期再靠自愈,白耗一次恢复额度。warmVisibleCovers 的队列切页
    不取消,会继续为上一页的封面发解析(每次是秒级 yt-dlp 提取)。
    """
    src = _player_js()
    assert "PREFETCH_TTL_MS = 20 * 60 * 1000" in src, "预热条目要有明确的过期时长"
    assert "const prefetched = new Map();   // url -> { task, at }" in src, \
        "预热条目要带时间戳"

    prefetch = _js_func_body(src, "prefetchOnline")
    assert "prefetchEntry(url)" in prefetch, \
        "取预热条目要走带过期判断的入口"
    assert "prefetched.set(url, { task, at: Date.now() })" in prefetch, \
        "写入时要带时间戳"

    entry = _js_func_body(src, "prefetchEntry")
    assert "PREFETCH_TTL_MS" in entry, "过期判断要用 TTL 常量"
    assert "prefetched.delete(url)" in entry, "过期条目要摘掉,让下一次重新预热"

    warm = _js_func_body(src, "warmVisibleCovers")
    assert "!prefetchEntry(url)" in warm, \
        "预热队列要跳过还没过期的条目,过期的要重新排进来"
    assert "activePageName()" in warm, "预热要认当前页"

    assert "export function cancelWarmQueue()" in src, \
        "切页要能取消预热队列"
    assert "watchPageSwitches" in src, "切页取消要挂在页面切换上"


def test_player_local_error_listener_not_once():
    """本地播放的 error 监听改成打开时挂、关闭时摘。

    旧写法 { once: true }:正常播完不摘,之后在线播放出错时,残留监听
    会把提示覆盖成 mkv 文案。
    """
    src = _player_js()
    # 只看代码:注释里提到「{ once: true }」是解释旧行为,不算命中
    code_only = _strip_js_comments(src)
    assert "once: true" not in code_only, \
        "本地 error 监听不得再用 { once: true }"
    assert "function attachLocalErrorHandler(" in src, "要有挂/摘成对的辅助函数"
    assert "function detachLocalErrorHandler()" in src, "关闭时要摘掉监听"
    open_body = _js_func_body(src, "openLocalPlayer")
    assert "attachLocalErrorHandler(v)" in open_body, "打开时要挂监听"
