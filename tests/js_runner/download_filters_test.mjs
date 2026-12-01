/* PROD-11 下载记录筛选 —— 行为驱动(零 npm 依赖,Node 18+ 原生 ESM)。

   从 static/js/pages/downloads.js 与 static/js/lib.js 里**抽真实源码**
   在 Node 里执行(不抄一份实现):

     1. 各状态分段过滤正确(全部 / 进行中 / 已完成 / 失败与中断);
     2. 状态 × UP 叠加;
     3. 文本过滤叠加(顶栏搜索);
     4. 筛选后空态文案:说清是「被筛选条件挡掉了」,不是「没有记录」;
     5. 切换筛选不改变已完成项的相对顺序(不按时间重排);
     6. 进行中任务仍在置顶(切筛选不顶动进行中的位置);
     7. 筛选状态记忆与清除(localStorage 键 + 清除按钮)。

   退出码 0 且打印「RESULT: ALL PASS」= 全部通过。 */

const fs = await import('node:fs');
const { fileURLToPath } = await import('node:url');

const BASE = new URL('../../', import.meta.url);
const DOWNLOADS_JS = process.argv[2]
  || fileURLToPath(new URL('static/js/pages/downloads.js', BASE));
const LIB_JS = process.argv[3]
  || fileURLToPath(new URL('static/js/lib.js', BASE));

const downloadsSrc = fs.readFileSync(DOWNLOADS_JS, 'utf8');
const libSrc = fs.readFileSync(LIB_JS, 'utf8');
const utilSrc = fs.readFileSync(fileURLToPath(new URL('static/js/util.js', BASE)), 'utf8');

/* 截 `function <name>(...) { ... }`(含花括号);先跳过形参默认值里的括号。
   被抽的函数体内没有不平衡的花括号,朴素配平足够。 */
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

/* 截 `const <name> = <字面量>;`(数组 / 字符串 / 数字都算)。
   断言到分号为止——这些常量都是单行字面量,不含函数调用。 */
function constSource(source, name, file) {
  const pattern = new RegExp('(?:export\\s+)?const\\s+' + name + '\\s*=\\s*([^;]+);');
  const match = pattern.exec(source);
  if (!match) throw new Error(file + ' 里找不到常量 ' + name);
  return `const ${name} = ${match[1]};`;
}

/* 截一段普通源码(按起止标记切片)。 */
function sliceSource(source, from, to, file) {
  const start = source.indexOf(from);
  if (start < 0) throw new Error(file + ' 里找不到标记 ' + from);
  const end = source.indexOf(to, start);
  if (end < 0) throw new Error(file + ' 里找不到标记 ' + to);
  return source.slice(start, end);
}

/* ---------- 最小 DOM 桩 ---------- */

/* localStorage:一个普通 Map 做的本机记忆。 */
function makeStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => { map.set(key, String(value)); },
    removeItem: (key) => { map.delete(key); },
    dump: () => Object.fromEntries(map),
  };
}

/* 元素桩:只实现筛选控件用到的那几个属性。 */
function makeEl(id, extra = {}) {
  return Object.assign({
    id,
    innerHTML: '',
    value: '',
    hidden: false,
    dataset: {},
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, on) { if (on) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
  }, extra);
}

/* ---------- 组装下载页的筛选逻辑(抽真实源码) ---------- */

const DOWNLOADS_FUNCTIONS = [
  'normalizedStatus',
  'statusBucket',
  'normStatusFilter',
  'readMemory',
  'writeMemory',
  'restoreFilterMemory',
  'persistFilterMemory',
  'filterActive',
  'taskFilterPasses',
  'collectUpNames',
  'clearFilters',
  'filterEmptyHint',
  'statusSegmentsHtml',
  'upOptionsHtml',
];

const DOWNLOADS_CONSTS = [
  'TASK_ACTIVE',
  'TASK_TERMINAL',
  'TASK_KNOWN',
  'STATUS_FILTER_SEGMENTS',
  'STATUS_BUCKET_ACTIVE',
  'STATUS_BUCKET_DONE',
  'STATUS_BUCKET_FAILED',
  'FILTER_STATUS_KEY',
  'FILTER_UP_KEY',
];

function buildDownloads(storage) {
  const body = [
    'const localStorage = __storage;',
    'const state = { mode: "downloads", view: "grid", items: [], itemById: new Map(), shown: 0, checked: new Set() };',
    functionSource(utilSrc, 'escapeHtml', 'util.js'),
    'const escapeAttr = escapeHtml;',
    'const dlFilter = { status: "all", up: "" };',
    DOWNLOADS_CONSTS.map((name) => constSource(downloadsSrc, name, 'downloads.js')).join('\n'),
    DOWNLOADS_FUNCTIONS.map((name) => functionSource(downloadsSrc, name, 'downloads.js')).join('\n'),
    'return {',
    '  dlFilter,',
    '  state,',
    `  ${DOWNLOADS_FUNCTIONS.join(', ')},`,
    '};',
  ].join('\n');
  return new Function('__storage', body)(storage);
}

