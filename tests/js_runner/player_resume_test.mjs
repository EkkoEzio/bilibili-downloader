/* PROD-05 在线播放续播(2026-12-01):Node 最小 DOM 桩真实执行 player.js,
   锁住行为而不是字符串:

     1. 服务端/本机给定的续播位置,在 metadata 就绪后真的跳过去(走 seekTo,
        音轨一起跳),并给出「从 H:MM 继续播放」提示;
     2. 用户先自己拖动/按键定位后,续播不再强行拉回;
     3. 续播只应用一次:换档/二次 metadata 不会把人拽回旧位置;
     4. 不足 1% / 超过 95% 从头;
     5. updated_at 很旧(服务端进度的首次观测时刻)不代表无效:照常续播;
     6. 播放中 ≥5 秒节流保存一次;暂停存一次;关闭时 keepalive 存一次;
     7. 本地播放不往 /api/online/progress 发请求(既有本地续播逻辑不动)。

   由 pytest(tests/test_play_progress.py)以 node 子进程驱动:
   退出码 0 = 全部通过,stdout 逐行打印场景结果。
   桩只有这一个文件,不得依赖 npm 包(项目无 node_modules)。
*/
import { pathToFileURL, fileURLToPath } from 'node:url';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

const noop = () => {};

/* ---------- 最小 DOM 桩(与既有驱动同款) ---------- */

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

function makeElement(id, state, overrides = {}) {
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
    focus() { if (state) state.activeElement = self; },
    blur() {},
    remove() {},
    appendChild(child) { target.children.push(child); return child; },
    insertBefore() {},
    replaceChildren() { target.children.length = 0; },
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
      if (key === 'innerHTML') return obj.props.innerHTML ?? '';
      if (key === 'value') return obj.props.value ?? '';
      if (key in obj) return obj[key];
      return obj.props[key];
    },
    set(obj, key, value) {
      if (key === 'textContent') { obj._textContent = String(value); return true; }
      obj.props[key] = value;
      return true;
    },
  });
  return self;
}

function makeDocumentStub() {
  const elements = new Map();
  const docListeners = [];
  const state = { activeElement: null };
  const doc = {
    _listeners: docListeners,
    _created: [],
    _stage: null,
    fullscreenElement: null,
    _exitFullscreenCalls: 0,
    exitFullscreen() { doc._exitFullscreenCalls += 1; doc.fullscreenElement = null; },
    get activeElement() { return state.activeElement; },
    set activeElement(value) { state.activeElement = value; },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeElement(id, state));
      return elements.get(id);
    },
    querySelector(sel) {
      if (sel === '.pl-stage') return doc._stage;
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener(type, handler) { docListeners.push({ type, handler }); },
    removeEventListener() {},
    createElement(tag) {
      const el = makeElement('created-' + tag, state);
      doc._created.push(el);
      return el;
    },
  };
  doc.body = makeElement('body', state);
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

const ONLINE_URL = 'https://www.bilibili.com/video/BV1xx411c7mD';

/* 装载播放器模块;fetch 桩把 qualities 请求回成给定 payload,
   /api/online/progress 的 POST 记进 posted。 */
async function loadPlayer(doc, payload, posted) {
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = makeLocalStorageStub();
  globalThis.requestAnimationFrame = noop;
  globalThis.fetch = (url, options = {}) => {
    const target = String(url);
    if (target.startsWith('/api/online/qualities')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve(payload) });
    }
    if (target === '/api/online/progress') {
      posted.push({ url: target, body: options.body || '',
                    keepalive: !!options.keepalive });
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true }) });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  };
  const playerUrl = pathToFileURL(path.join(jsRoot, 'player.js')).href
    + '?v=' + Math.random().toString(36).slice(2);
  return import(playerUrl);
}

/* 让 openOnlinePlayer 的 fetch/then 链跑完(都是立即 resolve 的桩)。 */
async function flush() {
  for (let i = 0; i < 12; i += 1) await Promise.resolve();
}

