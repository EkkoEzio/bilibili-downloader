/* TECH-15 认证上下文一致性(2026-12-01):Node 最小 DOM 桩真实执行
   follow.js,锁住「切账号后在途关注响应不落地」这条行为。

   背景:follow.js 的注释一直声称「账号已切换时请求是旧账号发的,结果也绝不入
   缓存」,但代码里**没有任何账号代际判断**——clearAuthBoundCache 只清缓存与
   定时器,在途请求返回后仍会把旧账号的关注态写回 statusByMid 与 DOM 胶囊。
   (A 账号已关注 / B 账号未关注的 UP,在 B 登录后显示「已关注」,点一下就把
   取关发给 B。)

   本驱动用真实的 follow.js 模块代码跑三件事:
     1. 切账号后在途响应**不落地**:不进 statusByMid、不改 DOM 胶囊;
     2. 没切账号的正常响应照常落地(别把功能改死);
     3. 丢弃的批次会重新排队,新账号下再查一次(否则关注态永远停在未知)。

   由 pytest(tests/test_auth_context.py)以 node 子进程驱动:退出码 0 = 全部
   断言通过,stdout 逐行打印场景结果。
   桩只有这一个文件,不得依赖 npm 包(项目无 node_modules)。
*/
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

/* ---------- 时间缩放(TECH-16:2026-12-01) ----------

   follow.js 的批次合并定时器是 60ms(`setTimeout(flush, 60)`),驱动要等
   它到期才能看到请求发出。与 player 驱动同理,把 setTimeout 的时长统一
   缩到 1/20:驱动自己的等待与产品定时器**同比缩放**,先后顺序与比例不变。

   被测语义一条没少:等的是同一个事件(定时器到期),不是「等够时长就
   假设它会发生」。 */
const TIME_SCALE = 1 / 20;
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;

globalThis.setTimeout = (fn, delay, ...args) =>
  realSetTimeout(fn, Math.max(1, Math.round((delay || 0) * TIME_SCALE)), ...args);
globalThis.clearTimeout = (handle) => realClearTimeout(handle);

/* ---------- 最小 DOM 桩 ---------- */

const noop = () => {};

function makeClassList() {
  const set = new Set();
  return {
    add: (...names) => names.forEach(n => set.add(n)),
    remove: (...names) => names.forEach(n => set.delete(n)),
    contains: n => set.has(n),
    toggle: (n, force) => {
      const on = force === undefined ? !set.has(n) : !!force;
      if (on) set.add(n); else set.delete(n);
      return on;
    },
  };
}

/* 关注胶囊桩:data-mid / data-followed / textContent 都要可断言。 */
function makeChip(mid) {
  const target = {
    dataset: { mid: String(mid) },
    classList: makeClassList(),
    attributes: {},
    _textContent: '',
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name]; },
    removeAttribute(name) { delete this.attributes[name]; },
    addEventListener() {},
    removeEventListener() {},
    closest() { return null; },
    disabled: false,
  };
  return new Proxy(target, {
    get(obj, key) {
      if (key in obj) return obj[key];
      if (key === 'textContent') return obj._textContent;
      return undefined;
    },
    set(obj, key, value) {
      if (key === 'textContent') { obj._textContent = String(value); return true; }
      obj[key] = value;
      return true;
    },
  });
}

function makeDocumentStub(chips) {
  const docListeners = [];
  return {
    _listeners: docListeners,
    _chips: chips,
    getElementById() { return null; },
    querySelector() { return null; },
    querySelectorAll(selector) {
      if (selector === '.vi-follow' || selector === '.vi-follow[data-mid]') {
        return chips.slice();
      }
      return [];
    },
    addEventListener(type, handler) { docListeners.push({ type, handler }); },
    removeEventListener() {},
    createElement() {
      return { classList: makeClassList(), setAttribute() {}, appendChild() {} };
    },
    body: { appendChild() {} },
  };
}

function makeWindowStub() {
  return { addEventListener: noop, removeEventListener: noop, dispatchEvent: noop };
}