/* ---------- 组装 lib.js 的 visiblePairs(抽真实源码) ---------- */

function buildLib(itemFilter, itemFilterActive) {
  const body = [
    'const state = { mode: "downloads", view: "grid", items: [], itemById: new Map(), shown: 0, checked: new Set() };',
    'let __ctrl = {};',
    'const page = () => __ctrl;',
    'const itemBusinessId = (it) => "task:" + String(it.task_id || it.title || "");',
    functionSource(libSrc, 'matchesQuery', 'lib.js'),
    functionSource(libSrc, 'activeItemFilter', 'lib.js'),
    functionSource(libSrc, 'itemFilterPasses', 'lib.js'),
    functionSource(libSrc, 'visiblePairs', 'lib.js'),
    'return {',
    '  setCtrl: (c) => { __ctrl = c; },',
    '  setItems: (items) => { state.items = items; },',
    '  setShown: (n) => { state.shown = n; },',
    '  visiblePairs: (q) => visiblePairs(q),',
    '};',
  ].join('\n');
  const api = new Function(body)();
  api.setCtrl({ itemFilter, itemFilterActive });
  return api;
}

/* ---------- 断言工具 ---------- */

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

/* ---------- 测试数据 ---------- */

/* 一份混合快照:进行中 2 条、已完成 4 条、失败/中断/取消 3 条。
   「进行中」在前(置顶),其余按时间倒序(finished_at 大 → 小)。 */
const TASKS = [
  { task_id: 'a1', status: 'downloading', uploader: 'UP甲', title: '甲-进行中-1', finished_at: 100 },
  { task_id: 'a2', status: 'queued', uploader: 'UP乙', title: '乙-排队', finished_at: 90 },
  { task_id: 'b1', status: 'done', uploader: 'UP甲', title: '甲-已完成-新', finished_at: 80 },
  { task_id: 'b2', status: 'done', uploader: 'UP乙', title: '乙-已完成', finished_at: 70 },
  { task_id: 'b3', status: 'done', uploader: 'UP丙', title: '丙-已完成', finished_at: 60 },
  { task_id: 'b4', status: 'done', uploader: 'UP甲', title: '甲-已完成-旧', finished_at: 50 },
  { task_id: 'c1', status: 'failed', uploader: 'UP乙', title: '乙-失败', finished_at: 40 },
  { task_id: 'c2', status: 'interrupted', uploader: 'UP丙', title: '丙-中断', finished_at: 30 },
  { task_id: 'c3', status: 'cancelled', uploader: 'UP甲', title: '甲-已取消', finished_at: 20 },
];

const items = TASKS.map((t) => Object.assign({}, t));
const byId = (list) => list.map((pair) => pair.id.replace(/^task:/, ''));

function makeFilter(storage, status = 'all', up = '') {
  const api = buildDownloads(storage);
  api.dlFilter.status = status;
  api.dlFilter.up = up;
  const lib = buildLib((item) => api.taskFilterPasses(item), () => api.filterActive());
  lib.setItems(items);
  lib.setShown(items.length);
  return { api, lib };
}

/* ---------- 场景 1:各状态分段过滤正确 ---------- */
{
  const storage = makeStorage();
  const { api, lib } = makeFilter(storage, 'active');
  const got = byId(lib.visiblePairs(''));
  const want = ['a1', 'a2'];
  record('filter_active_segment', JSON.stringify(got) === JSON.stringify(want),
    '进行中段应只剩 ' + JSON.stringify(want) + ',实际 ' + JSON.stringify(got));

  const done = byId(lib.visiblePairs(''));
  const doneApi = makeFilter(storage, 'done');
  doneApi.lib.setItems(items);
  const doneGot = byId(doneApi.lib.visiblePairs(''));
  const doneWant = ['b1', 'b2', 'b3', 'b4'];
  record('filter_done_segment', JSON.stringify(doneGot) === JSON.stringify(doneWant),
    '已完成段应只剩 ' + JSON.stringify(doneWant) + ',实际 ' + JSON.stringify(doneGot));

  const failApi = makeFilter(storage, 'failed');
  failApi.lib.setItems(items);
  const failGot = byId(failApi.lib.visiblePairs(''));
  const failWant = ['c1', 'c2', 'c3'];
  record('filter_failed_segment', JSON.stringify(failGot) === JSON.stringify(failWant),
    '失败与中断段应含 failed/interrupted/cancelled,实际 ' + JSON.stringify(failGot));

  const allApi = makeFilter(storage, 'all');
  allApi.lib.setItems(items);
  const allGot = byId(allApi.lib.visiblePairs(''));
  record('filter_all_segment', allGot.length === items.length,
    '全部段应显示全部 ' + items.length + ' 条,实际 ' + allGot.length);
}

