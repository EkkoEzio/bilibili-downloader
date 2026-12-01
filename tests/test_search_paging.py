"""PROD-15 剩余两项:搜索结果翻页 + UP 搜索关注态。

翻页的行为由 Node 驱动真实执行(search_paging_test.mjs):满页才有
「加载更多」、追加不重铺、到底收起、失败不推进页码、没实现 append 的
目标不给按钮。这里再锁住源码里的接线,防止被重构成「点了没反应」。
"""
import os

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "search_paging_test.mjs")


def _read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as handle:
        return handle.read()


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    assert os.path.isfile(DRIVER), "搜索翻页行为驱动必须存在"
    return node_driver_factory(DRIVER, timeout=120)


def test_search_paging_behavior(driver_run):
    proc = driver_run
    assert proc.returncode == 0, (
        f"搜索翻页行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}")
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


def test_search_paging_wiring():
    src = _read(JS_DIR, "search.js")
    assert "SEARCH_PAGE_SIZE" in src, "页大小要与后端 page_size 对齐成常量"
    assert "loadMoreSearch" in src, "要有点击入口"
    assert "data-search-more" in src, "按钮标记要走既有 click 委托"
    assert "target.append" in src, "结果追加必须走目标的 append,不能重铺"
    assert "没有更多" in src, "到底要明说,别让用户点一次才发现按钮没了"


def test_home_search_target_has_append():
    src = _read(JS_DIR, "pages", "home.js")
    start = src.index("registerSearchTarget('home'")
    block = src[start:src.index("});", start)]
    assert "append:" in block, "首页搜索目标要能追加下一页"
    assert "appendItems(" in block, "追加要复用 appendItems(按业务 ID 去重)"


def test_subs_search_target_has_append_and_follow_state():
    src = _read(JS_DIR, "pages", "subscriptions.js")
    assert "hydrateSearchFollowState" in src, "UP 搜索结果要回填关注态"
    assert "/api/relation/status?mids=" in src, "要复用批量关注状态接口"
    assert "baseline" in src, "回填前要记基线,别把用户刚点的关注态撤销"
    start = src.index("registerSearchTarget('subs'")
    block = src[start:src.index("});", start)]
    assert "append:" in block, "UP 搜索页要能追加下一页"
    assert "hydrateSearchFollowState(_mergedUps)" in block, "首屏也要回填关注态"


def test_relation_status_route_is_reused_not_reinvented():
    """关注态必须走既有批量接口(读关注列表缓存),不新增逐卡上游调用。"""
    src = _read(BASE, "app.py")
    assert '@app.route("/api/relation/status")' in src
    # 搜索接口本身仍不带关注态(由前端批量回填),后端不为此多打上游
    start = src.index('@app.route("/api/search")')
    search_route = src[start:src.index('@app.route', start + 10)]
    assert "relation" not in search_route, (
        "搜索路由不应自己查关注关系——那是逐卡上游调用,会撞风控")


def test_follow_hydration_keeps_string_mids():
    """回归:safeDecimalId 返回字符串,用 Number.isInteger 过滤会把整批 mids
    滤空,关注态永远不回填(2026-12-01 浏览器实测抓到过这一版)。
    """
    src = _read(JS_DIR, "pages", "subscriptions.js")
    start = src.index("async function hydrateSearchFollowState")
    block = src[start:src.index("\n}", start) + 2]
    assert "safeDecimalId" in block, "mid 要过 safeDecimalId 校验"
    # 只认调用形态「Number.isInteger(」;注释里会提到它,不能误伤。
    assert "Number.isInteger(mid)" not in block, (
        "safeDecimalId 返回字符串;再用 Number.isInteger 过滤会得到空数组")
    assert ".filter(Boolean)" in block, "过滤只保留非空字符串"
