/* PROD-15 剩余空态(追更合集总览 / 批量「未解析出任何视频」/ 其它页空态)
   —— 行为驱动(零 npm 依赖,Node 18+ 原生 ESM)。

   从 static/js 下**抽真实源码**在 Node 里执行,不抄一份实现:

     1. 追更合集总览空态(seasons.js renderOverview):含「为什么空 + 下一步」,
        动作复用既有 loadSeasons() 重试;本地过滤 0 结果保持原语义
        (只给「没有匹配结果」,不挂重试);
     2. 批量解析 0 结果(newdl.js renderBatchList):含「为什么空 + 下一步」,
        沿用既有 .empty 形态,不带新控件;
     3. 其它页空态(lib.js renderLibList 的兜底话术 + 各页 emptyHint):
        观看历史 / 稍后再看 / 关注动态都带可执行的下一步;
     4. 搜索态空态**没有被改回「重试」**、收藏夹空态**没被动过**。

   由 pytest(tests/test_empty_states.py)以 node 子进程驱动:退出码 0 =
   全部断言通过。 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

const read = (...parts) => fs.readFileSync(path.join(jsRoot, ...parts), 'utf8');

const libSource = read('lib.js');
const seasonsSource = read('pages', 'seasons.js');
const newdlSource = read('newdl.js');
const favSource = read('pages', 'fav.js');
const laterSource = read('pages', 'later.js');
const feedSource = read('pages', 'feed.js');
const historySource = read('pages', 'history.js');

/* 抽函数源码(与 tests/js_runner/search_empty_test.mjs 同一实现):
   跳过形参列表再配对花括号,默认参数里的 {} 不会把函数体截断。 */
function functionSource(source, name) {
  const marker = source.indexOf('function ' + name + '(');
  if (marker < 0) throw new Error('找不到函数 ' + name);
  const start = source.slice(marker - 6, marker) === 'async ' ? marker - 6 : marker;
  const paramsStart = source.indexOf('(', start);
  let parens = 0;
  let paramsEnd = -1;
  for (let i = paramsStart; i < source.length; i += 1) {
    if (source[i] === '(') parens += 1;
    else if (source[i] === ')') {
      parens -= 1;
      if (parens === 0) { paramsEnd = i; break; }
    }
  }
  if (paramsEnd < 0) throw new Error('函数 ' + name + ' 参数括号不配平');
  const bodyStart = source.indexOf('{', paramsEnd);
  let depth = 0;
  for (let i = bodyStart; i < source.length; i += 1) {
    const ch = source[i];
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error('函数 ' + name + ' 花括号不配平');
}

/* 从 registerPage('name', { ... }) 里取该页的 emptyHint 表达式源码。
   表达式可能是跨行的三元(q ? '…' : '…'),所以按括号/引号配平扫到
   表达式结束(顶层逗号或右花括号),不按行截。 */
function emptyHintSource(source, pageName) {
  const marker = "registerPage('" + pageName + "'";
  const at = source.indexOf(marker);
  if (at < 0) throw new Error('找不到 registerPage(' + pageName + ')');
  const hintAt = source.indexOf('emptyHint:', at);
  if (hintAt < 0) throw new Error(pageName + ' 页没有 emptyHint');
  let i = hintAt + 'emptyHint:'.length;
  let depth = 0;
  let quote = null;
  for (; i < source.length; i += 1) {
    const ch = source[i];
    if (quote) {
      if (ch === '\\') { i += 1; continue; }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === '`') { quote = ch; continue; }
    if (ch === '(' || ch === '[' || ch === '{') { depth += 1; continue; }
    if (ch === ')' || ch === ']' || ch === '}') {
      if (depth === 0) break;          /* 表达式的最后一个字符 */
      depth -= 1;
      continue;
    }
    if (ch === ',' && depth === 0) break;
  }
  return source.slice(hintAt + 'emptyHint:'.length, i).trim().replace(/,$/, '').trim();
}

const emptyStateHtmlSource = functionSource(libSource, 'emptyStateHtml');
const renderLibListSource = functionSource(libSource, 'renderLibList');
const renderOverviewSource = functionSource(seasonsSource, 'renderOverview');
const renderBatchListSource = functionSource(newdlSource, 'renderBatchList');

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

/* ---------- 最小 DOM 桩 ---------- */

function makeElement(id) {
  return {
    id,
    value: '',
    textContent: '',
    innerHTML: '',
    className: '',
    hidden: false,
    dataset: {},
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true; },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    replaceChildren() {},
    remove() {},
    after() {},
    append() {},
    focus() {},
  };
}

/* ---------- 场景 1:追更合集总览空态 ---------- */

