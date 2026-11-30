/* 主题:light / dark / auto(跟随系统)。localStorage 持久化,设置里可改。 */
import { icon } from './icons.js';
import { postJSON } from './net.js';

export function applyTheme(theme) {
  if (theme === 'auto') {
    document.body.classList.remove('dark');
    const sysDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    if (sysDark) document.body.classList.add('dark');
  } else if (theme === 'dark') {
    document.body.classList.add('dark');
  } else {
    document.body.classList.remove('dark');
  }
  syncThemeBtn();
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
