/* PROD-07 画中画(2026-12-01):Node 最小 DOM 桩真实执行 player.js,
   锁行为而不是字符串:

     1. 标准通道(Chromium/Edge/WebView2、Safari 13.1+):按钮存在且插在
        全屏键左边;点击调用 video.requestPictureInPicture();
     2. 按钮状态只认实际事件:点击后、事件到达前不改成「已进入」;
        enterpictureinpicture / leavepictureinpicture 才翻状态与 aria-label;
     3. 仅 WebKit 回退(Safari 10+/WKWebView):调用
        webkitSetPresentationMode('picture-in-picture') / ('inline'),
        状态由 webkitpresentationmodechanged 同步;
     4. 桌面壳实测形态:document.pictureInPictureEnabled 为 true、标准 API
        齐全,但 webkitSupportsPresentationMode('picture-in-picture') 为
        false(macOS WKWebView 默认禁 PiP)→ 不生成按钮,不是假入口;
     5. 两条通道都没有 → 不生成按钮;
     6. 调用抛错/被拒绝一律静默:不弹提示、不影响播放;NotSupportedError
        时收起按钮;
     7. 关闭播放器 / 自动连播切下一张:先退出画中画,再拆流/换源;
     8. 在线模式:进入画中画不暂停、不重挂 <audio>;浏览器若在 PiP 下
        暂停了 video,恢复时既有 onplay 同步逻辑照常把音轨接回去;
     9. 全屏与画中画互斥:进 PiP 前先退全屏,进全屏前先退 PiP;
    10. WebKit 通道等 loadedmetadata 后再判定(无媒体时它一律答 false)。

   由 pytest(tests/test_pip.py)以 node 子进程驱动:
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
      if (name === 'src') {
        delete target.props.src;
        if (doc) doc._log.push('src-cleared');
      }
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
    remove() {
      const parent = target.parentElement;
      if (parent && Array.isArray(parent.children)) {
        const at = parent.children.indexOf(self);
        if (at >= 0) parent.children.splice(at, 1);
      }
      if (doc && doc._elements.get(String(target.id)) === self) {
        doc._elements.delete(String(target.id));
      }
    },
    appendChild(child) { target.children.push(child); child.parentElement = self; return child; },
    insertBefore(child, ref) {
      const at = target.children.indexOf(ref);
      if (at < 0) target.children.push(child);
      else target.children.splice(at, 0, child);
      child.parentElement = self;
      return child;
    },
    replaceChildren() { target.children.length = 0; },
    matches() { return false; },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    load() { target.props.loadCalls = (target.props.loadCalls || 0) + 1; },
    play() {
      target.props.paused = false;
      target.props.playCalls = (target.props.playCalls || 0) + 1;
      return Promise.resolve();
    },
    pause() {
      target.props.paused = true;
      target.props.pauseCalls = (target.props.pauseCalls || 0) + 1;
      if (doc && target.id === 'player-audio') doc._log.push('audio-pause');
    },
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
      if (key === 'src' && obj.id === 'player-video' && doc) {
        doc._log.push('src-set:' + String(value));
      }
      obj.props[key] = value;
      return true;
    },
  });
  return self;
}

/* 给 <video> 装能力:标准 API / WebKit 回退 / 两者都没有。
   requestPip: undefined | 'resolve' | 'throw' | 'reject' | 'reject-notallowed' */
function installVideoCapabilities(doc, el, options = {}) {
  el.props.readyState = options.readyState == null ? 0 : options.readyState;
  el.props.webkitPresentationMode = options.webkitPresentationMode || 'inline';
  el.props.paused = true;
  if (options.requestPip) {
    el.props.requestPictureInPicture = function requestPictureInPicture() {
      doc._log.push('requestPip');
      doc._pipRequests += 1;
      if (options.requestPip === 'throw') throw new Error('boom');
      if (options.requestPip === 'reject' || options.requestPip === 'reject-notallowed') {
        const error = new Error('pip failed');
        error.name = options.requestPip === 'reject' ? 'NotSupportedError' : 'NotAllowedError';
        return Promise.reject(error);
      }
      return Promise.resolve();
    };
  }
  if (options.webkitSet) {
    el.props.webkitSetPresentationMode = function webkitSetPresentationMode(mode) {
      doc._log.push('webkitSet:' + String(mode));
      el.props.webkitPresentationMode = String(mode);
    };
  }
  if (options.webkitSupports !== undefined) {
    el.props.webkitSupportsPresentationMode = function webkitSupportsPresentationMode(mode) {
      if (mode !== 'picture-in-picture') return true;
      return typeof options.webkitSupports === 'function'
        ? !!options.webkitSupports(mode, el)
        : !!options.webkitSupports;
    };
  }
}

