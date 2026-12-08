"""2026-12-07 复盘:前端五处「看着小、实际是坏的」的行为。

行为断言在 ``tests/js_runner/ui_hygiene_test.mjs``(零 npm 依赖,Node 18+ 原生
ESM):从 ``static/js`` 里**抽真实源码**在 Node 里执行,不抄一份实现;由本文件
以 node 子进程驱动,退出码 0 = 全部通过。静态断言只锁「前提」(样式表默认值等)。

1. 侧栏「下载」徽标:样式表里 ``.nav-badge{display:none}``,JS 写
   ``style.display=''`` 等于删掉行内样式、退回隐藏——下载进行中什么都不显示;
2. 任务卡就地更新「值变才写」:状态标签在 ``.dp-status-live``(aria-live)里,
   SSE 每秒原样重写会让读屏反复播报;
3. 有可见勾选时,需要整页重建的 SSE 补丁仍要做就地更新(以前连
   ``updateTaskCard`` 也跳过,用户勾着东西期间所有进度条冻结);
4. 解析在途时关闭抽屉:「解析」按钮必须复位(代际推进后 finally 不再复位,
   按钮带着「解析中…」永久禁用);
5. 自动检查状态行(两处 ``role="status"``):每 5 秒轮询,文案没变不重写。
"""
import os
import re

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
CSS = os.path.join(BASE, "static", "css", "main.css")
DRIVER = os.path.join(BASE, "tests", "js_runner", "ui_hygiene_test.mjs")

CASES = [
    "badge_actually_shows",
    "task_card_writes_only_on_change",
    "deferred_rebuild_still_patches_cards",
    "drawer_close_resets_parse_button",
    "auto_refresh_status_writes_only_on_change",
    "startup_notices_reach_the_downloads_page",
]


def _src(*parts: str) -> str:
    with open(os.path.join(BASE, *parts), encoding="utf-8") as handle:
        return handle.read()


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享(别每个用例重跑一遍)。"""
    assert os.path.isfile(DRIVER), "行为驱动脚本要存在"
    return node_driver_factory(DRIVER, timeout=60)


def test_ui_hygiene_behavior(driver_run):
    proc = driver_run
    assert proc.returncode == 0, (
        f"前端行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}")
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", CASES)
def test_ui_hygiene_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止脚本被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}")


def test_badge_stylesheet_hides_by_default_and_js_names_a_real_display():
    """徽标的前提:样式表默认隐藏,JS 要显示就必须写具体值(不能再写 '')。"""
    assert re.search(r"\.nav-badge\s*\{[^}]*display\s*:\s*none", _src_css()), \
        "样式表里 .nav-badge 应默认 display:none(前提变了本包断言需复核)"
    body = _func_body(_src("static", "js", "pages", "downloads.js"), "updateBadge")
    assert "style.display = ''" not in body, \
        "置 '' 等于删掉行内样式、退回样式表的 display:none,徽标永远不显示"
    assert "'inline-block'" in body and "'none'" in body


def test_startup_notices_warning_bar_is_wired_to_health():
    """启动自检警示条(2026-12-08 复盘 F2)的前提与接线。

    /api/health 的 notices 必须有界面出口(下载页页头),关闭不做已读记忆
    (自检每次启动重新判定,不是常驻噪音)。
    """
    tpl = _src("templates", "index.html")
    assert 'id="dl-health-warn"' in tpl and "role=\"status\"" in tpl, \
        "下载页模板要有自检警示条(role=status,照搬 ffmpeg 提示形态)"
    body = _func_body(_src("static", "js", "pages", "downloads.js"),
                      "checkStartupNotices")
    assert "/api/health" in body, "数据源必须是 /api/health"
    assert "hidden" in body, "空表必须收起警示条"
    app_js = _src("static", "js", "app.js")
    assert "dismissHealthWarn: downloads.dismissHealthWarn" in app_js, \
        "关闭按钮走既有 window 桥接线(模板 onclick=dismissHealthWarn())"
    assert "localStorage" not in _func_body(
        _src("static", "js", "pages", "downloads.js"), "dismissHealthWarn"), \
        "关闭只藏本次,不做已读记忆——自检每次启动重新判定"


def _src_css() -> str:
    with open(CSS, encoding="utf-8") as handle:
        return handle.read()


def _func_body(src: str, name: str) -> str:
    """截出 function <name>(...) { ... }(按花括号配平)。"""
    marker = f"function {name}("
    start = src.find(marker)
    assert start >= 0, f"源码里找不到函数 {name}"
    paren = src.index("(", start)
    depth, sig_end = 0, -1
    for index in range(paren, len(src)):
        if src[index] == "(":
            depth += 1
        elif src[index] == ")":
            depth -= 1
            if depth == 0:
                sig_end = index + 1
                break
    assert sig_end > paren
    body_start = src.index("{", sig_end)
    depth = 0
    for index in range(body_start, len(src)):
        if src[index] == "{":
            depth += 1
        elif src[index] == "}":
            depth -= 1
            if depth == 0:
                return src[body_start:index + 1]
    raise AssertionError(f"函数 {name} 花括号不配平")
