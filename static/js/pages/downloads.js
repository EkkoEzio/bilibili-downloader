/* 下载记录页：稳定任务 ID 状态 + 单一聚合 SSE + 断线兜底轮询。 */
import { registerPage, state, libDom, renderPage, setItemExtras, LIB_PAGES,
         goPage, replaceItems, selectedVisibleItems, metaRowHtml,
         submitBatched, batchPreflight, batchSuccessText, batchFailureText,
         batchProgressText } from '../lib.js';
import { getJSON, postJSON, postEmpty, isAbortError } from '../net.js';
import { emptyStateHtml, loadingStateHtml } from '../lib.js';
import { icon } from '../icons.js';
import { escapeHtml, escapeAttr, formatBytes, formatDuration, bvFromUrl, dlKey,
         pageFromUrl, safeHttpUrl, safeDecimalId } from '../util.js';
import { announce, confirmAction, setBusy, toast, withPending } from '../confirm.js';

const TASK_ACTIVE = ['queued', 'downloading', 'merging', 'cancelling', 'retrying'];
const TASK_STATUS_CN = {
  queued: '排队中', downloading: '下载中', merging: '合并中',
  cancelling: '取消中', retrying: '重试中', failed: '失败',
  cancelled: '已取消', interrupted: '已中断',
};
const TASK_TERMINAL = ['done', 'failed', 'cancelled', 'interrupted'];
/* 可重新下载的终态:失败 / 已中断 / 已取消(PROD-10)。
   「可删除」的集合比它宽——已完成的任务也要能删记录/删文件——所以
   这里是**另一套**可选择性,只界定「重新下载」这一个动作收哪些入参,
   绝不放宽或收窄删除的选择语义。 */
const REDOWNLOADABLE_STATUS = ['failed', 'interrupted', 'cancelled'];
const TASK_KNOWN = new Set([...TASK_ACTIVE, ...TASK_TERMINAL]);
const TASK_STREAM_STALE_MS = 25000;
const TASK_POLL_INTERVAL_MS = 30000;

function normalizedStatus(value) {
  const status = String(value ?? '');
  return TASK_KNOWN.has(status) ? status : 'unknown';
}

function inlineStringArg(value) {
  return escapeAttr(JSON.stringify(String(value ?? '')));
}

let _doneKeys = new Set();
/* 进行中的任务键:让卡片在下载过程中就能显示「下载中」,而不是等下载完才有标记。 */
let _activeKeys = new Set();
let _loadGeneration = 0;
let _loadController = null;
let _dirty = false;

/* 聚合事件流状态：任务 Map 是任务快照的唯一真相；共享 lib.state 仅在下载页
   映射为可展示条目，切到其它内容页时绝不写入。 */
const _taskById = new Map();
let _taskRevision = 0;
let _taskStream = null;
let _taskStreamGeneration = 0;
let _taskStreamHealthy = false;
let _taskLastEventAt = 0;
let _taskReconnectTimer = null;
let _taskReconnectFailures = 0;
let _taskHealthTimer = null;
let _fallbackPollTimer = null;
let _pollController = null;

function doneKeySet(tasks) {
  return new Set(tasks.filter(t => t.status === 'done')
    .map(t => { const bv = bvFromUrl(t.url); return bv ? dlKey(bv, t.page || 1) : null; })
    .filter(Boolean));
}

/* 进行中任务的键集合:与 doneKeySet 同粒度((bv, 分P)),给卡片上的「下载中」角标用。
   只有集合本身变化才需要重绘卡片,进度/速度变化不走这里。 */
function activeKeySet(tasks) {
  return new Set(tasks.filter(t => TASK_ACTIVE.includes(t.status))
    .map(t => { const bv = bvFromUrl(t.url); return bv ? dlKey(bv, t.page || 1) : null; })
    .filter(Boolean));
}

function sameSet(a, b) {
  return a.size === b.size && [...a].every(value => b.has(value));
}

function isDownloaded(url) {
  const bv = bvFromUrl(url);
  return !!bv && _doneKeys.has(dlKey(bv, pageFromUrl(url)));
}

/* 卡片要展示的下载状态:''(无) / 'done'(已下载) / 'active'(下载中)。
   与 isDownloaded 同一套键规则,只是多做一步「进行中」判定——
   「已下载」优先:同一视频重复下载时按已完成算,不让角标在两个状态间抖。 */
function downloadState(url) {
  const bv = bvFromUrl(url);
  if (!bv) return '';
  const key = dlKey(bv, pageFromUrl(url));
  if (_doneKeys.has(key)) return 'done';
  return _activeKeys.has(key) ? 'active' : '';
}

function hasVisibleChecks() {
  /* 必须同时看 state.checked:换页回下载页时列表里残留上一轮的旧卡片,
     checkbox 的 checked 属性还在(goPage 只清状态、不清目标页 DOM),
     只按 DOM 判断会把幽灵勾选当成「用户正在选择」,整体重绘被永久搁置,
     卡片勾选态/操作条/计数三态从此不同步(2026-11-11 实测复现)。 */
  return state.checked.size > 0
    && document.querySelectorAll('.page.active input[data-libid]:checked').length > 0;
}

function updateBadge(tasks) {
  const active = tasks.filter(t => TASK_ACTIVE.includes(t.status)).length;
  const badge = document.getElementById('dl-badge');
  if (badge) {
    // 样式表里 .nav-badge{display:none}:写 '' 等于删掉行内样式、退回样式表的
    // 隐藏,徽标永远出不来(2026-12-07 审查)。要显示必须写一个具体值。
    const display = active > 0 ? 'inline-block' : 'none';
    if (badge.style.display !== display) badge.style.display = display;
    const text = String(active > 99 ? '99+' : active);
    if (badge.textContent !== text) badge.textContent = text;
  }
}

function applyTaskBadges(tasks) {
  const nextDone = doneKeySet(tasks);
  const nextActive = activeKeySet(tasks);
  // 两个集合任一变化都要重绘:只认 done 的话,「下载中」角标要等下一次整页刷新
  // 才出现或消失(开始下载时卡片上什么都看不到)。
  const changed = !sameSet(_doneKeys, nextDone) || !sameSet(_activeKeys, nextActive);
  _doneKeys = nextDone;
  _activeKeys = nextActive;
  updateBadge(tasks);
  return changed;
}

function taskToItem(task) {
  const status = normalizedStatus(task.status);
  return {
    task_id: String(task.task_id ?? ''), status,
    url: task.url, title: task.title || '(解析中)', label: task.label || '',
    page: task.page || 1,
    uploader: task.uploader || '', uploader_mid: safeDecimalId(task.uploader_mid) || 0,
    thumbnail: task.thumbnail || '', duration: task.duration || 0,
    view_at: task.finished_at || task.created_at || 0,
    progress: task.progress || 0, speed: task.speed || 0, eta: task.eta || 0,
    error: task.error || '',
    rename_conflict: task.rename_conflict || null,
    rename_error: task.rename_error || '',
    rename_skipped: task.rename_skipped || '',
    _sort: (TASK_ACTIVE.includes(status) ? 0 : 1) * 1e10
      - (task.finished_at || task.created_at || 0),
  };
}

function orderedTaskItems(tasks) {
  return tasks.map(taskToItem).sort((a, b) => a._sort - b._sort);
}

function taskNeedsCardRebuild(previous, next) {
  if (!previous) return true;
  const fields = [
    'status', 'title', 'url', 'label', 'page', 'uploader', 'uploader_mid',
    'thumbnail', 'duration', 'error', 'finished_at', 'created_at',
    'rename_conflict', 'rename_error', 'rename_skipped',
  ];
  return fields.some(field => JSON.stringify(previous[field] ?? null)
    !== JSON.stringify(next[field] ?? null));
}

/* ---------- 下载记录筛选(PROD-11) ----------

   页头两枚控件:状态分段(全部 / 进行中 / 已完成 / 失败与中断)与「按 UP」
   下拉。**纯前端过滤**:筛的是已经拿在手里的任务快照,不发任何请求。

   叠加语义(三个维度彼此独立,AND 叠加):
     状态分段 × UP 下拉 × 顶栏文本搜索
   文本搜索由 lib.js 的 renderFilterQuery/visiblePairs 负责,本页的
   itemFilter 谓词与它是**同一个 AND**里的两项。

   排序不受筛选影响(硬要求):
     - 「进行中置顶」照旧由 taskToItem 的 _sort 决定(state.items 的顺序);
     - 切筛选**不重排**已完成列表的相对顺序——visiblePairs 只决定留哪些,
       顺序永远沿用 state.items,列表不跳动。

   本机记忆:bd_dl_filter_status / bd_dl_filter_up(localStorage),刷新后仍在。 */
export const FILTER_STATUS_KEY = 'bd_dl_filter_status';
export const FILTER_UP_KEY = 'bd_dl_filter_up';

