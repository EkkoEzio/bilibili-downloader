/* PROD-06 连续播放(2026-12-01):Node 最小 DOM 桩真实执行 player.js,
   锁行为而不是字符串:

     1. 开关默认关,只在播放器控制条里(不进模板);点一下即开、再点即关,
        状态落 bd_play_autonext,下次加载仍是上次的选择;
     2. 播完(ended)按「播放开始时列表快照」的顺序打开下一张:
        在线卡 → openOnlinePlayer,已完成本地卡 → openLocalPlayer,
        与用户点那张卡自己的播放入口一致;
     3. 下一张的标题/UP/时长/档位/播放器状态随既有打开路径更新;
        下一张自己的续播照常应用(连播不绕过 onlineUserSeeked 语义);
     4. 列表末尾提示「已是最后一个」并停手;不循环;
     5. 下一项打不开 → 提示并停手,再播完一次也不会重试;
     6. 全屏容器在连播时原样保留(.pl-box 不换、不 exitFullscreen);
     7. 快照在播放开始时定格:之后列表顺序变了也不追新列表。

   由 pytest(tests/test_autonext.py)以 node 子进程驱动:
   退出码 0 = 全部通过,stdout 逐行打印场景结果。
   桩只有这一个文件,不得依赖 npm 包(项目无 node_modules)。
*/
import { pathToFileURL, fileURLToPath } from 'node:url';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

const noop = () => {};

/* ---------- 最小 DOM 桩 ---------- */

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

function makeElement(doc, tag, overrides = {}) {
  const target = {
    tagName: String(tag || '').toUpperCase(),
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
    setAttribute(name, value) { target.attributes[name] = String(value); },
    getAttribute(name) { return target.attributes[name]; },
    removeAttribute(name) {
      delete target.attributes[name];
      if (name === 'src') delete target.props.src;
    },
    hasAttribute(name) { return name in target.attributes; },
    addEventListener(type, handler) {
      if (!target.listeners[type]) target.listeners[type] = [];
      target.listeners[type].push(handler);
      target.events.added.push({ type, handler });
    },
    removeEventListener(type, handler) {
      target.events.removed.push({ type, handler });
      const list = target.listeners[type] || [];
      const at = list.indexOf(handler);
      if (at >= 0) list.splice(at, 1);
    },
    dispatchEvent() { return true; },
    focus() { if (doc) doc.activeElement = self; },
    blur() {},
    remove() {},
    appendChild(child) { target.children.push(child); child.parentElement = self; return child; },
    insertBefore(child) { target.children.push(child); child.parentElement = self; return child; },
    replaceChildren() { target.children.length = 0; },
    matches() { return false; },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    load() { target.props.loadCalls = (target.props.loadCalls || 0) + 1; },
    play() { target.props.paused = false; return Promise.resolve(); },
    pause() { target.props.paused = true; },
    scrollIntoView() {},
    click() {},
    ...overrides,
  };
  const self = new Proxy(target, {
    get(obj, key) {
      if (key === 'textContent') return obj._textContent;
      if (key === 'id') return obj.id;
      if (Object.prototype.hasOwnProperty.call(obj.props, key)) return obj.props[key];
      if (key === 'innerHTML') return '';
      if (key === 'value') return '';
      if (key === 'hidden') return false;
      return obj[key];
    },
    set(obj, key, value) {
      if (key === 'textContent') { obj._textContent = String(value); return true; }
      if (key === 'id') {
        obj.id = String(value);
        if (doc) doc._elements.set(String(value), self);
        return true;
      }
      obj.props[key] = value;
      return true;
    },
  });
  return self;
}