/* ---------- 场景 2:状态 × UP 叠加 ---------- */
{
  const storage = makeStorage();
  const { api, lib } = makeFilter(storage, 'done', 'UP甲');
  const got = byId(lib.visiblePairs(''));
  const want = ['b1', 'b4'];
  record('filter_status_and_up', JSON.stringify(got) === JSON.stringify(want),
    '已完成 × UP甲 应只剩 ' + JSON.stringify(want) + ',实际 ' + JSON.stringify(got));

  const empty = makeFilter(storage, 'failed', 'UP丙');
  empty.lib.setItems(items);
  const emptyGot = byId(empty.lib.visiblePairs(''));
  record('filter_status_and_up_empty', emptyGot.length === 1 && emptyGot[0] === 'c2',
    '失败与中断 × UP丙 应只剩 c2,实际 ' + JSON.stringify(emptyGot));
}

/* ---------- 场景 3:文本过滤叠加 ---------- */
{
  const storage = makeStorage();
  const { api, lib } = makeFilter(storage, 'done');
  const got = byId(lib.visiblePairs('乙'));
  record('filter_text_overlay', JSON.stringify(got) === JSON.stringify(['b2']),
    '已完成 × 文本「乙」应只剩 b2,实际 ' + JSON.stringify(got));

  const both = makeFilter(storage, 'done', 'UP甲');
  both.lib.setItems(items);
  const bothGot = byId(both.lib.visiblePairs('已完成-新'));
  record('filter_text_overlay_with_up',
    JSON.stringify(bothGot) === JSON.stringify(['b1']),
    '已完成 × UP甲 × 文本「已完成-新」应只剩 b1,实际 ' + JSON.stringify(bothGot));

  const none = makeFilter(storage, 'done');
  none.lib.setItems(items);
  const noneGot = byId(none.lib.visiblePairs('不存在的关键词'));
  record('filter_text_zero_match', noneGot.length === 0,
    '文本 0 结果应为空,实际 ' + JSON.stringify(noneGot));
}

/* ---------- 场景 4:筛选后空态文案 ---------- */
{
  const storage = makeStorage();
  const { api } = makeFilter(storage, 'failed', 'UP甲');
  const hint = api.filterEmptyHint('还没有下载记录，点右上角「新建下载」开始');
  const saysFiltered = hint.includes('筛选') && hint.includes('UP甲');
  const notSaysNoRecords = !hint.includes('还没有下载记录');
  record('empty_hint_filtered', saysFiltered && notSaysNoRecords,
    '筛选后空态要说清被筛掉: ' + hint);

  const none = makeFilter(storage, 'all');
  const base = none.api.filterEmptyHint('还没有下载记录，点右上角「新建下载」开始');
  record('empty_hint_unfiltered', base === '还没有下载记录，点右上角「新建下载」开始',
    '没筛选时保留原空态文案: ' + base);
}

/* ---------- 场景 5:切筛选不重排已完成列表 ---------- */
{
  const storage = makeStorage();
  const before = makeFilter(storage, 'all');
  before.lib.setItems(items);
  const beforeIds = byId(before.lib.visiblePairs(''));

  const after = makeFilter(storage, 'done');
  after.lib.setItems(items);
  const afterIds = byId(after.lib.visiblePairs(''));

  const beforeDone = beforeIds.filter((id) => id.startsWith('b'));
  const afterDone = afterIds.filter((id) => id.startsWith('b'));
  record('filter_keeps_done_order',
    JSON.stringify(beforeDone) === JSON.stringify(afterDone) && beforeDone.length > 1,
    '切筛选后已完成项相对顺序应不变:' + JSON.stringify(beforeDone) + ' → ' + JSON.stringify(afterDone));

  /* 再切回「全部」,顺序也要一样(来回切不抖动)。 */
  const back = makeFilter(storage, 'all');
  back.lib.setItems(items);
  const backIds = byId(back.lib.visiblePairs(''));
  record('filter_roundtrip_order', JSON.stringify(beforeIds) === JSON.stringify(backIds),
    '切回「全部」顺序应复原:' + JSON.stringify(beforeIds) + ' → ' + JSON.stringify(backIds));
}

