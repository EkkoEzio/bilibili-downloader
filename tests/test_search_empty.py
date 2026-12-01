"""PROD-15 搜索 0 结果动作与收藏夹空态(2026-12-01)。

本文件锁两件事:

1. **前端行为**——从 ``static/js/lib.js`` / ``static/js/pages/fav.js``
   抽真实源码在 Node 里执行,并真实加载 ``static/js/search.js`` 的 click
   委托(``tests/js_runner/search_empty_test.mjs``):
   - 搜索态 0 结果给「清空搜索」按钮(复用 ``data-search-exit`` 与
     ``.ghost`` 控件),不再给会重载推荐流的「重试」;
   - 非搜索空态仍是 ``data-lib-retry`` 的「重试」,``emptyRetry:false``
     的页面仍无按钮;
   - 点「清空搜索」清空输入并调用页面 exit(首页 exit 会还原推荐流);
   - 收藏夹空态含「为什么空 + 下一步」与既有 ``favLoadFolders`` 重试,
     本地过滤 0 结果保持原语义。
2. **结构**——动作文案/图标走既有控件,不新造样式。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以本包的断言
写在这里,不去碰 test_app.py。
"""
import os

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "search_empty_test.mjs")


def _src(name: str) -> str:
    with open(os.path.join(JS_DIR, name), encoding="utf-8") as handle:
        return handle.read()


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "空态行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


# ---------- 1. Node 行为驱动 ----------

def test_search_empty_and_fav_empty_behavior(driver_run):
    """搜索 0 结果 / 收藏夹空态:Node 真实执行 lib.js 与 fav.js 源码。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"空态行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "search_empty_action",
    "nonsearch_empty_retry",
    "search_exit_click",
    "fav_empty_copy",
])
def test_search_empty_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 结构:复用既有控件,不新造样式 ----------

def test_search_empty_action_reuses_existing_controls():
    """「清空搜索」复用 search.js 的 data-search-exit 委托与 .ghost 按钮。"""
    lib_js = _src("lib.js")
    assert "clearSearch" in lib_js, "emptyStateHtml 应支持「清空搜索」动作"
    assert "data-search-exit" in lib_js, "动作必须接 search.js 既有的退出搜索委托"
    assert "清空搜索" in lib_js
    assert "isSearchMode(state.mode)" in lib_js, \
        "搜索态判定必须按当前页,不能全局套用"
    search_js = _src("search.js")
    assert "[data-search-exit]" in search_js, \
        "search.js 的 click 委托仍是动作的落地点"


def test_fav_empty_state_has_next_step_and_retry():
    """收藏夹空态按文案规范补「为什么空 + 下一步」,重试走既有加载函数。"""
    fav_js = _src("pages/fav.js")
    assert "还没有收藏夹" in fav_js
    assert "B 站网页端创建收藏夹" in fav_js, "要告诉用户去哪里建收藏夹"
    assert "{ retry: 'favLoadFolders()' }" in fav_js, \
        "动作仍是既有 favLoadFolders 重试"
