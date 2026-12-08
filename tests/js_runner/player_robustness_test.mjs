/* TECH-10 播放器健壮性(2026-11-30):Node 最小 DOM 桩真实执行 player.js,
   锁住六条行为(2026-11-30)与 2026-12-07 复盘补的三条:

     0. 画面因缓冲停住时音轨跟着停、画面恢复后对齐续播(联动只操作音轨,
        从不暂停画面——反向联动会和起播逻辑形成死循环);
        短时间反复低缓冲停顿自动降一档(用户亲手选过档位则不降);
     1. 音轨 error 触发恢复(在线模式走 recoverOnlineStream);
     2. 恢复预算冷却:窗口内反复 error 不再无限恢复,超限给出提示;
     3. 关闭播放器后音轨被 load()(释放 /online/stream 连接);
     4. 拖动进度条期间 syncSeekBar 不回写滑块;
     5. 过期的预热条目会被重新预热;
     6. 切页清空预热队列(不再为上一页的封面发解析);
     7. 音视频两条轨同时出错只恢复一次(同会话单飞);
     8. 切换账号(auth:changed)后不复用旧账号的预热结果;
     9. 本地文件已不存在(后端 404)时提示「文件不在了」,不归因到封装。

   由 pytest(tests/test_player.py::test_player_robustness_behavior)以
   node 子进程驱动:退出码 0 = 全部断言通过,stdout 逐行打印场景结果。
   桩只有这一个文件,不得依赖 npm 包(项目无 node_modules)。
*/
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

/* ---------- 时间缩放(TECH-16:2026-12-01) ----------

   player.js 的定时器常量是**产品值**:预热间隔 WARM_GAP_MS=400ms、
   拖动空闲兜底 SCRUB_IDLE_MS=1500ms。驱动要等它们真的到期才能触发
   对应行为,于是单个驱动要跑 5.6 秒(全量测试里最慢的一条)。

   这里把 setTimeout 的时长统一缩到 1/20:
   - **驱动自己的等待与 player.js 的定时器同比缩放**,相对先后顺序与
     比例完全不变——「驱动等得比产品定时器久」这条前提照旧成立
     (Node 的定时器按到期时间排序触发,先后顺序不依赖负载);
   - Date.now **不缩放**:预热条目的 TTL(PREFETCH_TTL_MS)与恢复窗口
     (RECOVER_WINDOW_MS)按墙钟判定,场景 5 还要把时间推进 21 分钟。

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

function makeClassList(props) {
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

/* 宽容元素桩:已知属性/方法照实,未知读取给 undefined,未知调用给 noop。
   events 记录 add/removeEventListener 供断言监听清理;
   props._loadCalled 记录 load() 被调了几次(释放连接的证据)。 */
function makeElement(id) {
  const target = {
    id,
    props: {},
    events: { added: [], removed: [] },
    listeners: {},
    dataset: {},
    classList: makeClassList(),
    style: { setProperty(name, value) { this[name] = value; } },
    attributes: {},
    _textContent: '',
    children: [],
    offsetParent: {},
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name]; },
    removeAttribute(name) {
      delete this.attributes[name];
      // 真实 DOM 里 el.src = '...' 就是设属性,removeAttribute 会一并清掉
      if (name === 'src') delete this.props.src;
    },
    hasAttribute(name) { return name in this.attributes; },
    addEventListener(type, handler) {
      this.events.added.push({ type, handler });
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(handler);
    },
    removeEventListener(type, handler) {
      this.events.removed.push({ type, handler });
      const list = this.listeners[type] || [];
      const at = list.indexOf(handler);
      if (at >= 0) list.splice(at, 1);
    },
    dispatchEvent() { return true; },
    focus() {},
    blur() {},
    remove() {},
    appendChild(child) { this.children.push(child); },
    insertBefore() {},
    replaceChildren() { this.children.length = 0; },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    load() { this.props._loadCalled = (this.props._loadCalled || 0) + 1; },
    // play()/pause() 照实记 paused 与调用次数(与 player_resume_test 的桩同款):
    // 「音轨有没有跟着停」「画面有没有续播」要靠它们断言。
    play() {
      target.props.paused = false;
      target.props.playCalls = (target.props.playCalls || 0) + 1;
      return Promise.resolve();
    },
    pause() {
      target.props.paused = true;
      target.props.pauseCalls = (target.props.pauseCalls || 0) + 1;
    },
    scrollIntoView() {},
    click() {},
  };
  return new Proxy(target, {
    get(obj, key) {
      if (key in obj) return obj[key];
      if (key === 'textContent') return obj._textContent;
      if (key === 'innerHTML' || key === 'value') return obj.props[key] ?? '';
      return obj.props[key];
    },
    set(obj, key, value) {
      if (key === 'textContent') { obj._textContent = String(value); return true; }
      obj.props[key] = value;
      return true;
    },
  });
}

/* 页面元素桩:.page.active 会被 querySelector('.page.active') 取到。
   pageElements 里放的是「当前活动页」的卡片(vi-play-main)。 */
function makePageStub(name) {
  const stub = makeElement('page-' + name);
  stub.classList.add('active');
  stub.dataset.page = name;
  return stub;
}

function makeDocumentStub() {
  const elements = new Map();
  const docListeners = [];
  const pages = new Map();
  let activePage = '';
  const doc = {
    _listeners: docListeners,
    _pages: pages,
    get activePage() { return activePage; },
    set activePage(v) { activePage = v; },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeElement(id));
      return elements.get(id);
    },
    querySelector(sel) {
      if (sel === '.page.active') {
        if (!activePage) return null;
        if (!pages.has(activePage)) pages.set(activePage, makePageStub(activePage));
        return pages.get(activePage);
      }
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.page.active .vi-play-main[data-play-online]') {
        if (!activePage) return [];
        if (!pages.has(activePage)) pages.set(activePage, makePageStub(activePage));
        return pages.get(activePage).props.covers || [];
      }
      return [];
    },
    addEventListener(type, handler) { docListeners.push({ type, handler }); },
    removeEventListener() {},
    createElement(tag) {
      const el = makeElement('created-' + tag);
      el.textContentSet = text => { el.props.textContent = text; };
      return el;
    },
    body: makeElement('body'),
  };
  return doc;
}

function makeWindowStub() {
  return { addEventListener: noop, removeEventListener: noop, dispatchEvent: noop };
}

function makeLocalStorageStub() {
  const store = new Map();
  return {
    getItem: k => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: k => { store.delete(k); },
    clear: () => store.clear(),
  };
}

/* MutationObserver 桩:记录观察者,测试手动投递一次 class 变更。
   Node 没有全局 MutationObserver,不给桩的话 watchPageSwitches 会直接
   跳过——那就等于没测真实浏览器里走的这条路径。 */
function makeMutationObserverStub() {
  const observers = [];
  class MutationObserverStub {
    constructor(callback) {
      this.callback = callback;
      observers.push(this);
    }
    observe(target, options) {
      this.target = target;
      this.options = options;
    }
    disconnect() {}
  }
  return {
    MutationObserverStub,
    observers,
    /* 投递一条「某元素 class 变了」的变更记录。 */
    fire(target) {
      observers.forEach(obs => {
        if (typeof obs.callback === 'function') {
          obs.callback([{ type: 'attributes', attributeName: 'class', target }]);
        }
      });
    },
  };
}