/* ---------- 场景 6:进行中任务仍在置顶 ---------- */
{
  const storage = makeStorage();
  const { api, lib } = makeFilter(storage, 'all');
  const got = byId(lib.visiblePairs(''));
  const actives = got.filter((id) => id === 'a1' || id === 'a2');
  record('active_stays_on_top',
    actives.length === 2 && got.indexOf('a1') < got.indexOf('b1'),
    '进行中应在已完成之前:' + JSON.stringify(got));

  /* 切到「进行中」段,进行中的相对顺序也不变。 */
  const only = makeFilter(storage, 'active');
  only.lib.setItems(items);
  const onlyGot = byId(only.lib.visiblePairs(''));
  record('active_segment_order',
    JSON.stringify(onlyGot) === JSON.stringify(['a1', 'a2']),
    '进行中段顺序应与快照一致: ' + JSON.stringify(onlyGot));
}

/* ---------- 场景 7:筛选状态记忆与清除 ---------- */
{
  const storage = makeStorage();
  const { api } = makeFilter(storage, 'done', 'UP甲');
  api.persistFilterMemory();
  const dump = storage.dump();
  const statusKey = Object.keys(dump).find((k) => k.includes('status'));
  const upKey = Object.keys(dump).find((k) => k.includes('up'));
  record('filter_memory_written', !!statusKey && !!upKey && dump[statusKey] === 'done'
    && dump[upKey] === 'UP甲', '记忆键应落盘: ' + JSON.stringify(dump));

  /* 新会话(新 storage,同一份落盘数据)恢复后筛选仍在。 */
  const storage2 = makeStorage(dump);
  const restored = buildDownloads(storage2);
  restored.restoreFilterMemory();
  record('filter_memory_restored',
    restored.dlFilter.status === 'done' && restored.dlFilter.up === 'UP甲',
    '刷新后应恢复筛选: ' + JSON.stringify(restored.dlFilter));

  /* 清除:一键回到「全部 / 不限 UP」,并把记忆清掉。 */
  const cleared = restored.clearFilters();
  const dump2 = storage2.dump();
  record('filter_clear_resets',
    cleared.status === 'all' && cleared.up === '' && !cleared.status !== undefined
    && restored.filterActive() === false,
    '清除后应回到全部: ' + JSON.stringify(cleared));
  record('filter_clear_memory',
    Object.values(dump2).every((v) => !v),
    '清除后记忆应清空: ' + JSON.stringify(dump2));
}

/* ---------- 场景 8:UP 选项来源与去重 ---------- */
{
  const storage = makeStorage();
  const { api } = makeFilter(storage);
  const names = api.collectUpNames(items);
  record('up_names_deduped',
    JSON.stringify(names) === JSON.stringify(['UP甲', 'UP乙', 'UP丙']),
    'UP 名应去重且保序: ' + JSON.stringify(names));

  const html = api.upOptionsHtml(names, 'UP乙');
  record('up_options_html',
    html.includes('全部 UP') && html.includes('value="UP乙"') && html.includes('selected'),
    '下拉应有「全部 UP」与选中项: ' + html);

  const html2 = api.upOptionsHtml(names, '已消失的UP');
  record('up_options_keep_missing_selected',
    html2.includes('value="已消失的UP"') && html2.includes('selected'),
    '快照里没有的当前 UP 也要保留在选项里: ' + html2);
}

/* ---------- 场景 9:状态分段 HTML 用既有沙发形态 ---------- */
{
  const storage = makeStorage();
  const { api } = makeFilter(storage, 'failed');
  const html = api.statusSegmentsHtml('failed');
  record('status_segments_html',
    html.includes('uc-auto-pill') && html.includes('data-dl-filter-status="failed"')
    && html.includes('aria-pressed="true"') && html.includes('全部')
    && html.includes('进行中') && html.includes('已完成') && html.includes('失败与中断'),
    '状态分段应是既有沙发形态: ' + html);
}

/* ---------- 场景 10:「全部」段走原窗口语义(不一次渲染全部历史) ---------- */
{
  const storage = makeStorage();
  /* 没有筛选条件时,visiblePairs 必须按 state.shown 截断——
     否则下载页一次把几千条历史任务全渲染出来。 */
  const { api, lib } = makeFilter(storage, 'all');
  lib.setShown(4);
  const got = byId(lib.visiblePairs(''));
  record('filter_all_keeps_window', got.length === 4,
    '「全部」应按 shown 窗口截断,实际 ' + got.length + ' 条');

  /* 筛选生效时才走「命中即全展示」。 */
  const filtered = makeFilter(storage, 'done');
  filtered.lib.setShown(4);
  const filteredGot = byId(filtered.lib.visiblePairs(''));
  record('filter_active_ignores_window', filteredGot.length === 4,
    '已完成段共 4 条,应全部命中(不受 shown 窗口限制),实际 ' + filteredGot.length);
}

/* ---------- 汇总 ---------- */
const failed = results.filter((r) => !r.pass);
if (failed.length) {
  console.error('\nFAILURES:');
  for (const f of failed) console.error(' - ' + f.name + ' :: ' + f.detail);
  process.exit(1);
}
console.log('\nRESULT: ALL PASS');