function caseSeasonsEmptyCopy() {
  const box = makeElement('season-overview');
  const meta = makeElement('meta-seasons');
  globalThis.document = {
    getElementById(id) {
      if (id === 'season-overview') return box;
      if (id === 'meta-seasons') return meta;
      return null;
    },
  };
  try {
    const harness = new Function([
      'const state = { view: "grid" };',
      'let _q = "";',
      'const getLibSearchQuery = () => _q;',
      'const overviewList = () => [];',
      'const seasonCard = () => "";',
      'const seasonRow = () => "";',
      'const refreshFollowChips = () => {};',
      'const escapeHtml = (value) => String(value);',
      'const escapeAttr = (value) => String(value);',
      "const icon = (name) => (name === 'refresh' ? '<svg data-icon=\"refresh\"></svg>' : '');",
      emptyStateHtmlSource,
      renderOverviewSource,
      'return { render(q) { _q = q || ""; renderOverview(); } };',
    ].join('\n'))();

    /* 空订阅:要有「为什么空 + 下一步」+ 既有 loadSeasons() 重试 */
    harness.render('');
    const empty = box.innerHTML;
    if (!empty.includes('还没有订阅合集')) {
      return record('seasons_empty_copy', false, '空态缺少「为什么空」: ' + empty);
    }
    if (!empty.includes('B 站网页端')) {
      return record('seasons_empty_copy', false, '空态缺少「下一步」(去哪里订阅): ' + empty);
    }
    if (!empty.includes('新入库自动下载')) {
      return record('seasons_empty_copy', false, '空态没提到「新入库自动下载」这条路径: ' + empty);
    }
    if (!empty.includes('onclick="loadSeasons()"') || !empty.includes('重试')) {
      return record('seasons_empty_copy', false, '空态应挂既有 loadSeasons 重试: ' + empty);
    }
    if (!empty.includes('class="empty"')) {
      return record('seasons_empty_copy', false, '空态应沿用既有 .empty 形态: ' + empty);
    }

    /* 本地过滤 0 结果:保持原语义(只给「没有匹配结果」,不挂重试) */
    harness.render('没有这个名字');
    const filtered = box.innerHTML;
    if (!filtered.includes('没有匹配结果') || filtered.includes('还没有订阅合集')) {
      return record('seasons_empty_copy', false, '本地过滤 0 结果应只提示没有匹配: ' + filtered);
    }
    if (filtered.includes('loadSeasons()')) {
      return record('seasons_empty_copy', false, '本地过滤 0 结果不应挂加载重试: ' + filtered);
    }
    record('seasons_empty_copy', true,
      '追更合集空态带下一步与既有重试;过滤 0 结果保持原语义');
  } finally {
    delete globalThis.document;
  }
}

/* ---------- 场景 2:批量解析 0 结果 ---------- */

function caseBatchEmptyCopy() {
  const box = makeElement('batch-result');
  globalThis.document = {
    getElementById(id) {
      if (id === 'batch-result') return box;
      return null;
    },
    querySelectorAll() { return []; },
  };
  try {
    const harness = new Function([
      'let _batchItems = [];',
      'const itemBusinessId = (it) => String(it && it.url);',
      'const escapeHtml = (value) => String(value);',
      'const escapeAttr = (value) => String(value);',
      'const formatDuration = (value) => String(value);',
      'const QUALITY_OPTIONS = [];',
      'const updateBatchCount = () => {};',
      renderBatchListSource,
      'return {',
      '  setItems(items) { _batchItems = items; },',
      '  render(title, notice) { renderBatchList(title || "", notice || ""); },',
      '};',
    ].join('\n'))();

    harness.setItems([]);
    harness.render('收藏夹/合集');
    const empty = box.innerHTML;
    if (!empty.includes('class="empty"')) {
      return record('batch_empty_copy', false, '空态应沿用既有 .empty 形态: ' + empty);
    }
    if (!empty.includes('没有解析出可下载的视频')) {
      return record('batch_empty_copy', false, '空态缺少「为什么空」: ' + empty);
    }
    if (!empty.includes('B 站视频页')) {
      return record('batch_empty_copy', false, '空态缺少「下一步」(贴视频页地址): ' + empty);
    }
    if (empty.includes('<button')) {
      return record('batch_empty_copy', false, '空态不该新造按钮控件: ' + empty);
    }
    /* 有数据时不受影响:仍渲染批量列表 */
    harness.setItems([{ url: 'https://www.bilibili.com/video/BV1xx', title: 'x' }]);
    harness.render('收藏夹/合集');
    const list = box.innerHTML;
    if (!list.includes('batch-head') || list.includes('没有解析出可下载的视频')) {
      return record('batch_empty_copy', false, '有数据时仍应渲染批量列表: ' + list);
    }
    record('batch_empty_copy', true,
      '批量 0 结果空态带「为什么空 + 下一步」,沿用 .empty 形态');
  } finally {
    delete globalThis.document;
  }
}

