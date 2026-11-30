"""TECH-11 键盘可达性(2026-11-30)。

本文件锁住五件事:

1. 关闭态抽屉带 inert(打开时移除、关闭时置上),抽屉内的控件不进 Tab 序列;
2. 隐藏态的批量操作条 / 回到顶部按钮用 visibility:hidden 退出可聚焦序列;
3. `.app-exit-row` 的 hidden 属性不被 display:flex 盖掉(源码形态看不到
   「退出应用」这一行);
4. 搜索框 / select / 抽屉 textarea 的 focus-visible 焦点环还在
   (原来的 outline:none 把全局焦点环盖掉了);
5. 昼夜切换按钮的 aria-label 与 title 同步(读屏用户拿到的是与当前状态
   无关的旧文案)。

第 1 条是行为级的:Node 最小 DOM 桩真实执行 drawer.js,由
tests/js_runner/drawer_a11y_test.mjs 驱动(零 npm 依赖,Node 18+ 原生 ESM
+ 手写 DOM 桩)。其余是 CSS/JS 的契约断言(读文件 + 子串/结构解析)。

注意:tests/test_app.py 是单写者文件(其它工作包也在改),所以本包另起
test_a11y.py,不去碰 test_app.py。
"""
import subprocess
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parent.parent
CSS_PATH = BASE / "static" / "css" / "main.css"
JS_DIR = BASE / "static" / "js"
DRIVER = BASE / "tests" / "js_runner" / "drawer_a11y_test.mjs"


def _css() -> str:
    return CSS_PATH.read_text(encoding="utf-8")


def _js(name: str) -> str:
    return (JS_DIR / name).read_text(encoding="utf-8")


def _rule(css: str, selector: str) -> str:
    """截出某条 CSS 规则的声明体(花括号配平)。

    不能只做「选择器后面有没有某个声明」的裸子串断言——同一段文本可能出现在
    别的规则里,或者落在注释里。这里按选择器定位到规则起点再配平花括号。
    """
    index = css.index(selector)
    start = css.index("{", index)
    depth = 0
    for pos in range(start, len(css)):
        if css[pos] == "{":
            depth += 1
        elif css[pos] == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1:pos]
    raise AssertionError(f"规则 {selector} 的花括号不配平")


def _strip_css_comments(css: str) -> str:
    """去掉 CSS 注释,只留规则。

    断言「某条声明不许再出现」时,注释里解释旧写法的那句话会误伤。
    """
    out = []
    index = 0
    length = len(css)
    while index < length:
        if css.startswith("/*", index):
            end = css.find("*/", index + 2)
            index = length if end == -1 else end + 2
            continue
        out.append(css[index])
        index += 1
    return "".join(out)


# ---------- 1. 抽屉 inert(行为级) ----------

@pytest.fixture(scope="module")
def driver_run():
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert DRIVER.is_file(), "抽屉行为驱动脚本要存在"
    return subprocess.run(
        ["node", str(DRIVER)], capture_output=True, text=True, timeout=120,
    )


def test_drawer_inert_behavior(driver_run):
    """抽屉 inert 的行为断言:Node 最小 DOM 桩真实执行 drawer.js。

    覆盖 TECH-11 的第 1 条:首屏抽屉即 inert、打开时移除、关闭时重新置上;
    背景 inert 与抽屉 inert 两处对称;焦点圈定与焦点归还不被破坏。
    """
    proc = driver_run
    assert proc.returncode == 0, (
        f"抽屉无障碍行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "drawer_starts_inert",
    "drawer_inert_toggles_with_open_state",
    "background_inert_symmetric",
    "focus_trap_and_return_still_work",
    "drawer_inert_waits_for_dom_ready",
])
def test_drawer_inert_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止脚本被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    marker = f"[case] {case_name} -> PASS"
    assert marker in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


def test_drawer_js_has_paired_inert_logic():
    """静态层再锁一次:drawer.js 里必须有成对的「置 inert / 移除 inert」。

    行为断言已经覆盖语义;这条防止有人把 setDrawerInert 改成只有一支
    (比如只在 open 里移除、close 里漏掉),而行为桩恰好没跑到那个分支。
    """
    source = _js("drawer.js")
    assert "function setDrawerInert" in source, "drawer.js 应有独立的抽屉 inert 开关"
    assert "element.inert = !!inert" in source, \
        "抽屉 inert 应写在元素的 inert 属性上"
    assert "applyInert(drawerElement(), inert)" in source, \
        "抽屉壳自己要走 applyInert"
    open_body = source[source.index("export function openDrawer"):]
    open_body = open_body[:open_body.index("\n}")]
    close_body = source[source.index("export function closeDrawer"):]
    close_body = close_body[:close_body.index("\n}")]
    assert "setDrawerInert(false)" in open_body, "打开抽屉时必须移除 inert"
    assert "setDrawerInert(true)" in close_body, "关闭抽屉时必须置上 inert"
    # 属性写法也要有:只认 content attribute 的实现里 IDL 属性不生效
    assert "setAttribute('inert'" in source, "inert 应同时写成 content attribute"
    assert "removeAttribute('inert')" in source, "inert 的 content attribute 必须被移除"


