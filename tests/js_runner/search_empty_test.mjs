/* PROD-15 搜索 0 结果 / 收藏夹空态 —— 行为驱动(零 npm 依赖,Node 18+)。

   从 static/js/lib.js 与 static/js/pages/fav.js **抽真实源码**执行,不抄实现:

     1. 站内搜索 0 结果:空态给「清空搜索」(data-search-exit),不再给
        会重载推荐流的「重试」;
     2. 非搜索空态:仍是 data-lib-retry 的「重试」;页面明确 emptyRetry:false
        时仍不带按钮;
     3. 点「清空搜索」:search.js 的真实 click 委托清空输入并调用 exitSearch,
        页面 exit 被调用(还原列表的入口);
     4. 收藏夹空态:含「为什么空 + 下一步」文案与既有 favLoadFolders 重试;
        本地过滤 0 结果仍只给「没有匹配」,不挂重试。

   由 pytest(tests/test_search_empty.py)以 node 子进程驱动:退出码 0 =
   全部断言通过。 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

const libSource = fs.readFileSync(path.join(jsRoot, 'lib.js'), 'utf8');
const favSource = fs.readFileSync(path.join(jsRoot, 'pages', 'fav.js'), 'utf8');

/* 抽函数源码(与 tests/js_runner/batch_chunk_test.mjs 同一实现):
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

const emptyStateHtmlSource = functionSource(libSource, 'emptyStateHtml');
const renderLibListSource = functionSource(libSource, 'renderLibList');
const renderFoldersSource = functionSource(favSource, 'renderFolders');

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

/* ---------- 场景 1/2:renderLibList 的空态动作 ---------- */

function buildLibHarness() {
  const body = [
    'const state = { mode: "home", view: "grid", items: [], itemById: new Map(), shown: 0, checked: new Set() };',
    'let _searchMode = false;',
    'let _query = "";',
    'let _ctrl = { emptyHint: (q) => (q || _searchMode) ? "没有匹配结果（试试其他关键词）" : "暂无推荐内容" };',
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
    '  countCalls: () => _countCalls,',
    '};',
  ].join('\n');
  return new Function(body)();
}

function caseSearchEmptyAction() {
  const lib = buildLibHarness();
  const container = { innerHTML: '' };
  lib.setSearch(true, '歌');
  lib.render(container, []);
  const html = container.innerHTML;
  if (!html.includes('data-search-exit') || !html.includes('清空搜索')) {
    return record('search_empty_action', false,
      '搜索 0 结果没有「清空搜索」按钮: ' + html);
  }
  if (!html.includes('class="ghost"')) {
    return record('search_empty_action', false, '动作按钮应复用既有 .ghost 控件');
  }
  if (html.includes('data-lib-retry') || html.includes('重试')) {
    return record('search_empty_action', false,
      '搜索 0 结果不应再出现「重试」(会重载推荐流): ' + html);
  }
  if (lib.countCalls() !== 1) {
    return record('search_empty_action', false,
      '空态渲染后应补一次 updateLibCount,实际 ' + lib.countCalls());
  }
  record('search_empty_action', true, '搜索 0 结果 = 清空搜索(ghost + data-search-exit)');
}

function caseNonSearchEmptyKeepsRetry() {
  const lib = buildLibHarness();
  const container = { innerHTML: '' };
  lib.setSearch(false, '');
  lib.render(container, []);
  const html = container.innerHTML;
  if (!html.includes('data-lib-retry') || !html.includes('重试')) {
    return record('nonsearch_empty_retry', false,
      '非搜索空态应保留 data-lib-retry 的「重试」: ' + html);
  }
  if (html.includes('data-search-exit') || html.includes('清空搜索')) {
    return record('nonsearch_empty_retry', false, '非搜索空态不应出现「清空搜索」');
  }
  // 页面明确声明 emptyRetry:false(如 UP 搜索页)仍是无按钮空态
  lib.setCtrl({ emptyHint: () => '空', emptyRetry: false });
  const bare = { innerHTML: '' };
  lib.render(bare, []);
  if (bare.innerHTML.includes('<button')) {
    return record('nonsearch_empty_retry', false,
      'emptyRetry:false 的页面不应出现任何按钮: ' + bare.innerHTML);
  }
  record('nonsearch_empty_retry', true,
    '非搜索空态仍是重试;emptyRetry:false 仍无按钮');
}

/* ---------- 场景 3:点「清空搜索」真的退出搜索 ---------- */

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

function makePageStub() {
  return {
    dataset: { page: 'home' },
    querySelector(selector) {
      if (selector === '.sub-info') return null;
      if (selector === '.page-head') return { after() {} };
      return null;
    },
  };
}