function makeDocumentStub() {
  const docListeners = [];
  const elements = new Map();
  const doc = {
    _listeners: docListeners,
    _elements: elements,
    _page: null,
    _box: null,
    fullscreenElement: null,
    _exitFullscreenCalls: 0,
    activeElement: null,
    exitFullscreen() { doc._exitFullscreenCalls += 1; doc.fullscreenElement = null; },
    register(id, element) { elements.set(String(id), element); },
    getElementById(id) {
      return elements.get(String(id)) || null;
    },
    querySelector(sel) {
      if (sel === '.page.active') return doc._page;
      if (sel === '.pl-stage') return doc._stage;
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener(type, handler) { docListeners.push({ type, handler }); },
    removeEventListener() {},
    createElement(tag) { return makeElement(doc, tag); },
  };
  doc.body = makeElement(doc, 'body');
  /* 模板里播放器的那一组元素:模块初始化时会直接 getElementById。 */
  [
    'player', 'player-video', 'player-audio', 'player-title', 'player-sub',
    'player-tip', 'player-reveal', 'player-external', 'player-close',
    'pl-local-controls', 'pl-toggle', 'pl-time', 'pl-seek', 'pl-speed-segs',
    'pl-volume', 'pl-mute', 'pl-quality-wrap', 'pl-quality-segs', 'pl-full',
  ].forEach((id) => { elements.set(id, makeElement(doc, 'tag-' + id)); });
  doc._stage = makeElement(doc, 'stage');
  doc._box = makeElement(doc, 'box');
  return doc;
}

function makeWindowStub() {
  return { addEventListener: noop, removeEventListener: noop, dispatchEvent: noop };
}

function makeLocalStorageStub(store = new Map()) {
  return {
    _store: store,
    getItem: k => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: k => { store.delete(k); },
    clear: () => store.clear(),
  };
}

/* ---------- 列表卡片的 DOM 形状 ---------- */

function makeCard(doc, spec) {
  const card = makeElement(doc, 'div');
  card.className = 'video-item';
  const button = makeElement(doc, 'button');
  button.className = 'vi-play-main';
  button.dataset.playTitle = spec.title;
  button.dataset.playUp = spec.uploader || '';
  button.dataset.playDuration = String(spec.duration || 0);
  if (spec.size) button.dataset.playSize = String(spec.size);
  if (spec.url) button.dataset.playUrl = spec.url;
  if (spec.taskId) button.dataset.playTask = spec.taskId;
  else button.dataset.playOnline = spec.online;
  button.closest = (sel) => {
    if (sel.includes('.vi-play-main')) return button;
    if (sel === '.video-item') return card;
    return null;
  };
  const titleEl = makeElement(doc, 'div');
  titleEl.className = 'vi-title';
  titleEl.textContent = spec.title;
  card.textContent = spec.title;
  card.querySelector = (sel) => {
    if (sel.includes('.vi-play-main')) return button;
    if (sel === '.vi-title') return titleEl;
    if (sel === '[data-play-task]') return spec.taskId ? button : null;
    return null;
  };
  return { card, button, titleEl };
}

function mountPage(doc, cards) {
  const list = makeElement(doc, 'div');
  list.className = 'lib-list';
  const nodes = cards.map(c => c.card);
  list.querySelectorAll = (sel) => (sel === '.video-item' ? nodes : []);
  nodes.forEach((node) => { node.parentElement = list; });
  doc._page = list;
  return list;
}

/* ---------- 场景执行 ---------- */

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

function cleanupGlobals() {
  delete globalThis.document; delete globalThis.window;
  delete globalThis.localStorage; delete globalThis.fetch;
  delete globalThis.requestAnimationFrame;
}

const URL_A = 'https://www.bilibili.com/video/BV1aa411c7m1';
const URL_B = 'https://www.bilibili.com/video/BV1bb411c7m2';
const URL_C = 'https://www.bilibili.com/video/BV1cc411c7m3';

function payloadFor(url, { token = 'tok-a', resume = null } = {}) {
  return {
    ok: true,
    duration: 600,
    title: '示例',
    qualities: [{ label: '1080P', height: 1080, token }],
    audio: token + '-audio',
    resume,
  };
}

/* 装载播放器模块;qualities 请求按 ?url= 回对应 payload,并记录请求过的 URL。 */
async function loadPlayer(doc, options = {}) {
  const storage = options.storage || makeLocalStorageStub();
  const requested = options.requested || [];
  const payloads = options.payloads || {};
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = storage;
  globalThis.requestAnimationFrame = noop;
  globalThis.fetch = (url, fetchOptions = {}) => {
    const target = String(url);
    if (target.startsWith('/api/online/qualities')) {
      const parsed = new URL(target, 'http://localhost');
      const videoUrl = parsed.searchParams.get('url') || '';
      requested.push(videoUrl);
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve(payloads[videoUrl] || payloadFor(videoUrl)),
      });
    }
    if (target === '/api/online/progress') {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true }) });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  };
  const playerUrl = pathToFileURL(path.join(jsRoot, 'player.js')).href
    + '?v=' + Math.random().toString(36).slice(2);
  const mod = await import(playerUrl);
  return { mod, storage, requested };
}