def test_closed_drawer_css_has_visibility_fallback():
    """CSS 兜底:关闭态抽屉 visibility:hidden,打开态 visible。

    inert 是主修法;visibility 是不支持 inert 的浏览器(以及读屏软件对
    visibility 的处理更一致)的兜底。过渡配合写在注释里。
    """
    css = _strip_css_comments(_css())
    drawer_rule = _rule(css, ".drawer{")
    assert "visibility 0s linear .24s" in drawer_rule, \
        "关闭方向的 visibility 必须延迟到滑出结束(否则抽屉滑到一半凭空消失)"
    hidden_rule = _rule(css, ".drawer:not(.open){")
    assert "visibility:hidden" in hidden_rule, \
        "关闭态抽屉必须 visibility:hidden(否则控件仍在 Tab 序列里)"
    open_rule = _rule(css, ".drawer.open{")
    assert "visibility:visible" in open_rule, "打开态抽屉必须 visibility:visible"
    assert "visibility 0s" in open_rule, \
        "打开方向的 visibility 必须立即生效(0s 延迟)"


# ---------- 2. 隐藏的操作条 / 回顶按钮 ----------

def test_hidden_action_bar_and_back_top_leave_tab_order():
    """隐藏态的操作条与回顶按钮必须 visibility:hidden。

    原来只有 opacity:0,里面的按钮仍可 Tab 到(键盘用户能 Tab 进一条看不见
    的操作条)。隐藏态用 :not(.show) 显式声明,显示态补 visibility:visible。
    """
    css = _strip_css_comments(_css())
    bar_hidden = _rule(css, ".action-bar:not(.show){")
    assert "visibility:hidden" in bar_hidden, \
        "隐藏态的操作条必须 visibility:hidden"
    bar_show = _rule(css, ".action-bar.show{")
    assert "visibility:visible" in bar_show, "显示态的操作条必须 visibility:visible"

    top_hidden = _rule(css, ".back-top:not(.show){")
    assert "visibility:hidden" in top_hidden, \
        "隐藏态的回到顶部按钮必须 visibility:hidden"
    top_show = _rule(css, ".back-top.show{")
    assert "visibility:visible" in top_show, "显示态的回到顶部按钮必须 visibility:visible"


def test_action_bar_show_keeps_locked_prefix():
    """契约测试(test_app.py)锁死了 .action-bar.show 的前缀,这里再钉一次。

    test_app.py 里那条断言是:
        ".action-bar.show{transform:translate(-50%,0);opacity:1;" in css
    本包在 .action-bar.show 里追加了 visibility:visible,前缀未动。
    """
    css = _css()
    assert ".action-bar.show{transform:translate(-50%,0);opacity:1;" in css, \
        "test_app.py 锁死的 .action-bar.show 前缀不能动"


def test_visibility_transition_does_not_cut_the_slide_in_half():
    """visibility 是离散属性:跟着 opacity/transform 一起过渡会在 50% 处翻转,
    元素滑到一半就凭空消失。必须把 visibility 的过渡单独摘出来:
    隐藏方向延迟到动画结束,显示方向立即生效。
    """
    css = _strip_css_comments(_css())
    # 隐藏方向:延迟等于各自的动画时长(.action-bar .22s / .back-top .2s /
    # .drawer .24s)
    assert "visibility 0s linear .22s" in _rule(css, ".action-bar{"), \
        "操作条隐藏方向的 visibility 必须延迟到滑出结束"
    assert "visibility 0s linear .2s" in _rule(css, ".back-top{"), \
        "回顶按钮隐藏方向的 visibility 必须延迟到淡出结束"
    assert "visibility 0s linear .24s" in _rule(css, ".drawer{"), \
        "抽屉隐藏方向的 visibility 必须延迟到滑出结束"
    # 显示方向:立即生效
    assert "visibility 0s" in _rule(css, ".action-bar.show{"), \
        "操作条显示方向的 visibility 必须立即生效"
    assert "visibility 0s" in _rule(css, ".back-top.show{"), \
        "回顶按钮显示方向的 visibility 必须立即生效"
    assert "visibility 0s" in _rule(css, ".drawer.open{"), \
        "抽屉显示方向的 visibility 必须立即生效"
    # 兜底:不许出现把 visibility 混在 ease 过渡里的写法
    for selector in (".action-bar{", ".back-top{", ".drawer{"):
        rule = _rule(css, selector)
        assert "visibility .2s" not in rule and "visibility .22s" not in rule \
            and "visibility .24s" not in rule, \
            f"{selector} 的 visibility 不能与 ease 过渡混写(会在 50% 处翻转)"


