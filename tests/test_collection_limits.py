"""PROD-03:合集/收藏夹已见集合上限 300 → 500,以及 `_paged_get` 的静默截断。

两类断言:

1. 后端:翻页预算用尽而仍有下一页时必须抛 `PagedFetchTruncatedError`;
   450 条收藏夹可订阅、500 条边界通过、501 条明确失败(`collection_too_large`)、
   超过读取预算明确失败(`collection_page_limit`);超限失败不落盘、不推进游标。
2. 前端:seasons.js 的 `collectionAutoPick` 在收到上述两个错误码时,把 3 秒
   toast 换成当前页 `.page-head` 之后一条可关闭的 `.page-warn`(收藏页共用同一
   函数)。静态契约 + Node 真实执行两层(照 tests/test_subscriptions_status.py)。

文件所有权:本包只新增本文件,不改 tests/test_app.py。
"""
import inspect

import pytest

import bilibili_api
import up_list
from tests._frontend_helpers import js_dir, js_func_body

SEASONS_JS = js_dir() / "pages" / "seasons.js"
FAV_JS = js_dir() / "pages" / "fav.js"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(up_list, "UP_LIST_FILE", tmp_path / "up_list.json")
    return up_list


# ---------------------------------------------------------------------------
# 分页桩:按请求顺序弹页,记录 pn 序列
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


def _patch_pages(monkeypatch, pages):
    """让 requests.get 依次返回 pages;返回记录到的请求参数列表。"""
    queue = list(pages)
    calls = []

    def fake_get(url, cookies=None, headers=None, params=None, timeout=None):
        calls.append(dict(params or {}))
        assert queue, "请求页数超过测试提供的页数(分页没有停下)"
        return _Resp({"code": 0, "data": queue.pop(0)})

    monkeypatch.setattr(bilibili_api, "get_cookiejar", lambda: object())
    monkeypatch.setattr(bilibili_api.requests, "get", fake_get)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    return calls


def _media_pages(total, page_size=20, key="medias"):
    """把 total 条视频切成按 pn 顺序的响应页;最后一页 has_more=False。"""
    pages = []
    left = total
    pn = 0
    while left > 0:
        count = min(page_size, left)
        pages.append({
            key: [{"bvid": f"BV{pn}_{i}", "title": f"第{pn}页第{i}条", "attr": 0,
                   "cover": "", "duration": 10,
                   "upper": {"name": "UP", "mid": 1}} for i in range(count)],
            "has_more": left > count,
        })
        left -= count
        pn += 1
    return pages


def _following_pages(count, total):
    return [{"total": total,
             "list": [{"mid": i, "uname": f"U{i}", "face": ""}
                      for i in range(count)]}]


# ---------------------------------------------------------------------------
# _paged_get:页数用尽且仍有下一页 → 明确失败
# ---------------------------------------------------------------------------

def test_paged_get_raises_when_budget_exhausted(monkeypatch):
    """max_pages 用尽而 has_more 仍为真:抛可识别异常,不返回半截列表。"""
    calls = _patch_pages(monkeypatch, [
        {"list": [1, 2], "has_more": True},
        {"list": [3, 4], "has_more": True},
    ])

    def parse(data, _fetched):
        return data["list"], bool(data["has_more"])

    with pytest.raises(bilibili_api.PagedFetchTruncatedError) as info:
        bilibili_api._paged_get("https://x/api", {}, what="收藏夹内容",
                                max_pages=2, ps=2, parse=parse)

    exc = info.value
    assert exc.what == "收藏夹内容"
    assert (exc.max_pages, exc.ps, exc.limit) == (2, 2, 4)
    assert exc.fetched == 4 and exc.items == [1, 2, 3, 4]
    assert len(calls) == 2, "页数预算用尽即停,不得再多打一次上游"
    assert "已读取 4 条" in str(exc) and "读取上限 4 条" in str(exc)
    assert isinstance(exc, RuntimeError), "保持 RuntimeError 基类,既有 except 兼容"


