/* 主题:light / dark / auto(跟随系统)。localStorage 持久化,设置里可改。 */
import { icon } from './icons.js';
import { postJSON } from './net.js';

const THEME_KEY = 'bd_theme';     // 与 settings.js / toggleTheme 共用同一个键
const DARK_QUERY = '(prefers-color-scheme: dark)';

let _current = null;      // 最近一次应用的逻辑主题:light / dark / auto
let _systemBound = false; // auto 的 change 监听只注册一次

function systemPrefersDark() {
  return !!(window.matchMedia && window.matchMedia(DARK_QUERY).matches);
}

/* auto = 跟随系统。监听只注册一次(applyTheme 会被反复调用,重复注册会让
   一次系统切换执行多遍),系统切换时只有当前仍是 auto 才改外观——用户
   显式选了 light/dark,系统换了他也不该被拽走。切回 auto 由 applyTheme
   当场按系统值应用,不必等下一次 change。 */
function watchSystemTheme() {
  if (_systemBound || typeof window.matchMedia !== 'function') return;
  const query = window.matchMedia(DARK_QUERY);
  const onChange = () => {
    if (_current !== 'auto') return;
    document.body.classList.toggle('dark', query.matches);
    syncThemeBtn();
  };
  if (typeof query.addEventListener === 'function') {
    query.addEventListener('change', onChange);
  } else if (typeof query.addListener === 'function') {
    query.addListener(onChange);      // 旧 Safari 只有 addListener
  } else {
    return;
  }
  _systemBound = true;
}

export function applyTheme(theme) {
  _current = theme === 'light' || theme === 'dark' ? theme : 'auto';
  if (_current === 'auto') {
    document.body.classList.toggle('dark', systemPrefersDark());
    watchSystemTheme();
  } else {
    document.body.classList.toggle('dark', _current === 'dark');
  }
  syncThemeBtn();
}

/* 首帧主题:模块加载时同步读本机记忆应用一次,不等任何网络请求。
   app.js 的 init() 原先要等 settings.loadConfig() 与 /api/config 两次串行
   请求才应用主题,这段时间页面停在亮色——暗色用户会看到开屏闪白。
   配置回来后由 init() 再按配置校正(存储值优先,与设置抽屉同一优先级)。
   存储值缺失/不可用一律按 auto(跟随系统)。 */
export function primeTheme() {
  let stored = null;
  try { stored = localStorage.getItem(THEME_KEY); } catch (error) { stored = null; }
  applyTheme(stored);
  return _current;
}

/* 顶栏昼夜按钮跟随当前实际状态:暗色亮太阳(点击回亮色),亮色亮月亮(点击进暗色)
   aria-label 与 title 同步(2026-11-30 TECH-11):模板里只有一句静态的
   「切换昼夜模式」,title 却随状态变——读屏用户拿到的是与当前状态无关的旧文案。 */
function syncThemeBtn() {
  const btn = document.getElementById('tb-theme');
  if (!btn) return;
  const dark = document.body.classList.contains('dark');
  btn.innerHTML = icon(dark ? 'sun' : 'moon');
  const label = dark ? '切换为亮色' : '切换为暗色';
  btn.title = label;
  btn.setAttribute('aria-label', label);
}

/* 点击顶栏昼夜切换:按当前呈现的明/暗直接取反(auto 也落成明确值),
   与设置抽屉的「外观」select 及 /api/config 保持一致。 */
export function toggleTheme() {
  const next = document.body.classList.contains('dark') ? 'light' : 'dark';
  localStorage.setItem('bd_theme', next);
  applyTheme(next);
  const sel = document.getElementById('config-theme');
  if (sel) sel.value = next;
  postJSON('/api/config', { theme: next }).catch(() => {});
}
