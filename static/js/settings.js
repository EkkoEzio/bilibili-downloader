/* 设置（账号抽屉下半部分）：改动即生效，无保存按钮。 */
import { getJSON, postJSON, postEmpty } from './net.js';
import { applyTheme } from './theme.js';
import { toast, confirmAction, withPending } from './confirm.js';
import { safeHttpUrl } from './util.js';
import { formatDiskSpace, loadDiskSpaceNotice } from './pages/downloads.js';

export let DL_DIR = '~/Downloads/bilibili';
let _statusTimer = null;

export function setDlDir(v) { DL_DIR = v; }

/* 「退出应用」入口(仅打包版)。
   窗口关掉只是最小化到 Dock,后台照常监控下载;想彻底停掉走这里,
   不用去猜菜单栏那个小图标在哪(2026-11-22 用户报障「退不出去」)。 */
export async function quitApp() {
  const info = await getJSON('/api/app/info').catch(() => null);
  if (!info || !info.packaged) {
    toast('源码运行模式:请在启动终端按 Ctrl-C 退出');
    return;
  }
  const ok = await confirmAction({
    title: '退出应用',
    message: '退出会停掉后台的自动监控与下载队列，正在下载的任务会中断。',
    detail: '确定退出吗？',
    confirmLabel: '退出',
    danger: true,
  });
  if (!ok) return;
  try {
    await postEmpty('/api/app/quit');
    toast('正在退出…');
  } catch (error) {
    toast(error.message || '退出请求失败');
  }
}

/* 打包版才显示「退出应用」那一行。 */
export async function refreshAppExitRow() {
  const row = document.getElementById('app-exit-row');
  if (!row) return;
  const info = await getJSON('/api/app/info').catch(() => null);
  row.hidden = !(info && info.packaged);
}

function formatStatusTime(value) {
  const timestamp = Number(value);
  if (!Number.isFinite(timestamp) || timestamp <= 0) return '';
  return new Date(timestamp * 1000).toLocaleString('zh-CN', { hour12: false });
}

function renderAutoRefreshStatus(status) {
  const lines = [];
  if (status.running) lines.push('正在检查自动下载清单');
  else if (status.scheduler_running) lines.push('后台定时检查已启动');
  else lines.push('后台定时检查未运行');

  const next = formatStatusTime(status.next_run_at);
  if (next && !status.running) lines.push(`下次检查：${next}`);
  const lastSuccess = formatStatusTime(status.last_success_at);
  if (lastSuccess) lines.push(`上次完成：${lastSuccess}，入队 ${Number(status.last_enqueued) || 0} 条`);
  const partial = Number(status.last_partial_errors) || 0;
  // 这个计数同时包含 UP 与合集/收藏夹订阅的失败,文案不能只写「UP」。
  if (partial) lines.push(`上轮有 ${partial} 项检查失败（UP 或合集），其余已继续处理`);
  if (status.last_error) lines.push(`上轮错误：${status.last_error}`);
  return lines.join(' · ');
}

/* 往 role="status" 的 live region 写文案:值没变就不写。
   下面这两处状态行在账号抽屉打开期间每 5 秒轮询一次,原样重写会让读屏
   反复播报同一句话(2026-12-07 审查)。 */
function setTextIfChanged(element, text) {
  if (element && element.textContent !== text) element.textContent = text;
}

export async function loadAutoRefreshStatus() {
  const targets = [
    document.getElementById('auto-refresh-status'),
    document.getElementById('auto-refresh-subs-status'),
  ].filter(Boolean);
  if (!targets.length) return null;
  try {
    const status = await getJSON('/api/auto-refresh/status');
    const text = renderAutoRefreshStatus(status);
    targets.forEach((element) => setTextIfChanged(element, text));
    return status;
  } catch (error) {
    const text = `自动检查状态读取失败：${error.message || '请求失败'}`;
    targets.forEach((element) => setTextIfChanged(element, text));
    return null;
  }
}

/* 下载目录剩余空间(PROD-12):本地只读接口,零上游请求;拿不到就整行隐藏。 */
export async function loadDiskSpace() {
  const row = document.getElementById('config-disk-row');
  const text = document.getElementById('config-disk-space');
  if (!row || !text) return;
  try {
    const usage = await getJSON('/api/disk-space');
    if (!usage.ok || !usage.available) { row.hidden = true; return; }
    text.textContent = `剩余 ${formatDiskSpace(usage.free_bytes)} / 共 ${formatDiskSpace(usage.total_bytes)}`;
    row.hidden = false;
  } catch (error) {
    row.hidden = true;
  }
}