function makeDocumentStub(options = {}) {
  const docListeners = [];
  const elements = new Map();
  const doc = {
    _listeners: docListeners,
    _elements: elements,
    _page: null,
    _box: null,
    _stage: null,
    _log: [],
    fullscreenElement: null,
    _exitFullscreenCalls: 0,
    activeElement: null,
    _pipRequests: 0,
    _pipExitCalls: 0,
    pictureInPictureEnabled: options.pictureInPictureEnabled,
    pictureInPictureElement: null,
    exitFullscreen() {
      doc._exitFullscreenCalls += 1;
      doc._log.push('exitFullscreen');
      doc.fullscreenElement = null;
    },
    exitPictureInPicture() {
      doc._pipExitCalls += 1;
      doc._log.push('exitPip');
      doc.pictureInPictureElement = null;
      return Promise.resolve();
    },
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
  ].forEach((id) => {
    const el = makeElement(doc, 'tag-' + id);
    el.id = id;                    // Proxy 的 id setter 会同时登记进 elements
    if (id === 'player-video') installVideoCapabilities(doc, el, options);
    elements.set(id, el);
  });
  /* 控制条子元素按真实 DOM 挂到 #pl-local-controls 下,便于断言插入位置 */
  const bar = elements.get('pl-local-controls');
  ['pl-toggle', 'pl-time', 'pl-seek', 'pl-speed-segs', 'pl-volume',
    'pl-mute', 'pl-quality-wrap', 'pl-full'].forEach((id) => {
    const el = elements.get(id);
    if (!el) return;
    el.parentElement = bar;
    bar.children.push(el);
  });
  doc._stage = makeElement(doc, 'stage');
  doc._box = makeElement(doc, 'box');
  doc._stage.closest = (sel) => (sel === '.pl-box' ? doc._box : null);
  doc._box.requestFullscreen = () => {
    doc._log.push('requestFullscreen');
    doc.fullscreenElement = doc._box;
  };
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

/* ---------- 列表卡片与页面 ---------- */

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

function patchClosest(doc, id, selector) {
  const el = doc.getElementById(id);
  if (el) el.closest = (sel) => (sel === selector ? el : null);
  return el;
}

function pipButtonOf(doc) {
  const button = doc.getElementById('pl-pip');
  if (button) button.closest = (sel) => (sel === '#pl-pip' ? button : null);
  return button;
}

function openByClick(doc, card) {
  fireDoc(doc, 'click', card.button);
}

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

function enterPip(doc, v) {
  doc.pictureInPictureElement = v;
  fire(v, 'enterpictureinpicture');
}

function logIndex(doc, name) {
  return doc._log.indexOf(name);
}

/* ---------- 场景 ---------- */

/* 1. 标准通道:按钮存在、位置在全屏键左边、点击调用标准 API,
      状态只由事件更新(点击后不乐观翻状态)。 */
async function caseStandardSupported() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'resolve' });
  try {
    await loadPlayer(doc);
    const pip = pipButtonOf(doc);
    if (!pip) return record('standard_supported', false, '标准 API 可用却没有生成 #pl-pip');
    if (pip.getAttribute('aria-label') !== '进入画中画'
        || pip.getAttribute('aria-pressed') !== 'false') {
      return record('standard_supported', false,
        '初始 aria 状态不对:' + pip.getAttribute('aria-label')
        + ' / ' + pip.getAttribute('aria-pressed'));
    }
    const bar = doc.getElementById('pl-local-controls');
    const full = doc.getElementById('pl-full');
    if (pip.parentElement !== bar || bar.children.indexOf(pip) !== bar.children.indexOf(full) - 1) {
      return record('standard_supported', false, '画中画键没有紧挨在全屏键左边');
    }
    fireDoc(doc, 'click', pip);
    await flush();
    if (doc._pipRequests !== 1) {
      return record('standard_supported', false, '点击没有调用 requestPictureInPicture');
    }
    if (pip.getAttribute('aria-pressed') !== 'false') {
      return record('standard_supported', false, '事件到达前就乐观改成了已进入');
    }
    const v = doc.getElementById('player-video');
    enterPip(doc, v);
    if (pip.getAttribute('aria-pressed') !== 'true'
        || pip.getAttribute('aria-label') !== '退出画中画') {
      return record('standard_supported', false,
        'enterpictureinpicture 后状态没更新:' + pip.getAttribute('aria-pressed'));
    }
    fireDoc(doc, 'click', pip);
    await flush();
    if (doc._pipExitCalls !== 1) {
      return record('standard_supported', false, '已进入画中画时点击没有调用 exitPictureInPicture');
    }
    fire(v, 'leavepictureinpicture');
    if (pip.getAttribute('aria-pressed') !== 'false'
        || pip.getAttribute('aria-label') !== '进入画中画') {
      return record('standard_supported', false,
        'leavepictureinpicture 后状态没复位:' + pip.getAttribute('aria-pressed'));
    }
    record('standard_supported', true,
      '标准通道:生成按钮、调用 request/exit、状态只认 enter/leave 事件 成立');
  } catch (error) {
    record('standard_supported', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 2. 仅 WebKit 回退:走 webkitSetPresentationMode,状态由
      webkitpresentationmodechanged 同步。 */
async function caseWebkitFallback() {
  const doc = makeDocumentStub({
    pictureInPictureEnabled: false,
    webkitSupports: true,
    webkitSet: true,
    readyState: 1,
  });
  try {
    await loadPlayer(doc);
    const pip = pipButtonOf(doc);
    if (!pip) return record('webkit_fallback', false, '只有 WebKit API 时没有生成按钮');
    fireDoc(doc, 'click', pip);
    if (!doc._log.includes('webkitSet:picture-in-picture')) {
      return record('webkit_fallback', false,
        '点击没有调用 webkitSetPresentationMode(picture-in-picture):'
        + JSON.stringify(doc._log));
    }
    if (pip.getAttribute('aria-pressed') !== 'false') {
      return record('webkit_fallback', false, '事件到达前就乐观改成了已进入');
    }
    const v = doc.getElementById('player-video');
    v.props.webkitPresentationMode = 'picture-in-picture';
    fire(v, 'webkitpresentationmodechanged');
    if (pip.getAttribute('aria-pressed') !== 'true') {
      return record('webkit_fallback', false, 'webkitpresentationmodechanged 没有把状态置为已进入');
    }
    fireDoc(doc, 'click', pip);
    if (!doc._log.includes('webkitSet:inline')) {
      return record('webkit_fallback', false, '退出没有调用 webkitSetPresentationMode(inline)');
    }
    v.props.webkitPresentationMode = 'inline';
    fire(v, 'webkitpresentationmodechanged');
    if (pip.getAttribute('aria-pressed') !== 'false') {
      return record('webkit_fallback', false, '退出事件后状态没有复位');
    }
    record('webkit_fallback', true,
      'WebKit 回退:进入/退出走 webkitSetPresentationMode,状态由 mode 事件同步 成立');
  } catch (error) {
    record('webkit_fallback', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 3. 桌面壳实测形态:标准 API 齐全(pictureInPictureEnabled=true),
      但 WebKit 探测说这个壳不允许 PiP → 不生成按钮。 */
async function caseWebkitEmbedderDisabled() {
  const doc = makeDocumentStub({
    pictureInPictureEnabled: true,
    requestPip: 'resolve',
    webkitSupports: false,
    webkitSet: true,
    readyState: 4,
  });
  try {
    await loadPlayer(doc);
    if (doc.getElementById('pl-pip')) {
      return record('webkit_embedder_disabled', false,
        'pictureInPictureEnabled 的假阳性又生成了一个点了没反应的按钮');
    }
    const v = doc.getElementById('player-video');
    v.props.readyState = 4;
    fire(v, 'loadedmetadata');
    if (doc.getElementById('pl-pip')) {
      return record('webkit_embedder_disabled', false,
        'metadata 后重新评估仍然生成了按钮');
    }
    if (doc._pipRequests !== 0) {
      return record('webkit_embedder_disabled', false, '未经用户点击就发了 PiP 请求');
    }
    record('webkit_embedder_disabled', true,
      'macOS WKWebView 默认配置(标准开关是 true、探测是 false)下不生成按钮 成立');
  } catch (error) {
    record('webkit_embedder_disabled', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 4. 两条通道都没有:不生成按钮。 */
async function caseNoChannel() {
  const doc = makeDocumentStub({});
  try {
    await loadPlayer(doc);
    const v = doc.getElementById('player-video');
    v.props.readyState = 1;
    fire(v, 'loadedmetadata');
    if (doc.getElementById('pl-pip')) {
      return record('no_channel', false, '没有任何 PiP API 仍生成了按钮');
    }
    record('no_channel', true, '两通道都不可用时不生成按钮(不是置灰假按钮) 成立');
  } catch (error) {
    record('no_channel', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 5. 调用同步抛错:静默,不弹提示、不影响播放。 */
async function caseCallThrowsSilent() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'throw' });
  try {
    await loadPlayer(doc);
    const pip = pipButtonOf(doc);
    if (!pip) return record('call_throws_silent', false, '没有按钮');
    const v = doc.getElementById('player-video');
    v.props.src = '/api/stream/task-1';
    v.props.paused = false;
    let escaped = null;
    try {
      fireDoc(doc, 'click', pip);
    } catch (error) {
      escaped = error;
    }
    if (escaped) return record('call_throws_silent', false, '点击把异常抛给了页面:' + escaped.message);
    const tip = doc.getElementById('player-tip');
    if (tip.textContent) return record('call_throws_silent', false, '失败时弹了提示:' + tip.textContent);
    if (v.props.paused !== false || v.props.src !== '/api/stream/task-1') {
      return record('call_throws_silent', false, '失败影响了播放/换源');
    }
    record('call_throws_silent', true, 'PiP 调用抛错被静默吃掉,不弹提示、不打断播放 成立');
  } catch (error) {
    record('call_throws_silent', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 6. NotSupportedError:静默并把入口收起;NotAllowedError 保留按钮。 */
async function caseNotSupportedRemovesButton() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'reject' });
  try {
    await loadPlayer(doc);
    const pip = pipButtonOf(doc);
    if (!pip) return record('not_supported_removes_button', false, '没有按钮');
    fireDoc(doc, 'click', pip);
    await flush();
    if (doc.getElementById('pl-pip')) {
      return record('not_supported_removes_button', false,
        'NotSupportedError 之后假按钮还留在控制条上');
    }
    if (doc.getElementById('player-tip').textContent) {
      return record('not_supported_removes_button', false, '失败时弹了提示');
    }
    record('not_supported_removes_button', true,
      '引擎回 NotSupportedError 时静默收起按钮 成立');
  } catch (error) {
    record('not_supported_removes_button', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

async function caseNotAllowedKeepsButton() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'reject-notallowed' });
  try {
    await loadPlayer(doc);
    const pip = pipButtonOf(doc);
    if (!pip) return record('not_allowed_keeps_button', false, '没有按钮');
    fireDoc(doc, 'click', pip);
    await flush();
    if (!doc.getElementById('pl-pip')) {
      return record('not_allowed_keeps_button', false,
        'NotAllowedError(没有手势)把按钮也收掉了,用户无法重试');
    }
    record('not_allowed_keeps_button', true,
      'NotAllowedError 只静默失败,按钮保留供用户再试 成立');
  } catch (error) {
    record('not_allowed_keeps_button', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 7. 关闭播放器:先退出画中画,再拆流。 */
async function caseCloseExitsPip() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'resolve' });
  try {
    const card = makeCard(doc, onlineCard('视频一', URL_A));
    mountPage(doc, [card]);
    await loadPlayer(doc);
    openByClick(doc, card);
    await flush();
    const v = doc.getElementById('player-video');
    enterPip(doc, v);
    const close = patchClosest(doc, 'player-close', '#player-close');
    fireDoc(doc, 'click', close);
    if (doc._pipExitCalls !== 1) {
      return record('close_exits_pip', false, '关闭播放器没有退出画中画');
    }
    if (logIndex(doc, 'exitPip') > logIndex(doc, 'src-cleared')) {
      return record('close_exits_pip', false,
        '退出画中画的调用排在拆流之后:' + JSON.stringify(doc._log));
    }
    if (doc.getElementById('player').classList.contains('open')) {
      return record('close_exits_pip', false, '播放器没有关掉');
    }
    record('close_exits_pip', true, '关闭播放器时先退出画中画、再拆流 成立');
  } catch (error) {
    record('close_exits_pip', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 8. 自动连播切下一张:先退出上一张的画中画,再换源。 */
async function caseAutonextExitsPip() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'resolve' });
  try {
    const cardA = makeCard(doc, onlineCard('视频一', URL_A));
    const cardB = makeCard(doc, onlineCard('视频二', URL_B));
    mountPage(doc, [cardA, cardB]);
    await loadPlayer(doc, {
      payloads: {
        [URL_A]: payloadFor(URL_A, { token: 'tok-a' }),
        [URL_B]: payloadFor(URL_B, { token: 'tok-b' }),
      },
    });
    const autonext = doc.getElementById('pl-autonext');
    autonext.closest = (sel) => (sel === '#pl-autonext' ? autonext : null);
    fireDoc(doc, 'click', autonext);
    openByClick(doc, cardA);
    await flush();
    const v = doc.getElementById('player-video');
    enterPip(doc, v);
    finish(v);
    await flush();
    if (doc.getElementById('player-title').textContent !== '视频二') {
      return record('autonext_exits_pip', false,
        '连播没有切到第二张:' + doc.getElementById('player-title').textContent);
    }
    if (doc._pipExitCalls < 1) {
      return record('autonext_exits_pip', false, '连播换台前没有退出画中画');
    }
    if (logIndex(doc, 'exitPip') > logIndex(doc, 'src-set:/online/stream/tok-b')) {
      return record('autonext_exits_pip', false,
        '退出画中画排在换源之后:' + JSON.stringify(doc._log));
    }
    record('autonext_exits_pip', true,
      '自动连播换下一张前先退出画中画,再换源 成立');
  } catch (error) {
    record('autonext_exits_pip', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 9. 在线模式:进入 PiP 不暂停/不重挂 <audio>;浏览器若在 PiP 下暂停了
      video,恢复时既有 onplay 同步逻辑把音轨接回去。 */
async function caseOnlineAudioKeepsPlaying() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'resolve' });
  try {
    const card = makeCard(doc, onlineCard('视频一', URL_A));
    mountPage(doc, [card]);
    await loadPlayer(doc, { payloads: { [URL_A]: payloadFor(URL_A, { token: 'tok-a' }) } });
    openByClick(doc, card);
    await flush();
    const v = doc.getElementById('player-video');
    const a = doc.getElementById('player-audio');
    v.props.duration = 600;
    fire(v, 'loadedmetadata');
    await flush();
    const audioSrc = a.props.src;
    if (!audioSrc || a.props.hidden || a.props.paused) {
      return record('online_audio_keeps_playing', false,
        '起播后音轨状态不对:src=' + audioSrc + ' hidden=' + a.props.hidden
        + ' paused=' + a.props.paused);
    }
    const pauseCallsBefore = a.props.pauseCalls || 0;
    enterPip(doc, v);
    if (a.props.src !== audioSrc || a.props.hidden || a.props.paused) {
      return record('online_audio_keeps_playing', false,
        '进入画中画把独立音轨暂停/重挂/换源了');
    }
    if ((a.props.pauseCalls || 0) !== pauseCallsBefore) {
      return record('online_audio_keeps_playing', false, '进入画中画时调用了 audio.pause()');
    }
    /* 部分实现会在 PiP 下暂停 video:模拟 pause → play,音轨应被既有同步接回 */
    v.props.currentTime = 42;
    a.props.currentTime = 30;
    fire(v, 'pause');
    if (a.props.paused !== true) {
      return record('online_audio_keeps_playing', false, 'video 暂停没带着音轨一起停(既有语义被改)');
    }
    fire(v, 'play');
    if (a.props.paused !== false || a.props.currentTime !== 42) {
      return record('online_audio_keeps_playing', false,
        '恢复播放时音轨没有接回: paused=' + a.props.paused
        + ' t=' + a.props.currentTime);
    }
    record('online_audio_keeps_playing', true,
      '在线音轨在画中画下继续播放;video 被暂停后恢复仍按既有同步接回 成立');
  } catch (error) {
    record('online_audio_keeps_playing', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 10. 全屏与画中画互斥。 */
async function caseFullscreenMutualExclusion() {
  const doc = makeDocumentStub({ pictureInPictureEnabled: true, requestPip: 'resolve' });
  try {
    const card = makeCard(doc, onlineCard('视频一', URL_A));
    mountPage(doc, [card]);
    await loadPlayer(doc, { payloads: { [URL_A]: payloadFor(URL_A, { token: 'tok-a' }) } });
    openByClick(doc, card);
    await flush();
    const v = doc.getElementById('player-video');
    const pip = pipButtonOf(doc);
    const full = patchClosest(doc, 'pl-full', '#pl-full');

    doc.fullscreenElement = doc._box;           // 用户先按了 F 全屏
    fireDoc(doc, 'click', pip);
    if (logIndex(doc, 'exitFullscreen') < 0) {
      return record('fullscreen_mutual', false, '全屏时进画中画没有先退出全屏');
    }
    if (logIndex(doc, 'exitFullscreen') > logIndex(doc, 'requestPip')) {
      return record('fullscreen_mutual', false,
        '退出全屏排在画中画请求之后:' + JSON.stringify(doc._log));
    }

    /* 反向:在画中画中按全屏,先退画中画 */
    enterPip(doc, v);
    doc.fullscreenElement = null;
    fireDoc(doc, 'click', full);
    if (doc._pipExitCalls < 1) {
      return record('fullscreen_mutual', false, '画中画中进入全屏没有先退出画中画');
    }
    if (logIndex(doc, 'exitPip') > logIndex(doc, 'requestFullscreen')) {
      return record('fullscreen_mutual', false,
        '退出画中画排在全屏请求之后:' + JSON.stringify(doc._log));
    }
    record('fullscreen_mutual', true,
      '全屏与画中画互斥:任一方向都先退出另一个,不留两层浮层 成立');
  } catch (error) {
    record('fullscreen_mutual', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 11. WebKit 通道等 metadata 再判定:没有媒体时它一律答 false。 */
async function caseWebkitDeferredUntilMetadata() {
  const doc = makeDocumentStub({
    pictureInPictureEnabled: true,
    requestPip: 'resolve',
    webkitSupports: (mode, el) => el.props.readyState >= 1,
    webkitSet: true,
    readyState: 0,
  });
  try {
    await loadPlayer(doc);
    if (doc.getElementById('pl-pip')) {
      return record('webkit_deferred', false, '媒体还没就绪就生成了按钮(探测此时不可信)');
    }
    const v = doc.getElementById('player-video');
    v.props.readyState = 1;
    fire(v, 'loadedmetadata');
    if (!doc.getElementById('pl-pip')) {
      return record('webkit_deferred', false, 'metadata 之后没有补建按钮');
    }
    record('webkit_deferred', true,
      'WebKit 通道在 loadedmetadata 后重新评估并补建按钮 成立');
  } catch (error) {
    record('webkit_deferred', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* ---------- 入口 ---------- */

const scenarios = [
  caseStandardSupported,
  caseWebkitFallback,
  caseWebkitEmbedderDisabled,
  caseNoChannel,
  caseCallThrowsSilent,
  caseNotSupportedRemovesButton,
  caseNotAllowedKeepsButton,
  caseCloseExitsPip,
  caseAutonextExitsPip,
  caseOnlineAudioKeepsPlaying,
  caseFullscreenMutualExclusion,
  caseWebkitDeferredUntilMetadata,
];

for (const scenario of scenarios) {
  await scenario();
}

const failed = results.filter(item => !item.pass);
console.log('RESULT: ' + (failed.length ? 'FAIL' : 'ALL PASS'));
process.exit(failed.length ? 1 : 0);