/* 状态分段字典:[value, 文案, 该段收哪些状态]。
   'all' 收全部;'active' 收进行中(TASK_ACTIVE);'done' 只收 done;
   'failed' 收失败与中断(failed / interrupted / cancelled)。
   「失败与中断」把 cancelled 也带上:取消也是「没下成」,用户找失败时
   会一并想看;文案不叫「失败」而叫「失败与中断」正是为了不误伤语义。 */
export const STATUS_FILTER_SEGMENTS = [
  ['all', '全部', null],
  ['active', '进行中', 'active'],
  ['done', '已完成', 'done'],
  ['failed', '失败与中断', 'failed'],
];

const STATUS_BUCKET_ACTIVE = 'active';
const STATUS_BUCKET_DONE = 'done';
const STATUS_BUCKET_FAILED = 'failed';

export function statusBucket(status) {
  const value = normalizedStatus(status);
  if (TASK_ACTIVE.includes(value)) return STATUS_BUCKET_ACTIVE;
  if (value === 'done') return STATUS_BUCKET_DONE;
  if (['failed', 'interrupted', 'cancelled'].includes(value)) return STATUS_BUCKET_FAILED;
  return '';
}

/* 未在字典里的值一律回落 'all'——记忆里存了旧值/手改成脏值时不能白屏。 */
export function normStatusFilter(value) {
  const raw = String(value ?? '');
  return STATUS_FILTER_SEGMENTS.some(([id]) => id === raw) ? raw : 'all';
}

/* 筛选状态(纯前端,无后端)。status 段 + UP 名,各自可为空(=不过滤)。 */
export const dlFilter = {
  status: 'all',
  up: '',
};

function readMemory(key, fallback = '') {
  try { return localStorage.getItem(key) ?? fallback; }
  catch (error) { return fallback; }
}