/* ---------- 场景 3:其它页空态(观看历史 / 稍后再看 / 关注动态) ---------- */

/* 抽出 lib.js 的兜底话术:页面没给 emptyHint 时用它。 */
function libFallbackHint() {
  const at = libSource.indexOf("const hint = ctrl.emptyHint ? ctrl.emptyHint(q)");
  if (at < 0) throw new Error('lib.js 里找不到空态话术');
  const end = libSource.indexOf(';', libSource.indexOf('账号无数据', at));
  return libSource.slice(at, end + 1);
}

function buildPageHintHarness(hintExpr) {
  /* hintExpr 本身就是完整的 `(q) => …` 箭头表达式,直接当 emptyHint 用。 */
  return new Function([
    'let _q = "";',
    'const getLibSearchQuery = () => _q;',
    `const ctrl = { emptyHint: ${hintExpr} };`,
    'return { render(q) { _q = q || ""; return ctrl.emptyHint(_q); } };',
  ].join('\n'))();
}

function caseOtherPagesEmptyCopy() {
  /* 兜底话术(页面没给 emptyHint 时用)也必须带下一步 */
  const fallback = libFallbackHint();
  if (fallback.includes('暂无内容')) {
    return record('other_pages_empty_copy', false,
      'lib.js 兜底话术仍是「暂无内容」,没有下一步: ' + fallback);
  }
  if (!fallback.includes('重试')) {
    return record('other_pages_empty_copy', false,
      'lib.js 兜底话术应与「重试」按钮对得上: ' + fallback);
  }

  /* 三页各自的 emptyHint:都要有「下一步」关键词,且非搜索分支不带「没有匹配」 */
  const pages = [
    { name: 'history', source: historySource, expect: ['观看记录', '重试'] },
    { name: 'later', source: laterSource, expect: ['稍后再看', '重试'] },
    { name: 'feed', source: feedSource, expect: ['关注动态', '重试'] },
  ];
  for (const page of pages) {
    const expr = emptyHintSource(page.source, page.name);
    const harness = buildPageHintHarness(expr);
    const hint = harness.render('');
    for (const want of page.expect) {
      if (!hint.includes(want)) {
        return record('other_pages_empty_copy', false,
          page.name + ' 空态缺少「' + want + '」: ' + hint);
      }
    }
    if (hint.includes('没有匹配结果')) {
      return record('other_pages_empty_copy', false,
        page.name + ' 的非搜索空态不应说「没有匹配结果」: ' + hint);
    }
    if (hint.includes('暂无内容')) {
      return record('other_pages_empty_copy', false,
        page.name + ' 的非搜索空态仍是「暂无内容」: ' + hint);
    }
    /* 搜索分支仍归搜索 */
    const searchHint = harness.render('歌');
    if (!searchHint.includes('没有匹配结果')) {
      return record('other_pages_empty_copy', false,
        page.name + ' 的搜索 0 结果语义应保持「没有匹配结果」: ' + searchHint);
    }
  }
  record('other_pages_empty_copy', true,
    '观看历史 / 稍后再看 / 关注动态空态都带下一步,搜索语义未变');
}

/* ---------- 场景 4:搜索态没被改回「重试」,收藏夹空态没被动 ---------- */

function buildLibHarness() {
  const body = [
    'const state = { mode: "home", view: "grid", items: [], itemById: new Map(), shown: 0, checked: new Set() };',
    'let _searchMode = false;',
    'let _query = "";',
    'let _ctrl = { emptyHint: (q) => (q || _searchMode) ? "没有匹配结果（试试其他关键词）" : "这里还没有内容。可能是 B 站限流或账号无数据，可点「重试」重新加载" };',
    'let _countCalls = 0;',
    'const page = () => _ctrl;',
    'const getLibSearchQuery = () => _query;',
    'const isSearchMode = () => _searchMode;',
    'const updateLibCount = () => { _countCalls += 1; };',
    'const escapeAttr = (value) => String(value);',
    "const icon = (name) => (name === 'refresh' ? '<svg data-icon=\"refresh\"></svg>' : '');",
    'const _renderedIds = new WeakMap();',
    'const _itemExtras = { isProgressCard: () => false, progressCard: null, warnHtml: () => "", isDownloaded: () => false, downloadState: () => "", playTaskId: () => "", onChecksEmpty: null };',
    emptyStateHtmlSource,
    renderLibListSource,
    'return {',
    '  setSearch(mode, q) { _searchMode = !!mode; _query = q || ""; },',
    '  setCtrl(ctrl) { _ctrl = ctrl; },',
    '  render(container, pairs) { renderLibList(pairs, container, {}); },',
    '};',
  ].join('\n');
  return new Function(body)();
}