def test_paged_get_returns_full_list_when_has_more_false(monkeypatch):
    """正常的最后一页(has_more=False)不触发截断异常。"""
    _patch_pages(monkeypatch, [
        {"list": [1], "has_more": True},
        {"list": [2], "has_more": False},
    ])

    def parse(data, _fetched):
        return data["list"], bool(data["has_more"])

    out = bilibili_api._paged_get("https://x/api", {}, what="测试",
                                  max_pages=5, ps=2, parse=parse)
    assert out == [1, 2]


def test_fav_page_budget_covers_seen_cap_plus_one_page():
    """收藏夹翻页预算 = 上限条数 + 1 页(501–520 也要读出来交给上限判断)。"""
    sig = inspect.signature(bilibili_api.fetch_fav_content)
    budget = sig.parameters["max_pages"].default * sig.parameters["ps"].default
    assert up_list.COLLECTION_SEEN_MAX == 500
    assert budget >= up_list.COLLECTION_SEEN_MAX + sig.parameters["ps"].default


def test_fetch_fav_content_reads_450_items(monkeypatch):
    """450 条收藏夹要完整读完(以前 20 页 × 20 = 400 条处静默截断)。"""
    _patch_pages(monkeypatch, _media_pages(450))
    items = bilibili_api.fetch_fav_content(123)
    assert len(items) == 450


def test_fetch_fav_content_fails_beyond_budget(monkeypatch):
    """超过收藏夹翻页预算(>520 条):明确失败,不返回 520 条假装完整。"""
    calls = _patch_pages(monkeypatch, _media_pages(600))
    with pytest.raises(bilibili_api.PagedFetchTruncatedError) as info:
        bilibili_api.fetch_fav_content(123)
    assert info.value.fetched == 520
    assert len(calls) == 26, "26 页预算用尽即停"


def test_fetch_season_content_budget_is_600(monkeypatch):
    """合集 30 页 × 20 = 600 条:601 条起明确失败。"""
    calls = _patch_pages(monkeypatch, _media_pages(601))
    with pytest.raises(bilibili_api.PagedFetchTruncatedError) as info:
        bilibili_api.fetch_season_content(7)
    assert info.value.fetched == 600
    assert len(calls) == 30


def test_followings_all_keeps_partial_list_with_explicit_truncated(monkeypatch):
    """关注列表是唯一保留「部分列表 + truncated 标记」契约的调用方。

    关注 >500 时前端已有「仅加载了前 500 个」文案(UC-22),不能因为
    _paged_get 改严格就整页失败;但它必须显式带 truncated,不是静默截断。
    """
    _patch_pages(monkeypatch, _following_pages(50, 60))
    monkeypatch.setattr(bilibili_api, "_my_mid", lambda cj: 2974547)
    result = bilibili_api.fetch_followings_all(force=True, max_pages=1)
    assert len(result["items"]) == 50
    assert result["truncated"] is True


# ---------------------------------------------------------------------------
# 已见集合上限 500:订阅侧(纯存储)
# ---------------------------------------------------------------------------

def test_collection_cap_is_a_single_source_of_truth():
    """300 → 500 只改常量;每轮检查与滚动截断都符号引用它。"""
    assert up_list.COLLECTION_SEEN_MAX == 500
    refresh = inspect.getsource(__import__("auto_refresh")._refresh_collection)
    assert "up_list.COLLECTION_SEEN_MAX" in refresh
    assert "300" not in refresh, "每轮检查不得写字面量"
    store_src = (inspect.getsource(up_list.add_collection)
                 + inspect.getsource(up_list.commit_collection_seen))
    assert "COLLECTION_SEEN_MAX" in store_src
    assert "300" not in store_src, "基线检查/滚动截断不得写字面量"


