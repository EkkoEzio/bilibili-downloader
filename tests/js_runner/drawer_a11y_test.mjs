/* TECH-11 键盘可达性(2026-11-30):Node 最小 DOM 桩真实执行 drawer.js,
   锁住三条行为:

     1. 关闭态抽屉带 inert(壳上的 inert 属性为 true);
     2. 打开时移除 inert、关闭时重新置上(成对逻辑);
     3. 打开时背景 .app-shell / #lib-action-bar / #back-top 也被置 inert,
        关闭时解除——抽屉自身与背景两处都必须对称。

   由 pytest(tests/test_a11y.py)以 node 子进程驱动:退出码 0 = 全部断言通过。
   桩只有这一个文件,不得依赖 npm 包(项目无 node_modules)。
   drawer.js 会 import settings.js,后者又 import net/theme/confirm —— 全部
   都要在桩里给够最小实现,否则 import 期就炸。
*/
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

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

/* 宽容元素桩:inert 是我们真正要观察的属性,必须能读写。
   focus() 记录调用,用来断言焦点归还与焦点圈定的落点。 */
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
    isConnected: true,
    children: [],
    getClientRects() { return [{ width: 10, height: 10 }]; },
    setAttribute(name, value) {
      this.attributes[name] = value;
      // inert 是反射属性:写 attribute 等于写 IDL 属性(真实浏览器同此)
      if (name === 'inert') this.props.inert = true;
    },
    getAttribute(name) { return this.attributes[name]; },
    removeAttribute(name) {
      delete this.attributes[name];
      if (name === 'inert') this.props.inert = false;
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
    focus() { this._focusCount = (this._focusCount || 0) + 1; },
    blur() {},
    remove() {},
    appendChild(child) { this.children.push(child); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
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

/* 抽屉场景的 DOM 桩:
   - #drawer 是抽屉壳,inert 属性是本文件的核心观察点;
   - #dpanel-account / #dpanel-newdl 是两个面板;
   - .app-shell / #lib-action-bar / #back-top 是背景(抽屉打开时被 inert);
   - 焦点圈定要用 drawer.querySelectorAll(...) 与 panel.querySelector(...)。 */
function makeDrawerDom() {
  const byId = new Map();
  const get = (id) => {
    if (!byId.has(id)) byId.set(id, makeElement(id));
    return byId.get(id);
  };

  const drawer = get('drawer');
  const mask = get('drawer-mask');
  const shell = get('app-shell');
  const actionBar = get('lib-action-bar');
  const backTop = get('back-top');
  const body = get('body');

  const closeButton = makeElement('close-button');
  const focusableButton = makeElement('focusable-button');

  const accountPanel = makeElement('dpanel-account');
  accountPanel.querySelector = (sel) => (sel === '[data-drawer-close]' ? closeButton : null);
  accountPanel.querySelectorAll = () => [closeButton, focusableButton];

  const newdlPanel = makeElement('dpanel-newdl');
  newdlPanel.querySelector = (sel) => (sel === '[data-drawer-close]' ? closeButton : null);
  newdlPanel.querySelectorAll = () => [closeButton];

  const panels = [accountPanel, newdlPanel];
  const panelById = { 'dpanel-account': accountPanel, 'dpanel-newdl': newdlPanel };
  drawer.querySelectorAll = (sel) => {
    if (sel === '.drawer-panel') return panels;
    if (typeof sel === 'string' && sel.includes('button')) return [closeButton, focusableButton];
    return [];
  };

  const doc = {
    _byId: byId,
    body,
    getElementById(id) {
      if (panelById[id]) return panelById[id];
      return get(id);
    },
    querySelector(sel) {
      if (sel === 'dialog[open]') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.app-shell, #lib-action-bar, #back-top') return [shell, actionBar, backTop];
      if (sel === '.drawer-panel') return panels;
      return [];
    },
    addEventListener(type, handler) { (doc._listeners[type] ||= []).push(handler); },
    removeEventListener() {},
    dispatchEvent(event) {
      (doc._listeners[event.type] || []).forEach(handler => handler(event));
      return true;
    },
    createElement(tag) { return makeElement('created-' + tag); },
    _listeners: {},
  };
  return {
    doc,
    drawer,
    mask,
    shell,
    actionBar,
    backTop,
    body,
    panels,
    closeButton,
    focusableButton,
  };
}

/* 装配环境并 import drawer.js(带 cache-busting 查询串,ESM 缓存按 URL 记)。 */
async function loadDrawer(dom) {
  globalThis.document = dom.doc;
  globalThis.window = {
    addEventListener: noop,
    removeEventListener: noop,
    dispatchEvent: noop,
    requestAnimationFrame: noop,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    matchMedia: () => ({ matches: false, addListener: noop, removeListener: noop }),
  };
  globalThis.localStorage = {
    getItem: () => null,
    setItem: noop,
    removeItem: noop,
    clear: noop,
  };
  globalThis.fetch = () => Promise.reject(new Error('本用例不发请求'));
  globalThis.requestAnimationFrame = noop;
  globalThis.matchMedia = () => ({ matches: false, addListener: noop, removeListener: noop });
  const drawerUrl = pathToFileURL(path.join(jsRoot, 'drawer.js')).href
    + '?v=' + Math.random().toString(36).slice(2);
  const mod = await import(drawerUrl);
  return mod;
}

function cleanupGlobals() {
  delete globalThis.document;
  delete globalThis.window;
  delete globalThis.localStorage;
  delete globalThis.fetch;
  delete globalThis.requestAnimationFrame;
  delete globalThis.matchMedia;
}

/* ---------- 场景执行 ---------- */

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

/* 场景 1:首屏(抽屉未打开)抽屉壳就是 inert 的。
   原来只在 open/close 时动背景 inert,抽屉自身从未 inert —— 关闭态的二十来个
   控件仍在 Tab 序列里。 */
async function caseDrawerStartsInert() {
  const dom = makeDrawerDom();
  try {
    await loadDrawer(dom);
    if (dom.drawer.inert !== true) {
      return record('drawer_starts_inert', false,
        '抽屉首屏不是 inert,实际 inert=' + JSON.stringify(dom.drawer.inert));
    }
    /* content attribute 也必须写上:只认 attribute 的实现里 IDL 属性不生效 */
    if (!('inert' in dom.drawer.attributes)) {
      return record('drawer_starts_inert', false,
        '抽屉首屏没有 inert content attribute');
    }
    if (dom.drawer.classList.contains('open')) {
      return record('drawer_starts_inert', false, '抽屉首屏就带着 open 类');
    }
    record('drawer_starts_inert', true, '首屏抽屉壳为 inert 成立');
  } catch (error) {
    record('drawer_starts_inert', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 2:open → 移除 inert;close → 重新置 inert(成对逻辑)。 */
async function caseDrawerInertTogglesWithOpenState() {
  const dom = makeDrawerDom();
  try {
    const mod = await loadDrawer(dom);
    mod.openDrawer('account');
    if (dom.drawer.inert !== false) {
      return record('drawer_inert_toggles_with_open_state', false,
        '打开抽屉后仍是 inert,实际 inert=' + JSON.stringify(dom.drawer.inert));
    }
    if ('inert' in dom.drawer.attributes) {
      return record('drawer_inert_toggles_with_open_state', false,
        '打开抽屉后 inert content attribute 没有被移除');
    }
    if (!dom.drawer.classList.contains('open')) {
      return record('drawer_inert_toggles_with_open_state', false, '打开后没有 open 类');
    }
    if (dom.drawer.getAttribute('aria-hidden') !== 'false') {
      return record('drawer_inert_toggles_with_open_state', false,
        '打开后 aria-hidden 不是 false');
    }
    mod.closeDrawer();
    if (dom.drawer.inert !== true) {
      return record('drawer_inert_toggles_with_open_state', false,
        '关闭抽屉后没有重新置 inert,实际 inert=' + JSON.stringify(dom.drawer.inert));
    }
    if (dom.drawer.getAttribute('aria-hidden') !== 'true') {
      return record('drawer_inert_toggles_with_open_state', false,
        '关闭后 aria-hidden 不是 true');
    }
    record('drawer_inert_toggles_with_open_state', true, '打开移除 / 关闭置上 inert 成立');
  } catch (error) {
    record('drawer_inert_toggles_with_open_state', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 3:背景 inert 与抽屉 inert 互不干扰。
   背景(.app-shell / #lib-action-bar / #back-top)打开时 inert、关闭时解除;
   抽屉自身的状态必须与之独立 —— 曾经的 bug 形态是只动背景、抽屉永远不 inert。 */
async function caseBackgroundInertSymmetric() {
  const dom = makeDrawerDom();
  try {
    const mod = await loadDrawer(dom);
    mod.openDrawer('account');
    const backgrounds = [dom.shell, dom.actionBar, dom.backTop];
    for (const el of backgrounds) {
      if (el.inert !== true) {
        return record('background_inert_symmetric', false,
          '抽屉打开时背景 ' + el.id + ' 没有被 inert');
      }
    }
    if (dom.drawer.inert !== false) {
      return record('background_inert_symmetric', false, '抽屉自身没有解除 inert');
    }
    mod.closeDrawer();
    for (const el of backgrounds) {
      if (el.inert !== false) {
        return record('background_inert_symmetric', false,
          '抽屉关闭后背景 ' + el.id + ' 仍是 inert');
      }
    }
    if (dom.drawer.inert !== true) {
      return record('background_inert_symmetric', false, '抽屉关闭后自身没有置 inert');
    }
    record('background_inert_symmetric', true, '背景与抽屉两处 inert 对称 成立');
  } catch (error) {
    record('background_inert_symmetric', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 4:打开时焦点落在抽屉内的关闭按钮上(焦点圈定仍然有效),
   关闭后焦点归还到触发点(打开前的 activeElement)。 */
async function caseFocusTrapAndReturnStillWork() {
  const dom = makeDrawerDom();
  try {
    const trigger = makeElement('trigger-button');
    dom.doc.activeElement = trigger;
    const mod = await loadDrawer(dom);
    mod.openDrawer('account');
    if (dom.closeButton._focusCount < 1) {
      return record('focus_trap_and_return_still_work', false,
        '打开抽屉后焦点没有落到关闭按钮上');
    }
    mod.closeDrawer();
    if (trigger._focusCount < 1) {
      return record('focus_trap_and_return_still_work', false,
        '关闭抽屉后焦点没有归还到触发点');
    }
    record('focus_trap_and_return_still_work', true, '焦点圈定与焦点归还 成立');
  } catch (error) {
    record('focus_trap_and_return_still_work', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

/* 场景 5:DOM 尚未解析完时(readyState === 'loading'),置 inert 必须推迟到
   DOMContentLoaded —— 否则此时 getElementById('drawer') 拿到 null,
   「首屏抽屉 inert」就落空了(旧实现只管 open/close,首屏永远是可 Tab 的)。 */
async function caseDrawerInertWaitsForDomReady() {
  const dom = makeDrawerDom();
  dom.doc.readyState = 'loading';
  try {
    await loadDrawer(dom);
    if (dom.drawer.inert !== undefined && dom.drawer.inert === true) {
      return record('drawer_inert_waits_for_dom_ready', false,
        'DOM 未就绪时就置了 inert(此时抽屉元素还不存在)');
    }
    // 投递 DOMContentLoaded
    (dom.doc._listeners.DOMContentLoaded || []).forEach(handler => handler({ type: 'DOMContentLoaded' }));
    if (dom.drawer.inert !== true) {
      return record('drawer_inert_waits_for_dom_ready', false,
        'DOMContentLoaded 后抽屉仍不是 inert');
    }
    record('drawer_inert_waits_for_dom_ready', true, 'DOM 未就绪时推迟置 inert 成立');
  } catch (error) {
    record('drawer_inert_waits_for_dom_ready', false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  } finally {
    cleanupGlobals();
  }
}

const cases = [
  caseDrawerStartsInert,
  caseDrawerInertTogglesWithOpenState,
  caseBackgroundInertSymmetric,
  caseFocusTrapAndReturnStillWork,
  caseDrawerInertWaitsForDomReady,
];
for (const run of cases) {
  try { await run(); } catch (error) {
    record(run.name, false, '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  }
}

const failed = results.filter(r => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