async function flush() {
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
}

function fire(el, type) {
  const handler = el.props['on' + type];
  if (typeof handler === 'function') handler({ type, target: el });
  (el.listeners[type] || []).slice().forEach(fn => fn({ type, target: el }));
}

function fireDoc(doc, type, target) {
  const event = {
    type, target,
    key: target && target.key,
    metaKey: false, ctrlKey: false, altKey: false, shiftKey: false,
    isComposing: false,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation: noop,
  };
  doc._listeners.filter(l => l.type === type).forEach(l => l.handler(event));
  return event;
}

function toggleOf(doc) {
  const button = doc.getElementById('pl-autonext');
  if (button) button.closest = (sel) => (sel === '#pl-autonext' ? button : null);
  return button;
}

function openByClick(doc, card) {
  fireDoc(doc, 'click', card.button);
}

/* 打开在线播放器后把 <video> 的时长/位置摆到「播完」。 */
function finish(v, duration = 600) {
  v.props.duration = duration;
  v.props.currentTime = duration;
  fire(v, 'ended');
}

function onlineCard(title, url, extra = {}) {
  return {
    title,
    online: url,
    uploader: extra.uploader || 'UP-' + title,
    duration: extra.duration == null ? 600 : extra.duration,
    url: extra.url || '',
  };
}

function localCard(title, taskId, extra = {}) {
  return {
    title,
    taskId,
    uploader: extra.uploader || 'UP-' + title,
    duration: extra.duration == null ? 100 : extra.duration,
    size: extra.size || 1024,
    url: extra.url || 'https://www.bilibili.com/video/BV1zz411c7m9',
  };
}

/* ---------- 场景 ---------- */