/* 视频元素的事件既可能是 on* 属性(模块 wireVideoEvents 挂的),也可能是
   addEventListener(loadedmetadata 等),两者都要触发。 */
function fire(el, type) {
  const handler = el.props['on' + type];
  if (typeof handler === 'function') handler({ type, target: el });
  (el.listeners[type] || []).slice().forEach(fn => fn({ type, target: el }));
}

/* 触发布在 document 上的 input / click / keydown 监听。 */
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

function qualitiesPayload(resume, duration = 600) {
  return {
    ok: true,
    duration,
    title: '示例',
    qualities: [{ label: '1080P', height: 1080, token: 'tok-video' }],
    audio: 'tok-audio',
    resume,
  };
}

/* 打开在线播放器并把 metadata 设为 duration=600、currentTime=0。
   返回 { v, a, mod }。不自动 fire metadata——调用方决定时机。 */
async function openOnline(doc, payload, posted) {
  const mod = await loadPlayer(doc, payload, posted);
  mod.openOnlinePlayer(ONLINE_URL, { title: '示例' });
  await flush();
  const v = doc.getElementById('player-video');
  const a = doc.getElementById('player-audio');
  v.props.duration = 600;
  v.props.currentTime = 0;
  a.props.currentTime = 0;
  return { v, a, mod };
}

function nowSeconds() {
  return Math.floor(Date.now() / 1000);
}

/* ---------- 场景 ---------- */

