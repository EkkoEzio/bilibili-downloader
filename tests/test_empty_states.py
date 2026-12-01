"""PROD-15 剩余空态(2026-12-01,第二批)。

本文件锁四件事:

1. **追更合集总览空态**(``static/js/pages/seasons.js``):没有订阅任何合集时,
   文案给「为什么空 + 下一步」(去 B 站网页端把视频加入合集 → 点卡片档位
   开启「新入库自动下载」),动作复用既有 ``loadSeasons()`` 重试;本地过滤
   0 结果保持原语义(只提示没有匹配,不挂重试)。
2. **批量「未解析出任何视频」** (``static/js/newdl.js``):文案给
   「为什么空 + 下一步」(检查是不是 B 站视频页/合集页地址,或只贴一条
   视频页地址试试),沿用既有 ``.empty`` 形态,不带新控件。
3. **其它页面的空态文案** (``static/js/lib.js`` 兜底话术 +
   ``pages/history.js`` / ``pages/later.js`` / ``pages/feed.js``):
   观看历史 / 稍后再看 / 关注动态的空态都要有可执行的下一步,
   且与既有的「重试」按钮对得上。
4. **不回归前一批**:搜索 0 结果仍是「清空搜索」(不是「重试」),
   收藏夹空态保持上一批定稿不变。

行为部分由 ``tests/js_runner/empty_states_test.mjs`` 抽**真实源码**在 Node
里执行(零 npm 依赖);结构部分在本文件里做源码断言。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以断言写在这里,
不去碰 test_app.py。
"""
import os

import pytest

from ._frontend_helpers import js_dir, js_func_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(BASE, "tests", "js_runner", "empty_states_test.mjs")

SEASONS_JS = js_dir() / "pages" / "seasons.js"
NEWDL_JS = js_dir() / "newdl.js"
LIB_JS = js_dir() / "lib.js"
HISTORY_JS = js_dir() / "pages" / "history.js"
LATER_JS = js_dir() / "pages" / "later.js"
FEED_JS = js_dir() / "pages" / "feed.js"
FAV_JS = js_dir() / "pages" / "fav.js"
SEARCH_JS = js_dir() / "search.js"