/* fetch 桩:记录每次调用,默认直接 resolve 一个可播放的 payload;
   需要精确控制时用 pending 模式手动放行。 */
function makeFetchStub() {
  const calls = [];
  const fetchStub = (url, opts) => {
    const call = { url, opts: opts || {}, aborted: false };
    if (opts && opts.signal) {
      if (opts.signal.aborted) call.aborted = true;
      opts.signal.addEventListener('abort', () => { call.aborted = true; });
    }
    let resolveFetch, rejectFetch;
    const promise = new Promise((resolve, reject) => {
      resolveFetch = resolve;
      rejectFetch = reject;
    });
    call.resolveWithJson = payload => resolveFetch({
      ok: true, status: 200, json: () => Promise.resolve(payload),
    });
    call.resolveWithNull = () => resolveFetch({
      ok: true, status: 200, json: () => Promise.resolve(null),
    });
    /* 只关心状态码的探测(本地播放出错后的 HEAD):不带响应体。 */
    call.resolveWithStatus = status => resolveFetch({
      ok: status >= 200 && status < 300, status, json: () => Promise.resolve({}),
    });
    call.reject = reason => rejectFetch(reason);
    calls.push(call);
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

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
    await new Promise(r => setTimeout(r, 5));
  }
}

/* 统一的环境装配:每个场景重新 import player.js(带 cache-busting 查询串,
   ESM 缓存按 URL 记,不加串第二个场景拿到的是旧实例)。 */
async function loadPlayer(doc, fetchStub) {
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = makeLocalStorageStub();
  globalThis.fetch = fetchStub;
  globalThis.AbortController = AbortController;
  globalThis.requestAnimationFrame = noop;
  globalThis.matchMedia = () => ({ matches: false, addListener: noop, removeListener: noop });
  const observerStub = makeMutationObserverStub();
  globalThis.MutationObserver = observerStub.MutationObserverStub;
  const playerUrl = pathToFileURL(path.join(jsRoot, 'player.js')).href
    + '?v=' + Math.random().toString(36).slice(2);
  const mod = await import(playerUrl);
  return { mod, observerStub };
}

function cleanupGlobals() {
  delete globalThis.document; delete globalThis.window;
  delete globalThis.localStorage; delete globalThis.fetch;
  delete globalThis.matchMedia; delete globalThis.requestAnimationFrame;
  delete globalThis.MutationObserver;
}

const PLAYABLE = {
  ok: true, duration: 120, title: 'A',
  qualities: [{ label: '1080P', height: 1080, token: 'tokB' }],
  audio: 'aTok',
};

/* 触发媒体元素的 error:桩里 onerror 是属性,addEventListener 挂的监听
   在 listeners 里 —— 两条路径都走一遍(真实浏览器里两者都会被调用)。 */
function fireError(el) {
  if (!el) return;
  const list = (el.listeners && el.listeners.error) ? el.listeners.error.slice() : [];
  for (const handler of list) {
    if (typeof handler === 'function') handler({ type: 'error', target: el });
  }
  if (typeof el.onerror === 'function') el.onerror();
}

/* 只数解析请求:诊断埋点会额外发 /api/client-log,不算在内。 */
function qualityCalls(calls) {
  return calls.filter(call => String(call.url).includes('/api/online/qualities'));
}

/* 场景 1:音轨 error 触发恢复。
   DASH 音视频是两条独立流,音轨 token 过期时画面继续、声音没了。
   以前 <audio> 只有诊断用的 waiting 监听,error 完全不响应。 */