def test_add_collection_accepts_450_and_500_boundary(store):
    """450 条可订阅;边界 500 条仍通过。"""
    entry = store.add_collection(
        "fav", 1, seen_bvids=[f"BV{i}" for i in range(450)])
    assert len(entry["seen_bvids"]) == 450
    entry = store.add_collection(
        "fav", 2, seen_bvids=[f"BV{i}" for i in range(500)])
    assert len(entry["seen_bvids"]) == 500


def test_add_collection_rejects_501_with_actionable_message(store):
    """501 条拒绝,文案含当前条数 / 上限 / 下一步,且不落盘。"""
    with pytest.raises(up_list.UpListCapacityError) as info:
        store.add_collection(
            "fav", 3, seen_bvids=[f"BV{i}" for i in range(501)])
    message = str(info.value)
    assert "501" in message and "500" in message
    assert "手动分批下载" in message, "必须给出下一步(不订阅、手动分批)"
    assert store.list_collections() == [], "超限失败不得写入清单"


def test_commit_collection_seen_rolls_window_at_500(store):
    """存储提交按 500 滚动截断、保留调用方给的「新在前」头部。

    调用方(_refresh_collection)传的是接口顺序(最新在前),所以窗口保留前
    500 项即保留最新;窗口满时更旧的条目被挤出(这是滚动窗口的已知代价)。
    """
    store.add_collection("fav", 1, seen_bvids=["BVseed"])
    fresh = [f"BVnew{i}" for i in range(600)]
    store.commit_collection_seen("fav", 1, fresh)
    seen = store.list_collections()[0]["seen_bvids"]
    assert len(seen) == 500, "上限是 500,不是 300"
    assert seen[0] == fresh[0] and seen[-1] == fresh[499], "保留新在前的头部"
    assert "BVseed" not in seen, "窗口满时更旧的条目被挤出"


def test_refresh_collection_501_fails_before_touching_cursor(monkeypatch):
    """每轮检查:501 条该合集本轮失败,且不推进已见集合(游标语义不动)。"""
    import auto_refresh

    items = [{"bvid": f"BV{i}", "title": "t", "uploader": "U", "thumbnail": "",
              "duration": 0,
              "url": f"https://www.bilibili.com/video/BV{i}"} for i in range(501)]
    monkeypatch.setattr(auto_refresh.bapi, "fetch_season_content",
                        lambda cid, **kw: items)
    committed = []
    monkeypatch.setattr(auto_refresh.up_list, "commit_collection_seen",
                        lambda *args: committed.append(args))

    coll = {"kind": "season", "id": 1, "title": "某合集", "quality": "",
            "seen_bvids": ["BVseen"]}
    with pytest.raises(RuntimeError) as info:
        auto_refresh._refresh_collection(coll)
    assert "500" in str(info.value) and "501" in str(info.value)
    assert committed == [], "超限失败不得提交已见集合"


# ---------------------------------------------------------------------------
# 路由:两套错误码与文案
# ---------------------------------------------------------------------------

@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def test_collection_add_subscribes_450_item_fav(client, monkeypatch):
    """450 条收藏夹可订阅,基线是完整 450 条。"""
    _patch_pages(monkeypatch, _media_pages(450))
    r = client.post("/api/collection/add",
                    json={"kind": "fav", "id": 999, "title": "大收藏夹"})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is True
    assert body["baseline_count"] == 450
    stored = up_list.list_collections()
    assert len(stored) == 1 and len(stored[0]["seen_bvids"]) == 450


def test_collection_add_accepts_500_item_fav(client, monkeypatch):
    """500 条边界通过。"""
    _patch_pages(monkeypatch, _media_pages(500))
    r = client.post("/api/collection/add", json={"kind": "fav", "id": 1000})
    body = r.get_json()
    assert r.status_code == 200 and body["baseline_count"] == 500
    assert len(up_list.list_collections()[0]["seen_bvids"]) == 500


