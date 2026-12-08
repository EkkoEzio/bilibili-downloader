/* 2026-12-07 复盘:前端五处「看着小、实际是坏的」的行为(零 npm 依赖,Node 18+)。

   从 static/js 里**抽真实源码**在 Node 里执行(不抄一份实现):

     1. 侧栏「下载」徽标:有进行中任务时必须真的显示——样式表里
        .nav-badge{display:none},JS 置 '' 等于删掉行内样式、退回隐藏;
     2. 任务卡就地更新:值没变不重写 .dp-status-live 里的状态标签
        (aria-live 区,SSE 每秒原样重写会让读屏反复播报);
     3. 有可见勾选时,需要整页重建的 SSE 补丁仍要做就地更新
        (否则用户勾着东西期间,所有进度条冻结);
     4. 解析在途时关闭抽屉:「解析」按钮必须复位(否则永久禁用);
     5. 自动检查状态行(两处 role="status"):文案没变不重写。

   退出码 0 且打印「RESULT: ALL PASS」= 全部通过。 */

const fs = await import('node:fs');
const { fileURLToPath } = await import('node:url');

const BASE = new URL('../../', import.meta.url);
const read = (rel) => fs.readFileSync(fileURLToPath(new URL(rel, BASE)), 'utf8');
const downloadsSrc = read('static/js/pages/downloads.js');
const newdlSrc = read('static/js/newdl.js');
const settingsSrc = read('static/js/settings.js');
const cssSrc = read('static/css/main.css');