function writeMemory(key, value) {
  try {
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch (error) { /* 无痕模式等,忽略 */ }
}

/* 从本机记忆恢复筛选状态。页面初始化时调一次。 */
export function restoreFilterMemory() {
  dlFilter.status = normStatusFilter(readMemory(FILTER_STATUS_KEY, 'all'));
  dlFilter.up = String(readMemory(FILTER_UP_KEY, '') || '');
  return dlFilter;
}

/* 写回本机记忆。UP 名留空 = 不过滤,不落盘(免得留一条空串占位)。 */
export function persistFilterMemory() {
  writeMemory(FILTER_STATUS_KEY, dlFilter.status === 'all' ? '' : dlFilter.status);
  writeMemory(FILTER_UP_KEY, dlFilter.up || '');
}

/* 筛选是否生效(用于空态文案与「清除」按钮的启用态)。 */
export function filterActive() {
  return dlFilter.status !== 'all' || !!dlFilter.up;
}

/* 过滤器谓词:状态段 + UP 两个维度 AND。
   UP 用**显示名**比对:任务表里的 uploader 就是卡上显示的 UP 名,
   用户在卡上看到什么,下拉里就是什么。 */
export function taskFilterPasses(item) {
  const want = normStatusFilter(dlFilter.status);
  if (want !== 'all') {
    const segment = STATUS_FILTER_SEGMENTS.find(([id]) => id === want);
    if (segment && segment[2] !== statusBucket(item && item.status)) return false;
  }
  if (dlFilter.up) {
    if (String((item && item.uploader) || '') !== dlFilter.up) return false;
  }
  return true;
}

/* UP 列表:从**当前已渲染的任务卡**里取 UP 名去重。
   「已渲染」= state.items(下载页的 state.items 就是全部任务快照的投影,
   不是无限滚的可见窗口)——用户能想到的 UP 名都来自这里,不多发请求。 */
export function collectUpNames(items) {
  const names = [];
  const seen = new Set();
  for (const item of Array.isArray(items) ? items : []) {
    const name = String((item && item.uploader) || '').trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    names.push(name);
  }
  return names;
}

/* 「清除筛选」:一键回到「全部 / 不限 UP」。 */
export function clearFilters() {
  dlFilter.status = 'all';
  dlFilter.up = '';
  persistFilterMemory();
  return dlFilter;
}

/* 空态文案:筛选生效时说清是「被筛选条件挡掉了」,不是「没有记录」。
   否则用户会以为记录丢了,而去点「重试」或清空记录。
   文本搜索与筛选叠加时,两边的条件都写出来——用户才知道要放宽哪一个。 */
export function filterEmptyHint(baseHint, query = '') {
  if (!filterActive()) return baseHint;
  const parts = [];
  if (dlFilter.status !== 'all') {
    const segment = STATUS_FILTER_SEGMENTS.find(([id]) => id === dlFilter.status);
    parts.push(segment ? segment[1] : dlFilter.status);
  }
  if (dlFilter.up) parts.push('UP：' + dlFilter.up);
  const text = String(query || '').trim();
  if (text) parts.push('搜索：' + text);
  return `当前筛选（${parts.join(' · ')}）下没有匹配的记录——`
    + '记录没有被删掉，只是被筛选条件挡住了。'
    + '放宽条件或点「清除筛选」可看到全部记录';
}

/* ---------- 筛选控件(渲染与接线) ----------

   状态分段用既有「沙发」形态(.uc-auto-row + .uc-auto-pill,与 UP 卡/合集卡/
   收藏卡的自动下载档位同一套控件与交互约定:点一下切档、选中段实底、
   aria-pressed 表达状态),不新造组件。

   UP 筛选用既有 <select> 形态(设置抽屉里的下拉同一套样式),不新造下拉。

   控件元素由模板静态提供(index.html),JS 只负责把当前状态渲染上去 +
   挂一次 document 级委托(与 lib.js 的档位沙发同一模式:不用 window 桥)。 */

/* 状态分段的 HTML。value 与 STATUS_FILTER_SEGMENTS 一致。 */
export function statusSegmentsHtml(current) {
  const value = normStatusFilter(current);
  return STATUS_FILTER_SEGMENTS.map(([id, text]) => {
    const on = id === value;
    return `<button type="button" class="uc-auto-pill${on ? ' on' : ''}"`
      + ` data-dl-filter-status="${escapeAttr(id)}" aria-pressed="${on ? 'true' : 'false'}"`
      + `>${escapeHtml(text)}</button>`;
  }).join('');
}

/* UP 下拉的选项:「全部 UP」+ 当前任务快照里去重后的 UP 名。
   排序:按 UP 名升序(与列表顺序无关,下拉本身需要稳定的字典序)。
   当前选中的 UP 即使暂时不在快照里(记录已被删),也保留在列表里,
   否则 select 会退回第一项,用户以为筛选被清了。 */
export function upOptionsHtml(names, current) {
  const list = [...new Set((Array.isArray(names) ? names : [])
    .map(name => String(name || '').trim()).filter(Boolean))].sort();
  const chosen = String(current || '');
  const options = ['<option value="">全部 UP</option>'];
  for (const name of list) {
    options.push(`<option value="${escapeAttr(name)}"${name === chosen ? ' selected' : ''}>`
      + `${escapeHtml(name)}</option>`);
  }
  if (chosen && !list.includes(chosen)) {
    options.push(`<option value="${escapeAttr(chosen)}" selected>${escapeHtml(chosen)}</option>`);
  }
  return options.join('');
}

/* 把当前筛选状态渲染到控件上。列表刷新后要调一次(UP 列表会变)。

   幂等:SSE 每秒可能推一次 patch,控件只在**内容真的变了**时才重写
   innerHTML——否则每秒重建 <select> 会打断用户正在打开的下拉。 */
let _lastSegsHtml = '';
let _lastUpHtml = '';

export function syncFilterControls() {
  const segs = document.getElementById('dl-status-segs');
  if (segs) {
    const html = statusSegmentsHtml(dlFilter.status);
    if (html !== _lastSegsHtml) {
      segs.innerHTML = html;
      _lastSegsHtml = html;
    }
  }
  const select = document.getElementById('dl-up-filter');
  if (select) {
    const names = collectUpNames(state.items);
    const html = upOptionsHtml(names, dlFilter.up);
    if (html !== _lastUpHtml) {
      select.innerHTML = html;
      _lastUpHtml = html;
    }
    select.value = dlFilter.up;
  }
  const clear = document.getElementById('dl-filter-clear');
  if (clear) clear.hidden = !filterActive();
}

/* 切筛选后的统一收尾:落盘 → 重绘列表 → 同步控件。
   重绘走 renderPage()(lib.js 的整表渲染),visiblePairs 只决定留哪些,
   顺序沿用 state.items——已完成列表的相对顺序不变。 */
export function applyFilters() {
  persistFilterMemory();
  syncFilterControls();
  if (state.mode === 'downloads') renderPage();
}

/* 事件委托:点状态分段 / 选 UP / 点清除。注册一次,元素由模板静态提供。 */
document.addEventListener('click', (event) => {
  const seg = event.target.closest?.('[data-dl-filter-status]');
  if (seg) {
    const next = normStatusFilter(seg.dataset.dlFilterStatus);
    if (next === dlFilter.status) return;
    dlFilter.status = next;
    applyFilters();
    return;
  }
  const clear = event.target.closest?.('#dl-filter-clear');
  if (clear) {
    clearFilters();
    applyFilters();
  }
});

document.addEventListener('change', (event) => {
  const select = event.target.closest?.('#dl-up-filter');
  if (!select) return;
  const next = String(select.value || '');
  if (next === dlFilter.up) return;
  dlFilter.up = next;
  applyFilters();
});

/* 将任务快照投影到 UI。progress/speed/eta 变化只更新卡片；新增、删除、状态
   或排序字段变化才整体重绘。有可见勾选时延后重绘，但 Map 已按稳定 ID 更新，
   因此批量操作仍精确指向原任务。 */
function commitTaskCollection(tasks, options = {}) {
  const badgesChanged = applyTaskBadges(tasks);
  if (state.mode !== 'downloads') {
    if (badgesChanged && LIB_PAGES.includes(state.mode) && !hasVisibleChecks()) renderPage();
    return;
  }

  replaceItems(orderedTaskItems(tasks));
  const forceRender = options.forceRender === true;
  if (forceRender && hasVisibleChecks()) {
    _dirty = true;
    // 整页重绘推迟到取消勾选,但已存在卡片的就地更新不能一起停:否则只要
    // 用户勾着东西,任意一条任务换了状态(触发重建),其余任务的进度条就
    // 全部冻结(2026-12-07 审查)。就地更新只改卡片里的数值与状态标签,
    // 不碰勾选框。
    for (const task of options.changedTasks || []) updateTaskCard(task);
  } else if (forceRender) {
    _dirty = false;
    renderPage();
  } else {
    for (const task of options.changedTasks || []) updateTaskCard(task);
  }
  /* UP 下拉的选项来自当前任务快照:任务集变了(新增/删除/换 UP)就跟着刷新。
     只在下载页刷——切到别的页面时不去动别的页的控件。 */
  if (state.mode === 'downloads') syncFilterControls();
  if (forceRender || (options.changedTasks || []).some(t => TASK_TERMINAL.includes(t.status))) {
    loadStats();
    // 任务结束时盘上占用变了:跟着刷新页头的剩余空间(后端 8 秒缓存,便宜)。
    loadDiskSpaceNotice();
  }
}

function replaceTaskMap(tasks) {
  _taskById.clear();
  for (const task of Array.isArray(tasks) ? tasks : []) {
    const taskId = String(task && task.task_id || '');
    if (taskId) _taskById.set(taskId, task);
  }
}

function taskSnapshot() { return [..._taskById.values()]; }

function cancelDownloadLoad() {
  _loadGeneration++;
  if (_loadController) _loadController.abort();
  _loadController = null;
}

function downloadLoadIsCurrent(generation, controller) {
  return generation === _loadGeneration
    && controller === _loadController
    && !controller.signal.aborted;
}

/* ---------- ffmpeg 缺失提示(2026-11-30 TECH-01) ----------
   缺 ffmpeg 时绝大多数视频档位(需要合并音视频)下载不了。这是「不立刻
   致命但会持续咬人」的事,所以在下载页页头给一条可关闭的常驻提示——
   而不是等用户撞到失败才说。关闭状态按本机记忆(刷新后不再出现)。 */
const FFMPEG_WARN_DISMISS_KEY = 'bd_ffmpeg_warn_dismissed';

export async function checkFfmpegNotice() {
  let info;
  try {
    info = await getJSON('/api/app/info');
  } catch (error) {
    return;   // 拿不到信息就别添乱
  }
  const ff = (info && info.ffmpeg) || {};
  const warn = document.getElementById('dl-ffmpeg-warn');
  const text = document.getElementById('dl-ffmpeg-warn-text');
  if (!warn || !text) return;
  if (ff.ok) {
    warn.hidden = true;
    return;
  }
  if (localStorage.getItem(FFMPEG_WARN_DISMISS_KEY) === '1') return;
  const version = ff.version ? `（检测到的版本：${escapeHtml(ff.version)}）` : '';
  text.textContent = '系统缺少 ffmpeg，无法合并音视频，需要合并的清晰度档位'
    + '（绝大多数视频档位）会下载失败；已下载好的单文件不受影响。'
    + '请安装 ffmpeg 并确认它能在 PATH 里被找到'
    + '（macOS 用 brew install ffmpeg，Windows 用 winget install ffmpeg），'
    + `或改用不需要合并的档位（纯音频）。${version}`;
  warn.hidden = false;
}

export function dismissFfmpegWarn() {
  try {
    localStorage.setItem(FFMPEG_WARN_DISMISS_KEY, '1');
  } catch (error) { /* 无痕模式等,忽略 */ }
  const warn = document.getElementById('dl-ffmpeg-warn');
  if (warn) warn.hidden = true;
}

/* ---------- 启动自检警示条(2026-12-08 复盘 F2) ----------
   状态文件损坏备份、下载目录不可用回退等自检条目只进 /api/health 的内存
   notices,前端此前没有任何出口——health 路由的 docstring 承诺的「下载页
   警示条」从未实现,用户只在导出 JSON 里才能看到「历史被备份到了哪」。
   进下载页读一次(只读本地接口,零上游请求),有条目就显示;按 kind 翻译成
   人话,未知 kind 兜底显示 detail。关闭只藏本次会话:自检每次启动重新
   判定,没有「已读」记忆——它不是常驻噪音,是本次启动的事实。 */
const HEALTH_WARN_KINDS = {
  corrupt_backup: (n) => `启动时发现 ${n.file || '状态文件'} 已损坏，原文件已备份为 ${n.backup || '.corrupt-* 备份'}；本次以空记录启动，如需找回历史请从备份文件恢复。`,
  corrupt_backup_failed: (n) => `启动时发现 ${n.file || '状态文件'} 已损坏且备份失败，原文件可能仍在原位；请手动检查 ${n.backup || '同目录'} 后再操作。`,
  capacity_exceeded: (n) => `${n.file || '状态文件'} 超出安全上限，本次启动已失败保留原文件；请先备份后手动清理。`,
  schema_migrated: (n) => `任务记录是旧版本格式，本次启动已自动升级（记录不受影响）。`,
  fsync_failed: () => `部分数据落盘后未能完成断电保护（fsync 失败）：内容已写入，但极端断电时可能丢失最新写入。`,
  download_dir_fallback: (n) => `配置的下载目录 ${n.configured_folding || n.configured || '' } 不可用，本次已回退到默认目录 ${n.fallback || ''}；目录恢复后重启应用即可回到原目录。`,
};

function healthWarnText(notice) {
  const fn = HEALTH_WARN_KINDS[notice && notice.kind];
  const raw = (notice && (notice.detail || '')).trim();
  return fn ? fn(notice) : (raw || '启动自检发现异常，详情见诊断导出。');
}

export async function checkStartupNotices() {
  let info;
  try {
    info = await getJSON('/api/health');
  } catch (error) {
    return;   // 拿不到就别添乱
  }
  const warn = document.getElementById('dl-health-warn');
  const text = document.getElementById('dl-health-warn-text');
  if (!warn || !text) return;
  const notices = (info && info.notices) || [];
  if (!notices.length) {
    warn.hidden = true;
    return;
  }
  const seen = new Set();
  const lines = [];
  for (const notice of notices) {
    const line = healthWarnText(notice);
    if (seen.has(line)) continue;
    seen.add(line);
    lines.push(line);
  }
  text.textContent = lines.join(' ');
  warn.hidden = false;
}

export function dismissHealthWarn() {
  const warn = document.getElementById('dl-health-warn');
  if (warn) warn.hidden = true;
}

/* ---------- 下载目录剩余空间(PROD-12) ----------
   数据源是本机只读的 /api/disk-space(shutil.disk_usage,8 秒短缓存);
   零上游请求。文案两段式「剩余 12.3 GB / 共 460 GB」;拿不到就静默隐藏
   整行/整段,不报错。两个模块共用这里的格式化,避免两处各写一套进位规则。 */
export function formatDiskSpace(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = n;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  // 大数不要「460.0 GB」的假精度;小数保留一位(「12.3 GB」)。
  const text = value >= 100 ? String(Math.round(value)) : value.toFixed(1).replace(/\.0$/, '');
  return `${text} ${units[i]}`;
}

export function formatDiskSpaceMb(mb) {
  const n = Number(mb);
  return Number.isFinite(n) && n >= 0 ? formatDiskSpace(n * 1024 * 1024) : '';
}

function diskSpaceText(usage) {
  return `剩余 ${formatDiskSpace(usage.free_bytes)} / 共 ${formatDiskSpace(usage.total_bytes)}`;
}

export async function loadDiskSpaceNotice() {
  const el = document.getElementById('dl-disk-line');
  if (!el) return;
  try {
    const usage = await getJSON('/api/disk-space');
    if (!usage.ok || !usage.available) { el.hidden = true; el.textContent = ''; return; }
    el.textContent = diskSpaceText(usage);
    el.hidden = false;
  } catch (error) {
    // 拿不到就别添乱:隐藏整段,不显示「读取失败」。
    el.hidden = true;
    el.textContent = '';
  }
}

export async function loadDownloads(prefetchedTasks) {
  // 进页面时查一次 ffmpeg 可用性与下载目录剩余空间(都是本地接口,
  // 不产生上游请求)。不 await:提示条/空间行晚到不影响列表渲染。
  checkFfmpegNotice();
  checkStartupNotices();
  loadDiskSpaceNotice();
  // 筛选状态是本机记忆:进页面先恢复,渲染时按恢复后的条件过滤。
  restoreFilterMemory();
  cancelDownloadLoad();
  const generation = _loadGeneration;
  const controller = new AbortController();
  _loadController = controller;
  if (state.mode === 'downloads') {
    const d = libDom();
    if (d.meta) d.meta.textContent = '';
  }
  try {
    let tasks = prefetchedTasks;
    if (!Array.isArray(tasks)) {
      const response = await getJSON('/api/tasks', { signal: controller.signal });
      if (response.ok === false) throw new Error(response.error || '加载失败');
      tasks = Array.isArray(response.tasks) ? response.tasks : [];
    }
    if (!downloadLoadIsCurrent(generation, controller)) return;
    replaceTaskMap(tasks);
    commitTaskCollection(tasks, { forceRender: state.mode === 'downloads' });
  } catch (error) {
    if (isAbortError(error) || !downloadLoadIsCurrent(generation, controller)
        || state.mode !== 'downloads') return;
    const d = libDom();
    d.list.innerHTML = emptyStateHtml(escapeHtml(error.message || '加载失败'), { retry: 'loadDownloads()' });
  } finally {
    if (downloadLoadIsCurrent(generation, controller)) _loadController = null;
  }
}

/* ---------- 单一聚合 SSE ---------- */
function streamIsRecent() {
  return _taskStreamHealthy && Date.now() - _taskLastEventAt < TASK_STREAM_STALE_MS;
}

function clearFallbackTimer() {
  if (_fallbackPollTimer) clearTimeout(_fallbackPollTimer);
  _fallbackPollTimer = null;
}

function markTaskStreamHealthy(generation) {
  if (generation !== _taskStreamGeneration) return false;
  _taskStreamHealthy = true;
  _taskLastEventAt = Date.now();
  _taskReconnectFailures = 0;
  clearFallbackTimer();
  if (_pollController) _pollController.abort();
  return true;
}

function parseEventData(event) {
  try {
    const payload = JSON.parse(event.data);
    return payload && typeof payload === 'object' ? payload : null;
  } catch (error) {
    return null;
  }
}

function failTaskStream(generation) {
  if (generation !== _taskStreamGeneration) return;
  if (_taskStream) _taskStream.close();
  _taskStream = null;
  _taskStreamHealthy = false;
  _taskStreamGeneration++;
  scheduleFallbackPoll(0);
  if (_taskReconnectTimer) clearTimeout(_taskReconnectTimer);
  _taskReconnectFailures++;
  const delay = Math.min(30000, 1000 * (2 ** Math.min(_taskReconnectFailures, 5)));
  _taskReconnectTimer = setTimeout(() => {
    _taskReconnectTimer = null;
    ensureTaskStream();
  }, delay);
}

function handleTaskSnapshot(event, generation) {
  const payload = parseEventData(event);
  const revision = Number(payload && payload.revision);
  if (!payload || !Array.isArray(payload.tasks) || !Number.isInteger(revision) || revision < 1) {
    failTaskStream(generation);
    return;
  }
  if (!markTaskStreamHealthy(generation)) return;
  cancelDownloadLoad();
  _taskRevision = revision;
  replaceTaskMap(payload.tasks);
  commitTaskCollection(taskSnapshot(), { forceRender: state.mode === 'downloads' });
}

function handleTaskPatch(event, generation) {
  const payload = parseEventData(event);
  const revision = Number(payload && payload.revision);
  if (!payload || !Array.isArray(payload.upserts) || !Array.isArray(payload.removed)
      || !Number.isInteger(revision)) {
    failTaskStream(generation);
    return;
  }
  if (revision <= _taskRevision) {
    markTaskStreamHealthy(generation);
    return;
  }
  if (revision !== _taskRevision + 1) {
    failTaskStream(generation);
    return;
  }

  let rebuild = payload.removed.length > 0;
  for (const task of payload.upserts) {
    const taskId = String(task && task.task_id || '');
    if (!taskId) continue;
    const previous = _taskById.get(taskId);
    if (taskNeedsCardRebuild(previous, task)) rebuild = true;
    _taskById.set(taskId, task);
  }
  for (const rawId of payload.removed) _taskById.delete(String(rawId));
  _taskRevision = revision;
  if (!markTaskStreamHealthy(generation)) return;
  commitTaskCollection(taskSnapshot(), {
    forceRender: rebuild && state.mode === 'downloads',
    changedTasks: payload.upserts,
  });
}

function handleTaskHeartbeat(event, generation) {
  const payload = parseEventData(event);
  const revision = Number(payload && payload.revision);
  if (!Number.isInteger(revision) || revision !== _taskRevision) {
    failTaskStream(generation);
    return;
  }
  markTaskStreamHealthy(generation);
}

export function ensureTaskStream() {
  if (typeof EventSource !== 'function') {
    scheduleFallbackPoll(0);
    return null;
  }
  if (_taskStream && _taskStream.readyState !== 2) return _taskStream;
  if (_taskReconnectTimer) clearTimeout(_taskReconnectTimer);
  _taskReconnectTimer = null;

  const generation = ++_taskStreamGeneration;
  _taskRevision = 0;
  _taskStreamHealthy = false;
  const es = new EventSource('/api/tasks/events');
  _taskStream = es;
  es.addEventListener('snapshot', event => handleTaskSnapshot(event, generation));
  es.addEventListener('patch', event => handleTaskPatch(event, generation));
  es.addEventListener('heartbeat', event => handleTaskHeartbeat(event, generation));
  es.addEventListener('stream-error', () => failTaskStream(generation));
  es.onerror = () => failTaskStream(generation);
  return es;
}

export function startTaskUpdates() {
  ensureTaskStream();
  if (!_taskHealthTimer) {
    _taskHealthTimer = setInterval(() => {
      if (_taskStreamHealthy && !streamIsRecent()) failTaskStream(_taskStreamGeneration);
      else if (!_taskStream) scheduleFallbackPoll(0);
    }, 5000);
  }
}

/* 旧调用点仍可按 task_id 调用，但不再创建每任务 EventSource。 */
export function subscribeProgress(_taskId) {
  ensureTaskStream();
}

function scheduleFallbackPoll(delay = TASK_POLL_INTERVAL_MS) {
  if (streamIsRecent() || _fallbackPollTimer) return;
  _fallbackPollTimer = setTimeout(async () => {
    _fallbackPollTimer = null;
    await pollTasks();
    if (!streamIsRecent()) scheduleFallbackPoll(TASK_POLL_INTERVAL_MS);
  }, delay);
}

/* 仅在聚合流未健康或已超时时兜底；健康 SSE 期间调用会直接返回。 */
export async function pollTasks(force = false) {
  if (!force && streamIsRecent()) return;
  if (_pollController) return;
  const controller = new AbortController();
  _pollController = controller;
  try {
    const response = await getJSON('/api/tasks', { signal: controller.signal });
    if (response.ok === false) throw new Error(response.error || '加载失败');
    if (controller.signal.aborted || streamIsRecent()) return;
    const tasks = Array.isArray(response.tasks) ? response.tasks : [];
    replaceTaskMap(tasks);
    commitTaskCollection(tasks, { forceRender: state.mode === 'downloads' });
  } catch (error) {
    if (!isAbortError(error)) {
      // 保持现有快照；下一轮 fallback 会重试。
    }
  } finally {
    if (_pollController === controller) _pollController = null;
  }
}

/* ---------- 进度卡就地更新 ---------- */
function updateTaskCard(task) {
  if (state.mode !== 'downloads') return;
  const taskId = String(task.task_id ?? '');
  const card = document.getElementById('vt-' + taskId);
  if (!card) return;
  const rawProgress = Number(task.progress);
  const pct = Math.min(100, Math.max(0, Number.isFinite(rawProgress) ? rawProgress : 0));
  const progress = card.querySelector('.dp-bar');
  if (progress) progress.setAttribute('aria-valuenow', String(pct));
  const bar = card.querySelector('.dp-bar i');
  if (bar) bar.style.width = pct + '%';
  const set = (selector, value) => {
    const el = card.querySelector(selector);
    // 值没变就不写:状态标签所在的 .dp-status-live 是 aria-live 区,SSE 每秒
    // 推一次,原样重写会让读屏反复播报同一句(2026-12-07 审查)。
    if (el && value != null && el.textContent !== value) el.textContent = value;
  };
  set('.dp-pct', pct + '%');
  // 断流/卡顿时 speed/eta 会归零:必须显式清写,否则卡片一直挂着
  // 上一次的正值速度和「剩余 Ns」,看起来像还在下载。
  const speed = Number(task.speed);
  if (Number.isFinite(speed) && speed > 0) {
    set('.dp-spd', speed > 1024 ? (speed / 1024).toFixed(1) + ' MB/s' : speed.toFixed(0) + ' KB/s');
  } else {
    set('.dp-spd', '0 KB/s');
  }
  const eta = Number(task.eta);
  if (Number.isFinite(eta) && eta > 0) set('.dp-eta', '剩余 ' + Math.ceil(eta) + 's');
  else set('.dp-eta', '');
  const status = normalizedStatus(task.status);
  const tag = card.querySelector('.status-tag');
  if (tag) {
    const className = 'status-tag ' + status;
    if (tag.className !== className) tag.className = className;
    const label = TASK_STATUS_CN[status] || status;
    if (tag.textContent !== label) tag.textContent = label;
  }
}

export async function cancelTask(taskId, button = null) {
  try {
    await withPending(button, '取消中…', async () => {
      const response = await postEmpty('/api/cancel/' + encodeURIComponent(String(taskId ?? '')));
      if (response.ok === false) throw new Error(response.error || '取消失败');
    });
    announce('已发送取消请求');
  } catch (error) {
    announce(error.message || '取消失败', true);
    toast(error.message || '取消失败');
  }
}

/* 失败 / 中断 / 已取消的任务：给一条「重新下载」。
   任务内部的自动重试只有 2 次退避机会（downloader.max_retries）；耗尽之后，
   或应用重启把活跃任务改标 interrupted 之后，用户手上只剩一条死记录——
   只能把链接重新粘一遍。这里沿用原 URL 与原档位重建一条新任务：
   旧记录保留（历史不丢），新任务另起一条，不覆盖旧任务的产物。 */
export async function redownloadTask(taskId, button = null) {
  try {
    await withPending(button, '重新排队中…', async () => {
      const response = await postEmpty(
        '/api/task/' + encodeURIComponent(String(taskId ?? '')) + '/redownload');
      if (response.ok === false) throw new Error(response.error || '重新下载失败');
    });
    announce('已重新加入下载队列');
    await loadDownloads();
  } catch (error) {
    announce(error.message || '重新下载失败', true);
    toast(error.message || '重新下载失败');
  }
}

/* ---------- 批量重新下载(PROD-10) ----------

   应用重启会把进行中的任务改标 interrupted(终态、不续传),用户手上
   可能同时压着好几条死记录,只能一张卡一张卡点「重新下载」。这里只加
   一枚「重新下载选中」按钮:逐条调用**既有的**单任务重下路由,不新增
   后端路由、不改 downloader / 任务状态机,也不做启动时自动重排
   (决策 P3:那会改变「中断是终态」的语义,重启瞬间还可能一批同时
   撞上风控冷却集体失败)。

   两套可选择性必须分开:
   - 删除选择沿用原来的全量勾选(已完成的任务也要能删记录/删文件);
   - 重新下载只收失败 / 已中断 / 已取消,勾选里混进其它状态时如实
     计成「跳过」并说明原因。
   本操作不删任何文件,所以不给确认弹窗(破坏性操作才用原生 dialog)。 */

export function canRedownload(item) {
  const status = String(item && item.status || '');
  return REDOWNLOADABLE_STATUS.includes(status)
    && !!String(item && item.task_id || '');
}

/* 已勾选但不在可重下集合里的条目,按状态给一句跳过原因。 */
export function redownloadSkipReason(item) {
  const status = String(item && item.status || '');
  if (status === 'done') return '已完成';
  if (TASK_ACTIVE.includes(status)) return '进行中';
  return '状态不支持';
}

/* 后端结构化错误 → 可读文案。parse_failed(502)与未知错误保留后端原文:
   它已经写明「重新解析失败:稿件被删/链接失效/风控」,比泛化文案有用。 */
const REDOWNLOAD_ERROR_TEXT = {
  not_found: '任务不存在',
  invalid_state: '任务状态已变化，不能重新下载',
  duplicate_task: '同一视频相同清晰度已在下载',
  parse_busy: '解析请求排队已满，请稍后重试',
  upstream_rate_limited: 'B 站风控中，请稍后重试',
  auth_required: '未登录或登录已失效',
  auth_context_changed: '登录状态已变化，请重试',
};

export function redownloadErrorText(error) {
  const code = String(error && error.code || '');
  const payload = error && error.payload;
  if (code === 'task_capacity_exceeded' && payload && typeof payload === 'object') {
    const label = payload.capacity === 'pending' ? '等待队列' : '任务记录';
    return `${label}容量不足（上限 ${payload.limit} 条，已有 ${payload.current} 条）`;
  }
  if (REDOWNLOAD_ERROR_TEXT[code]) return REDOWNLOAD_ERROR_TEXT[code];
  const message = String(error && error.message || (payload && payload.error) || '');
  return message || '重新下载失败';
}

/* 进度文案的唯一出口:「重下中…（第 i / n 条）」。 */
export function redownloadProgressText(index, count) {
  return `重下中…（第 ${index} / ${count} 条）`;
}

/* 汇总:「成功 N 条 / 跳过 M 条（原因 条数，…）」。部分成功如实展示;
   跳过原因是按出现顺序去重的分组,同一原因只报一个数。 */
export function redownloadSummaryText(results) {
  const list = Array.isArray(results) ? results : [];
  if (list.length === 0) return '没有可重新下载的任务';
  const done = list.filter((result) => result && result.ok).length;
  const skipped = list.filter((result) => result && !result.ok);
  if (skipped.length === 0) return `成功 ${done} 条，已重新加入下载队列`;
  const counts = new Map();
  for (const result of skipped) {
    const reason = String(result.reason || '重新下载失败');
    counts.set(reason, (counts.get(reason) || 0) + 1);
  }
  const detail = [...counts].map(([reason, n]) => `${reason} ${n} 条`).join('，');
  return `成功 ${done} 条 / 跳过 ${skipped.length} 条（${detail}）`;
}

/* 顺序逐条提交:不并发(风控与解析闸都怕并发),一条失败只记自己的
   原因、继续下一条——不静默停在半路。submit 可注入,行为驱动直接测
   顺序/进度/部分失败;默认实现打既有单任务路由。 */
export async function runRedownloadBatch(eligible, skipped, options = {}) {
  const submit = options.submit || ((taskId) =>
    postEmpty('/api/task/' + encodeURIComponent(String(taskId)) + '/redownload'));
  const onProgress = options.onProgress || null;
  const results = (Array.isArray(skipped) ? skipped : []).map((item) => ({
    ok: false, task_id: item && item.task_id, reason: redownloadSkipReason(item),
  }));
  const list = Array.isArray(eligible) ? eligible : [];
  for (let index = 0; index < list.length; index += 1) {
    const item = list[index];
    if (onProgress) onProgress(index + 1, list.length);
    try {
      await submit(String(item && item.task_id || ''));
      results.push({ ok: true, task_id: item && item.task_id });
    } catch (error) {
      results.push({
        ok: false, task_id: item && item.task_id, reason: redownloadErrorText(error),
      });
    }
  }
  return results;
}

/* 操作条按钮的启用态与数量口径:只数可重下项,禁用时不显示 (0)。 */
function syncRedownloadButton() {
  const button = document.getElementById('ab-redownload-btn');
  if (!button) return;
  const eligible = selectedVisibleItems().filter(canRedownload).length;
  button.disabled = eligible === 0;
  button.textContent = eligible ? `重新下载选中（${eligible}）` : '重新下载选中';
  button.title = eligible
    ? `重新下载选中的 ${eligible} 条失败 / 已中断 / 已取消任务`
    : '先勾选失败 / 已中断 / 已取消的任务';
}

export async function redownloadSelected() {
  const selected = selectedVisibleItems();
  if (selected.length === 0) { toast('请先勾选要重新下载的任务'); return; }
  const eligible = selected.filter(canRedownload);
  const skipped = selected.filter((item) => !canRedownload(item));
  if (eligible.length === 0) {
    const message = redownloadSummaryText(
      skipped.map((item) => ({ ok: false, reason: redownloadSkipReason(item) })));
    setRedownloadNotice(message);
    toast(message);
    announce(message, true);
    return;
  }
  const button = document.getElementById('ab-redownload-btn');
  clearRedownloadNotice();
  // setBusy 只做「忙态」登记(保护初始 disabled/HTML);逐条进度直接改
  // textContent——setBusy 对同一元素重复调用会提前 return,刷新不了文案。
  setBusy(button, true);
  try {
    const results = await runRedownloadBatch(eligible, skipped, {
      onProgress: (index, count) => {
        if (button) button.textContent = redownloadProgressText(index, count);
      },
    });
    const message = redownloadSummaryText(results);
    state.checked.clear();
    await loadDownloads();
    setRedownloadNotice(message);
    toast(message);
    announce(message, results.some((result) => !result.ok));
  } catch (error) {
    const message = error.message || '重新下载失败';
    setRedownloadNotice(message);
    toast(message);
    announce(message, true);
  } finally {
    setBusy(button, false);
    syncRedownloadButton();
  }
}

/* ---------- 任务卡渲染 ---------- */
function taskWarnHtml(it) {
  const taskArg = inlineStringArg(it.task_id);
  if (it.rename_conflict) {
    return `<div class="dp-err dp-err-actions">名称冲突：已有同名文件
      <button class="ghost" onclick="resolveTaskConflict(${taskArg},'rename_with_index',this)">加 (1) 改名</button>
      <button class="ghost" onclick="resolveTaskConflict(${taskArg},'open_existing',this)">打开现有文件</button>
      <button class="ghost" onclick="resolveTaskConflict(${taskArg},'cancel',this)">忽略</button></div>`;
  }
  if (it.rename_error) {
    return `<div class="dp-err" title="${escapeAttr(it.rename_error)}">自动改名失败：${escapeHtml(String(it.rename_error).slice(0, 60))}</div>`;
  }
  if (it.rename_skipped) return '<div class="dp-err">已有同名同大小的文件，未覆盖改名</div>';
  return '';
}

function taskCardHtml(it, isGrid, checkHtml, checkedCls) {
  const status = normalizedStatus(it.status);
  const active = TASK_ACTIVE.includes(status);
  const rawProgress = Number(it.progress);
  const pct = Math.min(100, Math.max(0, Number.isFinite(rawProgress) ? rawProgress : 0));
  const rawSpeed = Number(it.speed);
  const speed = Number.isFinite(rawSpeed) && rawSpeed > 0 ? rawSpeed : 0;
  const rawEta = Number(it.eta);
  const eta = Number.isFinite(rawEta) && rawEta > 0 ? Math.ceil(rawEta) : 0;
  const spd = speed > 1024 ? (speed / 1024).toFixed(1) + ' MB/s' : speed.toFixed(0) + ' KB/s';
  /* 进度条只给真正有进度可看的状态(downloading/merging):排队/取消中/重试中
     画一条 0% 空灰条,像一条多余的分隔线(2026-11-17 用户反馈排版难看)。
     状态切换走 taskNeedsCardRebuild 整卡重建,不存在「该出现却没出现」的就地死角。 */
  const bar = status === 'downloading' || status === 'merging'
    ? `<div class="dp-bar" role="progressbar" aria-label="${escapeAttr(it.title || '任务')}下载进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><i style="width:${pct}%"></i></div>`
    : '';
  const err = ['failed', 'interrupted'].includes(status) && it.error
    ? `<div class="dp-err" title="${escapeAttr(it.error)}">${escapeHtml(String(it.error).slice(0, 80))}</div>` : '';
  const live = status === 'downloading'
    ? `<span class="dp-pct">${pct}%</span><span class="dp-spd">${spd}</span>`
      + (eta ? `<span class="dp-eta">剩余 ${eta}s</span>` : '')
    : (status === 'merging' ? '<span class="dp-eta">正在合并音视频…</span>' : '');
  // 状态标签单独放进 live region(只播报状态变化);每秒改写的进度/速度/ETA
  // 留在 live region 之外——否则读屏会持续播报数值(2026-11-30 TECH-11)。
  const statusTag = `<span class="status-tag ${status}">${TASK_STATUS_CN[status] || status}</span>`;
  const qLabel = it.label ? `<span class="q-label">[${escapeHtml(it.label)}]</span>` : '';
  const taskArg = inlineStringArg(it.task_id);
  const cancelBtn = active
    ? `<button class="danger" onclick="cancelTask(${taskArg},this)">取消</button>` : '';
  // 失败/中断/已取消：给一条「重新下载」（卡内紧凑档 28px，与取消钮同档）
  const retryBtn = REDOWNLOADABLE_STATUS.includes(status)
    ? `<button class="ghost dp-retry" onclick="redownloadTask(${taskArg},this)">重新下载</button>` : '';
  const targetUrl = safeHttpUrl(it.url);
  // 已下载的任务:标题点一下就本地播放(player.js 接管),不用再开浏览器新窗口。
  const playId = status === 'done' ? String(it.task_id || '') : '';
  const playAttrs = playId
    ? ` data-play-task="${escapeAttr(playId)}"`
      + ` data-play-up="${escapeAttr(it.uploader || '')}"`
      + ` data-play-duration="${escapeAttr(String(it.duration || 0))}"`
      + ` data-play-size="${escapeAttr(String(it.downloaded_bytes || 0))}"`
      + ` title="点击本地播放"`
    : '';
  const titleHtml = targetUrl
    ? `<a href="${escapeAttr(targetUrl)}" target="_blank" rel="noopener"${playAttrs}>${escapeHtml(it.title)}</a>`
    : escapeHtml(it.title);
  const thumbnail = safeHttpUrl(it.thumbnail, { httpsOnly: true });
  // 封面正中播放:已完成的走本地文件,还没下完/失败的回落到 B 站在线播放。
  const playData = ` data-play-title="${escapeAttr(it.title || '未命名视频')}"`
    + ` data-play-up="${escapeAttr(it.uploader || '')}"`
    + ` data-play-duration="${escapeAttr(String(it.duration || 0))}"`
    + (playId ? ` data-play-size="${escapeAttr(String(it.downloaded_bytes || 0))}"` : '')
    + (targetUrl ? ` data-play-url="${escapeAttr(targetUrl)}"` : '');
  const playSource = playId
    ? ` data-play-task="${escapeAttr(playId)}"`
    : (targetUrl ? ` data-play-online="${escapeAttr(targetUrl)}"` : '');
  const mainPlay = playSource
    ? `<button class="vi-play-main"${playSource}${playData} aria-label="播放:${escapeAttr(it.title || '')}" title="${playId ? '播放本地视频' : '在线播放'}">${icon('play')}</button>`
    : '';
  // 下载页没有播放/点赞数(任务记录不带 stat),封面左下角留空;时长与定位在右下角
  const durHtml = it.duration ? `<span class="thumb-dur">${escapeHtml(formatDuration(it.duration))}</span>` : '';
  // 内联 onclick 只能调挂在 window 上的函数,参数必须是字面量:
  // 这里沿用 JSON.stringify 生成字符串实参(与 lib.js 的 taskArg 同一写法)。
  const revealArg = escapeAttr(JSON.stringify(String(it.task_id ?? '')));
  const revealButton = it.task_id
    ? `<button class="vi-locate" type="button" title="在 Finder 中显示该视频" aria-label="在 Finder 中显示：${escapeAttr(it.title || '')}" onclick="event.stopPropagation();revealTask(${revealArg})">${icon('folder')}</button>`
    : '';
  // 「在 Finder 中显示」挪到元信息行与关注胶囊同排(2026-11-19 用户要求,
  // 与 lib.js 已完成卡同一位置);封面动作柱只留播放键 + 时长,列表小封面
  // 不会再被三件套撑爆裁切。
  const thumb = `<div class="thumb-wrap">${checkHtml}<img src="${escapeAttr(thumbnail)}" alt="" onerror="this.style.visibility='hidden'" loading="lazy">`
    + `<div class="thumb-bottom"><div class="thumb-actions">${mainPlay}<div class="thumb-row">${durHtml}</div></div></div></div>`;
  const uploaderMid = safeDecimalId(it.uploader_mid);
  /* 身份行与已完成卡(lib.js renderDefaultList)同一套控件:vi-ident「UP 主 · 时间」
     + 关注按钮。uploader/view_at 一直随任务下发,此前 vi-meta 只渲染关注按钮,
     进行中/失败的卡把 UP 名丢了(2026-11-17 用户报障)。
     2026-11-22:整行改用 lib.js 的 metaRowHtml 公共件。此前这里自写一份,
     与 lib.js 那份逐字重复后又各自漂移——Finder 按钮类名在本文件写成
     .vi-play vi-reveal(.vi-reveal 无对应 CSS)→ 继承绝对定位,在「下载中/
     失败/取消」的任务卡上逃出元信息行、落到卡片右下角。 */
  const metaHtml = metaRowHtml(it, uploaderMid, revealButton);
  const warn = taskWarnHtml(it);
  const domId = escapeAttr(String(it.task_id ?? ''));
  if (!isGrid) {
    return `
    <div class="video-item lv${checkedCls}" id="vt-${domId}">
      ${thumb}
      <div class="lv-body">
        <div class="vi-title" title="${escapeAttr(it.title || '')}">${titleHtml}</div>
        <div class="vi-meta">${metaHtml}</div>
        ${bar}
        <div class="dp-meta"><span class="dp-status-live" role="status" aria-live="polite">${statusTag}</span>${live}${qLabel}${cancelBtn}${retryBtn}</div>
        ${err}${warn}
      </div>
    </div>`;
  }
  return `
  <div class="video-item${checkedCls}" id="vt-${domId}">
    ${thumb}
    <div class="vi-title" title="${escapeAttr(it.title || '')}">${titleHtml}</div>
    <div class="vi-meta">${metaHtml}</div>
    ${bar}
    <div class="dp-meta"><span class="dp-status-live" role="status" aria-live="polite">${statusTag}</span>${live}${qLabel}${cancelBtn}${retryBtn}</div>
    ${err}${warn}
  </div>`;
}

/* ---------- 记录与文件操作 ---------- */
function deleteResultMessage(response, deleteFile) {
  const removed = Number(response.count) || 0;
  const retained = Number(response.retained_count) || 0;
  const lines = [`已删除 ${removed} 条记录`];
  if (retained) lines.push(`${retained} 条记录仍保留（任务可能仍在运行或已变化）`);
  if (deleteFile) {
    const deleted = Number(response.file_deleted_count) || 0;
    const skipped = Number(response.file_skipped_count) || 0;
    const failed = Number(response.file_failed_count) || 0;
    lines.push(`本地文件：已删除 ${deleted} 个，未找到或安全跳过 ${skipped} 个，失败 ${failed} 个`);
  }
  if (response.partial || Number(response.file_failed_count)) {
    lines.push('操作仅部分完成，请按上述结果检查保留项。');
  }
  return lines.join('\n');
}

export async function delSelected(deleteFile) {
  // 在打开模态确认前冻结稳定任务 ID；后续刷新或排序不能改变本次操作对象。
  const ids = selectedVisibleItems().map(item => item.task_id).filter(Boolean);
  if (ids.length === 0) { toast('请先勾选要删除的任务'); return; }
  const accepted = await confirmAction({
    title: deleteFile ? '删除记录和本地文件？' : '删除所选记录？',
    message: deleteFile
      ? `将删除 ${ids.length} 条任务记录及其可确认归属的本地文件。`
      : `将删除 ${ids.length} 条任务记录；本地文件会保留。`,
    detail: deleteFile ? '本地文件删除后无法恢复。路径归属不明确的文件会被安全跳过。' : '',
    confirmLabel: deleteFile ? '删除记录和文件' : '删除记录',
  });
  if (!accepted) return;
  const buttons = [document.getElementById('ab-del-rec'), document.getElementById('ab-del-file')];
  try {
    let response;
    await withPending(buttons, '删除中…', async () => {
      response = await postJSON('/api/task/delete', { ids, delete_file: deleteFile });
      if (!response.ok) throw new Error(response.error || '删除失败');
    });
    const message = deleteResultMessage(response, deleteFile);
    state.checked.clear();
    await loadDownloads();
    announce(message, !!response.partial);
    toast(message);
  } catch (error) {
    announce(error.message || '删除失败', true);
    toast(error.message || '删除失败');
  }
}

export async function clearAllRecords() {
  const accepted = await confirmAction({
    title: '清除全部已结束记录？',
    message: '将清除已完成、失败、已取消和已中断的任务记录。正在运行的任务与所有本地文件都会保留。',
    confirmLabel: '清除已结束记录',
  });
  if (!accepted) return;
  const button = document.getElementById('clear-terminal-btn');
  try {
    let response;
    await withPending(button, '清除中…', async () => {
      response = await postJSON('/api/tasks/clear', { delete_file: false });
      if (!response.ok) throw new Error(response.error || '清除失败');
    });
    const message = response.count
      ? `已清除 ${response.count} 条已结束记录，本地文件均已保留`
      : '没有可清除的已结束记录';
    state.checked.clear();
    await loadDownloads();
    announce(message);
    toast(message);
  } catch (error) {
    announce(error.message || '清除失败', true);
    toast(error.message || '清除失败');
  }
}

export async function clearInvalidRecords() {
  const accepted = await confirmAction({
    title: '清除失败和失效记录？',
    message: '将删除失败任务，以及已完成但本地文件已确认不存在的记录。不会删除现有本地文件。',
    confirmLabel: '确认清理',
  });
  if (!accepted) return;
  const button = document.getElementById('clean-invalid-btn');
  try {
    let response;
    await withPending(button, '清理中…', async () => {
      response = await postEmpty('/api/tasks/clean-invalid');
      if (!response.ok) throw new Error(response.error || '清理失败');
    });
    const message = response.removed
      ? `已删除 ${response.removed} 条记录\n（下载失败 ${response.failed} 条，文件已失效 ${response.invalid} 条）`
      : '没有失败或失效的记录';
    state.checked.clear();
    await loadDownloads();
    announce(message);
    toast(message);
  } catch (error) {
    announce(error.message || '清理失败', true);
    toast(error.message || '清理失败');
  }
}

/* ---------- 残留文件清理(PROD-13) ----------
   合并/下载被打断留下的 .part / .ytdl / .temp.<ext> 不进 manifest,
   「删除记录 + 文件」那条路径也清不掉它们,只能靠这里显式清理。

   口径:**永久删除**。仓库没有废纸篓依赖(既有的「删除记录 + 文件」也是
   unlink),所以确认框必须写明「永久删除」,不假装能撤销。
   服务端只接受相对路径,每个名字都会重新校验(在下载根内、仍是残留、
   不属于活跃任务);取消则什么都不删。 */
export async function cleanupResidualFiles() {
  const button = document.getElementById('cleanup-residual-btn');
  let scan;
  try {
    await withPending(button, '扫描中…', async () => {
      scan = await getJSON('/api/cleanup/scan');
      if (!scan || !scan.ok) throw new Error('扫描失败');
    });
  } catch (error) {
    const message = error.message || '扫描失败';
    announce(message, true);
    toast(message);
    return;
  }
  const files = Array.isArray(scan.files) ? scan.files : [];
  if (!files.length) {
    const message = scan.truncated
      ? '残留文件太多（超过 2000 个），请先手动清理一部分再试'
      : '没有残留文件';
    announce(message);
    toast(message);
    return;
  }
  const total = formatBytes(Number(scan.total_bytes) || 0);
  const list = files.slice(0, 20).map((item) => item.name).join('、');
  const more = files.length > 20 ? ` 等 ${files.length} 个文件` : '';
  const accepted = await confirmAction({
    title: '清理残留文件？',
    message: `将永久删除 ${files.length} 个残留文件（${total}）：${list}${more}。`
      + '这些是下载或合并中断留下的中间文件，不包含任何已完成的视频。',
    detail: '删除后无法恢复；已完成的视频与下载记录都不受影响。',
    confirmLabel: '永久删除',
  });
  if (!accepted) return;
  try {
    let result;
    await withPending(button, '清理中…', async () => {
      result = await postJSON('/api/cleanup/apply',
                              { names: files.map((item) => item.relpath) });
      if (!result || !result.ok) throw new Error(result.error || '清理失败');
    });
    const message = result.deleted
      ? `已清理 ${result.deleted} 个残留文件（${formatBytes(Number(result.freed_bytes) || 0)}）`
        + (result.skipped ? `，跳过 ${result.skipped} 个` : '')
        + (result.failed ? `，${result.failed} 个删除失败` : '')
      : '没有可清理的残留文件';
    announce(message, !!(result.failed));
    toast(message);
  } catch (error) {
    const message = error.message || '清理失败';
    announce(message, true);
    toast(message);
  }
}

export async function revealTask(taskId) {
  if (!taskId) return;
  try {
    taskId = encodeURIComponent(String(taskId));
    const response = await postEmpty('/api/task/' + taskId + '/reveal');
    if (!response.ok) toast('打开失败：' + (response.error || ''));
    else if (!response.found) toast('没找到该视频的文件（可能已被删除或移动），已打开下载目录。');
  } catch (error) { toast('打开失败：' + error.message); }
}

export async function resolveTaskConflict(taskId, action, button = null) {
  try {
    await withPending(button, '处理中…', async () => {
      const encodedTaskId = encodeURIComponent(String(taskId ?? ''));
      const allowedActions = ['rename_with_index', 'cancel', 'open_existing'];
      if (!allowedActions.includes(action)) throw new Error('非法处理动作');
      const response = await postJSON('/api/task/' + encodedTaskId + '/resolve-conflict', { action });
      if (!response.ok) throw new Error(response.error || '处理失败');
      await loadDownloads();
    });
    announce('名称冲突处理完成');
  } catch (error) {
    announce(error.message || '处理失败', true);
    toast(error.message || '处理失败');
  }
}

async function loadStats() {
  try {
    const response = await getJSON('/api/stats');
    if (!response.ok) return;
    const el = document.getElementById('dl-stats-line');
    /* 「总计」= 全部任务记录口径;列表 meta 的「已下载 N 条」是本页已完成数,
       同屏并存两个「总/已下载」会读成同一件事(2026-11-11 复查)。 */
    if (el) el.textContent = `总计 ${response.total_count} 条 · ${formatBytes(response.total_bytes)} · 本月 ${response.month_count} · 今日 ${response.day_count}`;
  } catch (error) { /* 统计失败不影响任务列表 */ }
}

/* ---------- 批量结果的常驻提示条(PROD-09 / PROD-10 共用形态) ----------

   分批提交是长动作(250 项 = 3 批),批量重下也可能有好几条结果。中途
   只弹 3 秒 toast,用户刚被带到下载页就看不到「第几批失败了、为什么」。
   这里复用页面既有的 .page-warn 形态(与 ffmpeg 提示同款、可关闭)把
   结果留在页面上,不新造浮层;关闭按钮用 addEventListener 接线,不走
   window 桥。两处各用各的元素 id/文案类:批量下载的结果条不会被
   「重新下载」的汇总覆盖(反之亦然)。 */
const BATCH_NOTICE_ID = 'dl-batch-notice';
const BATCH_NOTICE_TEXT = 'dl-batch-notice-text';
const REDOWNLOAD_NOTICE_ID = 'dl-redownload-notice';
const REDOWNLOAD_NOTICE_TEXT = 'dl-redownload-notice-text';

function createNotice(id, textClass) {
  const page = document.querySelector('.page[data-page="downloads"]');
  const head = page ? page.querySelector('.page-head') : null;
  if (!head) return null;
  const el = document.createElement('div');
  el.id = id;
  el.className = 'page-warn warn';
  el.setAttribute('role', 'status');
  const text = document.createElement('span');
  text.className = textClass;
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'ghost warn-close';
  close.setAttribute('aria-label', '关闭提示');
  close.textContent = '×';
  close.addEventListener('click', () => { el.hidden = true; });
  el.append(text, close);
  head.insertAdjacentElement('afterend', el);
  return el;
}

function setNotice(id, textClass, message) {
  const body = String(message || '');
  let el = document.getElementById(id);
  if (!body && !el) return;
  if (!el) el = createNotice(id, textClass);
  if (!el) return;
  const text = el.querySelector('.' + textClass);
  if (text) text.textContent = body;
  el.hidden = !body;
}

function setBatchNotice(message) {
  setNotice(BATCH_NOTICE_ID, BATCH_NOTICE_TEXT, message);
}

function clearBatchNotice() {
  setBatchNotice('');
}

function setRedownloadNotice(message) {
  setNotice(REDOWNLOAD_NOTICE_ID, REDOWNLOAD_NOTICE_TEXT, message);
}

function clearRedownloadNotice() {
  setRedownloadNotice('');
}

/* ---------- 所有内容页共用的批量下载 ---------- */
/* 超过 100 项时按 100 切批、顺序提交(后端单请求上限不变);批间显示
   「第 i / n 批」,parse_busy 退避重试同一批,容量不够在开始前就说明。
   分批/重试/汇总的实现只有一份,在 lib.js(PROD-09)。 */
export async function libDownload() {
  const selected = selectedVisibleItems();
  if (selected.length === 0) { toast('请至少勾选一项'); return; }
  /* 档位值存在批量条沙发容器 data-value 上(lib.js 渲染/点选维护) */
  const abQuality = document.getElementById('ab-quality');
  const label = abQuality ? (abQuality.dataset.value || '') : '';
  let items = selected.map((it) => ({
    url: it.url, title: it.title, page: it.page || pageFromUrl(it.url),
    thumbnail: it.thumbnail || '', uploader: it.uploader || '',
    uploader_mid: it.uploader_mid || 0, duration: it.duration || 0,
  }));
  const skipped = items.filter(it => isDownloaded(it.url)).length;
  items = items.filter(it => !isDownloaded(it.url));
  if (items.length === 0) { toast('所选项均已下载过'); return; }
  const submitButton = document.getElementById('ab-download-btn');
  let created = 0;
  clearBatchNotice();
  setBusy(submitButton, true, '提交中…');
  try {
    const pre = await batchPreflight(items.length);
    if (!pre.ok) {
      setBatchNotice(pre.notice);
      toast(pre.notice);
      announce(pre.notice, true);
      return;
    }
    const summary = await submitBatched(items, {
      submit: async (chunk) => {
        const response = await postJSON('/api/batch/download', { items: chunk, label });
        if (!response.ok) throw new Error(response.error || '启动失败');
        return response;
      },
      onProgress: (meta) => {
        if (!submitButton || meta.count <= 1) return;
        submitButton.textContent = `提交中…（${batchProgressText(meta.index, meta.count)}）`;
      },
      onBatch: (results) => {
        for (const response of results) {
          const ids = response.task_ids || [];
          created += ids.length;
          ids.forEach(subscribeProgress);
        }
      },
    });
    if (summary.ok) {
      const message = batchSuccessText(summary, created)
        + (skipped ? `（跳过 ${skipped} 个已下载）` : '');
      toast(message);
      announce(message);
      goPage('downloads');
      return;
    }
    // 部分失败:如实汇总「已提交几批、第几批、为什么」,并把已提交的批次带到下载页核对。
    const message = batchFailureText(summary);
    setBatchNotice(message);
    toast(message);
    announce(message, true);
    if (summary.submittedBatches > 0) goPage('downloads');
  } catch (error) {
    const message = error.message || '启动失败';
    setBatchNotice(message);
    toast(message);
    announce(message, true);
  } finally {
    setBusy(submitButton, false);
  }
}

/* (BV, 分P) → 已完成任务的本地播放入口。标题是否变成「点一下本地播放」,
   全看这里返不返回 ID;返空就是普通 B 站链接。 */
function playTaskId(url) {
  const bv = bvFromUrl(url);
  if (!bv) return '';
  const key = dlKey(bv, pageFromUrl(url));
  if (!_doneKeys.has(key)) return '';
  for (const task of _taskById.values()) {
    if (task.status !== 'done') continue;
    const taskBv = bvFromUrl(task.url);
    if (!taskBv) continue;
    if (dlKey(taskBv, task.page || 1) !== key) continue;
    return String(task.task_id || '');
  }
  return '';
}

/* 操作条按钮走 document 委托:模板里的按钮不挂内联 onclick——本包文件
   所有权不含 app.js,不再往 window 桥加成员。与 lib.js 的档位沙发同一
   套模式(元素由模板静态提供,监听只注册一次)。 */
document.addEventListener('click', (event) => {
  const button = event.target.closest?.('#ab-redownload-btn');
  if (!button || button.disabled) return;
  redownloadSelected();
});

setItemExtras({
  isProgressCard: (it) => state.mode === 'downloads' && !!it.status && it.status !== 'done',
  progressCard: taskCardHtml,
  warnHtml: taskWarnHtml,
  isDownloaded,
  downloadState,
  playTaskId,
  onChecksEmpty: () => {
    if (state.mode === 'downloads' && _dirty) {
      _dirty = false;
      commitTaskCollection(taskSnapshot(), { forceRender: true });
    }
  },
});

registerPage('downloads', {
  load: loadDownloads,
  retry: loadDownloads,
  deactivate: cancelDownloadLoad,
  actionBar: 'delete',
  actionBarSync: syncRedownloadButton,
  emptyRetry: false,
  /* 筛选(PROD-11)与文本搜索叠加:两者都命中才算留下。
     过滤只决定「留哪些」,顺序沿用 state.items(进行中置顶 + 其余按时间倒序),
     切筛选不重排已完成列表。
     itemFilterActive:当前真的在收窄列表时才走「命中即全展示」——
     「全部」段要跟没筛选时一样走原窗口,否则一次渲染全部历史任务。 */
  itemFilter: taskFilterPasses,
  itemFilterActive: filterActive,
  /* 空态文案:筛选生效时要说清「被筛选条件挡掉了」,不是「没有记录」;
     只有文本搜索(没有筛选)时仍是既有的「没有匹配结果」。 */
  emptyHint: (q) => {
    if (!filterActive()) {
      return q ? '没有匹配结果（试试其他关键词）' : '还没有下载记录，点右上角「新建下载」开始';
    }
    return filterEmptyHint('还没有下载记录，点右上角「新建下载」开始', q);
  },
  /* 统计口径唯一由 metaText 提供,不再旁路直写 meta 行:旧 updateDownloadsMeta
     先写「已下载 N 条」,renderDefaultList 随后覆盖成「共 N 条」,SSE 增量路径
     又写回——同一位置两种文案来回跳(2026-11-11 复现)。

     筛选生效时口径不变(「已下载 N 条」是全局口径,不随筛选变),
     但要补一句「筛选后 N 条」,否则用户不知道眼前这屏是全部还是一部分。 */
  metaText: (q, pairs) => {
    if (q) return `共 ${state.items.length} 条 · 匹配 ${pairs.length}`;
    const done = state.items.filter(item => item.status === 'done').length;
    const active = state.items.filter(item => TASK_ACTIVE.includes(item.status)).length;
    const base = `已下载 ${done} 条` + (active ? ` · 进行中 ${active}` : '');
    if (filterActive() && pairs.length !== state.items.length) {
      return base + ` · 筛选出 ${pairs.length} 条`;
    }
    return base;
  },
});