def test_collection_add_501_items_fails_too_large(client, monkeypatch):
    """501 条:collection_too_large,文案含条数/上限/未建立订阅/下一步。"""
    _patch_pages(monkeypatch, _media_pages(501))
    r = client.post("/api/collection/add", json={"kind": "fav", "id": 1001})
    body = r.get_json()
    assert r.status_code == 400
    assert body["code"] == "collection_too_large"
    for token in ("501", "500", "未建立订阅", "手动分批下载"):
        assert token in body["error"], f"文案缺「{token}」:{body['error']}"
    assert up_list.list_collections() == [], "未建立订阅:不得落盘"


def test_collection_add_600_item_season_fails_too_large(client, monkeypatch):
    """600 条合集落在 30 页预算内,按条数明确失败(不是翻页错误)。"""
    _patch_pages(monkeypatch, _media_pages(600))
    r = client.post("/api/collection/add", json={"kind": "season", "id": 1002})
    body = r.get_json()
    assert r.status_code == 400
    assert body["code"] == "collection_too_large"
    assert "600" in body["error"] and "500" in body["error"]
    assert up_list.list_collections() == []


def test_collection_add_over_page_budget_fails_page_limit(client, monkeypatch):
    """601 条合集:超过翻页预算 → collection_page_limit(与 too_large 区分)。"""
    _patch_pages(monkeypatch, _media_pages(601))
    r = client.post("/api/collection/add", json={"kind": "season", "id": 1003})
    body = r.get_json()
    assert r.status_code == 400
    assert body["code"] == "collection_page_limit"
    for token in ("已读取 600 条", "读取上限 600 条", "未建立订阅", "手动分批下载"):
        assert token in body["error"], f"文案缺「{token}」:{body['error']}"
    assert up_list.list_collections() == [], "未建立订阅:不得落盘"


def test_collection_add_fav_over_page_budget_fails_page_limit(client, monkeypatch):
    """收藏夹 >520 条:读不完就不订阅(不能拿 520 条当全集建基线)。"""
    _patch_pages(monkeypatch, _media_pages(700))
    r = client.post("/api/collection/add", json={"kind": "fav", "id": 1004})
    body = r.get_json()
    assert r.status_code == 400
    assert body["code"] == "collection_page_limit"
    assert "已读取 520 条" in body["error"]
    assert up_list.list_collections() == []


def test_season_content_route_maps_page_limit_to_stable_code(client, monkeypatch):
    """浏览合集详情遇到翻页预算:400 page_limit_exceeded,不是 500。"""
    import app as app_module

    def boom(season_id, **kw):
        raise bilibili_api.PagedFetchTruncatedError(
            "合集内容", 30, 20, [{"bvid": "BVx"}])

    monkeypatch.setattr(app_module.bapi, "fetch_season_content", boom)
    r = client.get("/api/season-content?season_id=1")
    body = r.get_json()
    assert r.status_code == 400
    assert body["code"] == "page_limit_exceeded"
    assert "未返回不完整的列表" in body["error"]


def test_fav_seasons_route_propagates_truncation(client, monkeypatch):
    """「我追的合集」列表同样明确失败,不再静默只显示前 100 个。"""
    import app as app_module

    def boom(**kw):
        raise bilibili_api.PagedFetchTruncatedError("合集列表", 5, 20, [])

    monkeypatch.setattr(app_module.bapi, "fetch_collected_seasons", boom)
    r = client.get("/api/fav-seasons")
    body = r.get_json()
    assert r.status_code == 400
    assert body["code"] == "page_limit_exceeded"


# ---------------------------------------------------------------------------
# 前端:常驻可关闭提示(静态契约)
# ---------------------------------------------------------------------------