/* 截 `function <name>(...) { ... }`(含花括号);先跳过形参默认值里的括号。 */
function functionSource(source, name, file) {
  const marker = source.indexOf('function ' + name + '(');
  if (marker < 0) throw new Error(file + ' 里找不到函数 ' + name);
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
  if (paramsEnd < 0) throw new Error(name + ' 参数括号不配平');
  const bodyStart = source.indexOf('{', paramsEnd);
  let depth = 0;
  for (let i = bodyStart; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error(name + ' 函数体花括号不配平');
}

/* 截 `const <name> = <字面量>;`(单行/多行字面量,内部不含分号)。 */
function constSource(source, name, file) {
  const pattern = new RegExp('(?:export\\s+)?const\\s+' + name + '\\s*=\\s*([^;]+);');
  const match = pattern.exec(source);
  if (!match) throw new Error(file + ' 里找不到常量 ' + name);
  return 'const ' + name + ' = ' + match[1] + ';';
}

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

/* 会数自己被写了几次的元素桩:textContent / className 每被赋值一次记一笔。 */
function countedEl(name, extra = {}) {
  return Object.assign({
    name,
    _text: '',
    textWrites: 0,
    _className: '',
    classWrites: 0,
    style: {},
    attrs: {},
    get textContent() { return this._text; },
    set textContent(value) { this.textWrites += 1; this._text = String(value); },
    get className() { return this._className; },
    set className(value) { this.classWrites += 1; this._className = String(value); },
    setAttribute(key, value) { this.attrs[key] = String(value); },
  }, extra);
}

function makeCard(id) {
  const els = {
    '.dp-bar': countedEl('bar'),
    '.dp-bar i': countedEl('barInner'),
    '.dp-pct': countedEl('pct'),
    '.dp-spd': countedEl('spd'),
    '.dp-eta': countedEl('eta'),
    '.status-tag': countedEl('tag'),
  };
  return { id, els, querySelector: (sel) => els[sel] || null };
}

function makeDoc({ cards = {}, byId = {} } = {}) {
  return {
    checkedVisible: false,
    getElementById(id) {
      if (Object.prototype.hasOwnProperty.call(byId, id)) return byId[id];
      if (id.startsWith('vt-')) return cards[id.slice(3)] || null;
      return null;
    },
    querySelectorAll(sel) {
      if (String(sel).includes('input[data-libid]:checked')) {
        return this.checkedVisible ? [{}] : [];
      }
      return [];
    },
  };
}

/* ---------- 下载页:徽标 / 就地更新 / 延迟重绘(抽真实源码) ---------- */

function buildDownloads(doc) {
  const body = [
    'const document = __doc;',
    'const state = { mode: "downloads", checked: new Set(["a"]), items: [], itemById: new Map(), shown: 0 };',
    "const LIB_PAGES = ['home', 'history', 'feed', 'subs', 'seasons', 'fav', 'later'];",
    'let _dirty = false;',
    'const calls = { renderPage: 0, replaceItems: 0, syncFilterControls: 0, loadStats: 0, loadDiskSpaceNotice: 0 };',
    'function applyTaskBadges() { return false; }',
    'function renderPage() { calls.renderPage += 1; }',
    'function replaceItems() { calls.replaceItems += 1; }',
    'function orderedTaskItems(tasks) { return tasks; }',
    'function syncFilterControls() { calls.syncFilterControls += 1; }',
    'function loadStats() { calls.loadStats += 1; }',
    'function loadDiskSpaceNotice() { calls.loadDiskSpaceNotice += 1; }',
    constSource(downloadsSrc, 'TASK_ACTIVE', 'downloads.js'),
    constSource(downloadsSrc, 'TASK_TERMINAL', 'downloads.js'),
    constSource(downloadsSrc, 'TASK_KNOWN', 'downloads.js'),
    constSource(downloadsSrc, 'TASK_STATUS_CN', 'downloads.js'),
    functionSource(downloadsSrc, 'normalizedStatus', 'downloads.js'),
    functionSource(downloadsSrc, 'hasVisibleChecks', 'downloads.js'),
    functionSource(downloadsSrc, 'updateBadge', 'downloads.js'),
    functionSource(downloadsSrc, 'updateTaskCard', 'downloads.js'),
    functionSource(downloadsSrc, 'commitTaskCollection', 'downloads.js'),
    'return { updateBadge, updateTaskCard, commitTaskCollection, state, calls, isDirty: () => _dirty, setDirty: (v) => { _dirty = v; } };',
  ].join('\n');
  return new Function('__doc', body)(doc);
}

/* 场景 1:徽标要真的显示。
   样式表里 .nav-badge{display:none};JS 写 style.display='' 等于删掉行内
   样式,元素继续按样式表隐藏——下载进行中侧栏什么都不显示(2026-12-07 审查)。 */
{
  const name = 'badge_actually_shows';
  try {
    if (!/\.nav-badge\s*\{[^}]*display\s*:\s*none/.test(cssSrc)) {
      throw new Error('前提变了:样式表里 .nav-badge 不再默认 display:none,本场景需复核');
    }
    const badge = countedEl('dl-badge');
    const api = buildDownloads(makeDoc({ byId: { 'dl-badge': badge } }));
    api.updateBadge([{ status: 'downloading' }, { status: 'queued' }, { status: 'done' }]);
    if (badge.style.display !== 'inline-block' || badge.textContent !== '2') {
      throw new Error('有进行中任务时徽标应显示并写 2,实际 display='
        + badge.style.display + ' text=' + badge.textContent);
    }
    api.updateBadge([{ status: 'done' }]);
    if (badge.style.display !== 'none') {
      throw new Error('没有进行中任务时徽标应隐藏,实际 display=' + badge.style.display);
    }
    api.updateBadge(Array.from({ length: 120 }, () => ({ status: 'downloading' })));
    if (badge.textContent !== '99+' || badge.style.display !== 'inline-block') {
      throw new Error('超过 99 应显示 99+,实际 ' + badge.textContent);
    }
    record(name, true, '进行中显示 inline-block、空闲隐藏、超 99 封顶 成立');
  } catch (error) {
    record(name, false, String(error && error.message || error));
  }
}

/* 场景 2:就地更新「值变才写」。
   SSE 每秒推一次同样的进度;状态标签在 .dp-status-live(aria-live)里,
   原样重写会让读屏反复播报。 */
{
  const name = 'task_card_writes_only_on_change';
  try {
    const card = makeCard('a');
    const api = buildDownloads(makeDoc({ cards: { a: card } }));
    const task = { task_id: 'a', status: 'downloading', progress: 10, speed: 1024, eta: 30 };
    api.updateTaskCard(task);
    api.updateTaskCard({ ...task });
    api.updateTaskCard({ ...task });
    const tag = card.els['.status-tag'];
    if (tag._text !== '下载中') throw new Error('状态标签文案不对: ' + tag._text);
    if (tag.textWrites !== 1) {
      throw new Error('三次同样的补丁,状态标签应只写 1 次,实际 ' + tag.textWrites + ' 次');
    }
    if (card.els['.dp-pct'].textWrites !== 1 || card.els['.dp-spd'].textWrites !== 1) {
      throw new Error('数值没变也不该重写');
    }
    api.updateTaskCard({ ...task, progress: 55, status: 'merging' });
    if (tag._text !== '合并中' || tag.textWrites !== 2 || tag.classWrites !== 2) {
      throw new Error('状态真变了必须写:文案=' + tag._text + ' 写入 ' + tag.textWrites + ' 次');
    }
    if (card.els['.dp-pct']._text !== '55%') throw new Error('进度变了必须更新');
    record(name, true, '同样的值不重写、变了才写 成立');
  } catch (error) {
    record(name, false, String(error && error.message || error));
  }
}

/* 场景 3:有可见勾选时,需要重建的补丁仍就地更新。
   整页重绘会丢勾选,所以推迟到取消勾选;但以前连 updateTaskCard 也一起
   跳过——用户勾着东西期间,任意一条任务换状态,所有进度条冻结。 */
{
  const name = 'deferred_rebuild_still_patches_cards';
  try {
    const cards = { a: makeCard('a'), b: makeCard('b') };
    const doc = makeDoc({ cards });
    const api = buildDownloads(doc);
    const before = { ...api.calls };
    doc.checkedVisible = true;
    const a2 = { task_id: 'a', status: 'downloading', progress: 55, speed: 2048, eta: 12 };
    const b2 = { task_id: 'b', status: 'merging', progress: 100, speed: 0, eta: 0 };
    api.commitTaskCollection([a2, b2], { forceRender: true, changedTasks: [a2, b2] });
    if (api.calls.renderPage !== before.renderPage) {
      throw new Error('有可见勾选时不得整页重绘(会丢勾选)');
    }
    if (!api.isDirty()) throw new Error('重绘应被标记为待办');
    if (cards.a.els['.dp-pct']._text !== '55%') {
      throw new Error('勾选期间已存在卡片的进度没有就地更新,实际 ' + cards.a.els['.dp-pct']._text);
    }
    if (cards.b.els['.status-tag']._text !== '合并中') {
      throw new Error('状态标签没有就地更新,实际 ' + cards.b.els['.status-tag']._text);
    }
    if (cards.b.els['.dp-eta']._text !== '') {
      throw new Error('卡住时「剩余 Ns」应被清掉,实际 ' + cards.b.els['.dp-eta']._text);
    }
    // 取消勾选之后:待办的重绘照常发生
    doc.checkedVisible = false;
    api.commitTaskCollection([a2, b2], { forceRender: true, changedTasks: [] });
    if (api.calls.renderPage !== before.renderPage + 1 || api.isDirty()) {
      throw new Error('取消勾选后应补一次整页重绘');
    }
    record(name, true, '勾选期间不重绘但就地更新、取消勾选后补重绘 成立');
  } catch (error) {
    record(name, false, String(error && error.message || error));
  }
}

/* 场景 4:解析在途时关抽屉,「解析」按钮必须复位。
   关抽屉会让解析请求中止并推进代际;parseVideo 的 finally 只认当前代际,
   不再复位按钮——按钮带着「解析中…」永久禁用(2026-12-07 审查)。 */
{
  const name = 'drawer_close_resets_parse_button';
  try {
    const marker = "document.addEventListener('drawer:closed'";
    const start = newdlSrc.indexOf(marker);
    if (start < 0) throw new Error('newdl.js 里找不到 drawer:closed 监听');
    const snippet = newdlSrc.slice(start).trim();
    const btn = { id: 'parse-btn', disabled: true, textContent: '解析中…' };
    const controller = { aborted: false, abort() { this.aborted = true; } };
    const body = [
      'const document = { handlers: [],',
      '  addEventListener(type, handler) { if (type === "drawer:closed") this.handlers.push(handler); },',
      '  getElementById(id) { return id === "parse-btn" ? __btn : null; } };',
      'let _parseGeneration = 7;',
      'let _parseController = __controller;',
      'const seen = { partCancelled: 0, busy: [] };',
      'function cancelPartRequest() { seen.partCancelled += 1; }',
      'function setBusy(el, busy) { seen.busy.push([el.id, busy]); }',
      snippet,
      'return { document, seen, generation: () => _parseGeneration, controller: () => _parseController };',
    ].join('\n');
    const api = new Function('__btn', '__controller', body)(btn, controller);
    if (api.document.handlers.length !== 1) throw new Error('drawer:closed 监听没有装上');
    api.document.handlers[0]();
    if (api.controller() !== null || !controller.aborted) {
      throw new Error('在途解析请求应被中止并丢弃');
    }
    if (api.generation() !== 8) throw new Error('代际应推进,阻止旧响应提交');
    if (api.seen.partCancelled !== 1) throw new Error('分 P 请求也应取消');
    if (api.seen.busy.length !== 1 || api.seen.busy[0][0] !== 'parse-btn' || api.seen.busy[0][1] !== false) {
      throw new Error('关抽屉时应复位「解析」按钮 setBusy(parse-btn, false),实际 ' + JSON.stringify(api.seen.busy));
    }
    record(name, true, '关抽屉:中止请求 + 推进代际 + 复位解析按钮 成立');
  } catch (error) {
    record(name, false, String(error && error.message || error));
  }
}

/* 场景 6:下载页启动自检警示条(2026-12-08 复盘 F2)。
   /api/health 的自检条目此前在界面上没有任何出口(只进诊断导出);
   checkStartupNotices 进页读一次,有条目按 kind 翻译、去重后显示,
   没条目保持隐藏;关闭只藏本次(自检每次启动重新判定,不做已读记忆)。 */
{
  const name = 'startup_notices_reach_the_downloads_page';
  try {
    const warn = countedEl('dl-health-warn');
    warn.hidden = true;
    const text = countedEl('dl-health-warn-text');
    const body = [
      'const document = { getElementById(id) { return id === "dl-health-warn" ? __warn : id === "dl-health-warn-text" ? __text : null; } };',
      'let __payload = null;',
      'const getJSON = () => Promise.resolve(__payload);',
      constSource(downloadsSrc, 'HEALTH_WARN_KINDS', 'downloads.js'),
      functionSource(downloadsSrc, 'healthWarnText', 'downloads.js'),
      functionSource(downloadsSrc, 'checkStartupNotices', 'downloads.js'),
      'return { check: (payload) => { __payload = payload; return checkStartupNotices(); } };',
    ].join('\n');
    const api = new Function('__warn', '__text', body)(warn, text);
    await api.check({ ok: true, notices: [] });
    if (warn.hidden !== true) throw new Error('无自检条目时警示条必须保持隐藏');
    await api.check({ ok: true, notices: [
      { kind: 'corrupt_backup', detail: 'd: tasks.json 已损坏备份', file: 'tasks.json', backup: 'tasks.json.corrupt-1' },
      { kind: 'download_dir_fallback', detail: 'd: 下载目录回退', configured_folding: '~/挂载点/downloads', fallback: '~/Downloads/bilibili' },
      { kind: 'corrupt_backup', detail: 'd: tasks.json 已损坏备份', file: 'tasks.json', backup: 'tasks.json.corrupt-1' },
    ] });
    if (warn.hidden !== false) throw new Error('有自检条目时警示条必须显示');
    if (text.textWrites !== 1) {
      throw new Error('文案只应写一次,实际 text=' + text.textWrites);
    }
    if (!text._text.includes('tasks.json') || !text._text.includes('备份')) {
      throw new Error('损坏备份条目必须翻译成人话: ' + text._text);
    }
    if (!text._text.includes('回退')) throw new Error('目录回退条目必须说明去向');
    if ((text._text.match(/备份为/g) || []).length !== 1) {
      throw new Error('重复的 corrupt_backup 应去重,实际: ' + text._text);
    }
    await api.check({ ok: true, notices: [] });
    if (warn.hidden !== true) throw new Error('自检清空后警示条应收起');
    record(name, true, '自检条目进下载页:翻译/去重/空表隐藏 成立');
  } catch (error) {
    record(name, false, String(error && error.message || error));
  }
}

/* 场景 5:自动检查状态行文案没变不重写。
   账号抽屉打开期间每 5 秒轮询一次,两处 role="status" 的 live region 被
   原样重写,读屏反复播报同一句(2026-12-07 审查)。 */
{
  const name = 'auto_refresh_status_writes_only_on_change';
  try {
    const first = countedEl('auto-refresh-status');
    const second = countedEl('auto-refresh-subs-status');
    const body = [
      'const document = { getElementById(id) { return id === "auto-refresh-status" ? __first : id === "auto-refresh-subs-status" ? __second : null; } };',
      'let __payload = null;',
      'const getJSON = () => Promise.resolve(__payload);',
      functionSource(settingsSrc, 'formatStatusTime', 'settings.js'),
      functionSource(settingsSrc, 'renderAutoRefreshStatus', 'settings.js'),
      functionSource(settingsSrc, 'setTextIfChanged', 'settings.js'),
      functionSource(settingsSrc, 'loadAutoRefreshStatus', 'settings.js'),
      'return { load: (payload) => { __payload = payload; return loadAutoRefreshStatus(); } };',
    ].join('\n');
    const api = new Function('__first', '__second', body)(first, second);
    const idle = { running: false, scheduler_running: true, next_run_at: 1900000000, last_enqueued: 2 };
    const run = (payload) => api.load(payload);
    await run(idle);
    await run({ ...idle });
    await run({ ...idle });
    if (first.textWrites !== 1 || second.textWrites !== 1) {
      throw new Error('三次同样的轮询应各写 1 次,实际 ' + first.textWrites + ' / ' + second.textWrites);
    }
    if (!first._text.includes('下次检查')) throw new Error('文案不对: ' + first._text);
    await run({ ...idle, running: true });
    if (first.textWrites !== 2 || !first._text.includes('正在检查')) {
      throw new Error('状态真变了必须写,实际 ' + first.textWrites + ' 次: ' + first._text);
    }
    record(name, true, '同样的轮询结果不重写、变了才写 成立');
  } catch (error) {
    record(name, false, String(error && error.message || error));
  }
}

const failed = results.filter(r => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
