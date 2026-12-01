/* PROD-04 播放器快捷键(2026-12-01):Node 最小 DOM 桩真实执行 player.js,
   锁住键位行为而不是字符串:

     1. m 切换静音(走 setMuted);
     2. j 后退 10 秒(走既有 seek 路径);
     3. 数字键 5 跳到 50%;
     4. 焦点在 input 上时按键不触发播放器动作;
     5. Cmd+M 不触发播放器动作;
     6. 播放器没打开时 f 不触发全屏;
     7. , / . 只在暂停态逐帧;
     8. 拖动进度条期间按 j:先 finishScrub 收尾,再跳到正确位置;
     9. ? 打开快捷键说明 <dialog>,焦点落在关闭按钮,关闭后焦点归还。

   由 pytest(tests/test_player_shortcuts.py)以 node 子进程驱动:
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

/* 宽容元素桩:已知属性/方法照实,未知读取给 props,未知调用会抛错
   (宁可炸也不静默通过——静默会让「没调用」被误判成「调用了」)。 */
function makeElement(id, state, overrides = {}) {
  const target = {
    id,
    props: {},                 // 显式赋值记录(src/currentTime/muted/...)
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
    _created: [],          // createElement 出来的元素(找说明弹窗用)
    _stage: null,          // querySelector('.pl-stage') 的返回值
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
      if (tag === 'dialog') {
        // 原生 <dialog> 的最小等价物:open 状态 + close 事件。
        // showModal 只对**在文档里**的 dialog 有效:游离元素在真实浏览器抛
        // InvalidStateError,弹窗永远打不开(2026-12-01 浏览器实测抓到的 bug)。
        // 桩里照实校验,否则「没挂进 body」会被静默放过。
        el.showModal = () => {
          if (!doc.body.children.includes(el)) {
            throw new Error('InvalidStateError: dialog is not attached to the document');
          }
          el.props.open = true;
        };
        el.close = () => {
          el.props.open = false;
          (el.listeners.close || []).slice().forEach(handler => handler({ type: 'close' }));
        };
      }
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

/* 每个场景重新 import:ESM 缓存按 URL 记,不加 cache-busting 串会拿到
   上一个场景的实例(它的 document 已经删了)。 */
async function loadPlayer(doc) {
  globalThis.document = doc;
  globalThis.window = makeWindowStub();
  globalThis.localStorage = makeLocalStorageStub();
  globalThis.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  globalThis.requestAnimationFrame = noop;
  const playerUrl = pathToFileURL(path.join(jsRoot, 'player.js')).href
    + '?v=' + Math.random().toString(36).slice(2);
  return import(playerUrl);
}

/* 走真实的事件路径:模块导入时注册的 document keydown 监听。 */
function fireKey(doc, options) {
  const event = {
    key: options.key,
    target: options.target || doc.body,
    metaKey: !!options.metaKey,
    ctrlKey: !!options.ctrlKey,
    altKey: !!options.altKey,
    shiftKey: !!options.shiftKey,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation: noop,
  };
  doc._listeners.filter(l => l.type === 'keydown').forEach(l => l.handler(event));
  return event;
}

/* 打开本地播放器(不碰网络),把时长/位置设成可控的 100 / 50。 */
function openLocal(doc, mod) {
  mod.openLocalPlayer('task-1', { title: '本地' });
  const videoEl = doc.getElementById('player-video');
  videoEl.props.duration = 100;
  videoEl.props.currentTime = 50;
  return videoEl;
}

/* ---------- 场景 ---------- */

/* 1. m 切换静音:走 setMuted,按钮状态同步。 */
async function caseMuteToggle() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);
    if (videoEl.props.muted !== false) {
      return record('mute_toggle', false, '打开播放器时未处于非静音,实际 muted=' + videoEl.props.muted);
    }
    fireKey(doc, { key: 'm' });
    if (videoEl.props.muted !== true) {
      return record('mute_toggle', false, '按 m 没有静音,实际 muted=' + videoEl.props.muted);
    }
    const muteButton = doc.getElementById('pl-mute');
    if (muteButton.dataset.state !== 'muted') {
      return record('mute_toggle', false, '按 m 后静音按钮状态没同步:' + muteButton.dataset.state);
    }
    fireKey(doc, { key: 'm' });
    if (videoEl.props.muted !== false) {
      return record('mute_toggle', false, '再按 m 没有取消静音,实际 muted=' + videoEl.props.muted);
    }
    record('mute_toggle', true, 'm 在静音/取消静音之间切换并同步按钮 成立');
  } catch (error) {
    record('mute_toggle', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 2. j 后退 10 秒(与 ←/→ 的 5 秒并存)。 */
async function caseJumpBackTenSeconds() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);     // currentTime = 50
    fireKey(doc, { key: 'j' });
    if (videoEl.props.currentTime !== 40) {
      return record('jump_back_ten_seconds', false,
        'j 没有后退 10 秒,currentTime=' + videoEl.props.currentTime);
    }
    fireKey(doc, { key: 'l' });
    if (videoEl.props.currentTime !== 50) {
      return record('jump_back_ten_seconds', false,
        'l 没有前进 10 秒,currentTime=' + videoEl.props.currentTime);
    }
    fireKey(doc, { key: 'ArrowLeft' });
    if (videoEl.props.currentTime !== 45) {
      return record('jump_back_ten_seconds', false,
        '← 没有后退 5 秒(既有键位被改坏),currentTime=' + videoEl.props.currentTime);
    }
    record('jump_back_ten_seconds', true, 'j/l 10 秒与 ←/→ 5 秒并存 成立');
  } catch (error) {
    record('jump_back_ten_seconds', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 3. 数字键按百分比跳:5 → 50%,0 → 0%,9 → 90%。 */
async function caseDigitSeeksToPercent() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);     // duration = 100
    videoEl.props.currentTime = 0;
    fireKey(doc, { key: '5' });
    if (videoEl.props.currentTime !== 50) {
      return record('digit_seeks_to_percent', false, '5 没有跳到 50%,currentTime=' + videoEl.props.currentTime);
    }
    fireKey(doc, { key: '9' });
    if (videoEl.props.currentTime !== 90) {
      return record('digit_seeks_to_percent', false, '9 没有跳到 90%,currentTime=' + videoEl.props.currentTime);
    }
    fireKey(doc, { key: '0' });
    if (videoEl.props.currentTime !== 0) {
      return record('digit_seeks_to_percent', false, '0 没有跳到开头,currentTime=' + videoEl.props.currentTime);
    }
    record('digit_seeks_to_percent', true, '0/5/9 分别跳到 0%/50%/90% 成立');
  } catch (error) {
    record('digit_seeks_to_percent', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 4. 焦点在输入类控件上时按键原样交给控件。 */
async function caseInputTargetIsNotHijacked() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);
    const inputTarget = {
      closest(sel) { return String(sel).includes('input') ? inputTarget : null; },
    };
    fireKey(doc, { key: 'm', target: inputTarget });
    if (videoEl.props.muted !== false) {
      return record('input_target_not_hijacked', false, '输入框里的 m 仍然触发了静音');
    }
    const before = videoEl.props.currentTime;
    fireKey(doc, { key: 'j', target: inputTarget });
    if (videoEl.props.currentTime !== before) {
      return record('input_target_not_hijacked', false, '输入框里的 j 仍然触发了快退');
    }
    record('input_target_not_hijacked', true, '输入框聚焦时 m / j 都不触发播放器动作 成立');
  } catch (error) {
    record('input_target_not_hijacked', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 5. 带 Cmd/Ctrl 的按键不碰播放器(Cmd+M 是系统最小化,Cmd+R 是刷新)。 */
async function caseCommandModifierIgnored() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);
    fireKey(doc, { key: 'm', metaKey: true });
    if (videoEl.props.muted !== false) {
      return record('command_modifier_ignored', false, 'Cmd+M 触发了静音');
    }
    const before = videoEl.props.currentTime;
    fireKey(doc, { key: 'j', ctrlKey: true });
    if (videoEl.props.currentTime !== before) {
      return record('command_modifier_ignored', false, 'Ctrl+J 触发了快退');
    }
    record('command_modifier_ignored', true, 'Cmd+M / Ctrl+J 都不触发播放器动作 成立');
  } catch (error) {
    record('command_modifier_ignored', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 5b. 页面级快捷键不被播放器吃掉:Cmd/Ctrl+R(刷新)、搜索框 Esc。 */
async function casePageShortcutsUntouched() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    // 播放器没打开:Esc 归页面,播放器不 preventDefault
    const escClosed = fireKey(doc, { key: 'Escape' });
    if (escClosed.defaultPrevented) {
      return record('page_shortcuts_untouched', false, '播放器关闭时 Esc 被播放器吞了');
    }
    // 播放器打开:Cmd/Ctrl+R 仍然不拦(交给 app.js 的刷新)
    openLocal(doc, mod);
    for (const modifier of ['metaKey', 'ctrlKey']) {
      const refresh = fireKey(doc, { key: 'r', [modifier]: true });
      if (refresh.defaultPrevented) {
        return record('page_shortcuts_untouched', false,
          modifier + ' + R 被播放器吞了');
      }
    }
    record('page_shortcuts_untouched', true, 'Esc(关闭态)与 Cmd/Ctrl+R 不被播放器拦截 成立');
  } catch (error) {
    record('page_shortcuts_untouched', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 6. 播放器没打开时 f 不触发全屏;打开后 f 正常全屏 / 退出全屏。 */
async function caseFullscreenOnlyWhenOpen() {
  const doc = makeDocumentStub();
  const counter = { entered: 0 };
  const box = makeElement('pl-box', null, {
    requestFullscreen() { counter.entered += 1; return Promise.resolve(); },
  });
  doc._stage = makeElement('pl-stage', null, {
    closest(sel) { return sel === '.pl-box' ? box : null; },
  });
  try {
    const mod = await loadPlayer(doc);
    fireKey(doc, { key: 'f' });
    if (counter.entered !== 0) {
      return record('fullscreen_only_when_open', false, '播放器没打开时 f 也触发了全屏');
    }
    openLocal(doc, mod);
    fireKey(doc, { key: 'f' });
    if (counter.entered !== 1) {
      return record('fullscreen_only_when_open', false, '播放器打开后 f 没有触发全屏,次数=' + counter.entered);
    }
    doc.fullscreenElement = box;
    fireKey(doc, { key: 'f' });
    if (doc._exitFullscreenCalls !== 1) {
      return record('fullscreen_only_when_open', false, '全屏态再按 f 没有退出全屏');
    }
    record('fullscreen_only_when_open', true, '关闭时不响应、打开时全屏/退出全屏 成立');
  } catch (error) {
    record('fullscreen_only_when_open', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 7. , / . 只在暂停态逐帧;步长是 1001/30000 秒。 */
async function caseFrameStepOnlyWhenPaused() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);     // currentTime = 50,play() 后 paused=false
    const playingAt = videoEl.props.currentTime;
    fireKey(doc, { key: '.' });
    if (videoEl.props.currentTime !== playingAt) {
      return record('frame_step_only_when_paused', false, '播放态按 . 也逐帧了');
    }
    videoEl.props.paused = true;
    fireKey(doc, { key: '.' });
    const forward = videoEl.props.currentTime - playingAt;
    if (Math.abs(forward - 1001 / 30000) > 1e-9) {
      return record('frame_step_only_when_paused', false,
        '. 的步长不是 1001/30000,实际 ' + forward);
    }
    fireKey(doc, { key: ',' });
    if (Math.abs(videoEl.props.currentTime - playingAt) > 1e-9) {
      return record('frame_step_only_when_paused', false,
        ', 没有退回一帧,currentTime=' + videoEl.props.currentTime);
    }
    record('frame_step_only_when_paused', true, '暂停态逐帧、播放态不响应、步长 1001/30000 成立');
  } catch (error) {
    record('frame_step_only_when_paused', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 8. 拖动进度条期间按 j:先 finishScrub 收尾,再跳到正确位置。
   否则拖动守卫会一直挡住 timeupdate 的回写,滑块停在旧位置。 */
async function caseSeekDuringScrubFinishesIt() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);
    const seekBar = doc.getElementById('pl-seek');
    const seekTarget = { id: 'pl-seek', value: '700' };
    doc._listeners.filter(l => l.type === 'pointerdown')
      .forEach(l => l.handler({ target: seekTarget }));
    doc._listeners.filter(l => l.type === 'input')
      .forEach(l => l.handler({ target: seekTarget }));
    if (videoEl.props.currentTime !== 70) {
      return record('seek_during_scrub_finishes_it', false,
        '拖动没有把位置改到 70,currentTime=' + videoEl.props.currentTime);
    }
    fireKey(doc, { key: 'j' });
    if (videoEl.props.currentTime !== 60) {
      return record('seek_during_scrub_finishes_it', false,
        '拖动后按 j 没有跳到 60,currentTime=' + videoEl.props.currentTime);
    }
    if (String(seekBar.props.value) !== '600') {
      return record('seek_during_scrub_finishes_it', false,
        '拖动守卫没有收尾,滑块停在 ' + seekBar.props.value);
    }
    record('seek_during_scrub_finishes_it', true, '拖动中按键先收尾再跳、滑块恢复回写 成立');
  } catch (error) {
    record('seek_during_scrub_finishes_it', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 9. ? 打开快捷键说明 <dialog>:内容含全部键位,焦点落在关闭按钮,
   关闭后焦点回到打开前的位置;弹窗开着时播放器键位让路。 */
function textOf(element) {
  const parts = [element._textContent || ''];
  for (const child of element.children || []) parts.push(textOf(child));
  return parts.join(' ');
}

async function caseHelpDialog() {
  const doc = makeDocumentStub();
  try {
    const mod = await loadPlayer(doc);
    const videoEl = openLocal(doc, mod);
    const origin = doc.getElementById('player-close');
    doc.activeElement = origin;

    fireKey(doc, { key: '?', shiftKey: true });
    const dialog = doc._created.find(el => el.props.className === 'confirm-dialog');
    if (!dialog) {
      return record('help_dialog', false, '按 ? 没有创建说明弹窗');
    }
    if (dialog.props.open !== true) {
      return record('help_dialog', false, '说明弹窗没有以 showModal 打开');
    }
    const text = textOf(dialog);
    const needed = ['空格 / K', '← / →', 'J / L', '↑ / ↓', 'M', 'F', '0 - 9', ', / .', 'Esc', 'Tab / Shift+Tab', '?'];
    const missing = needed.filter(item => !text.includes(item));
    if (missing.length) {
      return record('help_dialog', false, '说明弹窗缺少键位: ' + missing.join('、'));
    }
    const form = dialog.children[2];
    const closeButton = form && form.children[0];
    if (!closeButton) {
      return record('help_dialog', false, '说明弹窗里没有关闭按钮');
    }
    if (doc.activeElement !== closeButton) {
      return record('help_dialog', false, '打开后焦点没有落在关闭按钮上');
    }
    // 弹窗开着时播放器键位让路
    const mutedBefore = videoEl.props.muted;
    fireKey(doc, { key: 'm' });
    if (videoEl.props.muted !== mutedBefore) {
      return record('help_dialog', false, '说明弹窗开着时 m 仍然触发了静音');
    }
    dialog.close();
    if (dialog.props.open !== false) {
      return record('help_dialog', false, '关闭后弹窗仍是 open 状态');
    }
    if (doc.activeElement !== origin) {
      return record('help_dialog', false, '关闭后焦点没有归还给打开前的元素');
    }
    record('help_dialog', true, '? 打开说明、键位齐全、焦点圈定与归还 成立');
  } catch (error) {
    record('help_dialog', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 9b. 播放器没打开时,? 仍然能打开说明(PROD-04 的唯一例外键)。 */
async function caseHelpDialogWhenClosed() {
  const doc = makeDocumentStub();
  try {
    await loadPlayer(doc);
    fireKey(doc, { key: '?', shiftKey: true });
    const dialog = doc._created.find(el => el.props.className === 'confirm-dialog');
    if (!dialog || dialog.props.open !== true) {
      return record('help_dialog_when_closed', false, '播放器关闭时按 ? 没有打开说明');
    }
    dialog.close();
    record('help_dialog_when_closed', true, '播放器关闭时 ? 仍能打开说明 成立');
  } catch (error) {
    record('help_dialog_when_closed', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

const cases = [
  caseMuteToggle,
  caseJumpBackTenSeconds,
  caseDigitSeeksToPercent,
  caseInputTargetIsNotHijacked,
  caseCommandModifierIgnored,
  casePageShortcutsUntouched,
  caseFullscreenOnlyWhenOpen,
  caseFrameStepOnlyWhenPaused,
  caseSeekDuringScrubFinishesIt,
  caseHelpDialog,
  caseHelpDialogWhenClosed,
];
for (const run of cases) {
  try { await run(); } catch (error) {
    record(run.name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  }
}

const failed = results.filter(r => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
