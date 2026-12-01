/* 搜索结果翻页(PROD-15)的行为驱动。

在 Node 里用最小 DOM 桩真实执行 search.js,锁四件事:

1. **满页才有「加载更多」**:第一页 20 条 → 提示条出现按钮;不满 20 条 → 不出现。
2. **追加不重铺**:点「加载更多」请求 page=2,结果走 target.append,
   已有结果不动;累计条数写进提示条。
3. **到底即收起**:下一页不满 20 条 → 判定到底,「加载更多」消失并写「没有更多」。
4. **失败不推进页码**:加载失败保留按钮,再点仍请求同一页(不会跳页丢结果)。

模板/页面本身不参与:这里只验 search.js 的分页状态机。
零 npm 依赖。
*/
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

const noop = () => {};
let failures = 0;

function record(name, ok, detail = '') {
  const line = `[case] ${name} -> ${ok ? 'PASS' : 'FAIL'}${ok ? '' : ' :: ' + detail}`;
  console.log(line);
  if (!ok) failures += 1;
}

/* ---------- DOM 桩 ---------- */

function makeEl(id, tag = 'div') {
  const target = {
    id,
    tagName: tag.toUpperCase(),
    children: [],
    dataset: {},
    attributes: {},
    _textContent: '',
    disabled: false,
    className: '',
    appendChild(child) { this.children.push(child); return child; },
    insertBefore(child) { this.children.unshift(child); return child; },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] ?? null; },
    removeAttribute(name) { delete this.attributes[name]; },
    addEventListener() {},
    removeEventListener() {},
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    after(node) { target._after = node; },
    focus() {},
    remove() { target._removed = true; },
  };
  return new Proxy(target, {
    get(obj, key) {
      if (key === 'textContent') return obj._textContent;
      if (key in obj) return obj[key];
      return obj.props ? obj.props[key] : undefined;
    },
    set(obj, key, value) {
      if (key === 'textContent') { obj._textContent = String(value); return true; }
      obj[key] = value;
      return true;
    },
  });
}

