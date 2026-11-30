/* 抽屉壳：打开/关闭、焦点圈定、背景 inert 与生命周期事件。 */
import { loadConfigIntoUI } from './settings.js';

let _returnFocus = null;
let _activeName = null;

function drawerElement() { return document.getElementById('drawer'); }

/* inert 的两条写法都做一遍:支持 inert 的浏览器里 HTMLElement.inert 是反射属性,
   会同步成 content attribute;但属性写法对「只认 attribute 的实现」也有效。
   完全不支持 inert 的浏览器里两者都无害(属性只是一段无用标记),
   那种情况下靠 CSS 的 visibility:hidden 兜底。 */
function applyInert(element, inert) {
  if (!element) return;
  element.inert = !!inert;
  if (inert) element.setAttribute('inert', '');
  else element.removeAttribute('inert');
}

function setBackgroundInert(inert) {
  document.querySelectorAll('.app-shell, #lib-action-bar, #back-top').forEach((element) => {
    applyInert(element, inert);
  });
}

/* 抽屉自身也必须 inert(2026-11-30 TECH-11)。
   关闭态抽屉只被 translateX(100%) 移出屏幕,面板里的二十来个控件(按钮、
   输入框、select、textarea)仍在 Tab 序列里——键盘用户能 Tab 进一条看不见
   的抽屉;可聚焦元素落在 aria-hidden 容器内也是 ARIA 违规。
   与「背景 inert」对称:关闭时置 inert,打开时移除。 */
function setDrawerInert(inert) {
  applyInert(drawerElement(), inert);
}

function focusableElements() {
  const drawer = drawerElement();
  if (!drawer) return [];
  return [...drawer.querySelectorAll(
    'button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])',
  )].filter((element) => !element.hidden && element.getClientRects().length > 0);
}

export function openDrawer(name) {
  const drawer = drawerElement();
  document.querySelectorAll('.drawer-panel').forEach(p => p.classList.remove('active'));
  const panel = document.getElementById('dpanel-' + name);
  if (!drawer || !panel) return;

  if (!drawer.classList.contains('open')) _returnFocus = document.activeElement;
  _activeName = name;
  panel.classList.add('active');
  drawer.classList.add('open');
  drawer.setAttribute('aria-hidden', 'false');
  document.getElementById('drawer-mask').classList.add('open');
  document.body.classList.add('drawer-open');
  /* 打开时先解除 inert,再移动焦点:顺序反了的话,焦点落点仍在 inert 子树里,
     浏览器会把它退回到 body,焦点圈定就断了。 */
  setDrawerInert(false);
  setBackgroundInert(true);
  if (name === 'account') loadConfigIntoUI();
  document.dispatchEvent(new CustomEvent('drawer:opened', { detail: { name } }));

  const closeButton = panel.querySelector('[data-drawer-close]');
  (closeButton || focusableElements()[0] || drawer).focus();
}

export function closeDrawer() {
  const drawer = drawerElement();
  if (!drawer || !drawer.classList.contains('open')) return;
  const closedName = _activeName;
  drawer.classList.remove('open');
  drawer.setAttribute('aria-hidden', 'true');
  document.getElementById('drawer-mask').classList.remove('open');
  document.body.classList.remove('drawer-open');
  setBackgroundInert(false);
  /* 关闭后立刻 inert:抽屉正在滑出屏幕的 240ms 里,里面的控件不该再被 Tab 到。
     可见性由 CSS 的 visibility 过渡负责,这里只管可聚焦性。 */
  setDrawerInert(true);
  _activeName = null;
  document.dispatchEvent(new CustomEvent('drawer:closed', { detail: { name: closedName } }));
  if (_returnFocus && _returnFocus.isConnected && typeof _returnFocus.focus === 'function') {
    _returnFocus.focus();
  }
  _returnFocus = null;
}

/* 首屏抽屉就是关着的:直接给壳置 inert,避免「必须先打开一次才生效」。
   抽屉壳在 HTML 里带 aria-hidden="true",与这里的 inert 状态一致。
   ES module 是 defer 的,正常情况下 DOM 已解析完;万一脚本被提前执行,
   这里兜一次 DOMContentLoaded(别让「首屏可 Tab 进抽屉」复活)。 */
function initDrawerInert() {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => setDrawerInert(true), { once: true });
    return;
  }
  setDrawerInert(true);
}

initDrawerInert();

document.addEventListener('keydown', (event) => {
  const drawer = drawerElement();
  if (!drawer || !drawer.classList.contains('open')) return;
  if (document.querySelector('dialog[open]')) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    closeDrawer();
    return;
  }
  if (event.key !== 'Tab') return;
  const focusable = focusableElements();
  if (!focusable.length) {
    event.preventDefault();
    drawer.focus();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});