def _src(path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "空态行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


# ---------- 1. Node 行为驱动 ----------

def test_empty_states_behavior(driver_run):
    """四处空态:Node 真实执行 lib.js / seasons.js / newdl.js 源码。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"空态行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "seasons_empty_copy",
    "batch_empty_copy",
    "other_pages_empty_copy",
    "search_and_fav_untouched",
    "empty_data_no_error",
])
def test_empty_states_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 追更合集总览空态 ----------

def test_seasons_empty_state_has_next_step_and_retry():
    """追更合集空态:「为什么空 + 下一步」+ 既有 loadSeasons 重试。"""
    seasons_js = _src(SEASONS_JS)
    body = js_func_body(seasons_js, "renderOverview", where="pages/seasons.js")
    assert "还没有订阅合集" in body, "要说清「为什么空」"
    assert "B 站网页端" in body, "要告诉用户去哪里订阅"
    assert "新入库自动下载" in body, "要给出「新入库自动下载」这条路径"
    assert "retry: 'loadSeasons()'" in body, \
        "动作仍是既有 loadSeasons 重试,不新造控件"
    assert "emptyStateHtml(" in body, "沿用既有空态构造器"


def test_seasons_filtered_empty_keeps_original_semantics():
    """本地过滤 0 结果:只提示没有匹配,不挂加载重试。

    断言要落在**两个分支各自的调用**上:有搜索词走的那支是
    ``emptyStateHtml('没有匹配结果（试试其他关键词）')``,不带任何动作选项;
    带动作的那支是无搜索词时。子串相等即可——两个分支的文案不同,
    不会互相误伤。
    """
    seasons_js = _src(SEASONS_JS)
    body = js_func_body(seasons_js, "renderOverview", where="pages/seasons.js")
    assert "emptyStateHtml('没有匹配结果（试试其他关键词）')" in body, \
        "过滤 0 结果仍用既有话术,且不带动作选项"
    assert "emptyStateHtml(q" not in body, \
        "过滤 0 结果不应再挂条件动作"


# ---------- 3. 批量「未解析出任何视频」 ----------

def test_batch_empty_state_has_next_step():
    """批量 0 结果:「为什么空 + 下一步」,沿用 .empty 形态。"""
    newdl_js = _src(NEWDL_JS)
    body = js_func_body(newdl_js, "renderBatchList", where="newdl.js")
    assert "没有解析出可下载的视频" in body, "要说清「为什么空」"
    assert "B 站视频页" in body, "要告诉用户检查链接形态"
    assert "class=\"empty\"" in body, "沿用既有 .empty 形态"
    assert "<button" not in body.split("if (_batchItems.length === 0)")[1].split("return;")[0], \
        "空态不新造按钮控件"


# ---------- 4. 其它页面的空态文案 ----------

def test_lib_fallback_empty_hint_has_next_step():
    """lib.js 兜底话术也要带下一步。

    断言落在**实际的字符串字面量**上,不看注释:注释里为了解释问题
    会引用「暂无内容」这个词,那是说明不是话术。
    兜底话术不能把话说死在「点某枚按钮」上——``emptyRetry:false`` 的页面
    没有「重试」按钮,所以下一步必须按钮在不在都成立(刷新重试)。
    """
    lib_js = _src(LIB_JS)
    body = js_func_body(lib_js, "renderLibList", where="lib.js")
    hint_line = body[body.index("const hint ="):body.index("const hint =") + 400]
    assert "'暂无内容（可能 B 站限流或账号无数据）'" not in hint_line, \
        "兜底话术不得停在「暂无内容」"
    assert "重试" in hint_line, "兜底话术要给出下一步(按钮在不在都成立)"
    assert "没有匹配结果" in hint_line, "搜索 0 结果语义不变"


@pytest.mark.parametrize("path,label,expected", [
    (HISTORY_JS, "history", "观看记录"),
    (LATER_JS, "later", "稍后再看"),
    (FEED_JS, "feed", "关注动态"),
])
def test_other_pages_empty_hint_has_next_step(path, label, expected):
    """观看历史 / 稍后再看 / 关注动态:空态都要有可执行的下一步。"""
    source = _src(path)
    assert "emptyHint:" in source, f"{label} 页应自己给 emptyHint"
    assert expected in source, f"{label} 的空态要说明「为什么空」"
    assert "重试" in source, f"{label} 的空态要给出下一步(与「重试」按钮对得上)"
    assert "暂无内容" not in source, f"{label} 的空态不得停在「暂无内容」"
    assert "没有匹配结果（试试其他关键词）" in source, \
        f"{label} 的搜索 0 结果语义不变"


# ---------- 5. 不回归前一批 ----------

def test_search_empty_still_clear_search_not_retry():
    """搜索 0 结果仍是「清空搜索」,不得被改回「重试」。"""
    lib_js = _src(LIB_JS)
    body = js_func_body(lib_js, "renderLibList", where="lib.js")
    search_branch = body[body.index("isSearchMode(state.mode)"):]
    search_branch = search_branch[:search_branch.index("} else if")]
    assert "clearSearch: true" in search_branch, "搜索 0 结果仍走「清空搜索」"
    assert "data-lib-retry" not in search_branch, "搜索 0 结果不得挂「重试」"
    search_js = _src(SEARCH_JS)
    assert "[data-search-exit]" in search_js, \
        "动作仍落在 search.js 的既有退出搜索委托"


def test_fav_empty_state_unchanged():
    """收藏夹空态是上一批定稿,本轮不得改动。"""
    fav_js = _src(FAV_JS)
    body = js_func_body(fav_js, "renderFolders", where="pages/fav.js")
    assert "还没有收藏夹" in body
    assert "B 站网页端创建收藏夹" in body
    assert "retry: 'favLoadFolders()'" in body