def test_seasons_catch_routes_limit_errors_to_persistent_warn():
    src = SEASONS_JS.read_text(encoding="utf-8")
    assert ("const COLLECTION_LIMIT_CODES = "
            "['collection_too_large', 'collection_page_limit']") in src, \
        "两个超限错误码都要走常驻提示"

    pick = js_func_body(src, "collectionAutoPick", where="seasons.js")
    assert "collectionLimitNotice(btn, error)" in pick, "catch 必须接常驻提示"
    assert "if (!persistent) toast(" in pick, "普通错误仍走既有 toast"
    assert "announce(error.message" in pick, "常驻提示也要播报(读屏用户)"

    notice = js_func_body(src, "collectionLimitNotice", where="seasons.js")
    assert "page-warn warn" in notice, "复用既有 .page-warn 形态(不新造组件)"
    assert "warn-close" in notice, "关闭按钮复用既有 .warn-close 样式"
    assert "insertAdjacentElement('afterend', el)" in notice, \
        "插在当前页 .page-head 之后、列表之前"
    assert "textContent" in notice and "innerHTML" not in notice, \
        "文案只用 textContent 写"
    assert "el.hidden = true" in notice, "× 关闭后本页不再自动弹出"
    assert "el.hidden = false" in notice, "同一错误再次发生可重新出现"
    assert "page.querySelector('.page-head')" in notice, "按当前页定位页头"

    # 收藏页与合集页共用同一个函数(收藏页没有自己的点击处理器)
    fav_src = FAV_JS.read_text(encoding="utf-8")
    assert "function collectionLimitNotice" not in fav_src, \
        "共用函数只定义一次,收藏页不重复实现"


# ---------------------------------------------------------------------------
# 前端:Node 真实执行行为
# ---------------------------------------------------------------------------