function makeDocument() {
  const listeners = [];
  const input = makeEl('tb-search', 'input');
  input.value = '';
  const subInfo = makeEl('sub-info');
  const hintMap = new Map();     // pageName -> hint element
  const pageEls = new Map();

  function pageEl(name) {
    if (pageEls.has(name)) return pageEls.get(name);
    const el = makeEl('page-' + name);
    el.querySelector = (sel) => {
      if (sel === '.sub-info') return subInfo;
      if (sel === '.page-head') return subInfo;
      if (sel === '.search-hint') return hintMap.get(name) || null;
      return null;
    };
    pageEls.set(name, el);
    return el;
  }

  const doc = {
    _listeners: listeners,
    _hintFor: name => hintMap.get(name) || null,
    createElement(tag) { return makeEl('created-' + tag, tag); },
    getElementById(id) {
      if (id === 'tb-search') return input;
      return null;
    },
    querySelector(sel) {
      if (sel === '.page.active') {
        return doc._activePage ? { dataset: { page: doc._activePage } } : null;
      }
      const m = sel.match(/^\.page\[data-page="([^"]+)"\]$/);
      if (m) return pageEl(m[1]);
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener(type, handler) { listeners.push({ type, handler }); },
    removeEventListener() {},
    body: makeEl('body'),
    // 测试辅助:让 setHint 的「插到 sub-info 之后」的记录落到该页
    _captureHint(name, node) { hintMap.set(name, node); },
  };
  // sub-info.after 不知道是哪一页:用当前活动页名兜底(搜索只服务当前页)
  subInfo.after = (node) => {
    const active = doc._activePage;
    if (active) hintMap.set(active, node);
  };
  return doc;
}

function fireKey(doc, key, value) {
  const input = doc.getElementById('tb-search');
  if (value !== undefined) input.value = value;
  for (const l of doc._listeners.filter(x => x.type === 'keydown')) {
    l.handler({
      key,
      preventDefault: noop,
      target: { closest: () => ({ value: input.value, dispatchEvent: noop }) },
    });
  }
}

function fireClick(doc, selector) {
  for (const l of doc._listeners.filter(x => x.type === 'click')) {
    l.handler({
      target: {
        closest: (sel) => (sel === selector ? makeEl('hit') : null),
      },
    });
  }
}

function makeFetch() {
  const calls = [];
  const fetchStub = (url, opts = {}) => new Promise((resolve, reject) => {
    calls.push({
      url: String(url),
      opts,
      resolveWithJson: (payload) => resolve({ ok: true, json: async () => payload }),
      rejectWith: (error) => reject(error),
    });
  });
  return { fetchStub, calls };
}

const flush = async (n = 4) => { for (let i = 0; i < n; i += 1) await Promise.resolve(); };

const PAGE = 20;
const items = (prefix, n) => Array.from({ length: n }, (_, i) => ({ title: `${prefix}${i}` }));

function hintButtons(doc) {
  const hint = doc._hintFor(doc._activePage);
  if (!hint) return { text: '', more: false, moreDisabled: false };
  return {
    text: hint.children.map(c => c._textContent).join(' '),
    more: hint.children.some(c => c.getAttribute('data-search-more') !== null),
    moreDisabled: hint.children.some(c => c.getAttribute('data-search-more') !== null && c.disabled),
  };
}

async function run() {
  const doc = makeDocument();
  globalThis.document = doc;
  globalThis.window = { _bdSearchActive: false };
  globalThis.localStorage = { getItem: () => null, setItem: noop, removeItem: noop };
  const { fetchStub, calls } = makeFetch();
  globalThis.fetch = fetchStub;
  const mod = await import(pathToFileURL(path.join(jsRoot, 'search.js')).href);

  const applied = [];
  const appended = [];
  mod.registerSearchTarget('home', {
    kind: 'video',
    apply: (list) => applied.push(list),
    append: (list) => appended.push(list),
    exit: noop,
  });

  doc._activePage = 'home';

  /* 1. 第一页满 20 → 有「加载更多」 */
  fireKey(doc, 'Enter', 'paging');
  calls.at(-1).resolveWithJson({ ok: true, items: items('a', PAGE) });
  await flush();
  let hint = hintButtons(doc);
  record('first_page_applied', applied.length === 1 && applied[0].length === PAGE,
    'apply=' + JSON.stringify(applied.map(x => x.length)));
  record('first_page_has_more', hint.more && !hint.moreDisabled, JSON.stringify(hint));
  record('first_page_hint_count', hint.text.includes(String(PAGE)), hint.text);

  /* 2. 加载更多 → page=2,走 append,累计 40 */
  fireClick(doc, '[data-search-more]');
  const second = calls.at(-1);
  record('more_requests_page_2', /[?&]page=2(?:&|$)/.test(second.url), second.url);
  second.resolveWithJson({ ok: true, items: items('b', PAGE) });
  await flush();
  hint = hintButtons(doc);
  record('more_appends_not_replaces',
    appended.length === 1 && appended[0].length === PAGE && applied.length === 1,
    `applied=${applied.length} appended=${appended.length}`);
  record('more_still_has_more', hint.more, JSON.stringify(hint));
  record('more_hint_count_40', hint.text.includes(String(PAGE * 2)), hint.text);

  /* 3. 下一页不满 20 → 到底,按钮消失 */
  fireClick(doc, '[data-search-more]');
  calls.at(-1).resolveWithJson({ ok: true, items: items('c', 5) });
  await flush();
  hint = hintButtons(doc);
  record('last_page_no_more', !hint.more, JSON.stringify(hint));
  record('last_page_hint_count_45', hint.text.includes(String(PAGE * 2 + 5)), hint.text);
  record('last_page_hint_no_more_word', hint.text.includes('没有更多'), hint.text);

  /* 4. 空页也算到底 */
  fireKey(doc, 'Enter', 'paging-empty');
  calls.at(-1).resolveWithJson({ ok: true, items: items('d', PAGE) });
  await flush();
  fireClick(doc, '[data-search-more]');
  calls.at(-1).resolveWithJson({ ok: true, items: [] });
  await flush();
  hint = hintButtons(doc);
  record('empty_page_exhausts', !hint.more && hint.text.includes('没有更多'), JSON.stringify(hint));

  /* 5. 失败不推进页码:再点仍请求 page=2 */
  fireKey(doc, 'Enter', 'paging-fail');
  calls.at(-1).resolveWithJson({ ok: true, items: items('e', PAGE) });
  await flush();
  fireClick(doc, '[data-search-more]');
  const failing = calls.at(-1);
  record('fail_requests_page_2', /[?&]page=2(?:&|$)/.test(failing.url), failing.url);
  failing.rejectWith(new Error('network down'));
  await flush();
  hint = hintButtons(doc);
  record('fail_keeps_more_button', hint.more, JSON.stringify(hint));
  record('fail_hint_says_error', hint.text.includes('加载更多失败'), hint.text);
  fireClick(doc, '[data-search-more]');
  const retry = calls.at(-1);
  record('fail_retry_same_page', /[?&]page=2(?:&|$)/.test(retry.url), retry.url);

  /* 6. 没实现 append 的目标不给按钮(避免点击后替换掉已有结果) */
  mod.registerSearchTarget('later', {
    kind: 'video',
    apply: noop,
    exit: noop,
  });
  doc._activePage = 'later';
  fireKey(doc, 'Enter', 'no-append');
  calls.at(-1).resolveWithJson({ ok: true, items: items('f', PAGE) });
  await flush();
  const noAppendHint = hintButtons(doc);
  record('no_append_no_button', !noAppendHint.more, JSON.stringify(noAppendHint));

  delete globalThis.document;
  delete globalThis.window;
  delete globalThis.localStorage;
  delete globalThis.fetch;

  if (failures) {
    console.log(`RESULT: FAIL ${failures}`);
    process.exitCode = 1;
  } else {
    console.log('RESULT: ALL PASS');
  }
}

run().catch((error) => {
  console.error('driver crashed:', error && error.stack || error);
  process.exitCode = 1;
});