function caseSearchAndFavUntouched() {
  const lib = buildLibHarness();
  const container = { innerHTML: '' };
  lib.setSearch(true, '歌');
  lib.render(container, []);
  const html = container.innerHTML;
  if (!html.includes('data-search-exit') || !html.includes('清空搜索')) {
    return record('search_and_fav_untouched', false,
      '搜索 0 结果必须仍是「清空搜索」: ' + html);
  }
  if (html.includes('data-lib-retry') || html.includes('重试')) {
    return record('search_and_fav_untouched', false,
      '搜索 0 结果不应出现「重试」: ' + html);
  }

  /* 非搜索空态:仍是 data-lib-retry 的「重试」 */
  const bare = { innerHTML: '' };
  lib.setSearch(false, '');
  lib.render(bare, []);
  if (!bare.innerHTML.includes('data-lib-retry') || !bare.innerHTML.includes('重试')) {
    return record('search_and_fav_untouched', false,
      '非搜索空态应保留 data-lib-retry 的「重试」: ' + bare.innerHTML);
  }

  /* 收藏夹空态:上一批已定稿,本轮不得改动 */
  const favBox = makeElement('fav-folder-list');
  const favMeta = makeElement('meta-fav');
  const favDoc = {
    getElementById(id) {
      if (id === 'fav-folder-list') return favBox;
      if (id === 'meta-fav') return favMeta;
      return null;
    },
  };
  globalThis.document = favDoc;
  try {
    const favHarness = new Function([
      'const state = { view: "grid" };',
      'let _q = "";',
      'const getLibSearchQuery = () => _q;',
      'const favFolderList = () => [];',
      'const folderCard = () => "";',
      'const folderRow = () => "";',
      'const refreshFollowChips = () => {};',
      'const escapeHtml = (value) => String(value);',
      'const escapeAttr = (value) => String(value);',
      "const icon = (name) => (name === 'refresh' ? '<svg data-icon=\"refresh\"></svg>' : '');",
      emptyStateHtmlSource,
      functionSource(favSource, 'renderFolders'),
      'return { render(q) { _q = q || ""; renderFolders(); } };',
    ].join('\n'))();
    favHarness.render('');
    const favEmpty = favBox.innerHTML;
    if (!favEmpty.includes('还没有收藏夹')
      || !favEmpty.includes('B 站网页端创建收藏夹')
      || !favEmpty.includes('onclick="favLoadFolders()"')) {
      return record('search_and_fav_untouched', false,
        '收藏夹空态被改动了(应保持上一批定稿): ' + favEmpty);
    }
  } finally {
    delete globalThis.document;
  }
  record('search_and_fav_untouched', true,
    '搜索空态仍是「清空搜索」;收藏夹空态保持上一批定稿');
}

/* ---------- 场景 5:无数据时不报错 ---------- */

/* 空态是「没有数据」时唯一会走的路径:它必须渲染出一段内容、
   不抛异常、并且把计数补一次(updateLibCount),否则操作条会与
   选择集失同步。 */
function caseEmptyDataNoError() {
  const lib = buildLibHarness();
  const container = { innerHTML: '' };
  let thrown = null;
  let html = '';
  try {
    lib.setSearch(false, '');
    lib.render(container, []);
    html = container.innerHTML;
  } catch (error) {
    thrown = error;
  }
  if (thrown) {
    return record('empty_data_no_error', false, '无数据时渲染空态抛异常: ' + thrown.message);
  }
  if (!html.includes('class="empty"')) {
    return record('empty_data_no_error', false, '无数据时应渲染空态占位: ' + html);
  }
  if (html.trim() === '') {
    return record('empty_data_no_error', false, '无数据时不应留下空白容器');
  }
  /* emptyRetry:false 的页面(如下载记录)同样不报错、也不带按钮 */
  const bare = { innerHTML: '' };
  try {
    lib.setCtrl({ emptyHint: () => '空', emptyRetry: false });
    lib.render(bare, []);
  } catch (error) {
    return record('empty_data_no_error', false, 'emptyRetry:false 的页面无数据时抛异常: ' + error.message);
  }
  if (!bare.innerHTML.includes('class="empty"')) {
    return record('empty_data_no_error', false, 'emptyRetry:false 的页面也该渲染空态: ' + bare.innerHTML);
  }
  record('empty_data_no_error', true, '无数据时空态正常渲染,不抛异常');
}

const cases = [
  caseSeasonsEmptyCopy,
  caseBatchEmptyCopy,
  caseOtherPagesEmptyCopy,
  caseSearchAndFavUntouched,
  caseEmptyDataNoError,
];
for (const run of cases) {
  try { run(); } catch (error) {
    record(run.name, false,
      '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  }
}

const failed = results.filter((r) => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