export function loadConfigIntoUI() {
  loadAutoRefreshStatus();
  loadDiskSpace();
  return getJSON('/api/config').then(r => {
    if (!r.ok) return;
    document.getElementById('config-dir-input').value = r.download_dir || DL_DIR;
    document.getElementById('config-concurrent').value = String(r.max_concurrent || 2);
    document.getElementById('config-ratelimit').value = String(r.ratelimit_mbps || 0);
    const theme = r.theme || localStorage.getItem('bd_theme') || 'auto';
    const el = document.getElementById('config-theme');
    if (el) el.value = theme;
    const checks = {
      'config-save-danmaku': r.save_danmaku,
      'config-save-subtitle': r.save_subtitle,
      'config-save-cover': r.save_cover,
      'config-sort-by-up': r.sort_by_up,
      'config-notify': r.notify,
    };
    for (const [id, v] of Object.entries(checks)) {
      const c = document.getElementById(id);
      if (c) c.checked = !!v;
    }
    const interval = document.getElementById('config-auto-interval');
    if (interval) interval.value = String(r.auto_refresh_minutes || 30);
  }).catch((error) => {
    const status = document.getElementById('auto-refresh-status');
    if (status) status.textContent = `设置读取失败：${error.message || '请求失败'}`;
  });
}

function flashSaved() {
  const el = document.getElementById('save-flash');
  if (!el) return;
  el.classList.add('show');
  clearTimeout(flashSaved._t);
  flashSaved._t = setTimeout(() => el.classList.remove('show'), 1400);
}

export async function saveConfigField(patch) {
  try {
    const r = await postJSON('/api/config', patch);
    if (!r.ok) throw new Error(r.error || '保存失败');
    if ('download_dir' in patch) {
      setDlDir(r.download_dir);
      // 换目录可能换了盘:设置行与下载页页头都要按新目录重查。
      loadDiskSpace();
      loadDiskSpaceNotice();
    }
    flashSaved();
    if ('auto_refresh_minutes' in patch) loadAutoRefreshStatus();
    return r;
  } catch (e) { toast('保存失败: ' + e.message); }
}

export function saveChk(name, el) {
  const patch = {};
  patch[name] = el.checked;
  saveConfigField(patch);
}

export function saveDir() {
  const v = document.getElementById('config-dir-input').value.trim();
  if (v) saveConfigField({ download_dir: v });
}

export function saveTheme(v) {
  localStorage.setItem('bd_theme', v);
  applyTheme(v);
  saveConfigField({ theme: v });
}

export function resetConfigDir() {
  document.getElementById('config-dir-input').value = '~/Downloads/bilibili';
  saveConfigField({ download_dir: '~/Downloads/bilibili' });
}

export async function loadConfig() {
  try {
    const r = await getJSON('/api/config');
    if (r.ok) setDlDir(r.download_dir);
  } catch (e) { /* 入口兜底，失败用默认 */ }
}

/* ---------------- 诊断（PROD-14）与检查更新（PROD-16） ----------------
   数据源是只读的本地聚合接口 /api/diagnostics：它不产生任何 B 站请求。
   这里只做展示与导出——版本行、复制到剪贴板、预览后导出、检查更新。
   所有动态文本都用 textContent / DOM 节点写入,链接一律过 safeHttpUrl。 */

const UPDATE_FAILURE_TEXT = {
  timeout: '检查超时，请检查网络后重试',
  network_error: '连不上 GitHub，请检查网络后重试',
  rate_limited: '访问太频繁，请稍后再试',
  unavailable: '检查更新组件缺失，请重新安装完整安装包',
  no_release: 'GitHub 上还没有发布版本',
  invalid_response: 'GitHub 返回的内容无法识别，暂时无法检查',
  invalid_version: 'GitHub 上的版本号无法识别，暂时无法检查',
  invalid_local_version: '本机版本号无法识别，无法比较版本',
  redirect_blocked: 'GitHub 指向了其它站点，出于安全考虑已停止检查',
  too_many_redirects: 'GitHub 跳转次数过多，已停止检查',
  http_error: 'GitHub 暂时不可用，稍后再试',
  internal_error: '检查更新时发生意外错误，稍后再试',
};

/* 失败原因码 → 人话。未知原因码统一「检查失败」,不把内部术语透给用户。 */
export function updateFailureText(reason) {
  const key = String(reason || '');
  return UPDATE_FAILURE_TEXT[key] || '检查失败，请稍后重试';
}

function diagVersionsText(info) {
  const ffmpeg = (info && info.ffmpeg) || {};
  const app = (info && info.app_version) || '未知版本';
  const ytdlp = (info && info.yt_dlp_version) || '未知';
  const python = (info && info.python_version) || '未知';
  const ff = ffmpeg.ok ? `ffmpeg ${ffmpeg.version || '已安装'}` : 'ffmpeg 未安装';
  return `应用 ${app} · yt-dlp ${ytdlp} · ${ff} · Python ${python}`;
}

function diagStatus(message) {
  const status = document.getElementById('diag-update-status');
  if (status) status.textContent = String(message || '');
}

/* 读诊断信息失败的文案。404 单独给:静态资源是即时生效的,后端路由要重启
   才注册——升级后还没重启时,用户会先撞上这个组合,提示里要写出下一步。 */
function diagReadErrorText(error) {
  if (error && error.status === 404) return '诊断接口不可用，重启应用后再试';
  return `诊断信息读取失败：${(error && error.message) || '请求失败'}`;
}

