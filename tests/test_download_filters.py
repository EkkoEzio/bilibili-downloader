"""PROD-11 下载记录筛选(2026-12-01)。

本文件锁三件事:

1. **前端行为**——从 ``static/js/pages/downloads.js`` 与 ``static/js/lib.js``
   抽真实源码在 Node 里执行(``tests/js_runner/download_filters_test.mjs``):
   - 各状态分段过滤正确(全部 / 进行中 / 已完成 / 失败与中断);
   - 状态 × UP 叠加;
   - 文本过滤叠加(顶栏搜索);
   - 筛选后空态文案:说清是「被筛选条件挡掉了」,不是「没有记录」;
   - 切换筛选不改变已完成项的相对顺序(不按时间重排);
   - 进行中任务仍在置顶;
   - 筛选状态记忆与清除。
2. **结构**——控件复用既有形态(状态分段用 ``.uc-auto-pill`` 沙发、
   UP 筛选用既有 ``<select>``),不新造组件;纯前端过滤,不新增后端请求。
3. **模板**——下载页页头下有筛选行,且页头 CTA 仍是唯一的「新建下载」入口。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以本包的断言
写在这里,不去碰 test_app.py。
"""
import os

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
TPL = os.path.join(BASE, "templates", "index.html")
DRIVER = os.path.join(BASE, "tests", "js_runner", "download_filters_test.mjs")


def _src(*parts: str) -> str:
    with open(os.path.join(JS_DIR, *parts), encoding="utf-8") as handle:
        return handle.read()


def _tpl() -> str:
    with open(TPL, encoding="utf-8") as handle:
        return handle.read()


def _func_body(src: str, name: str) -> str:
    """截出 `function <name>(...) { ... }` 的函数体(含花括号)。

    整包子串断言看不出「谁在调用」——同一个字符串出现在别处不代表目标
    函数真的用它。这里按花括号配平把断言收窄到具体函数。"""
    marker = f"function {name}("
    start = src.find(marker)
    assert start >= 0, f"源码里找不到函数 {name}"
    paren = src.index("(", start)
    depth = 0
    sig_end = -1
    for index in range(paren, len(src)):
        if src[index] == "(":
            depth += 1
        elif src[index] == ")":
            depth -= 1
            if depth == 0:
                sig_end = index + 1
                break
    assert sig_end > paren, f"函数 {name} 参数括号不配平"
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


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "下载记录筛选行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


# ---------- 1. Node 行为驱动 ----------