/* 1. 默认关:即使列表里有下一张,播完也不动。 */
async function caseDefaultOff() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, onlineCard('视频一', URL_A));
    const cardB = makeCard(doc, onlineCard('视频二', URL_B));
    const page = mountPage(doc, [cardA, cardB]);
    const { requested } = await loadPlayer(doc, {
      payloads: { [URL_A]: payloadFor(URL_A, { token: 'tok-a' }) },
    });
    const toggle = toggleOf(doc);
    if (!toggle) return record('default_off', false, '播放器控制条上没有生成 #pl-autonext');
    if (toggle.classList.contains('on') || toggle.getAttribute('aria-pressed') !== 'false') {
      return record('default_off', false, '开关默认应为关');
    }
    openByClick(doc, cardA);
    await flush();
    const v = doc.getElementById('player-video');
    const beforeSrc = v.props.src;
    finish(v);
    await flush();
    if (v.props.src !== beforeSrc) {
      return record('default_off', false, '开关关着仍换了 src:' + v.props.src);
    }
    if (doc.getElementById('player-title').textContent !== '视频一') {
      return record('default_off', false, '开关关着仍换了标题:' + doc.getElementById('player-title').textContent);
    }
    if (requested.length !== 1) {
      return record('default_off', false, '开关关着仍发起了下一张的解析:' + JSON.stringify(requested));
    }
    if (page.querySelectorAll('.video-item').length !== 2) {
      return record('default_off', false, '页面桩被破坏');
    }
    record('default_off', true, '开关默认关闭,播完不动作 成立');
  } catch (error) {
    record('default_off', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 2. 开关点一下开、再点一下关,状态落 bd_play_autonext,重新加载仍生效。 */
async function caseTogglePersists() {
  const shared = new Map();
  try {
    const doc = makeDocumentStub();
    await loadPlayer(doc, { storage: makeLocalStorageStub(shared) });
    const toggle = toggleOf(doc);
    if (!toggle) return record('toggle_persists', false, '没有 #pl-autonext');
    fireDoc(doc, 'click', toggle);
    if (globalThis.localStorage.getItem('bd_play_autonext') !== '1') {
      return record('toggle_persists', false, '开启后没有写 bd_play_autonext=1');
    }
    if (!toggle.classList.contains('on') || toggle.getAttribute('aria-pressed') !== 'true') {
      return record('toggle_persists', false, '开启后胶囊没有 on / aria-pressed=true');
    }
    cleanupGlobals();

    /* 同一份 localStorage、新的页面:模块重新加载后应读到「开」。 */
    const doc2 = makeDocumentStub();
    await loadPlayer(doc2, { storage: makeLocalStorageStub(shared) });
    const toggle2 = toggleOf(doc2);
    if (!toggle2 || !toggle2.classList.contains('on')
        || toggle2.getAttribute('aria-pressed') !== 'true') {
      return record('toggle_persists', false, '重新加载后开关没有恢复成开');
    }
    fireDoc(doc2, 'click', toggle2);
    if (shared.get('bd_play_autonext') !== '0') {
      return record('toggle_persists', false, '关闭后没有写 bd_play_autonext=0');
    }
    if (toggle2.classList.contains('on') || toggle2.getAttribute('aria-pressed') !== 'false') {
      return record('toggle_persists', false, '关闭后胶囊仍显示 on');
    }
    record('toggle_persists', true, '开关点击切换并落 bd_play_autonext,重新加载仍生效 成立');
  } catch (error) {
    record('toggle_persists', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 3. 在线 → 在线:按列表顺序打开下一张,标题/UP/时长/档位同步,
      下一张自己的续播照常应用(连播不绕过 onlineUserSeeked)。 */
async function caseOnlineNext() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, onlineCard('视频一', URL_A, { uploader: 'UP一' }));
    const cardB = makeCard(doc, onlineCard('视频二', URL_B, { uploader: 'UP二', duration: 420 }));
    mountPage(doc, [cardA, cardB]);
    const { requested } = await loadPlayer(doc, {
      payloads: {
        [URL_A]: payloadFor(URL_A, { token: 'tok-a' }),
        [URL_B]: payloadFor(URL_B, {
          token: 'tok-b',
          resume: { position: 120, duration: 420, updated_at: Math.floor(Date.now() / 1000), source: 'local' },
        }),
      },
    });
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    await flush();
    const v = doc.getElementById('player-video');
    const a = doc.getElementById('player-audio');
    if (doc.getElementById('player-title').textContent !== '视频一') {
      return record('online_next', false, '第一张标题不对');
    }
    if (!String(v.props.src || '').includes('tok-a')) {
      return record('online_next', false, '第一张没有起播:' + v.props.src);
    }
    finish(v);
    await flush();

    if (doc.getElementById('player-title').textContent !== '视频二') {
      return record('online_next', false, '播完没有切到第二张,标题=' + doc.getElementById('player-title').textContent);
    }
    const sub = doc.getElementById('player-sub').textContent;
    if (!sub.includes('UP二') || !sub.includes('7:00')) {
      return record('online_next', false, 'UP/时长没有同步:' + sub);
    }
    if (!String(v.props.src || '').includes('tok-b')) {
      return record('online_next', false, '第二张没有换流:' + v.props.src);
    }
    if (doc.getElementById('pl-quality-wrap').hidden) {
      return record('online_next', false, '在线模式清晰度档位被隐藏了');
    }
    if (requested.filter(u => u === URL_B).length !== 1) {
      return record('online_next', false, '第二张没有按在线路径重新解析:' + JSON.stringify(requested));
    }

    /* 下一张自己的续播:metadata 就绪后跳到 2:00,而不是沿用上一张的位置。 */
    v.props.duration = 420;
    v.props.currentTime = 0;
    a.props.currentTime = 0;
    fire(v, 'loadedmetadata');
    if (v.props.currentTime !== 120 || a.props.currentTime !== 120) {
      return record('online_next', false, '第二张的续播没有应用:video=' + v.props.currentTime
        + ' audio=' + a.props.currentTime);
    }
    const tip = doc.getElementById('player-tip').textContent;
    if (!tip.includes('继续播放') || !tip.includes('2:00')) {
      return record('online_next', false, '第二张的续播提示不对:' + tip);
    }
    record('online_next', true, '在线连播:下一张换流、标题/UP/时长/档位同步、自己的续播生效 成立');
  } catch (error) {
    record('online_next', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 4. 本地 → 本地:已完成卡走 data-play-task / /api/stream,与点击一致。 */
async function caseLocalNext() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, localCard('本地一', 'task-1'));
    const cardB = makeCard(doc, localCard('本地二', 'task-2', { size: 2048 }));
    mountPage(doc, [cardA, cardB]);
    await loadPlayer(doc);
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    const v = doc.getElementById('player-video');
    if (v.props.src !== '/api/stream/task-1') {
      return record('local_next', false, '第一张没有走本地流:' + v.props.src);
    }
    finish(v, 100);
    await flush();
    if (doc.getElementById('player-title').textContent !== '本地二') {
      return record('local_next', false, '播完没有切到第二张:' + doc.getElementById('player-title').textContent);
    }
    if (v.props.src !== '/api/stream/task-2') {
      return record('local_next', false, '第二张没有走本地流:' + v.props.src);
    }
    const metaListeners = (v.listeners.loadedmetadata || []).length;
    if (metaListeners !== 1) {
      return record('local_next', false,
        '上一张的 metadata 监听没有摘:' + metaListeners + ' 个(应为 1)');
    }
    if (!doc.getElementById('player-sub').textContent.includes('2.0 KB')) {
      return record('local_next', false, '第二张的大小没有同步:' + doc.getElementById('player-sub').textContent);
    }
    if (!doc.getElementById('pl-quality-wrap').hidden || !doc.getElementById('player-audio').hidden) {
      return record('local_next', false, '本地模式没有收起在线档位/音轨');
    }
    const reveal = doc.getElementById('player-reveal');
    if (reveal.hidden) {
      return record('local_next', false, '本地播放的 Finder 入口没有显示');
    }
    record('local_next', true, '本地连播:下一张走既有 /api/stream + data-play-task 路径 成立');
  } catch (error) {
    record('local_next', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 5. 本地 → 在线:跨模式连播走同一条打开路径,档位/音轨切回在线。 */
async function caseCrossMode() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, localCard('本地一', 'task-1'));
    const cardB = makeCard(doc, onlineCard('在线二', URL_B));
    mountPage(doc, [cardA, cardB]);
    await loadPlayer(doc, { payloads: { [URL_B]: payloadFor(URL_B, { token: 'tok-b' }) } });
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    const v = doc.getElementById('player-video');
    finish(v, 100);
    await flush();
    if (doc.getElementById('player-title').textContent !== '在线二') {
      return record('cross_mode', false, '没有切到在线卡:' + doc.getElementById('player-title').textContent);
    }
    if (!String(v.props.src || '').includes('tok-b')) {
      return record('cross_mode', false, '在线卡没有换流:' + v.props.src);
    }
    if (doc.getElementById('pl-quality-wrap').hidden) {
      return record('cross_mode', false, '切到在线后清晰度档位仍是隐藏的');
    }
    if (doc.getElementById('player-audio').hidden) {
      return record('cross_mode', false, '切到在线后 DASH 音轨仍是隐藏的');
    }
    const metaListeners = (v.listeners.loadedmetadata || []).length;
    if (metaListeners !== 1) {
      return record('cross_mode', false,
        '本地→在线后残留了本地的 metadata 监听:' + metaListeners + ' 个(应为 1)');
    }
    record('cross_mode', true, '本地→在线连播:档位/音轨随模式切回 成立');
  } catch (error) {
    record('cross_mode', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 5b. 在线 → 本地:在线还没等到 metadata 就切走时,旧监听不能落到本地片上。 */
async function caseOnlineToListCleansListeners() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, onlineCard('在线一', URL_A));
    const cardB = makeCard(doc, localCard('本地二', 'task-2'));
    mountPage(doc, [cardA, cardB]);
    await loadPlayer(doc, { payloads: { [URL_A]: payloadFor(URL_A, { token: 'tok-a' }) } });
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    await flush();                        // 解析完成,onReady 已挂,但还没 metadata
    const v = doc.getElementById('player-video');
    finish(v);                            // 模拟播完(期间 metadata 一直没来)
    await flush();
    if (doc.getElementById('player-title').textContent !== '本地二') {
      return record('online_to_local_cleanup', false,
        '没有切到本地卡:' + doc.getElementById('player-title').textContent);
    }
    if (v.props.src !== '/api/stream/task-2') {
      return record('online_to_local_cleanup', false, '本地卡没有换流:' + v.props.src);
    }
    const metaListeners = (v.listeners.loadedmetadata || []).length;
    if (metaListeners !== 1) {
      return record('online_to_local_cleanup', false,
        '在线→本地后残留了在线的 metadata 监听:' + metaListeners + ' 个(应为 1)');
    }
    record('online_to_local_cleanup', true,
      '在线→本地连播摘掉了在线的 metadata 监听,本地片按自己的续播打开 成立');
  } catch (error) {
    record('online_to_local_cleanup', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 6. 列表末尾:提示「已是最后一个」并停手,不循环。 */
async function caseQueueEnd() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, onlineCard('唯一一张', URL_A));
    mountPage(doc, [cardA]);
    const { requested } = await loadPlayer(doc, {
      payloads: { [URL_A]: payloadFor(URL_A, { token: 'tok-a' }) },
    });
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    await flush();
    const v = doc.getElementById('player-video');
    finish(v);
    await flush();
    const tip = doc.getElementById('player-tip').textContent;
    if (tip !== '已是最后一个') {
      return record('queue_end', false, '末尾提示不对:' + tip);
    }
    if (requested.length !== 1) {
      return record('queue_end', false, '末尾仍发了解析请求:' + JSON.stringify(requested));
    }
    if (doc.getElementById('player-title').textContent !== '唯一一张') {
      return record('queue_end', false, '末尾仍换了标题');
    }
    fire(v, 'ended');
    await flush();
    if (doc.getElementById('player-tip').textContent !== '已是最后一个') {
      return record('queue_end', false, '再次播完的提示不对:' + doc.getElementById('player-tip').textContent);
    }
    record('queue_end', true, '列表末尾提示「已是最后一个」并停手,不循环 成立');
  } catch (error) {
    record('queue_end', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 7. 下一项打不开:提示并停手;再播完一次也不重试。 */
async function caseNextOpenFails() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, onlineCard('视频一', URL_A));
    const cardB = makeCard(doc, onlineCard('坏链接', 'https://example.com/video/2'));
    mountPage(doc, [cardA, cardB]);
    await loadPlayer(doc, { payloads: { [URL_A]: payloadFor(URL_A, { token: 'tok-a' }) } });
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    await flush();
    const v = doc.getElementById('player-video');
    finish(v);
    await flush();
    const tip = doc.getElementById('player-tip').textContent;
    if (tip !== '下一个视频打不开,已停止自动连播') {
      return record('next_open_fails', false, '失败提示不对:' + tip);
    }
    if (doc.getElementById('player-title').textContent !== '视频一') {
      return record('next_open_fails', false, '打不开时仍换了标题:' + doc.getElementById('player-title').textContent);
    }
    fire(v, 'ended');
    await flush();
    if (doc.getElementById('player-tip').textContent !== '没有可连播的下一个视频') {
      return record('next_open_fails', false, '再次播完又去重试了:' + doc.getElementById('player-tip').textContent);
    }
    record('next_open_fails', true, '下一项打不开时提示并清空快照,不循环重试 成立');
  } catch (error) {
    record('next_open_fails', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 8. 全屏下连播:复用同一个 .pl-box / 同一个 <video>,不退出全屏。 */
async function caseFullscreenKept() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, localCard('本地一', 'task-1'));
    const cardB = makeCard(doc, localCard('本地二', 'task-2'));
    mountPage(doc, [cardA, cardB]);
    await loadPlayer(doc);
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    const box = doc._box;
    doc.fullscreenElement = box;          // 模拟用户按 F 进入全屏
    const v = doc.getElementById('player-video');
    finish(v, 100);
    await flush();
    if (doc.fullscreenElement !== box) {
      return record('fullscreen_kept', false, '连播把全屏容器换掉/退出了');
    }
    if (doc._exitFullscreenCalls !== 0) {
      return record('fullscreen_kept', false, '连播调用了 exitFullscreen');
    }
    if (!doc.getElementById('player').classList.contains('open')) {
      return record('fullscreen_kept', false, '连播把播放器关掉了');
    }
    if (v.props.src !== '/api/stream/task-2') {
      return record('fullscreen_kept', false, '全屏下没有切到第二张:' + v.props.src);
    }
    record('fullscreen_kept', true, '全屏容器原样保留,连播照常切到下一张 成立');
  } catch (error) {
    record('fullscreen_kept', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 9. 快照在播放开始时定格:之后列表顺序变化不追新列表。 */
async function caseSnapshotFrozen() {
  const doc = makeDocumentStub();
  try {
    const cardA = makeCard(doc, onlineCard('视频一', URL_A));
    const cardB = makeCard(doc, onlineCard('视频二', URL_B));
    const cardC = makeCard(doc, onlineCard('视频三', URL_C));
    const page = mountPage(doc, [cardA, cardB]);
    const { requested } = await loadPlayer(doc, {
      payloads: {
        [URL_A]: payloadFor(URL_A, { token: 'tok-a' }),
        [URL_B]: payloadFor(URL_B, { token: 'tok-b' }),
        [URL_C]: payloadFor(URL_C, { token: 'tok-c' }),
      },
    });
    fireDoc(doc, 'click', toggleOf(doc));
    openByClick(doc, cardA);
    await flush();
    const v = doc.getElementById('player-video');
    // 播放开始后列表被改写(等价于翻页/筛选后重渲染):顺序变成 三、一
    page.querySelectorAll = (sel) => (sel === '.video-item' ? [cardC.card, cardA.card] : []);
    [cardC.card, cardA.card].forEach((node) => { node.parentElement = page; });
    finish(v);
    await flush();
    if (doc.getElementById('player-title').textContent !== '视频二') {
      return record('snapshot_frozen', false, '没有按播放开始时的快照走下一张:' + doc.getElementById('player-title').textContent);
    }
    if (requested.includes(URL_C)) {
      return record('snapshot_frozen', false, '追了新列表(解析了视频三)');
    }
    record('snapshot_frozen', true, '列表快照在播放开始时定格,翻页/筛选后不追新列表 成立');
  } catch (error) {
    record('snapshot_frozen', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* ---------- 入口 ---------- */

const scenarios = [
  caseDefaultOff,
  caseTogglePersists,
  caseOnlineNext,
  caseLocalNext,
  caseCrossMode,
  caseOnlineToListCleansListeners,
  caseQueueEnd,
  caseNextOpenFails,
  caseFullscreenKept,
  caseSnapshotFrozen,
];

for (const scenario of scenarios) {
  await scenario();
}

const failed = results.filter(item => !item.pass);
console.log('RESULT: ' + (failed.length ? 'FAIL' : 'ALL PASS'));
process.exit(failed.length ? 1 : 0);