function makeDocumentStub() {
  const elements = new Map();
  const listeners = [];
  const page = makePageStub();
  return {
    _listeners: listeners,
    _page: page,
    active: 'home',
    body: makeElement('body'),
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeElement(id));
      return elements.get(id);
    },
    querySelector(selector) {
      if (selector === '.page.active') return this.active ? page : null;
      if (selector === '.page[data-page="home"]') return page;
      return null;
    },
    querySelectorAll() { return []; },
    createElement(tag) { return makeElement('created-' + tag); },
    addEventListener(type, handler) { listeners.push({ type, handler }); },
    removeEventListener() {},
  };
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

async function caseSearchExitClick() {
  const doc = makeDocumentStub();
  globalThis.document = doc;
  globalThis.window = { addEventListener() {}, removeEventListener() {} };
  globalThis.localStorage = {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  };
  const calls = [];
  globalThis.fetch = (url, opts) => {
    const call = { url, opts: opts || {} };
    const promise = new Promise((resolve) => {
      call.resolveWithJson = (payload) => resolve({
        ok: true, status: 200, json: () => Promise.resolve(payload),
      });
    });
    calls.push(call);
    return promise;
  };
  try {
    const search = await import(pathToFileURL(path.join(jsRoot, 'search.js')).href);
    let applied = 0;
    let exited = 0;
    search.registerSearchTarget('home', {
      kind: 'video',
      apply: () => { applied += 1; },
      exit: () => { exited += 1; },
    });

    const input = doc.getElementById('tb-search');
    input.value = '歌';
    const enterEvent = {
      key: 'Enter',
      preventDefault() {},
      target: { closest: (selector) => (selector === '.lib-search' ? input : null) },
    };
    doc._listeners.filter((l) => l.type === 'keydown').forEach((l) => l.handler(enterEvent));
    const call = calls[calls.length - 1];
    if (!call) return record('search_exit_click', false, '回车没有发起 /api/search 请求');
    call.resolveWithJson({ ok: true, items: [] });     // 0 结果
    await flushMicrotasks();
    if (!search.isSearchMode('home')) {
      return record('search_exit_click', false, '0 结果落地后未进入搜索态(空态动作无从出现)');
    }
    if (applied !== 1) {
      return record('search_exit_click', false, '搜索结果未落地,applied=' + applied);
    }

    // 空态按钮带的正是 data-search-exit;用 search.js 的真实 click 委托点它
    const clickEvent = {
      target: { closest: (selector) => (selector === '[data-search-exit]' ? {} : null) },
    };
    doc._listeners.filter((l) => l.type === 'click').forEach((l) => l.handler(clickEvent));
    if (exited !== 1) {
      return record('search_exit_click', false,
        '点「清空搜索」应调用页面 exit 一次,实际 ' + exited);
    }
    if (search.isSearchMode('home')) {
      return record('search_exit_click', false, '点「清空搜索」后仍处于搜索态');
    }
    if (input.value !== '') {
      return record('search_exit_click', false, '点「清空搜索」没有清空输入框');
    }
    record('search_exit_click', true, 'data-search-exit 清空输入 + 退出搜索 + 页面 exit');
  } finally {
    delete globalThis.document;
    delete globalThis.window;
    delete globalThis.localStorage;
    delete globalThis.fetch;
  }
}

/* ---------- 场景 4:收藏夹空态 ---------- */

function caseFavEmptyCopy() {
  const box = makeElement('fav-folder-list');
  const meta = makeElement('meta-fav');
  globalThis.document = {
    getElementById(id) {
      if (id === 'fav-folder-list') return box;
      if (id === 'meta-fav') return meta;
      return null;
    },
  };
  try {
    const harness = new Function([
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
      renderFoldersSource,
      'return { render(q) { _q = q || ""; renderFolders(); } };',
    ].join('\n'))();

    harness.render('');
    const empty = box.innerHTML;
    if (!empty.includes('还没有收藏夹') || !empty.includes('B 站网页端创建收藏夹')) {
      return record('fav_empty_copy', false,
        '空态缺少「为什么空 + 下一步」: ' + empty);
    }
    if (!empty.includes('onclick="favLoadFolders()"') || !empty.includes('重试')) {
      return record('fav_empty_copy', false,
        '空态应挂既有 favLoadFolders 重试: ' + empty);
    }
    harness.render('没有这个名字');
    const filtered = box.innerHTML;
    if (!filtered.includes('没有匹配的收藏夹') || filtered.includes('还没有收藏夹')) {
      return record('fav_empty_copy', false,
        '本地过滤 0 结果应只提示没有匹配: ' + filtered);
    }
    if (filtered.includes('favLoadFolders()')) {
      return record('fav_empty_copy', false, '本地过滤 0 结果不应挂加载重试');
    }
    record('fav_empty_copy', true,
      '收藏夹空态带下一步与既有重试;过滤 0 结果保持原语义');
  } finally {
    delete globalThis.document;
  }
}

const cases = [
  caseSearchEmptyAction,
  caseNonSearchEmptyKeepsRetry,
  caseSearchExitClick,
  caseFavEmptyCopy,
];
for (const run of cases) {
  try { await run(); } catch (error) {
    record(run.name, false,
      '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  }
}

const failed = results.filter((r) => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