/* 版本行:打开账号抽屉时读一次。缺 ffmpeg 时整行转警示色(文案里写「未安装」)。 */
export async function loadDiagnosticInfo() {
  const element = document.getElementById('diag-versions');
  if (!element) return null;
  try {
    const info = await getJSON('/api/diagnostics');
    element.textContent = diagVersionsText(info);
    element.classList.toggle('diag-warn', !(info.ffmpeg && info.ffmpeg.ok));
    return info;
  } catch (error) {
    element.textContent = diagReadErrorText(error);
    element.classList.add('diag-warn');
    return null;
  }
}

async function fetchDiagnosticJSON() {
  const info = await getJSON('/api/diagnostics');
  return JSON.stringify(info, null, 2);
}

/* 剪贴板不可用(非安全上下文 / 权限被拒)时的降级通道:
   把文本放进抽屉里的 textarea 并选中,用户按一次 ⌘/Ctrl+C 即可。 */
function showCopyFallback(text) {
  const area = document.getElementById('diag-copy-fallback');
  if (!area) {
    diagStatus('自动复制不可用，请改用「导出 JSON」');
    return;
  }
  area.value = text;
  area.hidden = false;
  area.focus();
  area.select();
  diagStatus('自动复制不可用，文本已选中，请按 ⌘/Ctrl+C 手动复制');
}

export async function copyDiagnostics() {
  let text = '';
  try {
    text = await fetchDiagnosticJSON();
  } catch (error) {
    diagStatus(diagReadErrorText(error));
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    toast('诊断信息已复制到剪贴板');
  } catch (error) {
    showCopyFallback(text);
  }
}

function downloadDiagnosticJSON(text) {
  try {
    const blob = new Blob([text], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `bilibili-downloader-diagnostics-${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast('诊断信息已导出');
  } catch (error) {
    diagStatus(`导出失败：${error.message || '浏览器不允许下载'}`);
  }
}

/* 导出前的预览确认。照 confirm.js 的写法:原生 <dialog> + returnValue,
   不落盘就不写文件。浏览器不支持 showModal 时直接放行(一个 JSON 下载
   不是破坏性操作,降级只为不把功能卡死)。 */
function confirmDiagnosticExport(text) {
  const dialog = document.getElementById('diag-dialog');
  const preview = document.getElementById('diag-preview');
  if (!dialog || !preview || typeof dialog.showModal !== 'function') {
    return Promise.resolve(true);
  }
  preview.textContent = text;
  dialog.returnValue = '';
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), { once: true });
    try {
      dialog.showModal();
    } catch (error) {
      resolve(true);
    }
  });
}

export async function exportDiagnostics() {
  let text = '';
  try {
    text = await fetchDiagnosticJSON();
  } catch (error) {
    diagStatus(diagReadErrorText(error));
    return;
  }
  const accepted = await confirmDiagnosticExport(text);
  if (!accepted) return;
  downloadDiagnosticJSON(text);
}

/* 检查更新:只在点击时出网(后端带 1 小时缓存、固定主机、不经 B 站治理器)。 */
function renderUpdateResult(result, element) {
  element.textContent = '';
  const current = String((result && result.current_version) || '').replace(/^v/i, '');
  if (!result || result.ok !== true) {
    element.textContent = updateFailureText(result && result.reason);
    return;
  }
  if (!result.update_available) {
    element.textContent = current ? `已是最新版本（v${current}）` : '已是最新版本';
    return;
  }
  const latest = String(result.latest_version || '').replace(/^v/i, '');
  element.append(latest ? `有新版本 v${latest}` : '有新版本');
  const url = safeHttpUrl(result.release_url || '', { httpsOnly: true });
  if (url) {
    const link = document.createElement('a');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener';
    link.textContent = '查看更新';
    element.append(' ', link);
  }
}

export async function checkForUpdates() {
  const button = document.getElementById('diag-update-btn');
  const status = document.getElementById('diag-update-status');
  if (!button || !status) return;
  status.textContent = '';
  await withPending([button], '检查中…', async () => {
    try {
      const result = await getJSON('/api/app/update-check');
      renderUpdateResult(result, status);
    } catch (error) {
      status.textContent = `检查失败：${error.message || '请求失败'}`;
    }
  });
}

/* 诊断按钮就在账号抽屉里:模块是 defer 的,加载时 DOM 已解析,直接绑。
   新代码不走 window 桥,也不再往 index.html 塞内联 onclick。 */
for (const [id, handler] of [
  ['diag-copy-btn', copyDiagnostics],
  ['diag-export-btn', exportDiagnostics],
  ['diag-update-btn', checkForUpdates],
]) {
  const element = document.getElementById(id);
  if (element) element.addEventListener('click', () => { handler(); });
}

document.addEventListener('drawer:opened', (event) => {
  if (!event.detail || event.detail.name !== 'account') return;
  clearInterval(_statusTimer);
  _statusTimer = window.setInterval(loadAutoRefreshStatus, 5000);
  loadDiagnosticInfo();
});
document.addEventListener('drawer:closed', () => {
  clearInterval(_statusTimer);
  _statusTimer = null;
});