/* fetch 桩:每次调用挂起,测试手动放行 payload。 */
function makeFetchStub() {
  const calls = [];
  const fetchStub = (url, opts) => {
    let resolveFetch, rejectFetch;
    const promise = new Promise((resolve, reject) => {
      resolveFetch = resolve;
      rejectFetch = reject;
    });
    calls.push({
      url, opts: opts || {},
      resolveWithJson: payload => resolveFetch({
        ok: true, status: 200, json: () => Promise.resolve(payload),
      }),
      reject: reason => rejectFetch(reason),
    });
    return promise;
  };
  return { fetchStub, calls };
}

/* ---------- 场景执行 ---------- */

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

async function flushMicrotasks() {
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    await new Promise(r => setTimeout(r, 5));
  }
}

/* follow.js 的 flush 用 60ms 定时器合并同一批渲染;驱动要等得起。 */
async function waitFor(ms) {
  await new Promise(r => setTimeout(r, ms));
}

/* 派发 auth:changed(与 login.js 的 emitAuthChange 同形:detail 带
   incarnation + generation)。 */
function fireAuthChanged(doc, incarnation, generation) {
  doc._listeners
    .filter(l => l.type === 'auth:changed')
    .forEach(l => l.handler({
      detail: {
        previousGeneration: generation - 1,
        generation,
        incarnation,
        source: 'qr',
        authenticated: true,
        loggedIn: true,
      },
    }));
}

/* 每个场景用**独立的模块实例**:ES module 按 URL 缓存,同一 URL 的第二次
   import 拿回同一个实例(模块级的 statusByMid / authVersion 会串场)。
   查询串只影响 follow.js 自身,相对导入 ./net.js 的解析不受影响。 */
let moduleSeq = 0;
async function importFollowFresh() {
  moduleSeq += 1;
  const url = pathToFileURL(path.join(jsRoot, 'follow.js')).href
    + '?tech15=' + moduleSeq;
  return import(url);
}

/* 场景 1:切账号后在途响应不落地(不入缓存、不改 DOM) */
async function caseStaleResponseDiscarded() {
  const chips = [makeChip(1001), makeChip(1002)];
  const doc = makeDocumentStub(chips);
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = { getItem: () => null, setItem: noop, removeItem: noop };
  const { fetchStub, calls } = makeFetchStub();
  globalThis.fetch = fetchStub;
  try {
    const mod = await importFollowFresh();

    // 先让模块认领一个账号(A),再发起关注状态查询。
    fireAuthChanged(doc, 'a'.repeat(32), 1);
    mod.refreshFollowChips();
    await waitFor(120);
    await flushMicrotasks();
    const firstCall = calls[calls.length - 1];
    if (!firstCall) return record('stale_response_discarded', false, '没有发起关注状态请求');

    // 请求在途时切到账号 B。
    fireAuthChanged(doc, 'b'.repeat(32), 2);

    // A 的响应这时才回来:旧账号的关注态绝不能落地。
    firstCall.resolveWithJson({
      ok: true, logged_in: true,
      statuses: { 1001: true, 1002: true },
    });
    await flushMicrotasks();

    const chip = chips[0];
    if (chip.dataset.followed === '1') {
      return record('stale_response_discarded', false,
        '旧账号的响应仍写进了 DOM 胶囊(dataset.followed=' + chip.dataset.followed + ')');
    }
    if (chip.textContent === '已关注') {
      return record('stale_response_discarded', false,
        '旧账号的响应仍改了胶囊文案:' + chip.textContent);
    }
    // 缓存里也不能有旧状态:refreshFollowChips 命中缓存时会**同步**把
    // statusByMid 里的值贴回胶囊。调用它之后同步检查胶囊即可判定。
    mod.refreshFollowChips();
    if (chip.dataset.followed === '1') {
      return record('stale_response_discarded', false,
        '旧账号的结果进了 statusByMid(重新渲染时直接命中缓存贴回「已关注」)');
    }
    record('stale_response_discarded', true,
      '切账号后旧响应既未改 DOM 也未进缓存 成立');
  } finally {
    delete globalThis.document; delete globalThis.window;
    delete globalThis.localStorage; delete globalThis.fetch;
  }
}