_DRIVER = r"""
import fs from 'node:fs';

const src = fs.readFileSync(__SRC_PATH__, 'utf8');
const failures = [];
function check(name, ok, detail) {
  if (!ok) failures.push(name + (detail === undefined ? '' : ' -> ' + detail));
}

function sliceBalanced(start) {
  const open = src.indexOf('{', start);
  let depth = 0;
  for (let i = open; i < src.length; i += 1) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('花括号不配平');
}

const fnStart = src.indexOf('function collectionLimitNotice(');
if (fnStart < 0) throw new Error('找不到 collectionLimitNotice');
const fnSrc = sliceBalanced(fnStart);
const constStart = src.indexOf('const COLLECTION_LIMIT_CODES');
const prelude = src.slice(constStart, fnStart);

function makeEl(tag) {
  const el = {
    tag, className: '', textContent: '', hidden: false, role: null,
    children: [], listeners: {},
    append(...nodes) { this.children.push(...nodes); },
    setAttribute(name, value) { this[name] = value; },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    querySelector(sel) {
      if (!sel.startsWith('.')) return null;
      const cls = sel.slice(1);
      for (const child of this.children) {
        if (String(child.className).split(/\s+/).includes(cls)) return child;
        const nested = child.querySelector ? child.querySelector(sel) : null;
        if (nested) return nested;
      }
      return null;
    },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return ''; },
    set() { throw new Error('提示条不得使用 innerHTML'); },
  });
  return el;
}

function makePage(label) {
  const page = makeEl(label);
  const head = makeEl('div');
  const stats = { inserts: 0, head };
  head.insertAdjacentElement = (position, el) => {
    stats.inserts += 1;
    check(label + ':提示插在页头之后', position === 'afterend', position);
    page.children.push(el);
  };
  page.querySelector = (sel) => {
    if (sel === '.page-head') return head;
    if (!sel.startsWith('.')) return null;
    const cls = sel.slice(1);
    return page.children.find(
      (c) => String(c.className).split(/\s+/).includes(cls)) || null;
  };
  return { page, stats };
}

const seasons = makePage('seasons');
const fav = makePage('fav');

globalThis.document = {
  querySelector: () => null,   // 走 btn.closest('.page') 分支
  createElement: (tag) => makeEl(tag),
};

const api = new Function(
  'state',
  prelude + '\n' + fnSrc + '\nreturn { collectionLimitNotice };'
)({ mode: 'seasons' });

const seasonsBtn = { closest: (sel) => (sel === '.page' ? seasons.page : null) };
const favBtn = { closest: (sel) => (sel === '.page' ? fav.page : null) };

const MSG_TOO_LARGE = '该合集/收藏夹含 501 条，超过单订阅去重上限 500 条；'
  + '请先在 B 站把条目减到 500 条以内，或改为手动分批下载（不订阅）；未建立订阅';
const MSG_PAGE_LIMIT = '合集内容超过读取上限：已读取 600 条，读取上限 600 条；'
  + '未建立订阅，可手动分批下载（不订阅）';

const first = api.collectionLimitNotice(
  seasonsBtn, { code: 'collection_too_large', message: MSG_TOO_LARGE });
check('超限错误返回 true(已接管提示)', first === true, String(first));
check('合集页只建一条', seasons.page.children.length === 1,
  String(seasons.page.children.length));

const bar = seasons.page.children[0];
const classes = String(bar.className).split(/\s+/);
check('复用 .page-warn', classes.includes('page-warn'), bar.className);
check('复用 .warn 底色', classes.includes('warn'), bar.className);
check('带 coll-limit-warn 标记', classes.includes('coll-limit-warn'), bar.className);
check('role=status(读屏播报)', bar.role === 'status', String(bar.role));

const text = bar.querySelector('.coll-limit-text');
check('文案取后端错误消息', !!text && text.textContent === MSG_TOO_LARGE,
  text && text.textContent);

const close = bar.querySelector('.warn-close');
check('关闭按钮复用 .warn-close', !!close && close.className === 'ghost warn-close',
  close && close.className);
check('关闭按钮有无障碍名', !!close && close['aria-label'] === '关闭提示',
  close && close['aria-label']);
check('关闭按钮是 ×', !!close && close.textContent === '×', close && close.textContent);

close.listeners.click();
check('× 关闭后隐藏', bar.hidden === true, String(bar.hidden));

const second = api.collectionLimitNotice(
  seasonsBtn, { code: 'collection_page_limit', message: MSG_PAGE_LIMIT });
check('同一错误再次发生可重新出现', second === true && bar.hidden === false,
  String(bar.hidden));
check('不重复插入', seasons.stats.inserts === 1, String(seasons.stats.inserts));
check('仍然只有一条', seasons.page.children.length === 1,
  String(seasons.page.children.length));
check('文案换成这次的条数/上限', text.textContent === MSG_PAGE_LIMIT, text.textContent);

const unrelated = api.collectionLimitNotice(
  seasonsBtn, { code: 'http_error', message: '服务器处理失败' });
check('普通错误不走常驻条', unrelated === false, String(unrelated));
check('普通错误不改动常驻条', bar.hidden === false && seasons.page.children.length === 1);

const favFirst = api.collectionLimitNotice(
  favBtn, { code: 'collection_too_large', message: MSG_TOO_LARGE });
check('收藏页复用同一函数', favFirst === true, String(favFirst));
check('两页各自一条,互不串页',
  fav.page.children.length === 1 && seasons.page.children.length === 1,
  String(fav.page.children.length) + '/' + String(seasons.page.children.length));

if (failures.length) {
  console.error('FAIL:\n' + failures.join('\n'));
  process.exit(1);
}
console.log('RESULT: ALL PASS');
"""


def test_limit_warn_behavior(node_driver, tmp_path):
    """行为级:建条、关闭、再次出现、普通错误不接管、两页互不串页。"""
    import json

    driver = tmp_path / "collection_limit_warn_test.mjs"
    driver.write_text(_DRIVER.replace("__SRC_PATH__", json.dumps(str(SEASONS_JS))),
                      encoding="utf-8")
    proc = node_driver(str(driver), timeout=60)
    assert proc.returncode == 0, (
        f"合集超限常驻提示行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-2000:]}\n{proc.stderr[-1200:]}")
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"