# ---------- 3. .app-exit-row 的 hidden ----------

def test_app_exit_row_hidden_is_display_none():
    """`.app-exit-row[hidden]` 必须显式 display:none。

    .app-exit-row 是 display:flex,优先级盖掉浏览器默认的 hidden 规则 →
    源码形态下账号抽屉里「退出应用」这一行照常可见(点下去只会得到
    not_packaged)。同 .pl-* / .search-clear 的既有处理。
    """
    css = _strip_css_comments(_css())
    rule = _rule(css, ".app-exit-row[hidden]{")
    assert "display:none" in rule, \
        ".app-exit-row[hidden] 必须 display:none(display:flex 会盖掉 hidden 属性)"


# ---------- 4. 焦点环 ----------

def test_search_input_and_select_keep_focus_visible_ring():
    """搜索框与 select 的键盘焦点环必须还在。

    `.search-input,select{...outline:none}` 与全局 `:focus-visible{outline:...}`
    同为 (0,1,0),位置更靠后 → 键盘用户看不到焦点环(只剩 1px border-color
    变化)。修法是给这两个选择器补 :focus-visible 的 outline。
    """
    css = _strip_css_comments(_css())
    assert ":focus-visible{outline:2px solid var(--accent-bright)" in css, \
        "全局 :focus-visible 焦点环要保留"
    rule = _rule(css, ".search-input:focus-visible,")
    assert "outline:2px solid var(--accent-bright)" in rule, \
        "搜索框/select 必须按 :focus-visible 补回焦点环"
    assert "outline-offset" in rule, "焦点环要有偏移量,否则贴在边框上认不出"


def test_drawer_textarea_keeps_focus_visible_ring():
    """抽屉里的 textarea 同理:outline:none 盖掉了全局焦点环。"""
    css = _strip_css_comments(_css())
    rule = _rule(css, ".drawer-body>textarea:focus-visible{")
    assert "outline:2px solid var(--accent-bright)" in rule, \
        "抽屉 textarea 必须按 :focus-visible 补回焦点环"


# ---------- 5. 昼夜按钮的 aria-label ----------

def test_theme_button_aria_label_follows_title():
    """昼夜按钮的 aria-label 必须与 title 同步。

    模板里 aria-label 是静态的「切换昼夜模式」,而 title 随明暗状态变——
    读屏用户拿到的是与当前状态无关的旧文案。
    """
    source = _js("theme.js")
    assert "syncThemeBtn" in source, "theme.js 应保留 syncThemeBtn"
    body = source[source.index("function syncThemeBtn"):]
    body = body[:body.index("\n}")]
    assert "setAttribute('aria-label'" in body, \
        "syncThemeBtn 必须同步 aria-label"
    assert "btn.title = label" in body, "title 与 aria-label 必须用同一个文案变量"
    assert "const label =" in body, \
        "title 与 aria-label 必须来自同一个变量(不能各写各的)"


def test_theme_button_aria_label_is_actually_set_to_a_label():
    """再钉一层:aria-label 的值不能是空串或 undefined。"""
    source = _js("theme.js")
    assert "'切换为亮色'" in source and "'切换为暗色'" in source, \
        "昼夜按钮的两条 aria-label 文案要写在 theme.js 里"
    assert "aria-label=\"切换昼夜模式\"" not in source, \
        "theme.js 不该再留静态 aria-label(会被动态值覆盖)"


# ---------- 跨文件:downloads.js 的 aria-live(本包不落盘,给主会话的建议) ----------

def test_downloads_js_aria_live_scoped_to_status_only():
    """任务卡的 live region 只包状态标签,每秒变的数值必须在它之外。

    旧形态是整块 .dp-meta 带 aria-live="polite",而 .dp-pct/.dp-spd/.dp-eta
    每秒被就地改写,读屏会持续播报数值。现在 live region 收窄到
    .dp-status-live(只含状态标签),两种视图(列表 / 网格)一致。
    """
    source = (JS_DIR / "pages" / "downloads.js").read_text(encoding="utf-8")
    assert 'class="dp-meta" aria-live="polite"' not in source, \
        "整块 .dp-meta 不得再带 aria-live——数值每秒变化会刷屏"
    assert 'class="dp-status-live" role="status" aria-live="polite"' in source, \
        "live region 必须收窄到 .dp-status-live"
    # 两种视图都要有(否则列表播报、网格静默,行为不一致)
    assert source.count('class="dp-status-live"') == 2, \
        "列表视图与网格视图都应有状态播报区"
    # 状态标签单独抽出来,live region 里只有它
    assert 'const statusTag = ' in source, "状态标签必须单独抽出"