def test_download_filters_behavior(driver_run):
    """下载记录筛选:Node 真实执行 downloads.js 与 lib.js 源码。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"筛选行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "filter_active_segment",
    "filter_done_segment",
    "filter_failed_segment",
    "filter_all_segment",
    "filter_status_and_up",
    "filter_status_and_up_empty",
    "filter_text_overlay",
    "filter_text_overlay_with_up",
    "filter_text_zero_match",
    "empty_hint_filtered",
    "empty_hint_unfiltered",
    "filter_keeps_done_order",
    "filter_roundtrip_order",
    "active_stays_on_top",
    "active_segment_order",
    "filter_memory_written",
    "filter_memory_restored",
    "filter_clear_resets",
    "filter_clear_memory",
    "up_names_deduped",
    "up_options_html",
    "up_options_keep_missing_selected",
    "status_segments_html",
    "filter_all_keeps_window",
    "filter_active_ignores_window",
])
def test_download_filters_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 结构:复用既有控件,不新造组件 ----------

def test_status_filter_reuses_sofa_segments():
    """状态分段复用既有「沙发」形态(.uc-auto-row/.uc-auto-pill)。

    与 UP 卡 / 合集卡 / 收藏卡的自动下载档位同一套控件与交互约定:
    点一下切档、选中段实底、aria-pressed 表达状态。
    """
    dl_js = _src("pages", "downloads.js")
    assert "uc-auto-pill" in dl_js, "状态分段必须复用既有的沙发胶囊"
    assert "uc-auto-row" in dl_js or 'id="dl-status-segs"' in _tpl(), \
        "分段要挂在既有的沙发容器里"
    assert "data-dl-filter-status" in dl_js, "分段按钮要带状态值"
    assert "aria-pressed" in dl_js, "分段选中态要用 aria-pressed 表达"


def test_up_filter_uses_existing_select_control():
    """UP 筛选用既有 <select> 形态,不新造下拉组件。"""
    tpl = _tpl()
    dl_js = _src("pages", "downloads.js")
    assert 'id="dl-up-filter"' in tpl, "下载页页头下要有 UP 筛选下拉"
    assert "<select" in tpl, "UP 筛选应复用既有 <select> 形态"
    assert 'aria-label="按 UP 主筛选下载记录"' in tpl, "下拉要有可读的无障碍名"
    assert "<option" in dl_js or "option" in dl_js, "选项由 JS 渲染"


def test_filter_row_lives_in_downloads_page_head():
    """筛选行在下载页页头下,且不引入第二处「新建下载」入口。"""
    tpl = _tpl()
    start = tpl.index('<div class="page" data-page="downloads">')
    end = tpl.index('<div class="page" data-page="history">')
    page = tpl[start:end]
    assert 'id="dl-filters"' in page, "下载页要有筛选行容器"
    assert 'id="dl-status-segs"' in page, "下载页要有状态分段"
    assert 'id="dl-up-filter"' in page, "下载页要有 UP 下拉"
    assert 'id="dl-filter-clear"' in page, "下载页要有「清除筛选」"
    # 页头 CTA 唯一性(与 test_frontend 的既有断言同一口径)
    assert page.count("openDrawer('newdl')") == 1, \
        "「新建下载」在下载页页头只能有一个入口"


def test_filter_is_pure_frontend_no_new_backend_request():
    """筛选是纯前端过滤:不新增任何后端请求。

    逐个筛选用到的函数查有没有网络调用——整包子串断言会被同一文件里
    别的函数(getJSON('/api/app/info') 等)误伤。
    """
    dl_js = _src("pages", "downloads.js")
    for name in (
        "statusBucket", "normStatusFilter", "readMemory", "writeMemory",
        "restoreFilterMemory", "persistFilterMemory", "filterActive",
        "taskFilterPasses", "collectUpNames", "clearFilters", "filterEmptyHint",
        "statusSegmentsHtml", "upOptionsHtml", "syncFilterControls", "applyFilters",
    ):
        body = _func_body(dl_js, name)
        for forbidden in ("getJSON(", "postJSON(", "postEmpty(", "fetch("):
            assert forbidden not in body, \
                f"{name} 不得发后端请求(发现 {forbidden})"


def test_filter_uses_memory_keys_and_clear_action():
    """筛选状态走本机记忆,并提供一键清除。"""
    dl_js = _src("pages", "downloads.js")
    assert "bd_dl_filter_status" in dl_js, "状态筛选要有本机记忆键"
    assert "bd_dl_filter_up" in dl_js, "UP 筛选要有本机记忆键"
    assert "localStorage.setItem" in dl_js, "筛选状态要落盘"
    assert "localStorage.getItem" in dl_js, "筛选状态要能恢复"
    assert "export function clearFilters" in dl_js, "要有一键清除"
    assert "restoreFilterMemory" in dl_js, "进页面要恢复筛选状态"


def test_filter_hook_registers_item_filter_not_reorder():
    """过滤钩子只决定「留哪些」,不重排——visiblePairs 里不得出现排序调用。"""
    lib_js = _src("lib.js")
    dl_js = _src("pages", "downloads.js")
    assert "itemFilter" in lib_js, "lib.js 要支持页级额外过滤"
    assert "itemFilter: taskFilterPasses" in dl_js, "下载页要注册过滤谓词"
    # visiblePairs 内部不得排序/重排
    start = lib_js.index("export function visiblePairs")
    body = lib_js[start:lib_js.index("\n}", start)]
    for forbidden in (".sort(", ".reverse("):
        assert forbidden not in body, \
            f"visiblePairs 内不得 {forbidden} 重排 state.items(切筛选会让列表跳动)"


def test_filter_only_applies_when_actually_active():
    """筛选没生效时必须走原窗口语义,不能一次把全部历史任务渲染出来。

    itemFilter 是**注册**在页控制器上的,不看它当前有没有在收窄列表;
    lib.js 因此需要一个「当前是否真的在筛」的开关(itemFilterActive),
    否则下载页即使在「全部」段也会一次渲染几千条历史任务。
    """
    lib_js = _src("lib.js")
    dl_js = _src("pages", "downloads.js")
    assert "itemFilterActive" in lib_js, \
        "lib.js 要能区分「注册了过滤器」与「过滤器当前生效」"
    assert "itemFilterActive: filterActive" in dl_js, \
        "下载页要声明筛选当前是否生效"


def test_filter_empty_hint_is_not_the_no_records_copy():
    """筛选后空态不能说「还没有下载记录」——那会让用户以为记录丢了。"""
    dl_js = _src("pages", "downloads.js")
    assert "export function filterEmptyHint" in dl_js, "筛选后要有专门的空态文案"
    body = dl_js[dl_js.index("export function filterEmptyHint"):]
    body = body[:body.index("\n}")]
    assert "筛选" in body, "空态文案要说清是被筛选条件挡掉了"
    assert "filterActive()" in body, "空态文案按「筛选是否生效」分流"


# ---------------------------------------------------------------------------
# 布局不变量:筛选行不得放进吸顶页头
# ---------------------------------------------------------------------------

def test_filter_row_is_outside_the_sticky_page_head():
    """筛选行必须在 page-head **之外**(否则吸顶区长期占两行)。

    2026-12-01 裁决:页头是 `position:sticky` 的,720px 高的窗口里两行吸顶
    会吃掉 15% 屏高;放在内容区第一行则随内容滚走,吸顶页头保持一行。

    已知代价(刻意接受):下载页首卡因此比其他页低约一行(实测 183 vs 137px)。
    这不是「页头不等高」——各页 page-head 仍统一 65px,由
    test_frontend.py::test_sub_info_row_height_uniform_across_pages 锁定;
    这是本页独有的一行工具栏。
    """
    import os
    import re

    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(base, "templates", "index.html"),
              encoding="utf-8") as handle:
        html = handle.read()
    head_open = html.index('<div class="page-head">', html.index('data-page="downloads"'))
    # 取筛选行自己的开标签位置(不是 id= 的位置,否则会把它的 <div 算进来)
    filters_at = html.index('<div class="dl-filters"', head_open)
    between = html[head_open:filters_at]
    # 去掉注释再数标签:注释里提到 </div> 会污染计数。
    between = re.sub(r"<!--.*?-->", "", between, flags=re.S)
    opened = len(re.findall(r"<div\b", between))
    closed = len(re.findall(r"</div>", between))
    assert opened == closed, (
        f"筛选行必须放在 page-head 之外:page-head 到筛选行之间还有 {opened - closed} "
        "个未闭合的 <div>(说明筛选行在 page-head 内)——放进吸顶页头会让下载页"
        "首卡比其他页低一整行")