/* 场景 2:没切账号的正常响应照常落地(别把功能改死) */
async function caseNormalResponseLands() {
  const chips = [makeChip(2001)];
  const doc = makeDocumentStub(chips);
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = { getItem: () => null, setItem: noop, removeItem: noop };
  const { fetchStub, calls } = makeFetchStub();
  globalThis.fetch = fetchStub;
  try {
    const mod = await importFollowFresh();

    fireAuthChanged(doc, 'c'.repeat(32), 5);
    mod.refreshFollowChips();
    await waitFor(120);
    await flushMicrotasks();
    const call = calls[calls.length - 1];
    if (!call) return record('normal_response_lands', false, '没有发起关注状态请求');

    call.resolveWithJson({ ok: true, logged_in: true, statuses: { 2001: true } });
    await flushMicrotasks();

    const chip = chips[0];
    if (chip.dataset.followed !== '1') {
      return record('normal_response_lands', false,
        '同账号的正常响应没落地(dataset.followed=' + chip.dataset.followed + ')');
    }
    if (chip.textContent !== '已关注') {
      return record('normal_response_lands', false, '胶囊文案不对:' + chip.textContent);
    }
    record('normal_response_lands', true, '同账号响应正常落地 成立');
  } finally {
    delete globalThis.document; delete globalThis.window;
    delete globalThis.localStorage; delete globalThis.fetch;
  }
}

/* 场景 3:丢弃的批次重新排队,新账号下再查一次 */
async function caseDiscardedBatchRequeued() {
  const chips = [makeChip(3001)];
  const doc = makeDocumentStub(chips);
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = { getItem: () => null, setItem: noop, removeItem: noop };
  const { fetchStub, calls } = makeFetchStub();
  globalThis.fetch = fetchStub;
  try {
    const mod = await importFollowFresh();

    fireAuthChanged(doc, 'd'.repeat(32), 1);
    mod.refreshFollowChips();
    await waitFor(120);
    await flushMicrotasks();
    const firstCall = calls[calls.length - 1];
    if (!firstCall) return record('discarded_batch_requeued', false, '没有发起关注状态请求');

    fireAuthChanged(doc, 'e'.repeat(32), 2);
    // 取样点必须在**丢弃发生之前**:follow.js 的重新排队由 60ms 合并定时器
    // 发出(驱动里已按时间缩放),它可能在驱动的等待期间就发出去——取样点
    // 放在丢弃之后就永远数不到那次新增请求了。
    // 这里数的是「丢弃之后有没有再发一次请求」,与取样点的位置无关。
    const callsBeforeDiscard = calls.length;
    firstCall.resolveWithJson({ ok: true, logged_in: true, statuses: { 3001: true } });
    await flushMicrotasks();

    // 丢弃后必须再发一次请求(新账号下重新查),否则关注态永远停在未知。
    await waitFor(200);
    await flushMicrotasks();
    if (calls.length <= callsBeforeDiscard) {
      return record('discarded_batch_requeued', false,
        '丢弃的批次没有重新排队,新账号下再也没查过关注状态');
    }
    const secondCall = calls[calls.length - 1];
    secondCall.resolveWithJson({ ok: true, logged_in: true, statuses: { 3001: false } });
    await flushMicrotasks();

    const chip = chips[0];
    if (chip.dataset.followed !== '0') {
      return record('discarded_batch_requeued', false,
        '新账号的响应没落地(dataset.followed=' + chip.dataset.followed + ')');
    }
    record('discarded_batch_requeued', true, '丢弃后重新排队并按新账号落地 成立');
  } finally {
    delete globalThis.document; delete globalThis.window;
    delete globalThis.localStorage; delete globalThis.fetch;
  }
}

async function main() {
  await caseStaleResponseDiscarded();
  await caseNormalResponseLands();
  await caseDiscardedBatchRequeued();

  const failed = results.filter(r => !r.pass);
  if (failed.length) {
    console.log('RESULT: FAIL (' + failed.length + '/' + results.length + ')');
    process.exit(1);
  }
  console.log('RESULT: ALL PASS (' + results.length + ' cases)');
}

main().catch((error) => {
  console.error('驱动异常:', error && error.stack ? error.stack : error);
  process.exit(1);
});