async function caseAudioErrorTriggersRecovery() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    const url = 'https://www.bilibili.com/video/BV1audio1errX';
    mod.openOnlinePlayer(url, { title: 'A' });
    const first = calls[0];
    if (!first) return record('audio_error_triggers_recovery', false, '打开在线播放没有发起解析请求');
    first.resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    // 起播后音轨应挂上 /online/stream/<audioToken>
    if (!audioEl.props.src) {
      return record('audio_error_triggers_recovery', false, '起播后音轨没有 src');
    }
    const before = qualityCalls(calls).length;
    // 音轨断流:error 必须走恢复入口(重新解析拿新 token)
    fireError(audioEl);
    await flushMicrotasks();
    const after = qualityCalls(calls).length;
    if (after !== before + 1) {
      return record('audio_error_triggers_recovery', false,
        '音轨 error 没有触发恢复请求,解析请求数 ' + before + ' -> ' + after);
    }
    const recoverCall = qualityCalls(calls)[after - 1];
    if (!recoverCall.url.includes('/api/online/qualities')) {
      return record('audio_error_triggers_recovery', false, '恢复请求没走 /api/online/qualities');
    }
    // 提示应说明正在自动恢复
    const tip = doc.getElementById('player-tip').textContent;
    if (!String(tip).includes('自动恢复')) {
      return record('audio_error_triggers_recovery', false, '没有「正在自动恢复」的提示,实际: ' + tip);
    }
    // 恢复请求落地后应换上新源(新 token),而不是停在旧 src
    recoverCall.resolveWithJson({
      ...PLAYABLE, qualities: [{ label: '720P', height: 720, token: 'tokC' }], audio: 'aTok2',
    });
    await flushMicrotasks();
    if (videoEl.props.src !== '/online/stream/tokC') {
      return record('audio_error_triggers_recovery', false,
        '恢复后没有换上新视频源,实际 src=' + videoEl.props.src);
    }
    mod.closeLocalPlayer();
    record('audio_error_triggers_recovery', true, '音轨 error → 重新解析 → 换源续播 成立');
  } catch (error) {
    record('audio_error_triggers_recovery', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 2:恢复预算冷却。
   额度 2 次 + onplay 回满 = 无限恢复:流反复「起播即断」时可以一直循环。
   现在 60 秒窗口内最多 3 次,超出就停手并提示手动重开。 */
async function caseRecoveryCooldown() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    const url = 'https://www.bilibili.com/video/BV1cooldown1X';
    mod.openOnlinePlayer(url, { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();

    // 起播(模拟浏览器 play 事件)→ 额度回满;再反复打断
    videoEl.onplay();
    await flushMicrotasks();

    // 窗口内连续 4 轮「起播即断」:每轮 onplay 回满 + error 触发一次恢复。
    // 前 3 轮应当发出恢复请求,第 4 轮起必须被冷却挡住。
    let recoveries = 0;
    for (let round = 0; round < 4; round += 1) {
      const before = qualityCalls(calls).length;
      videoEl.onplay();          // 额度回满
      fireError(audioEl);        // 断流
      await flushMicrotasks();
      if (qualityCalls(calls).length > before) {
        recoveries += 1;
        const pending = qualityCalls(calls);
        pending[pending.length - 1].resolveWithJson(PLAYABLE);
        await flushMicrotasks();
      } else {
        // 被冷却挡住:提示必须是「请重新打开」口径
        const tip = doc.getElementById('player-tip').textContent;
        if (!String(tip).includes('重新打开')) {
          return record('recovery_cooldown', false,
            '冷却触发时的提示不是「重新打开」口径,实际: ' + tip);
        }
        return record('recovery_cooldown', true,
          '窗口内最多 3 次恢复,第 ' + (round + 1) + ' 轮被冷却挡住(共 ' + recoveries + ' 次恢复请求)');
      }
    }
    return record('recovery_cooldown', false,
      '4 轮「起播即断」都发出了恢复请求,冷却没生效');
  } catch (error) {
    record('recovery_cooldown', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 3:关闭播放器后音轨被 load()(释放连接)。
   以前 closeLocalPlayer 对 video 做了 pause + removeAttribute + load(),
   对 audio 少了 load() —— 浏览器仍留着已缓冲的音频连接,
   /online/stream 的连接数不归零。 */
async function caseCloseReleasesAudioTrack() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1close0001X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    if (!audioEl.props.src) {
      return record('close_releases_audio_track', false, '起播后音轨没有 src,场景无效');
    }
    const audioLoadsBefore = audioEl.props._loadCalled || 0;
    const videoLoadsBefore = videoEl.props._loadCalled || 0;
    mod.closeLocalPlayer();
    const audioLoadsAfter = audioEl.props._loadCalled || 0;
    const videoLoadsAfter = videoEl.props._loadCalled || 0;
    if (audioLoadsAfter <= audioLoadsBefore) {
      return record('close_releases_audio_track', false,
        '关闭时音轨没有 load(),load 次数 ' + audioLoadsBefore + ' -> ' + audioLoadsAfter);
    }
    if (videoLoadsAfter <= videoLoadsBefore) {
      return record('close_releases_audio_track', false, '关闭时视频轨也没有 load()');
    }
    if (audioEl.props.src) {
      return record('close_releases_audio_track', false, '关闭后音轨 src 还在: ' + audioEl.props.src);
    }
    record('close_releases_audio_track', true, '关闭时视频轨与音轨都 load(),src 已摘');
  } catch (error) {
    record('close_releases_audio_track', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 4:拖动进度条期间 syncSeekBar 不回写滑块。
   timeupdate 约 4Hz 一次,无条件回写会与用户抢滑块(进度条被拽回去)。 */
async function caseScrubbingDoesNotWriteSeekBar() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const videoEl = doc.getElementById('player-video');
    const seekBar = doc.getElementById('pl-seek');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1scrub0001X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    videoEl.props.duration = 100;
    videoEl.props.currentTime = 10;

    // 正常态:timeupdate 会回写滑块(这是既有行为,别改坏)
    videoEl.ontimeupdate();
    if (String(seekBar.props.value) !== '100') {
      return record('scrubbing_does_not_write_seek_bar', false,
        '正常态 timeupdate 没有回写滑块,value=' + seekBar.props.value);
    }

    // 用户按下并拖动:pointerdown + input
    const seekTarget = { id: 'pl-seek', value: '700' };
    doc._listeners.filter(l => l.type === 'pointerdown')
      .forEach(l => l.handler({ target: seekTarget }));
    doc._listeners.filter(l => l.type === 'input')
      .forEach(l => l.handler({ target: seekTarget }));

    // 拖动中:timeupdate 不再回写滑块值
    seekBar.props.value = '700';
    videoEl.props.currentTime = 20;   // 播放位置在动
    videoEl.ontimeupdate();
    if (String(seekBar.props.value) !== '700') {
      return record('scrubbing_does_not_write_seek_bar', false,
        '拖动期间 timeupdate 仍回写了滑块,value=' + seekBar.props.value);
    }
    // 底色仍跟着走(用户能看到进度在哪儿)
    if (!seekBar.style['--played']) {
      return record('scrubbing_does_not_write_seek_bar', false, '拖动期间底色没有更新');
    }

    // 松手:pointerup 后恢复回写,并按真实位置同步一次
    videoEl.props.currentTime = 70;
    doc._listeners.filter(l => l.type === 'pointerup')
      .forEach(l => l.handler({ target: seekTarget }));
    if (String(seekBar.props.value) !== '700') {
      return record('scrubbing_does_not_write_seek_bar', false,
        '松手后没有按真实位置同步滑块,value=' + seekBar.props.value);
    }
    videoEl.props.currentTime = 80;
    videoEl.ontimeupdate();
    if (String(seekBar.props.value) !== '800') {
      return record('scrubbing_does_not_write_seek_bar', false,
        '松手后 timeupdate 没有恢复回写,value=' + seekBar.props.value);
    }
    record('scrubbing_does_not_write_seek_bar', true,
      '拖动期间不回写、松手后恢复并同步一次 成立');
  } catch (error) {
    record('scrubbing_does_not_write_seek_bar', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 5:过期的预热条目会被重新预热。
   prefetched 原来只增不删:长会话里点到几十分钟前预热过的卡,先撞
   token 过期再靠自愈,白耗一次恢复额度。现在条目带时间戳,过期重预热。 */
async function caseStalePrefetchIsRefreshed() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const videoEl = doc.getElementById('player-video');
    const url = 'https://www.bilibili.com/video/BV1stale0001X';

    // 第一次:正常预热(悬停)
    const cover = makeElement('cover');
    cover.dataset.playOnline = url;
    const pointerEnter = { target: { closest: () => cover } };
    doc._listeners.filter(l => l.type === 'pointerenter')
      .forEach(l => l.handler(pointerEnter));
    if (calls.length !== 1) {
      return record('stale_prefetch_is_refreshed', false,
        '悬停没有发起预热请求,请求数 ' + calls.length);
    }
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();

    // 立刻点开:复用预热结果,不重新请求
    const beforeOpen = calls.length;
    mod.openOnlinePlayer(url, { title: 'A' });
    await flushMicrotasks();
    if (calls.length !== beforeOpen) {
      return record('stale_prefetch_is_refreshed', false, '新鲜的预热条目没有被复用');
    }
    if (videoEl.props.src !== '/online/stream/tokB') {
      return record('stale_prefetch_is_refreshed', false, '复用预热结果后没有起播');
    }
    mod.closeLocalPlayer();
    await flushMicrotasks();

    // 把时间推进到 TTL 之后(预热条目 20 分钟过期),再点同一张卡:
    // 必须重新解析,而不是复用 20 分钟前的旧结果。
    const realNow = Date.now;
    Date.now = () => realNow() + 21 * 60 * 1000;
    try {
      const beforeStale = calls.length;
      mod.openOnlinePlayer(url, { title: 'A' });
      await flushMicrotasks();
      if (calls.length !== beforeStale + 1) {
        return record('stale_prefetch_is_refreshed', false,
          '过期预热条目没有被重新解析,请求数 ' + beforeStale + ' -> ' + calls.length);
      }
      calls[calls.length - 1].resolveWithJson({
        ...PLAYABLE, qualities: [{ label: '720P', height: 720, token: 'tokD' }],
      });
      await flushMicrotasks();
      if (videoEl.props.src !== '/online/stream/tokD') {
        return record('stale_prefetch_is_refreshed', false,
          '重新解析后的源没有生效,实际 src=' + videoEl.props.src);
      }
      mod.closeLocalPlayer();
    } finally {
      Date.now = realNow;
    }
    record('stale_prefetch_is_refreshed', true, '新鲜条目复用、过期条目重新解析 成立');
  } catch (error) {
    record('stale_prefetch_is_refreshed', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 6:切页清空预热队列。
   warmVisibleCovers 的预热队列切页不取消,会继续为上一页的封面发解析
   ——每次解析是秒级的 yt-dlp 提取,白烧 CPU。
   这里走真实浏览器那条路:MutationObserver 收到 .page 的 class 变更。 */
async function casePageSwitchCancelsWarmQueue() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    // 首页有 3 张可在线播放的卡
    const covers = ['BV1home0001X', 'BV1home0002X', 'BV1home0003X'].map(bv => {
      const el = makeElement('cover-' + bv);
      el.dataset.playOnline = `https://www.bilibili.com/video/${bv}`;
      return el;
    });
    const homePage = makePageStub('home');
    homePage.props.covers = covers;
    doc._pages.set('home', homePage);
    doc.activePage = 'home';

    // 首屏预热:起一个队列(WARM_GAP_MS = 400ms,第一个 tick 之后才发请求)
    mod.warmVisibleCovers();
    await new Promise(r => setTimeout(r, 600));
    const beforeSwitch = qualityCalls(calls).length;
    if (beforeSwitch < 1) {
      return record('page_switch_cancels_warm_queue', false, '首页预热没有发起任何解析请求');
    }
    if (!observerStub.observers.length) {
      return record('page_switch_cancels_warm_queue', false, '没有挂上 MutationObserver,切页取消无法生效');
    }

    // 切页:浏览器改 .page 的 active class → observer 回调 → 队列丢掉。
    // 这里不主动调 warmVisibleCovers:真实浏览器里是 observer 先动手。
    doc.activePage = 'downloads';
    const downloadsPage = makePageStub('downloads');
    downloadsPage.props.covers = [];
    doc._pages.set('downloads', downloadsPage);
    observerStub.fire(homePage);      // .page 的 class 变了
    // 让在途的那个预热落地(否则 warmInflight 一直是 1,队列不会继续)
    for (const call of qualityCalls(calls)) call.resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    await new Promise(r => setTimeout(r, 1200));
    const afterSwitch = qualityCalls(calls).length;
    // 队列最多放行 1 个在途(MAX_INFLIGHT_WARM=1),切页后不应再有新请求
    if (afterSwitch > beforeSwitch) {
      return record('page_switch_cancels_warm_queue', false,
        '切页后仍为上一页的封面发解析,请求数 ' + beforeSwitch + ' -> ' + afterSwitch);
    }
    // 新页渲染完再预热一次:新页有卡才发请求
    const downloadsCovers = ['BV1down0001X', 'BV1down0002X'].map(bv => {
      const el = makeElement('cover-' + bv);
      el.dataset.playOnline = `https://www.bilibili.com/video/${bv}`;
      return el;
    });
    downloadsPage.props.covers = downloadsCovers;
    mod.warmVisibleCovers();
    await new Promise(r => setTimeout(r, 700));
    const afterRewarm = qualityCalls(calls).length;
    if (afterRewarm <= afterSwitch) {
      return record('page_switch_cancels_warm_queue', false,
        '切页后新页的卡没有被预热,请求数 ' + afterSwitch + ' -> ' + afterRewarm);
    }
    // 显式取消入口也可用
    mod.cancelWarmQueue();
    record('page_switch_cancels_warm_queue', true,
      '切页后旧队列作废(' + beforeSwitch + ' -> ' + afterSwitch + ')、新页重新预热到 ' + afterRewarm);
  } catch (error) {
    record('page_switch_cancels_warm_queue', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 7:本地播放的 error 监听关闭时摘掉。
   旧写法 { once: true }:正常播完不摘,之后在线播放出错时,
   残留监听会把提示覆盖成 mkv 文案。 */
async function caseLocalErrorListenerDetached() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const videoEl = doc.getElementById('player-video');
    const tip = doc.getElementById('player-tip');

    mod.openLocalPlayer('task-1', { title: '本地' });
    const added = videoEl.events.added.filter(ev => ev.type === 'error');
    if (!added.length) {
      return record('local_error_listener_detached', false, '打开本地播放没有挂 error 监听');
    }
    mod.closeLocalPlayer();
    const removed = videoEl.events.removed.filter(ev => ev.type === 'error');
    if (removed.length < added.length) {
      return record('local_error_listener_detached', false,
        '关闭时没有摘掉本地 error 监听: added=' + added.length + ' removed=' + removed.length);
    }
    // 摘掉之后,在线播放出错不得被 mkv 文案覆盖
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1local001X', { title: 'A' });
    const pending = qualityCalls(calls);
    pending[pending.length - 1].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    fireError(doc.getElementById('player-video'));
    await flushMicrotasks();
    const text = String(tip.textContent || '');
    if (text.includes('mkv')) {
      return record('local_error_listener_detached', false,
        '在线播放出错仍被本地 mkv 文案覆盖: ' + text);
    }
    record('local_error_listener_detached', true, '本地监听关闭即摘、在线提示未被覆盖 成立');
  } catch (error) {
    record('local_error_listener_detached', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 4b:键盘改进度条时没有 pointerup,靠空闲兜底恢复回写。
   键盘操作 range 不会触发 pointerdown,浏览器也不一定发 change;
   若不回写,用户用方向键挪了进度条,滑块会一直停在旧位置。 */
async function caseKeyboardScrubEventuallyResumes() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const videoEl = doc.getElementById('player-video');
    const seekBar = doc.getElementById('pl-seek');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1keybd0001X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    videoEl.props.duration = 100;
    videoEl.props.currentTime = 10;

    // 键盘:只有 input 事件,没有 pointerdown/pointerup/change
    const seekTarget = { id: 'pl-seek', value: '400' };
    doc._listeners.filter(l => l.type === 'input')
      .forEach(l => l.handler({ target: seekTarget }));
    seekBar.props.value = '400';
    videoEl.props.currentTime = 20;
    videoEl.ontimeupdate();
    if (String(seekBar.props.value) !== '400') {
      return record('keyboard_scrub_eventually_resumes', false,
        '键盘改动期间仍被回写,value=' + seekBar.props.value);
    }
    // 空闲兜底(SCRUB_IDLE_MS = 1500ms)之后恢复回写
    await new Promise(r => setTimeout(r, 1800));
    videoEl.props.currentTime = 40;
    videoEl.ontimeupdate();
    if (String(seekBar.props.value) !== '400') {
      return record('keyboard_scrub_eventually_resumes', false,
        '空闲兜底后没有恢复回写,value=' + seekBar.props.value);
    }
    record('keyboard_scrub_eventually_resumes', true,
      '键盘改动期间不回写、空闲兜底后恢复 成立');
  } catch (error) {
    record('keyboard_scrub_eventually_resumes', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 4c:换源/清空 src 时的 error 不算断流。
   浏览器在 removeAttribute('src') 或换源时会抛 MEDIA_ELEMENT_ERROR
   (Empty src attribute)——那不是断流,不该触发一次无意义的恢复
   (会白耗恢复额度,还会弹「正在自动恢复」吓人)。 */
async function caseEmptySrcErrorIsNotAStreamFailure() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  try {
    const { mod, observerStub } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1empty0001X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();

    // 换源:src 被清空(浏览器随即抛 error)
    const before = qualityCalls(calls).length;
    audioEl.props.src = '';
    videoEl.props.src = '';
    fireError(audioEl);
    fireError(videoEl);
    await flushMicrotasks();
    if (qualityCalls(calls).length !== before) {
      return record('empty_src_error_is_not_stream_failure', false,
        '空 src 的 error 触发了恢复请求');
    }
    const tip = doc.getElementById('player-tip').textContent;
    if (String(tip).includes('自动恢复')) {
      return record('empty_src_error_is_not_stream_failure', false,
        '空 src 的 error 弹了「正在自动恢复」,实际: ' + tip);
    }
    record('empty_src_error_is_not_stream_failure', true,
      '空 src 的 error 不触发恢复 成立');
  } catch (error) {
    record('empty_src_error_is_not_stream_failure', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 1b:音视频两条轨同时出错,只恢复一次。
   DASH 的音视频是两条独立流,token 一起过期时两条轨几乎同时报 error。
   以前两次 error 并发两次恢复:扣两次额度、发两次解析,第二次换源还把
   第一次的续播打断(2026-12-07 审查)。 */
async function caseDualTrackErrorRecoversOnce() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'dual_track_error_recovers_once';
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1dualerr1X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    const before = qualityCalls(calls).length;
    fireError(audioEl);
    fireError(videoEl);
    await flushMicrotasks();
    const after = qualityCalls(calls).length;
    if (after !== before + 1) {
      return record(name, false, '两条轨同时出错应只发 1 次恢复请求,实际 ' + (after - before) + ' 次');
    }
    qualityCalls(calls)[after - 1].resolveWithJson({
      ...PLAYABLE, qualities: [{ label: '720P', height: 720, token: 'tokD' }], audio: 'aTok3',
    });
    await flushMicrotasks();
    if (videoEl.props.src !== '/online/stream/tokD') {
      return record(name, false, '恢复后没有换上新视频源,实际 src=' + videoEl.props.src);
    }
    // 这一次恢复已落地:再断一次要允许新一轮恢复(在途标志已释放)
    const settled = qualityCalls(calls).length;
    fireError(audioEl);
    await flushMicrotasks();
    if (qualityCalls(calls).length !== settled + 1) {
      return record(name, false, '上一次恢复完成后再次出错没有发起新的恢复,在途标志没有释放');
    }
    mod.closeLocalPlayer();
    record(name, true, '双轨同时出错只恢复一次、完成后可再次恢复 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 5b:切换账号后不复用旧账号的预热结果。
   预热是按「当时的登录态」解析的(档位、token 都绑定账号);以前 prefetched
   从不听 auth:changed,切号后点开仍复用旧结果(2026-12-07 审查)。 */
async function caseAuthChangeClearsPrefetch() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'auth_change_clears_prefetch';
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const url = 'https://www.bilibili.com/video/BV1authchg1X';
    // 旧账号:悬停预热一次并落地
    const cover = makeElement('cover');
    cover.dataset.playOnline = url;
    const pointerEnter = { target: { closest: () => cover } };
    doc._listeners.filter(l => l.type === 'pointerenter')
      .forEach(l => l.handler(pointerEnter));
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    // 对照:不切号时点开复用预热,不发请求
    const warmCount = qualityCalls(calls).length;
    mod.openOnlinePlayer(url, { title: 'A' });
    await flushMicrotasks();
    if (qualityCalls(calls).length !== warmCount) {
      return record(name, false, '没切号时应当复用预热结果,却重新发了请求');
    }
    mod.closeLocalPlayer();
    await flushMicrotasks();
    // 切换账号:login.js 派发 auth:changed
    const listeners = doc._listeners.filter(l => l.type === 'auth:changed');
    if (!listeners.length) {
      return record(name, false, 'player.js 没有监听 auth:changed,预热结果会跨账号复用');
    }
    listeners.forEach(l => l.handler({ type: 'auth:changed' }));
    const beforeOpen = qualityCalls(calls).length;
    mod.openOnlinePlayer(url, { title: 'A' });
    await flushMicrotasks();
    const playCalls = qualityCalls(calls).slice(beforeOpen);
    if (playCalls.length !== 1 || !String(playCalls[0].url).includes('reason=play')) {
      return record(name, false, '切号后打开播放应按新登录态重新解析(reason=play)一次,实际 '
        + playCalls.length + ' 次: ' + playCalls.map(c => c.url).join(' | '));
    }
    playCalls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    mod.closeLocalPlayer();
    record(name, true, 'auth:changed 后预热缓存清空、按新登录态重新解析 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 7b:本地文件已不存在时,提示说「文件不在了」而不是「封装播不了」。
   后端对缺失文件回 404 media_not_found,但浏览器对 404 与 mkv 给的是同一个
   error 事件;以前一律提示封装问题,让人去怪 mkv(2026-12-07 审查)。 */
async function caseLocalMissingFileSaysSo() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'local_missing_file_says_so';
  const probes = () => calls.filter(c => c.opts && c.opts.method === 'HEAD');
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const videoEl = doc.getElementById('player-video');
    const tip = doc.getElementById('player-tip');
    mod.openLocalPlayer('task-gone', { title: '本地' });
    fireError(videoEl);
    await flushMicrotasks();
    const first = probes()[0];
    if (!first || !String(first.url).includes('/api/stream/task-gone')) {
      return record(name, false, '本地播放出错后没有探测该文件是否还在');
    }
    first.resolveWithStatus(404);
    await flushMicrotasks();
    const gone = String(tip.textContent || '');
    if (!gone.includes('不在')) {
      return record(name, false, '文件已不存在时应提示文件不在了,实际: ' + gone);
    }
    if (gone.includes('mkv')) {
      return record(name, false, '文件不存在却归因到封装: ' + gone);
    }
    // 文件还在:才归因到封装
    mod.openLocalPlayer('task-mkv', { title: '本地' });
    fireError(videoEl);
    await flushMicrotasks();
    const second = probes().pop();
    second.resolveWithStatus(200);
    await flushMicrotasks();
    const kept = String(tip.textContent || '');
    if (!kept.includes('mkv')) {
      return record(name, false, '文件还在时仍应提示封装问题,实际: ' + kept);
    }
    mod.closeLocalPlayer();
    record(name, true, '文件缺失(404)与封装不支持的提示分开 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 1c:视频轨缓冲停住时,音轨必须一起停;画面恢复时对齐画面位置续播。
   DASH 的音视频是两条独立流:视频轨缓冲耗尽触发 waiting 时 <video> 自己会停
   (但 paused 仍是 false,也不发 pause 事件),<audio> 的缓冲往往还有一两百秒
   ——没人管它就会继续往前播。画面恢复后偏差超过 0.6s,syncAudioToVideo 把音轨
   硬拉回画面位置,那一段声音就重播一次(2026-12-08 日志实测:视频停在 365.2s,
   音轨一路走到 370s 再被拉回;另一会话音轨位置成段回退 152.1 → 146.1s)。
   这正是「音画不同步」与「声音重复播放」的来源。
   桩里 pause()/play() 要照实记 paused 状态(与 player_resume_test 的桩同款),
   否则「暂停了没有」无从断言。 */
function makeStallMedia(el, { duration, time }) {
  el.props.paused = false;
  el.props.duration = duration;
  el.props.currentTime = time;
  el.props.readyState = 4;
  // 缓冲余量:视频轨给 0(缓冲耗尽),音轨给 120(缓冲充足)
  el.props.bufferedAhead = el.id === 'player-audio' ? 120 : 0;
  el.buffered = { length: 1, start: () => Math.max(0, time - 1), end: () => time + el.props.bufferedAhead };
}

/* 模拟一次真实的缓冲停顿:停住的那条轨就绪状态掉到 2(有数据但不够播),
   浏览器随即发出 waiting;另一条轨保持可播。 */
function stall(el) {
  el.props.readyState = 2;
  fireMedia(el, 'waiting');
}

function fireMedia(el, type) {
  const list = (el.listeners && el.listeners[type]) ? el.listeners[type].slice() : [];
  for (const handler of list) {
    if (typeof handler === 'function') handler({ type, target: el });
  }
}

/* 点一下播放键(播放器把点击委托在 document 上)。 */
function clickToggle(doc, toggle) {
  doc._listeners.filter(l => l.type === 'click')
    .forEach(l => l.handler({ target: { closest: sel => (sel === '#pl-toggle' ? toggle : null) } }));
}

async function caseVideoStallPausesAudio() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'video_stall_pauses_audio';
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1vstall01X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    makeStallMedia(videoEl, { duration: 600, time: 300 });
    makeStallMedia(audioEl, { duration: 600, time: 300.05 });
    // 起播成功(真实浏览器会发 play 事件):之后才算正常播放中
    videoEl.onplay();

    // 画面缓冲耗尽:视频轨 waiting,音轨缓冲充足(不报 waiting)
    stall(videoEl);
    if (audioEl.props.paused !== true) {
      return record(name, false, '视频轨 waiting 后音轨没有暂停,声音会继续往前跑');
    }
    // 停顿期间播放图标仍是「播放中」:这不是用户暂停
    if (doc.getElementById('pl-toggle').dataset.state !== 'playing') {
      return record(name, false, '缓冲停顿期间播放图标被改成了暂停态');
    }

    // 停顿期间 timeupdate 不许把音轨拉起来,也不许改它的倍速或位置。
    // 给两条轨制造一个落在软区间(0.25–0.6s)的偏差:没有停顿保护的话,
    // syncAudioToVideo 会在这时把音轨倍速调成 1±0.15。
    const rateBefore = audioEl.props.playbackRate;
    const audioTimeBefore = 300.4;    // 偏差 0.4s,落在软区间(0.25–0.6s)
    audioEl.props.currentTime = audioTimeBefore;
    videoEl.props.currentTime = 300;
    videoEl.ontimeupdate();
    if (audioEl.props.paused !== true || audioEl.props.playbackRate !== rateBefore
        || Number(audioEl.props.currentTime) !== audioTimeBefore) {
      return record(name, false, '停顿期间 timeupdate 动了音轨(重播 / 改倍速的来源): paused='
        + audioEl.props.paused + ' rate=' + audioEl.props.playbackRate + '/' + rateBefore
        + ' time=' + audioEl.props.currentTime);
    }

    // 画面恢复:音轨对齐画面位置后续播
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    if (audioEl.props.paused !== false) {
      return record(name, false, '画面恢复后音轨没有续播,会出现「画面在动没有声音」');
    }
    if (Math.abs(Number(audioEl.props.currentTime) - 300) > 0.25) {
      return record(name, false, '画面恢复后音轨没有对齐画面位置,音轨位置=' + audioEl.props.currentTime);
    }
    // 单次停顿(不足 45 秒窗口内的第 2 次)不触发自动降档:档位与提示都不变
    if (videoEl.props.src !== '/online/stream/tokB') {
      return record(name, false, '单次缓冲停顿就换了档位: ' + videoEl.props.src);
    }
    if (String(doc.getElementById('player-tip').textContent).includes('自动切到')) {
      return record(name, false, '单次缓冲停顿就提示了自动降档');
    }
    mod.closeLocalPlayer();
    record(name, true, '视频轨缓冲停顿时音轨同步暂停、恢复后对齐续播 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 1g:起播阶段两条轨接连 waiting,不得互相把对方暂停。
   真实浏览器回归实测(2026-12-08):起播瞬间 video waiting → audio waiting,
   旧判定把这两次都当成「播放中途的缓冲停顿」,两轨互相暂停后再没人把画面
   拉起来——两条轨都停在原地,图标却显示「播放中」。 */
async function caseStartupWaitingDoesNotDeadlock() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'startup_waiting_does_not_deadlock';
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1startup01X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    // 起播阶段:两条轨都还没缓冲够(readyState 0–2),浏览器接连发出 waiting
    makeStallMedia(videoEl, { duration: 600, time: 0 });
    makeStallMedia(audioEl, { duration: 600, time: 0 });
    videoEl.props.readyState = 2;
    audioEl.props.readyState = 2;
    const pauseCallsBefore = (videoEl.props.pauseCalls || 0) + (audioEl.props.pauseCalls || 0);
    videoEl.onplay();
    fireMedia(videoEl, 'waiting');
    fireMedia(audioEl, 'waiting');
    if (videoEl.props.paused === true || audioEl.props.paused === true) {
      return record(name, false, '起播阶段的 waiting 把轨暂停了: video=' + videoEl.props.paused
        + ' audio=' + audioEl.props.paused);
    }
    if ((videoEl.props.pauseCalls || 0) + (audioEl.props.pauseCalls || 0) > pauseCallsBefore) {
      return record(name, false, '起播阶段的 waiting 触发了 pause() 调用');
    }
    // 更贴近实测的时序:画面先进入可播并开始走(但还没离开起播点),
    // 音轨这时才报 waiting(它比画面晚就绪几十毫秒)。画面「可播」不代表
    // 「在往前走」——这时踩刹车,音轨恢复后画面已被暂停,没人再把它拉起来。
    videoEl.props.readyState = 4;
    videoEl.props.currentTime = 0.1;
    audioEl.props.readyState = 1;
    fireMedia(audioEl, 'waiting');
    if (videoEl.props.paused === true) {
      return record(name, false, '画面还在起播点时,音轨的起跑等待把画面暂停了');
    }
    // 随后两条轨陆续就绪、开始播放:位置正常向前,不残留停顿状态
    videoEl.props.readyState = 4;
    audioEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    fireMedia(audioEl, 'playing');
    videoEl.props.currentTime = 5;
    audioEl.props.currentTime = 5.3;      // 起播初期的正常小偏差
    videoEl.ontimeupdate();
    if (audioEl.props.paused !== false || videoEl.props.paused !== false) {
      return record(name, false, '两轨就绪后没有保持播放: video=' + videoEl.props.paused + ' audio=' + audioEl.props.paused);
    }
    mod.closeLocalPlayer();
    record(name, true, '起播阶段两轨接连 waiting 不互相暂停、就绪后正常播放 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 1d:停顿期间用户按暂停必须保持暂停;画面恢复后音轨要直接续播。
   a) 画面停顿 → 用户按暂停 → 画面恢复:两条轨都保持暂停,不被自动续播。
      画面因缓冲停住时 paused 仍是「未暂停」,用户这一下要让两条轨都真的停住,
      否则缓冲一恢复浏览器就自己把画面续播了。
   b) 画面恢复时音轨的 readyState 通常是 1(刚被暂停过),而暂停中的 <audio>
      不会再发 canplay——「等音轨就绪再续」等于永远等不到(2026-12-08 真实
      浏览器回归实测:画面走到 127s,音轨停在原位仍是暂停,「画面在动、没声音」)。
      正确行为是恢复时直接对齐并续播,由浏览器决定何时出声。 */
async function caseStallEdgesKeepUserIntent() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'stall_edges_keep_user_intent';
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    const toggle = doc.getElementById('pl-toggle');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1stalledgeX', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    makeStallMedia(videoEl, { duration: 600, time: 100 });
    makeStallMedia(audioEl, { duration: 600, time: 100 });
    videoEl.onplay();

    // a) 画面停顿 → 用户按暂停(走播放键那条路径)→ 画面恢复:必须还是暂停
    stall(videoEl);
    if (audioEl.props.paused !== true) return record(name, false, 'a) 音轨没有随画面停顿暂停');
    clickToggle(doc, toggle);
    if (toggle.dataset.state !== 'paused') {
      return record(name, false, 'a) 停顿期间按暂停,图标没有变成暂停态: ' + toggle.dataset.state);
    }
    if (videoEl.props.paused !== true || audioEl.props.paused !== true) {
      return record(name, false, 'a) 停顿期间按暂停,两条轨没有都真的停住: video='
        + videoEl.props.paused + ' audio=' + audioEl.props.paused);
    }
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    if (videoEl.props.paused !== true || audioEl.props.paused !== true) {
      return record(name, false, 'a) 用户已暂停,画面恢复事件却把轨续播了');
    }
    // 用户暂停后再点播放键:正常起播,音轨对齐续播
    makeStallMedia(videoEl, { duration: 600, time: 100 });
    makeStallMedia(audioEl, { duration: 600, time: 100 });
    videoEl.props.paused = true;
    audioEl.props.paused = true;
    toggle.dataset.state = 'paused';
    clickToggle(doc, toggle);
    if (videoEl.props.paused !== false) return record(name, false, 'a) 暂停后再点播放键,画面没有续播');
    videoEl.onplay();
    if (audioEl.props.paused !== false) return record(name, false, 'a) 暂停后再点播放键,音轨没有续播');

    // b) 再次停顿;画面恢复时音轨的 readyState 是 1(刚被暂停过,真实浏览器里就是如此)
    stall(videoEl);
    if (audioEl.props.paused !== true) return record(name, false, 'b) 再次停顿时音轨没有暂停');
    audioEl.props.readyState = 1;
    audioEl.props.currentTime = 100.4;     // 停顿期间音轨位置有偏移(真实浏览器里会有)
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    if (audioEl.props.paused !== false) {
      return record(name, false, 'b) 画面恢复后音轨没有续播(画面在动、没声音)');
    }
    if (Math.abs(Number(audioEl.props.currentTime) - 100) > 0.25) {
      return record(name, false, 'b) 画面恢复时音轨没有对齐画面位置: ' + audioEl.props.currentTime);
    }
    // 恢复之后再来的音轨事件不能重复触发续播(停顿状态已经清掉)
    const playsAfterResume = audioEl.props.playCalls || 0;
    fireMedia(audioEl, 'canplay');
    fireMedia(audioEl, 'playing');
    if ((audioEl.props.playCalls || 0) !== playsAfterResume) {
      return record(name, false, 'b) 音轨事件重复触发了续播');
    }
    mod.closeLocalPlayer();
    record(name, true, '停顿期间用户暂停保持暂停、音轨未就绪时等就绪再续 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 1e:联动只操作音轨,永远不许暂停画面。
   音轨的缓冲一直比画面多出一两百秒,真正缺数据的只有画面轨。曾加过
   「音轨停住就暂停画面」的反向联动,真实浏览器回归实测(2026-12-08)它会
   和起播逻辑形成死循环:画面恢复 → 音轨被对齐时短暂 waiting → 画面被暂停
   → 音轨恢复 → 画面被拉起 → 再对齐……22 秒内循环约 4.6 万次。
   这条场景锁住两件事:音轨的 waiting / playing / canplay 都不碰画面的
   播放与暂停;画面恢复时的音轨续播也不会反过来触发画面暂停。 */
async function caseAudioTrackEventsNeverTouchVideo() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'audio_track_events_never_touch_video';
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1nohold01X', { title: 'A' });
    calls[0].resolveWithJson(PLAYABLE);
    await flushMicrotasks();
    makeStallMedia(videoEl, { duration: 600, time: 200 });
    makeStallMedia(audioEl, { duration: 600, time: 200 });
    videoEl.onplay();
    const videoPauseBefore = videoEl.props.pauseCalls || 0;
    const videoPlayBefore = videoEl.props.playCalls || 0;
    // 起播阶段的时序:画面刚起播(还在起播点附近),音轨报一次 waiting
    videoEl.props.currentTime = 0.1;
    audioEl.props.readyState = 1;
    fireMedia(audioEl, 'waiting');
    // 播放中途:音轨 waiting / canplay / playing 各种组合
    audioEl.props.currentTime = 200;
    audioEl.props.readyState = 2;
    videoEl.props.currentTime = 200;
    fireMedia(audioEl, 'waiting');
    audioEl.props.readyState = 4;
    fireMedia(audioEl, 'canplay');
    fireMedia(audioEl, 'playing');
    if ((videoEl.props.pauseCalls || 0) !== videoPauseBefore) {
      return record(name, false, '音轨事件触发了画面的 pause(): 反向联动回来了');
    }
    if (videoEl.props.paused === true) {
      return record(name, false, '音轨事件把画面停住了');
    }
    // 画面停顿 → 恢复的完整一轮:只动音轨,画面不被调用 pause() / play()
    videoEl.props.readyState = 2;
    stall(videoEl);
    if (audioEl.props.paused !== true) return record(name, false, '画面停顿时音轨没有暂停');
    videoEl.props.readyState = 4;
    videoEl.props.currentTime = 205;
    fireMedia(videoEl, 'playing');
    if (audioEl.props.paused !== false) {
      return record(name, false, '画面恢复后音轨没有续播: ' + audioEl.props.paused);
    }
    if ((videoEl.props.pauseCalls || 0) !== videoPauseBefore
        || (videoEl.props.playCalls || 0) !== videoPlayBefore) {
      return record(name, false, '画面停顿联动调用了画面的 pause() / play(): '
        + 'pause ' + videoPauseBefore + '→' + (videoEl.props.pauseCalls || 0)
        + ' play ' + videoPlayBefore + '→' + (videoEl.props.playCalls || 0));
    }
    if (videoEl.props.paused !== false) return record(name, false, '联动改变了画面的暂停状态');
    mod.closeLocalPlayer();
    record(name, true, '音轨事件与画面停顿联动都不碰画面的播放/暂停 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 1f:短时间内反复低缓冲停顿 → 自动降一档;用户亲手选过档位则不降。
   卡顿的来源是 CDN 节点当时的吞吐跟不上码率(视频轨缓冲余量长期 0–3s)。
   默认仍起最高档;45 秒内低缓冲停 2 次才降,每次播放最多降 2 档,最低档不再降。 */
async function caseRepeatedStallsStepDownQuality() {
  const doc = makeDocumentStub();
  const { fetchStub, calls } = makeFetchStub();
  const name = 'repeated_stalls_step_down_quality';
  const ladder = {
    ...PLAYABLE,
    qualities: [{ label: '2160P', height: 2160, token: 'tok4k' },
      { label: '1080P', height: 1080, token: 'tokB' },
      { label: '360P', height: 360, token: 'tokS' }],
  };
  try {
    const { mod } = await loadPlayer(doc, fetchStub);
    const audioEl = doc.getElementById('player-audio');
    const videoEl = doc.getElementById('player-video');
    const tipEl = doc.getElementById('player-tip');
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1autostep1X', { title: 'A' });
    calls[0].resolveWithJson(ladder);
    await flushMicrotasks();
    makeStallMedia(videoEl, { duration: 600, time: 50 });
    makeStallMedia(audioEl, { duration: 600, time: 50 });
    videoEl.onplay();
    const audioPauseBefore = audioEl.props.pauseCalls || 0;
    const audioLoadBefore = audioEl.props._loadCalled || 0;

    // 第 1 次低缓冲停顿:只记录,不降档
    stall(videoEl);
    if (videoEl.props.src !== '/online/stream/tok4k') {
      return record(name, false, '第 1 次停顿就降档了');
    }
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    // 第 2 次:45 秒窗口内,降一档到 1080P
    videoEl.props.currentTime = 77;
    stall(videoEl);
    if (videoEl.props.src !== '/online/stream/tokB') {
      return record(name, false, '第 2 次停顿没有自动降档,src=' + videoEl.props.src);
    }
    if (!String(tipEl.textContent).includes('1080P')) {
      return record(name, false, '自动降档没有说明切到了哪一档: ' + tipEl.textContent);
    }
    // 换源后 metadata 就绪 → 续播位置是降档前的画面位置
    videoEl.listeners.loadedmetadata.slice().forEach(h => h({ type: 'loadedmetadata', target: videoEl }));
    await flushMicrotasks();
    if (Math.abs(Number(videoEl.props.currentTime) - 77) > 0.5) {
      return record(name, false, '自动降档后没有回到原来的播放位置: ' + videoEl.props.currentTime);
    }

    // 再连停两次:降到最低档
    makeStallMedia(videoEl, { duration: 600, time: 300 });
    makeStallMedia(audioEl, { duration: 600, time: 300 });
    videoEl.onplay();
    stall(videoEl);
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    stall(videoEl);
    if (videoEl.props.src !== '/online/stream/tokS') {
      return record(name, false, '第 3、4 次停顿后没有降到第 2 档,src=' + videoEl.props.src);
    }
    videoEl.listeners.loadedmetadata.slice().forEach(h => h({ type: 'loadedmetadata', target: videoEl }));
    await flushMicrotasks();
    // 已到降档上限(也是最低档):再停也不动
    makeStallMedia(videoEl, { duration: 600, time: 400 });
    makeStallMedia(audioEl, { duration: 600, time: 400 });
    videoEl.onplay();
    stall(videoEl);
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    stall(videoEl);
    if (videoEl.props.src !== '/online/stream/tokS') {
      return record(name, false, '已达降档上限,却又降了: ' + videoEl.props.src);
    }
    mod.closeLocalPlayer();

    // 新的一次播放 + 用户亲手选了档位:缓冲再反复也不自动降
    mod.openOnlinePlayer('https://www.bilibili.com/video/BV1autostep2X', { title: 'B' });
    qualityCalls(calls).slice(-1)[0].resolveWithJson(ladder);
    await flushMicrotasks();
    makeStallMedia(videoEl, { duration: 600, time: 20 });
    makeStallMedia(audioEl, { duration: 600, time: 20 });
    videoEl.onplay();
    const segs = [...doc.getElementById('pl-quality-segs').children];
    const picked = segs[1];
    doc._listeners.filter(l => l.type === 'click')
      .forEach(l => l.handler({ target: { closest: sel => (sel === '#pl-quality-segs .pl-seg' && picked) ? picked : null } }));
    if (videoEl.props.src !== '/online/stream/tokB') {
      return record(name, false, '用户选 1080P 后没有切到 1080P: ' + videoEl.props.src);
    }
    videoEl.listeners.loadedmetadata.slice().forEach(h => h({ type: 'loadedmetadata', target: videoEl }));
    await flushMicrotasks();
    makeStallMedia(videoEl, { duration: 600, time: 30 });
    makeStallMedia(audioEl, { duration: 600, time: 30 });
    videoEl.onplay();
    stall(videoEl);
    videoEl.props.readyState = 4;
    fireMedia(videoEl, 'playing');
    stall(videoEl);
    if (videoEl.props.src !== '/online/stream/tokB') {
      return record(name, false, '用户亲手选的档位被自动降档改掉了');
    }
    mod.closeLocalPlayer();
    record(name, true, '45 秒内 2 次低缓冲停顿降一档、上限 2 档、最低档不降、用户选档后不降 成立');
  } catch (error) {
    record(name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

const cases = [
  caseAudioErrorTriggersRecovery,
  caseVideoStallPausesAudio,
  caseStartupWaitingDoesNotDeadlock,
  caseStallEdgesKeepUserIntent,
  caseAudioTrackEventsNeverTouchVideo,
  caseRepeatedStallsStepDownQuality,
  caseRecoveryCooldown,
  caseCloseReleasesAudioTrack,
  caseScrubbingDoesNotWriteSeekBar,
  caseKeyboardScrubEventuallyResumes,
  caseEmptySrcErrorIsNotAStreamFailure,
  caseStalePrefetchIsRefreshed,
  casePageSwitchCancelsWarmQueue,
  caseLocalErrorListenerDetached,
  caseDualTrackErrorRecoversOnce,
  caseAuthChangeClearsPrefetch,
  caseLocalMissingFileSaysSo,
];
for (const run of cases) {
  try { await run(); } catch (error) {
    record(run.name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  }
}

const failed = results.filter(r => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