/* 1. metadata 就绪后跳到续播位置,音轨一起跳,提示说清从哪继续。 */
async function caseResumeSeeksAfterMetadata() {
  const doc = makeDocumentStub();
  const posted = [];
  try {
    const { v, a } = await openOnline(
      doc, qualitiesPayload({ position: 300, duration: 600,
                              updated_at: nowSeconds(), source: 'server' }), posted);
    fire(v, 'loadedmetadata');
    if (v.props.currentTime !== 300) {
      return record('resume_seeks_after_metadata', false,
        'metadata 后没有跳到 300,currentTime=' + v.props.currentTime);
    }
    if (a.props.currentTime !== 300) {
      return record('resume_seeks_after_metadata', false,
        '音轨没有跟视频一起跳,audio.currentTime=' + a.props.currentTime);
    }
    const tip = doc.getElementById('player-tip').textContent;
    if (!tip.includes('继续播放') || !tip.includes('5:00')) {
      return record('resume_seeks_after_metadata', false, '续播提示不对:' + tip);
    }
    record('resume_seeks_after_metadata', true,
      'metadata 后经 seekTo 跳到 5:00(音轨同步)并提示 成立');
  } catch (error) {
    record('resume_seeks_after_metadata', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 2. 用户已经自己拖过:metadata 就绪后不许把位置拉回续播点。 */
async function caseResumeDoesNotFightUserSeek() {
  const doc = makeDocumentStub();
  const posted = [];
  try {
    const { v } = await openOnline(
      doc, qualitiesPayload({ position: 120, duration: 600,
                              updated_at: nowSeconds(), source: 'server' }), posted);
    const bar = doc.getElementById('pl-seek');
    bar.props.value = 500;                 // 50% → 300 秒
    fireDoc(doc, 'input', bar);
    if (v.props.currentTime !== 300) {
      return record('resume_does_not_fight_user_seek', false,
        '拖动没有生效,currentTime=' + v.props.currentTime);
    }
    fire(v, 'loadedmetadata');
    if (v.props.currentTime !== 300) {
      return record('resume_does_not_fight_user_seek', false,
        'metadata 把用户拖到的位置覆盖成 ' + v.props.currentTime);
    }
    record('resume_does_not_fight_user_seek', true,
      '用户先拖动后,续播不再强行跳 成立');
  } catch (error) {
    record('resume_does_not_fight_user_seek', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 3. 续播只应用一次:换档/二次 metadata 不再把人拉回旧位置。 */
async function caseResumeAppliedOnlyOnce() {
  const doc = makeDocumentStub();
  const posted = [];
  try {
    const { v } = await openOnline(
      doc, qualitiesPayload({ position: 300, duration: 600,
                              updated_at: nowSeconds(), source: 'server' }), posted);
    fire(v, 'loadedmetadata');
    if (v.props.currentTime !== 300) {
      return record('resume_applied_only_once', false,
        '首次 metadata 没跳到位:' + v.props.currentTime);
    }
    v.props.currentTime = 420;
    fire(v, 'loadedmetadata');
    if (v.props.currentTime !== 420) {
      return record('resume_applied_only_once', false,
        '二次 metadata 把位置拉回 ' + v.props.currentTime);
    }
    record('resume_applied_only_once', true,
      '续播只在第一次 metadata 应用 成立');
  } catch (error) {
    record('resume_applied_only_once', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 4. 不足 1% / 超过 95% 从头。 */
async function caseResumeThresholds() {
  const cases = [
    { position: 3, expect: 0, label: '3/600(0.5%)' },
    { position: 580, expect: 0, label: '580/600(96.7%)' },
    { position: 60, expect: 60, label: '60/600(10%)' },
  ];
  try {
    for (const item of cases) {
      const doc = makeDocumentStub();
      const posted = [];
      try {
        const { v } = await openOnline(
          doc, qualitiesPayload({ position: item.position, duration: 600,
                                  updated_at: nowSeconds(), source: 'server' }),
          posted);
        fire(v, 'loadedmetadata');
        if (v.props.currentTime !== item.expect) {
          return record('resume_thresholds', false,
            item.label + ' 应跳 ' + item.expect + ',实际 ' + v.props.currentTime);
        }
      } finally {
        cleanupGlobals();
      }
    }
    record('resume_thresholds', true, '1% 以下/95% 以上从头、中间正常续播 成立');
  } catch (error) {
    record('resume_thresholds', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 5. 服务端进度没有时间戳:updated_at 是首次观测时刻,可能很旧——
   那不代表位置无效,只有来源不存在时才从头。 */
async function caseOldServerProgressStillUsed() {
  try {
    const old = nowSeconds() - 11 * 60;
    const doc = makeDocumentStub();
    try {
      const { v } = await openOnline(
        doc, qualitiesPayload({ position: 300, duration: 600,
                                updated_at: old, source: 'server' }), []);
      fire(v, 'loadedmetadata');
      if (v.props.currentTime !== 300) {
        return record('old_server_progress_used', false,
          '旧的服务端观测被误当成无效,currentTime=' + v.props.currentTime);
      }
    } finally {
      cleanupGlobals();
    }
    const doc2 = makeDocumentStub();
    try {
      const { v } = await openOnline(
        doc2, qualitiesPayload({ position: 300, duration: 600,
                                 updated_at: old, source: 'local' }), []);
      fire(v, 'loadedmetadata');
      if (v.props.currentTime !== 300) {
        return record('old_server_progress_used', false,
          '旧的本机记录没有生效:' + v.props.currentTime);
      }
    } finally {
      cleanupGlobals();
    }
    record('old_server_progress_used', true,
      'updated_at 旧的服务端/本机位置照常续播 成立');
  } catch (error) {
    record('old_server_progress_used', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 6. 播放中按 ≥5 秒节流保存。 */
async function caseProgressThrottled() {
  const doc = makeDocumentStub();
  const posted = [];
  const realNow = Date.now;
  let clock = 1_000_000;
  Date.now = () => clock;
  try {
    const { v } = await openOnline(doc, qualitiesPayload(null), posted);
    v.props.currentTime = 30;
    fire(v, 'timeupdate');                  // 第一次:距上次 0 → 保存
    if (posted.length !== 1) {
      return record('progress_throttled', false,
        '首次 timeupdate 没有保存,posted=' + posted.length);
    }
    clock += 1000;
    v.props.currentTime = 35;
    fire(v, 'timeupdate');                  // 1 秒后:节流,不保存
    if (posted.length !== 1) {
      return record('progress_throttled', false,
        '5 秒内又保存了一次,posted=' + posted.length);
    }
    clock += 5001;
    v.props.currentTime = 40;
    fire(v, 'timeupdate');                  // 超过 5 秒:保存
    if (posted.length !== 2) {
      return record('progress_throttled', false,
        '超过 5 秒仍未保存,posted=' + posted.length);
    }
    const body = JSON.parse(posted[1].body);
    if (body.url !== ONLINE_URL || body.position !== 40) {
      return record('progress_throttled', false, '保存内容不对:' + posted[1].body);
    }
    record('progress_throttled', true, '播放中 ≥5 秒节流保存一次 成立');
  } catch (error) {
    record('progress_throttled', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    Date.now = realNow;
    cleanupGlobals();
  }
}

/* 7. 暂停时保存一次。 */
async function caseProgressSavedOnPause() {
  const doc = makeDocumentStub();
  const posted = [];
  try {
    const { v } = await openOnline(doc, qualitiesPayload(null), posted);
    v.props.currentTime = 42;
    fire(v, 'pause');
    if (posted.length !== 1) {
      return record('progress_saved_on_pause', false,
        '暂停没有保存,posted=' + posted.length);
    }
    const body = JSON.parse(posted[0].body);
    if (body.position !== 42 || body.duration !== 600) {
      return record('progress_saved_on_pause', false, '保存内容不对:' + posted[0].body);
    }
    record('progress_saved_on_pause', true, '暂停保存当前位置 成立');
  } catch (error) {
    record('progress_saved_on_pause', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 8. 关闭播放器时保存,且走 keepalive。 */
async function caseProgressSavedOnCloseWithKeepalive() {
  const doc = makeDocumentStub();
  const posted = [];
  try {
    const { v, mod } = await openOnline(doc, qualitiesPayload(null), posted);
    v.props.currentTime = 77;
    mod.closeLocalPlayer();
    const kept = posted.filter(item => item.keepalive);
    if (!kept.length) {
      return record('progress_saved_on_close', false,
        '关闭时没有 keepalive 保存,posted=' + JSON.stringify(posted));
    }
    const body = JSON.parse(kept[0].body);
    if (body.position !== 77) {
      return record('progress_saved_on_close', false, '关闭保存的位置不对:' + kept[0].body);
    }
    record('progress_saved_on_close', true, '关闭时 keepalive 保存当前位置 成立');
  } catch (error) {
    record('progress_saved_on_close', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 9. 本地播放不往 /api/online/progress 发请求(既有本地续播不动)。 */
async function caseLocalPlaybackDoesNotPostOnlineProgress() {
  const doc = makeDocumentStub();
  const posted = [];
  try {
    const mod = await loadPlayer(doc, qualitiesPayload(null), posted);
    mod.openLocalPlayer('task-1', { title: '本地' });
    const v = doc.getElementById('player-video');
    v.props.duration = 100;
    v.props.currentTime = 50;
    fire(v, 'timeupdate');
    fire(v, 'pause');
    if (posted.length !== 0) {
      return record('local_playback_no_online_post', false,
        '本地播放也发了在线进度请求:' + posted.length);
    }
    const stored = globalThis.localStorage.getItem('bd_play_pos:task-1');
    if (stored !== '50') {
      return record('local_playback_no_online_post', false,
        '本地续播的 localStorage 记录没写: ' + stored);
    }
    record('local_playback_no_online_post', true,
      '本地播放只走 localStorage,不发在线进度请求 成立');
  } catch (error) {
    record('local_playback_no_online_post', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* ---------- 入口 ---------- */

const scenarios = [
  caseResumeSeeksAfterMetadata,
  caseResumeDoesNotFightUserSeek,
  caseResumeAppliedOnlyOnce,
  caseResumeThresholds,
  caseOldServerProgressStillUsed,
  caseProgressThrottled,
  caseProgressSavedOnPause,
  caseProgressSavedOnCloseWithKeepalive,
  caseLocalPlaybackDoesNotPostOnlineProgress,
];

for (const scenario of scenarios) {
  await scenario();
}

const failed = results.filter(item => !item.pass);
console.log('RESULT: ' + (failed.length ? 'FAIL' : 'ALL PASS'));
process.exit(failed.length ? 1 : 0);
