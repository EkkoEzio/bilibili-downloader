/* 列表页公共框架：页控制器注册表 + 稳定业务 ID 状态 + 标准列表渲染 +
   无限滚 + 勾选/批量操作条 + 视图切换 + 搜索 +「缓存优先→后台拉新」。

   页控制器契约（各页面模块通过 registerPage 注册）：
   - load()             进入页面/刷新时的数据加载入口（必需）
   - render(d)          渲染当前视图；缺省用 renderDefaultList
   - reset()            goPage 进入该页时的复位
   - chunk()            无限滚每页条数
   - infinite           'items' | 'own' | 'none'
   - advanceChunk()     无限滚推进一块，返回 false 表示本地没有更多
   - actionBar          'download' | 'delete'
   - actionBarVisible() 操作条是否适用当前视图
   - actionBarSync()    勾选变化后同步本页专属的操作条控件(启用态/计数)
   - emptyHint(q)       空态文案
   - retry()            空态/错误态的重新加载
   - showCount          是否显示总数
   - metaText(q, pairs)  自定义统计行文案(缺省「共 N 条」;用于总数不可得的页面)
   - onViewToggle()     列表/网格切换时的额外复位 */
import { icon } from './icons.js';
import { refreshFollowChips } from './follow.js';
import { warmVisibleCovers } from './player.js';
import { escapeHtml, escapeAttr, sig, formatDuration, formatTime, formatDay,
         safeHttpUrl, safeDecimalId, bvFromUrl, pageFromUrl, nonNegativeInt } from './util.js';
import { getJSON, isAbortError } from './net.js';
import { isSearchMode, exitSearch } from './search.js';
import { AUTO_QUALITY_SEGMENTS } from './quality.js';

/* ---------- 共享状态（所有标准列表页共用） ---------- */
export const state = {
  mode: 'history',
  view: localStorage.getItem('bd_lib_view') || 'grid',
  items: [],                 // 仅负责展示顺序
  itemById: new Map(),       // 稳定业务 ID -> 当前条目
  shown: 0,
  checked: new Set(),        // Set<string>，永不保存数组下标
};

function stableHash(value) {
  let hash = 0x811c9dc5;
  for (let i = 0; i < value.length; i++) {
    hash ^= value.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, '0');
}

/* 业务 ID 的唯一来源。标准视频使用 (BV, P)，任务使用不可复用的 task_id；
   其余类型供同一状态模型扩展。fallback 仍由内容确定，不依赖数组位置。 */
export function itemBusinessId(item) {
  const it = item && typeof item === 'object' ? item : {};
  const taskId = String(it.task_id ?? '').trim();
  if (taskId) return `task:${taskId}`;

  const bvid = String(it.bvid || bvFromUrl(it.url) || '').trim();
  if (bvid) {
    const rawPage = Number.parseInt(it.page, 10);
    const page = Number.isFinite(rawPage) && rawPage > 0 ? rawPage : pageFromUrl(it.url || '');
    return `video:${bvid}#p${page}`;
  }

  const mid = safeDecimalId(it.mid);
  if (mid) return `up:${mid}`;
  if (it.kind === 'folder' && it.id != null) return `folder:${String(it.id)}`;
  if (it.kind === 'season' && it.id != null) return `season:${String(it.id)}`;

  const explicit = String(it.id ?? '').trim();
  if (explicit) return `item:${explicit}`;
  const fingerprint = JSON.stringify([
    String(it.url ?? ''), String(it.title ?? ''), String(it.uploader ?? ''),
    Number(it.duration) || 0,
  ]);
  return `item:${stableHash(fingerprint)}`;
}

/* 替换是所有列表写入的统一入口：重建 Map，并让选择集与新快照求交。
   同一业务 ID 若重复出现，保留第一次的位置、使用最后一次的数据。 */
export function replaceItems(items) {
  const nextItems = [];
  const nextMap = new Map();
  const positions = new Map();
  for (const item of Array.isArray(items) ? items : []) {
    const id = itemBusinessId(item);
    if (positions.has(id)) {
      nextItems[positions.get(id)] = item;
    } else {
      positions.set(id, nextItems.length);
      nextItems.push(item);
    }
    nextMap.set(id, item);
  }
  state.items = nextItems;
  state.itemById = nextMap;
  for (const id of [...state.checked]) {
    if (!nextMap.has(id)) state.checked.delete(id);
  }
  return nextItems;
}

export function appendItems(items) {
  return replaceItems([...state.items, ...(Array.isArray(items) ? items : [])]);
}

export function selectedVisibleItems() {
  return [...document.querySelectorAll('.page.active input[data-libid]:checked')]
    .map((input) => state.itemById.get(String(input.dataset.libid || '')))
    .filter(Boolean);
}

export function libDom() {
  const m = state.mode;
  return {
    list: document.getElementById('list-' + m),
    meta: document.getElementById('meta-' + m),
  };
}

/* ---------- 页控制器注册表 ---------- */
export const LIB_PAGES = [];
const PAGES = {};

export function registerPage(name, ctrl) {
  PAGES[name] = ctrl;
  LIB_PAGES.push(name);
}

export function page(name) { return PAGES[name || state.mode]; }

/* ---------- 页面路由 ---------- */
/* 顶栏搜索框:全站唯一,placeholder 跟随当前页(2026-11-21 搜索栏收进顶栏,
   各页页头工具条的搜索框退役)。site-search 页(home/subs)回车/防抖自动搜,
   其余页本地过滤,行为与原每页搜索框一致。 */
const PAGE_SEARCH_PLACEHOLDER = {
  home: '搜全站视频，回车搜索',
  subs: '搜全站 UP 主，回车搜索',
  seasons: '搜索合集名称',
  fav: '搜索收藏夹名称',
  downloads: '搜索标题 / UP 主',
  history: '搜索标题 / UP 主',
  feed: '搜索标题 / UP 主',
  later: '搜索标题 / UP 主',
};

function syncTopSearch(name) {
  const input = document.getElementById('tb-search');
  if (!input) return;
  input.value = '';
  input.placeholder = PAGE_SEARCH_PLACEHOLDER[name] || '搜索';
  const clear = input.closest('.search-wrap')?.querySelector('.search-clear');
  if (clear) clear.hidden = true;
}

export function goPage(name, skipLoad) {
  document.querySelectorAll('.nav-item').forEach((item) => {
    const active = item.dataset.page === name;
    item.classList.toggle('active', active);
    if (active) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  });
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.dataset.page === name));
  document.querySelector('.content').scrollTop = 0;
  if (LIB_PAGES.includes(name)) {
    const previous = page(state.mode);
    if (previous && previous !== page(name) && previous.deactivate) previous.deactivate();
    // 离开的页面若在站内搜索态:主动退出并撤提示条(换页清输入是程序赋值,
    // 不触发 input 事件,搜索态不会自行解除,提示条会残留到下次回到该页)。
    // 无条件退出搜索态(2026-11-23 审查,遗留项 25):搜索只是「发起」、
    // 响应未落地时 isSearchMode 还是 false,只在搜索态才退出会让在途请求
    // 跨页存活;exitSearch 现在会中止在途请求,无条件调用才是完整清理。
    exitSearch(state.mode);
    cancelCachedLoads();
    state.mode = name;
    replaceItems([]);
    state.shown = 0;
    state.checked.clear();
    // 换页时选择集已清空,操作条必须同步收起:收藏/合集的首屏是卡片而不是
    // 可勾选列表,不主动收起就会把上一个页面(如下载记录)的删除条留在顶部,
    // 盖住新页面的页头。
    updateActionBar();
    const ctrl = page(name);
    if (ctrl.reset) ctrl.reset();
    syncTopSearch(name);
    if (!skipLoad) refreshLib();
  }
}

export function refreshLib() {
  const ctrl = page();
  if (ctrl && ctrl.load) ctrl.load();
}

/* 当前页刷新:页自己的刷新动作优先(订阅页 refreshSubs 绕缓存、
   收藏/追更的 favRefresh/seasonRefresh 兼顾详情态),否则统一 load()。
   触发入口是 Cmd/Ctrl+R 拦截;顶栏刷新按钮已删(2026-11-21 用户要求,
   与快捷键同一函数属重复入口)。 */
export function refreshCurrentPage() {
  const ctrl = page();
  if (ctrl && typeof ctrl.refresh === 'function') { ctrl.refresh(); return; }
  refreshLib();
}

/* ---------- 每页条数自适应 ---------- */
/* 卡片列宽下限与间距只有一处事实源:CSS 的 --card-min / --card-gap。
   JS 里再抄一份 200/14 时,卡片一改大小首屏条数就按旧列数算——按 7 列要
   25 条,实际只排得下 5 列,首屏要么多拉一页,要么留半屏空白。
   getComputedStyle 返回的是活对象,媒体查询换了令牌值也能立刻读到。 */
let _rootStyle = null;
function cardMetrics() {
  if (!_rootStyle) _rootStyle = getComputedStyle(document.documentElement);
  const num = (name, fallback) => {
    const v = parseFloat(_rootStyle.getPropertyValue(name));
    return Number.isFinite(v) && v > 0 ? v : fallback;
  };
  return { min: num('--card-min', 260), gap: num('--card-gap', 16) };
}

/* rowH:一行的总高(16:9 封面 + 两行标题 + 元信息)。卡片变宽时封面跟着变高,
   这里取保守估计——估小只是多拉几条,估大首屏会留白。 */
export function computePageSize(rowH = 250) {
  if (state.view === 'list') {
    return Math.max(10, parseInt(localStorage.getItem('bd_list_size') || '30', 10));
  }
  const { min, gap } = cardMetrics();
  const d = libDom();
  const w = (d && d.list) ? d.list.clientWidth : 1664;
  const cols = Math.max(2, Math.floor((w + gap) / (min + gap)));
  const rows = Math.max(2, Math.floor((window.innerHeight - 150) / rowH) + 1);
  return cols * rows;
}

export function defaultChunk() {
  return computePageSize();
}

/* UP 卡与视频卡同列宽,只是每行更矮(封面 + 三行文字) */
export function upCardChunk() {
  return computePageSize(76);
}

export function curChunk() {
  const ctrl = page();
  return ctrl.chunk ? ctrl.chunk() : defaultChunk();
}

/* ---------- 渲染分发 ---------- */
export function renderPage() {
  const d = libDom();
  if (!d.list) return;
  const ctrl = page();
  (ctrl.render || renderDefaultList)(d);
}

/* 追加渲染:只把新增条目拼到列表末尾,已渲染的卡片 DOM 不动。
   滚动加载走这条——整表重建会让图片全部重载,滚着滚着整屏闪一下
   (2026-11-22 用户报障)。自定义 render 的页面仍走整表渲染。 */
export function appendPageItems() {
  const d = libDom();
  if (!d.list) return;
  const ctrl = page();
  if (typeof ctrl.render === 'function') { ctrl.render(d); return; }
  const q = renderFilterQuery();
  const pairs = visiblePairs(q);
  renderLibList(pairs, d.list, { append: true });
  updateMeta(d, q, pairs);   // 追加后统计行要跟着更新,否则一直停在旧计数
}

function matchesQuery(it, q) {
  const t = (it.title || '').toLowerCase();
  const u = (it.uploader || '-').toLowerCase();
  return t.includes(q) || u.includes(q);
}

/* ---------- 页级额外过滤(PROD-11 下载记录筛选) ----------

   页控制器可注册 itemFilter(it) => boolean,与文本过滤**叠加**(AND)。
   放在这里而不是各页自己写一遍,是为了让「过滤」与「排序」彻底分开:
   visiblePairs 只决定**留哪些**,顺序永远由 state.items 决定——
   切筛选不会把已完成列表按时间重排,列表不跳动。

   itemFilterActive() 说明该过滤**当前是否真的在收窄列表**
   (缺省:注册了 itemFilter 就算生效)。页面用它区分「筛选器开着但
   当前是『全部』」与「正在按某条件筛」——前者要走原窗口语义,
   不能把整页任务一次性全渲染出来。

   当前页没注册 itemFilter 就没有额外过滤,其它页面行为一字不变。 */
function activeItemFilter() {
  const ctrl = page();
  if (!ctrl || typeof ctrl.itemFilter !== 'function') return null;
  if (typeof ctrl.itemFilterActive === 'function') {
    return ctrl.itemFilterActive() ? ctrl.itemFilter : null;
  }
  return ctrl.itemFilter;
}

/* 有额外过滤时,命中项**已经全展示**了(见 visiblePairs 的窗口语义),
   无限滚没有东西可再推进——不推进才不会白白重建 DOM。 */
function hasActiveItemFilter() {
  return !!activeItemFilter();
}

/* 谓词出错时**放行**而不是隐藏:过滤器的 bug 不该让用户的记录凭空消失
   (宁可多显示几条,也不要静默吞掉记录)。 */
function itemFilterPasses(it, filter) {
  try { return !!filter(it); }
  catch (error) { return true; }
}

/* 当前应渲染的 (条目, 稳定业务 ID) 对。遍历 state.items 只负责维持顺序，
   选择与反查均不再依赖位置；搜索或刷新重排不会把操作转移到另一条记录。

   额外过滤(PROD-11):页控制器注册的 itemFilter 与文本过滤**叠加**(AND),
   但**绝不重排**——顺序永远由 state.items 给的那一套决定(下载页是
   「进行中置顶 + 其余按时间倒序」)。切筛选不会把已完成列表按时间重排。

   窗口语义(与既有文本过滤一致):
   - 有任何过滤条件(文本 / itemFilter)→ 命中即全展示,不按 shown 窗口截断;
     否则命中项落在原窗口之外时会被算成「没有记录」——用户明明还有
     失败/中断的记录,却看到一句空态;
   - 没有过滤条件 → 按原窗口(index < state.shown)截断。 */
export function visiblePairs(q) {
  const pairs = [];
  const filter = activeItemFilter();
  const filtering = !!q || !!filter;
  state.items.forEach((it, index) => {
    if (!filtering && !(index < state.shown)) return;
    if (q && !matchesQuery(it, q)) return;
    if (filter && !itemFilterPasses(it, filter)) return;
    pairs.push({ it, id: itemBusinessId(it) });
  });
  return pairs;
}

/* ---------- 卡片元信息行（公共件） ----------

   身份行 = vi-ident「UP 主 · 时间」+ 右侧操作组 vi-meta-actions（定位 / 关注）。
   下载记录页与其它列表页共用同一套控件，抽到这里避免两处各写一份再各自
   漂移：2026-11-22 审查发现下载页自写了一份 Finder 按钮，类名写成
   .vi-play vi-reveal（.vi-reveal 没有对应 CSS）→ 继承 .vi-play 的绝对定位，
   在「下载中/失败/取消」的任务卡上逃出元信息行、落到卡片右下角。 */
export function followChipHtml(mid, name, fallback = '该UP') {
  if (!mid) return '';
  const safeMid = escapeAttr(String(mid));
  const label = escapeAttr(name || fallback);
  return `<button class="vi-follow" type="button" data-mid="${safeMid}"`
    + ` data-name="${escapeAttr(name || '')}" aria-pressed="false"`
    + ` aria-label="关注 ${label}">关注</button>`;
}

export function identityHtml(it, mid) {
  const upName = escapeHtml(it.uploader || '-');
  const parts = [mid
    ? `<a href="https://space.bilibili.com/${escapeAttr(String(mid))}" target="_blank" rel="noopener">${upName}</a>`
    : upName];
  if (it.view_at) parts.push(escapeHtml(formatTime(it.view_at)));
  return `<span class="vi-ident">${parts.join(' · ')}</span>`;
}

/* locateHtml: 行内操作钮（如 Finder 定位），由调用方按页面语义决定是否渲染。 */
export function metaRowHtml(it, mid, locateHtml = '') {
  return `${identityHtml(it, mid)}`
    + `<span class="vi-meta-actions">${locateHtml}${followChipHtml(mid, it.uploader)}</span>`;
}

/* 统计行文案。metaText 给"总数拿不到"的页面自己定义统计口径
   (如观看历史是服务端分页,上游只回当页列表)。缺省仍是「共 N 条」;
   showCount:false 会留出一整行空白,只在确实没话可说时才用。
   整表渲染与增量追加共用这一份,否则追加后计数会停在旧值。 */
function updateMeta(d, q, pairs) {
  if (!d || !d.meta) return;
  const ctrl = page();
  if (typeof ctrl.metaText === 'function') d.meta.textContent = ctrl.metaText(q, pairs);
  else d.meta.textContent = q
    ? `共 ${state.items.length} 条 · 匹配 ${pairs.length}`
    : (ctrl.showCount === false ? '' : `共 ${state.items.length} 条`);
}

export function renderDefaultList(d = libDom()) {
  if (!d || !d.list) return;
  const q = renderFilterQuery();
  if (!state.shown) state.shown = curChunk();
  const pairs = visiblePairs(q);
  renderLibList(pairs, d.list);
  updateMeta(d, q, pairs);
  maybeFillScreen();
}

/* ---------- 无限滚 ---------- */
let _filling = false;

function infiniteMode() {
  const ctrl = page();
  const v = ctrl ? (typeof ctrl.infinite === 'function' ? ctrl.infinite() : ctrl.infinite) : 'none';
  return v || 'items';
}

export function maybeFillScreen() {
  if (_filling || getLibSearchQuery()) return;
  if (hasActiveItemFilter()) return;
  if (infiniteMode() === 'none') return;
  const sc = document.querySelector('.content');
  if (!sc || sc.scrollHeight > sc.clientHeight + 2) return;
  _filling = true;
  try {
    for (let i = 0; i < 10 && sc.scrollHeight <= sc.clientHeight + 2; i++) {
      if (!advanceDefaultChunk()) break;
    }
  } finally { _filling = false; }
}

export function maybeLoadMore() {
  if (getLibSearchQuery()) return;
  if (hasActiveItemFilter()) return;
  if (infiniteMode() === 'none') return;
  advanceDefaultChunk();
}

export function advanceDefaultChunk() {
  const ctrl = page();
  if (typeof ctrl.advanceChunk === 'function') {
    const r = ctrl.advanceChunk();
    if (r !== undefined) return r;
  }
  if (state.shown >= state.items.length) {
    if (typeof ctrl.fetchMore === 'function') ctrl.fetchMore();
    return false;
  }
  state.shown += curChunk();
  renderLibList(visiblePairs(renderFilterQuery()), libDom().list, { append: true });
  return true;
}

export function scrollToTop() {
  document.querySelector('.content').scrollTo({ top: 0, behavior: 'smooth' });
}

/* ---------- 「缓存优先 → 后台拉新 → 静默替换」 ----------
   2026-11-11 起 cachedLoad 对有更新的数据直接静默替换(勾选集不会被清掉,
   replaceItems 只丢弃新列表里没有的项),不再弹「查看最新」提示条;
   showFreshHint/applyFresh 机制已随该决策删除(2026-11-22 清理)。
   dismissFresh 保留为幂等清理:各页 deactivate 与 cachedLoad 起始时清掉
   可能残留的旧提示条 DOM,无条时是无害空操作。 */

export function dismissFresh(pageName) {
  const pg = document.querySelector(`.page[data-page="${pageName}"]`);
  const bar = pg && pg.querySelector('.fresh-hint');
  if (bar) bar.remove();
}

/* 每个 cacheKey 只有一个请求代际。新调用、换页或切换同页数据源都会取消旧请求；
   abort 与 generation 双保险，旧 response/catch/finally 均无权提交 UI。 */
const _bgInFlight = new Map();
const _bgGeneration = new Map();

export function cancelCachedLoads(pageName = null) {
  for (const [cacheKey, slot] of _bgInFlight) {
    if (pageName === null || slot.page === pageName) {
      slot.controller.abort();
      _bgInFlight.delete(cacheKey);
    }
  }
}

export async function cachedLoad(opts) {
  const { page: pageName, api: apiUrl, cacheKey, extract, apply, stillValid } = opts;
  const previous = _bgInFlight.get(cacheKey);
  if (previous) previous.controller.abort();
  const generation = (_bgGeneration.get(cacheKey) || 0) + 1;
  const controller = new AbortController();
  const slot = { page: pageName, generation, controller };
  _bgGeneration.set(cacheKey, generation);
  _bgInFlight.set(cacheKey, slot);
  dismissFresh(pageName);

  const current = () => _bgGeneration.get(cacheKey) === generation
    && !controller.signal.aborted && stillValid();
  let shown = null;
  try {
    try {
      const cached = await getJSON('/api/cache/' + cacheKey, { signal: controller.signal });
      if (current() && cached.ok && cached.data && cached.data.ok) {
        shown = extract(cached.data);
        apply(cached.data);
      }
    } catch (error) {
      if (isAbortError(error)) return;
    }

    if (shown === null && current()) {
      /* 无缓存可显示:先铺骨架占位卡(消除首屏空白数秒);页面自带加载态的
         (传了 showLoading)仍用自己的 */
      if (opts.showLoading) opts.showLoading();
      else renderListSkeleton();
    }
    const freshResponse = await getJSON(apiUrl, { signal: controller.signal });
    if (!current()) return;
    if (!freshResponse.ok) {
      if (shown === null && opts.showError) opts.showError(freshResponse.error || '加载失败');
      return;
    }

    const fresh = extract(freshResponse);
    if (shown === null) {
      if (current()) apply(freshResponse);
      return;
    }
    if (sig(fresh) !== sig(shown) && current()) {
      // 有更新就直接换,不再问「是否刷新」。
      // replaceItems 只丢弃「新列表里已经没有的」勾选,仍在的勾选会保留,
      // 所以静默替换不会把用户正在选的东西清掉(见 replaceItems 实现)。
      if (_bgGeneration.get(cacheKey) === generation && stillValid()) apply(freshResponse);
    }
  } catch (error) {
    if (!isAbortError(error) && shown === null && opts.showError && current()) {
      opts.showError(error.message || '加载失败');
    }
  } finally {
    const active = _bgInFlight.get(cacheKey);
    if (active && active.generation === generation) _bgInFlight.delete(cacheKey);
  }
}

/* ---------- 首屏骨架:无缓存数据时先铺占位卡,数据到达后被整体替换 ---------- */
export function renderListSkeleton() {
  const d = libDom();
  if (!d || !d.list) return;
  const isGrid = state.view === 'grid';
  const n = Math.max(4, Math.min(curChunk(), 24));
  d.list.className = 'lib-list' + (isGrid ? ' lib-grid' : '');
  const card = isGrid
    ? '<div class="video-item sk" aria-hidden="true"><div class="sk-thumb sk-block"></div><div class="sk-line sk-block"></div><div class="sk-line w2 sk-block"></div></div>'
    : '<div class="video-item lv sk" aria-hidden="true"><div class="sk-thumb sk-block"></div><div class="lv-body"><div class="sk-line sk-block"></div><div class="sk-line w2 sk-block"></div></div></div>';
  d.list.innerHTML = card.repeat(n);
}

/* ---------- 空态 / 加载态（唯一实现） ----------
   各页面只传文案与重试动作；class、图标和按钮结构统一在这里。
   clearSearch=true 时给「清空搜索」:站内搜索 0 结果时原来的「重试」会
   重载推荐流/订阅清单,把搜索结果冲掉——这里复用 search.js 已委托的
   data-search-exit 控件(清空输入并退出搜索态,页面自己的 exit 负责还原列表),
   不新造样式。 */
export function emptyStateHtml(message, { retry = '', retryId = '', dataLibRetry = false,
                                         clearSearch = false } = {}) {
  let attrs = '';
  if (retry) attrs += ` onclick="${retry}"`;
  if (retryId) attrs += ` data-id="${escapeAttr(retryId)}"`;
  if (dataLibRetry) attrs += ' data-lib-retry';
  let actionHtml = '';
  if (clearSearch) {
    actionHtml = '<br><button class="ghost" type="button" data-search-exit>清空搜索</button>';
  } else if (retry || dataLibRetry) {
    actionHtml = `<br><button class="ghost"${attrs}>${icon('refresh')} 重试</button>`;
  }
  return `<div class="empty">${message}${actionHtml}</div>`;
}

export function loadingStateHtml(text) {
  return `<div class="empty"><span class="spinner"></span>${escapeHtml(text)}</div>`;
}

/* ---------- 列表项渲染（标准视频卡） ---------- */
const _itemExtras = {
  isProgressCard: () => false,
  progressCard: null,
  warnHtml: () => '',
  isDownloaded: () => false,
  downloadState: () => '',
  playTaskId: () => '',
  onChecksEmpty: null,
};

export function setItemExtras(x) { Object.assign(_itemExtras, x); }
export function isUrlDownloaded(url) { return _itemExtras.isDownloaded(url); }

/* 每个容器已渲染的业务 ID:增量追加时用来判断哪些是新的。
   整表重建(innerHTML = ...)会把所有 <img> 重建,浏览器重新请求
   (loading="lazy" 的也会重新触发)→ 滚动加载时整屏闪一下
   (2026-11-22 用户报障:「滚着滚着一会儿闪一下」)。 */
const _renderedIds = new WeakMap();

export function renderLibList(pairs, container, options = {}) {
  if (pairs.length === 0) {
    const ctrl = page();
    const q = getLibSearchQuery();
    /* 空态按文案规范写「为什么空 + 下一步」。兜底话术(页面没给 emptyHint
       时用)也必须带下一步:空态分支默认挂 data-lib-retry 的「重试」,
       但 emptyRetry:false 的页面没有按钮——所以兜底话术不能把话说死在
       「点某枚按钮」上,得给一个按钮在不在都成立的下一步(刷新重试)。
       只写「暂无内容」等于把用户丢在一句状态描述上。
       搜索态的 0 结果仍是「没有匹配结果」,语义归搜索,不归本页。 */
    const hint = ctrl.emptyHint ? ctrl.emptyHint(q)
      : (q ? '没有匹配结果（试试其他关键词）'
        : '这里还没有内容。可能是 B 站限流或账号无数据，可以刷新页面重试');
    if (isSearchMode(state.mode)) {
      /* 站内搜索 0 结果:原「重试」调的是页面 retry(首页会重载推荐流),
         点一下就把搜索结果冲掉了。给「清空搜索」退出搜索并让页面 exit
         还原列表;按钮复用 search.js 的 data-search-exit 委托。 */
      container.innerHTML = emptyStateHtml(hint, { clearSearch: true });
    } else if (ctrl.emptyRetry === false) {
      container.innerHTML = emptyStateHtml(hint);
    } else {
      container.innerHTML = emptyStateHtml(hint, { dataLibRetry: true });
    }
    // 空态分支没有可勾选 DOM,不会经过末尾的 updateLibCount;在这里补一次,
    // 保证换页/清空后操作条与计数总是和 state.checked 对齐。
    updateLibCount();
    return;
  }
  const isGrid = state.view === 'grid';
  container.className = 'lib-list' + (isGrid ? ' lib-grid' : '');
  const seen = _renderedIds.get(container);
  const fresh = (options.append && seen)
    ? pairs.filter((pair) => !seen.has(String(pair.id)))
    : pairs;
  const html = fresh.map(({ it, id }) => {
    const libId = String(id);
    const checked = state.checked.has(libId);
    const checkedAttr = checked ? 'checked' : '';
    const checkedCls = checked ? ' checked' : '';
    const itemLabel = escapeAttr(it.title || '未命名视频');
    const checkHtml = `<label class="vi-check-hit"><input type="checkbox" data-libid="${escapeAttr(libId)}" ${checkedAttr} aria-label="选择：${itemLabel}" onchange="toggleLibCheck(this.dataset.libid, this.checked)" class="vi-check"></label>`;
    if (_itemExtras.isProgressCard(it)) {
      return _itemExtras.progressCard(it, isGrid, checkHtml, checkedCls);
    }
    // 下载状态标记:已下载 / 下载中。两种视图都挂封面右上角,与合集卡的「追更中」
    // 共用同一枚角标(.uc-badge)——标题后不再放任何衍生胶囊(2026-11-17 用户定稿:
    // 视频标题后不放胶囊,状态信息一律上封面或元信息行)。
    const dlState = state.mode !== 'downloads' ? _itemExtras.downloadState(it.url) : '';
    const coverBadgeHtml = dlState === 'done'
      ? `<span class="uc-badge ok">${icon('check')}已下载</span>`
      : (dlState === 'active' ? '<span class="uc-badge dl">下载中</span>' : '');
    const pct = it.watched_pct || 0;
    // 观看进度条压在封面底边(2026-11-18 用户要求,不再挂卡片正文底部)
    const showProgress = it.duration && pct > 0 && pct < 100;
    const watchbar = showProgress
      ? `<div class="vi-watchbar" role="progressbar" aria-label="观看进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.min(pct, 100)}"><i style="width:${Math.min(pct, 100)}%"></i></div>`
      : '';
    const uploaderMid = safeDecimalId(it.uploader_mid);
    // 播放/点赞搬到封面左下角,和右下角的时长胶囊同一种视觉语言(半透明小胶囊):
    // 视频卡上「关于这个视频的数字」集中在一块,标题下面只留身份与关注。
    const statParts = [];
    if (it.stat_view) statParts.push(`<span class="vi-stat v-view">${icon('play')} ${escapeHtml(it.stat_view)}</span>`);
    if (it.stat_like) statParts.push(`<span class="vi-stat v-like">${icon('like')} ${escapeHtml(it.stat_like)}</span>`);
    const coverStats = statParts.length
      ? `<div class="thumb-stats">${statParts.join('')}</div>` : '';
    // 关注状态:按钮先渲染成未知态,follow.js 批量查完再落成「关注 / 已关注」。
    // 模板在 followChipHtml（公共件）里,下载记录页复用同一份。
    const taskArg = escapeAttr(JSON.stringify(String(it.task_id ?? '')));
    // 「在 Finder 中显示」:下载记录专属操作,放元信息行与关注胶囊同排
    // (2026-11-19 用户要求,找一处网格/列表两态都放得下的位置——封面动作柱
    // 在列表 150px 小封面上放三件套会被裁掉一半)。文件夹图标与播放三角
    // 区分开,不抢「谁播谁定位」的语义。
    const locateHtml = (state.mode === 'downloads' && it.task_id)
      ? `<button class="vi-locate" type="button" title="在 Finder 中显示该视频" aria-label="在 Finder 中显示：${itemLabel}" onclick="event.stopPropagation();revealTask(${taskArg})">${icon('folder')}</button>` : '';
    const metaHtml = metaRowHtml(it, uploaderMid, locateHtml);
    const targetUrl = safeHttpUrl(it.url);
    // 已下载的条目:标题带 data-play-task,点一下就地播放(见 player.js);
    // 没下载过的仍是普通 B 站链接,不拦截、不改语义。
    const playTaskId = _itemExtras.playTaskId ? String(_itemExtras.playTaskId(it.url) || '') : '';
    // 播放按钮的公共数据:标题/UP/时长给播放器头部,url 给「到 B 站」按钮。
    const playData = ` data-play-title="${itemLabel}"`
      + ` data-play-up="${escapeAttr(it.uploader || '')}"`
      + ` data-play-duration="${escapeAttr(String(it.duration || 0))}"`
      + (targetUrl ? ` data-play-url="${escapeAttr(targetUrl)}"` : '');
    const playAttrs = playTaskId
      ? ` data-play-task="${escapeAttr(playTaskId)}"${playData} title="点击本地播放"`
      : ` title="${itemLabel}"`;
    // 播放入口:右下角,压在时长胶囊上方。放正中会挡封面本身(用户明确嫌这个)。
    const playSource = playTaskId
      ? ` data-play-task="${escapeAttr(playTaskId)}"`
      : (targetUrl ? ` data-play-online="${escapeAttr(targetUrl)}"` : '');
    const mainPlay = playSource
      ? `<button class="vi-play-main"${playSource}${playData} aria-label="播放:${itemLabel}" title="${playTaskId ? '播放本地视频' : '在线播放'}">${icon('play')}</button>`
      : '';
    const titleHtml = targetUrl
      ? `<a href="${escapeAttr(targetUrl)}" target="_blank" rel="noopener"${playAttrs}>${escapeHtml(it.title)}</a>`
      : escapeHtml(it.title);
    const durHtml = it.duration ? `<span class="thumb-dur">${escapeHtml(formatDuration(it.duration))}</span>` : '';
    const thumbnail = safeHttpUrl(it.thumbnail, { httpsOnly: true });
    const thumbCls = 'thumb-wrap';
    const warnHtml = _itemExtras.warnHtml(it);
    if (!isGrid) {
      return `
      <div class="video-item lv${checkedCls}">
        <div class="${thumbCls}">
          ${checkHtml}
          <img src="${escapeAttr(thumbnail)}" alt="" onerror="this.style.visibility='hidden'" loading="lazy">
          <div class="thumb-bottom">
            ${coverStats}
            <div class="thumb-actions">
              ${mainPlay}
              <div class="thumb-row">${durHtml}</div>
            </div>
          </div>
          ${watchbar}
          ${coverBadgeHtml}
        </div>
        <div class="lv-body">
          <div class="vi-title" title="${itemLabel}">${titleHtml}</div>
          <div class="vi-meta">${metaHtml}</div>
          ${warnHtml}
        </div>
      </div>`;
    }
    return `
    <div class="video-item${checkedCls}">
      <div class="${thumbCls}">
        ${checkHtml}
        <img src="${escapeAttr(thumbnail)}" alt="" onerror="this.style.visibility='hidden'" loading="lazy">
        <div class="thumb-bottom">
          ${coverStats}
          <div class="thumb-actions">
            ${mainPlay}
            <div class="thumb-row">${durHtml}</div>
          </div>
        </div>
        ${watchbar}
        ${coverBadgeHtml}
      </div>
      <div class="vi-title" title="${itemLabel}">${titleHtml}</div>
      <div class="vi-meta">${metaHtml}</div>
      ${warnHtml}
    </div>`;
  }).join('');
  if (options.append && seen && seen.size) {
    // 增量:只往末尾追加,已渲染的卡片 DOM 完全不动(图片不重载 → 不闪)
    container.insertAdjacentHTML('beforeend', html);
  } else {
    container.innerHTML = html;
    if (seen) seen.clear();
  }
  const rendered = seen || new Set();
  fresh.forEach((pair) => rendered.add(String(pair.id)));
  _renderedIds.set(container, rendered);
  updateLibCount();
  // 卡片渲染完再批量落关注状态:一次请求覆盖这一页所有 UP 主
  refreshFollowChips();
  // 顺手预热首屏几张卡的在线档位,让「点播放」时不必等解析
  warmVisibleCovers();
}

/* ---------- 合集/收藏夹卡片（唯一实现） ----------
   seasons.js 与 fav.js 只传业务差异（进入函数、角标、自动下载控件），
   封面结构、计数、标题行与键盘操作统一在这里，避免两份实现再次漂移。 */
/* 收藏夹/合集卡封面媒体区(2026-11-18 用户要求):有夹内最新收藏视频的封面
   就拼图——>=9 张 3x3、4-8 张 2x2、1-3 张单图;没有再回落单封面,
   两者皆无返回空串,卡片落到「暂无封面」占位。fav.js 拼图数据到货后就地
   补封面时也复用这里,避免两份实现漂移。 */
export function collectionCoverMedia(cover, covers = []) {
  const list = (Array.isArray(covers) ? covers : [])
    .map((value) => safeHttpUrl(value, { httpsOnly: true })).filter(Boolean);
  const gram = (cls, n) => `<div class="fc-gram ${cls}" aria-hidden="true">`
    + list.slice(0, n).map((value) =>
      `<img src="${escapeAttr(value)}" alt="" loading="lazy"`
      + ` onerror="this.style.visibility='hidden'">`).join('')
    + `</div>`;
  if (list.length >= 9) return gram('gram9', 9);
  if (list.length >= 4) return gram('gram4', 4);
  const safeCover = safeHttpUrl(list[0] || cover, { httpsOnly: true });
  return safeCover
    ? `<img src="${escapeAttr(safeCover)}" alt="" onerror="this.hidden=true" loading="lazy">`
    : '';
}

export function collectionCard({ id, title, count, cover = '', badge = '', covers = [],
                                 onEnter = 'seasonEnter', autoHtml = '',
                                 upName = '', upMid = 0, latestLabel = '' }) {
  const itemCount = nonNegativeInt(count);
  const image = collectionCoverMedia(cover, covers);
  // 元信息行(2026-11-17 用户要求,做成视频卡式):UP 名 · 更新时间 · 关注胶囊。
  // 关注按钮复用视频卡的 .vi-follow:follow.js 在 document 上委托接管状态与
  // 点击,渲染后 refreshFollowChips() 批量落「关注/已关注」。
  const followChip = followChipHtml(upMid, upName);
  // UP 名与视频卡 .vi-ident 同构:space 主页链接,新标签打开
  const upHtml = upName
    ? (upMid
        ? `<a class="fc-up" href="https://space.bilibili.com/${escapeAttr(String(upMid))}" target="_blank" rel="noopener">${escapeHtml(upName)}</a>`
        : `<span class="fc-up">${escapeHtml(upName)}</span>`)
    : '';
  const ident = [upHtml,
                 latestLabel ? `<span class="fc-latest">${escapeHtml(latestLabel)}</span>` : '']
    .filter(Boolean).join(' · ');
  const metaHtml = (ident || followChip)
    ? `<div class="fc-meta"><span class="fc-ident">${ident}</span>${followChip}</div>`
    : '';
  // 档位沙发压在封面左下角(2026-11-17 用户要求,与 UP 卡同一位置、同一套暗底
  // 配色);「n 个视频」角标留在右下角,沙发给右侧留白避让。
  // 卡片点击守卫:档位行自己 stopPropagation;元信息行和关注按钮不拦——
  // 关注按钮的点击必须冒泡到 document(follow.js 委托),所以按目标在卡片层放行。
  return `
  <div class="fav-card" role="button" tabindex="0" onclick="event.target.closest('.uc-auto-row,.fc-meta,.vi-follow')||${onEnter}(this.dataset.id)" onkeydown="if(event.target!==this)return;if(event.key==='Enter'||event.key===' '){event.preventDefault();${onEnter}(this.dataset.id)}" data-id="${escapeAttr(String(id ?? ''))}">
    <div class="fc-cover">
      <span class="fc-placeholder" aria-hidden="true">${icon('bilibili')}<span>暂无封面</span></span>
      ${image}
      ${badge}
      <span class="fc-count">${itemCount} 个视频</span>
      <div class="uc-actions">${autoHtml}</div>
    </div>
    <div class="fc-head">
      <div class="fc-title" title="${escapeAttr(title || '')}">${escapeHtml(title || '(未命名)')}</div>
      ${metaHtml}
    </div>
  </div>`;
}

export function collectionRow({ id, title, count, badge = '', onEnter = 'seasonEnter',
                                autoHtml = '', iconName = 'layers',
                                upName = '', latestLabel = '' }) {
  const itemCount = nonNegativeInt(count);
  const info = [upName ? escapeHtml(upName) : '',
                latestLabel ? escapeHtml(latestLabel) : '']
    .filter(Boolean).join(' · ');
  return `
    <div class="fav-folder" role="button" tabindex="0" onclick="${onEnter}(this.dataset.id)" onkeydown="if(event.target!==this)return;if(event.key==='Enter'||event.key===' '){event.preventDefault();${onEnter}(this.dataset.id)}" data-id="${escapeAttr(String(id ?? ''))}">
      <div class="fav-icon">${icon(iconName)}</div>
      <div class="fav-main">
        <div class="fav-name">${escapeHtml(title || '(未命名)')}${badge}</div>
        <div class="fav-count">${info ? `${info} · ` : ''}${itemCount} 个视频</div>
      </div>
      ${autoHtml}
      <span class="fav-arrow">${icon('chevron')}</span>
    </div>`;
}

/* ---------- 列表/网格视图切换 ---------- */
export function updateLibViewBtn() {
  document.querySelectorAll('.view-btn').forEach(btn => {
    const label = state.view === 'grid' ? '切换为列表视图' : '切换为网格视图';
    btn.innerHTML = state.view === 'grid' ? icon('list') : icon('grid');
    btn.title = label;
    btn.setAttribute('aria-label', label);
  });
}

export function toggleLibView() {
  state.view = state.view === 'list' ? 'grid' : 'list';
  localStorage.setItem('bd_lib_view', state.view);
  updateLibViewBtn();
  state.shown = 0;
  const ctrl = page();
  if (ctrl.onViewToggle) ctrl.onViewToggle();
  renderPage();
}

/* ---------- 搜索过滤 ---------- */
export function getLibSearchQuery() {
  // 搜索框已收进顶栏(全站唯一),过滤词就是它的当前值。
  const el = document.getElementById('tb-search');
  return el ? el.value.trim().toLowerCase() : '';
}

/* 渲染用的有效过滤词:当前页处于站内搜索态时返回 ''——结果由 B 站匹配
   (自带纠错/模糊,搜「傅立叶」返回「傅里叶」),不得再用原文 includes
   筛一遍,否则纠错结果全部落空(2026-11-17 首页 18 条命中被筛成 0)。
   非搜索页(下载记录/观看历史等)过滤行为不变;搜索态的翻页抑制
   (maybeFillScreen/maybeLoadMore)仍读原文,继续拦住推荐流补页。 */
export function renderFilterQuery() {
  const q = getLibSearchQuery();
  if (!q) return '';
  const pg = document.querySelector('.page.active');
  if (pg && isSearchMode(pg.dataset.page)) return '';
  return q;
}

/* 搜索防抖:每个按键都全量重渲染,大列表连续输入会卡;静默 250ms 后只渲染一次。
   与站内搜索(search.js)的防抖同一档;视图切换要即时反馈,走 renderPage() 不走这里。 */
let _filterTimer = null;
export function applyLibFilter() {
  // 有搜索目标的页面(home/subs)由 search.js 自动搜索,跳过本地过滤。
  // 先撤销已排队的重绘再让位:内联 oninput 触发时搜索态可能刚置位,
  // 旧定时器若还挂着,会按原文把列表闪成一次空态。
  clearTimeout(_filterTimer);
  if (window._bdSearchActive) return;
  _filterTimer = setTimeout(renderPage, 250);
}

/* 搜索栏清除按钮:输入有内容时显示 ×,点击清空并触发过滤/退出搜索 */
document.addEventListener('input', (event) => {
  const input = event.target.closest?.('.lib-search');
  if (!input) return;
  const wrap = input.closest('.search-wrap');
  if (!wrap) return;
  const clear = wrap.querySelector('.search-clear');
  if (clear) clear.hidden = !input.value;
});

/* ---------- 勾选与批量操作 ---------- */
function findVisibleCheckbox(libId) {
  return [...document.querySelectorAll('.page.active input[data-libid]')]
    .find((input) => String(input.dataset.libid || '') === libId) || null;
}

export function toggleLibCheck(libId, checked) {
  const id = String(libId || '');
  const next = !!checked && state.itemById.has(id);
  if (next) state.checked.add(id); else state.checked.delete(id);
  const cb = findVisibleCheckbox(id);
  if (cb) cb.checked = next;
  const item = cb ? cb.closest('.video-item') : null;
  if (item) item.classList.toggle('checked', next);
  updateLibCount();
}

document.addEventListener('click', (e) => {
  // 勾选热区本身就是 label,原生就会切换 checkbox 并触发它的 onchange;
  // 这里再翻一次会把结果抵消掉(点一下等于没点),所以先让开。
  // 封面上的播放/定位按钮同样在 thumb-wrap 里:点它们不能顺手把卡片勾上。
  if (e.target.closest('.vi-check-hit, .vi-play-main, .vi-play, .vi-follow')) return;
  const thumb = e.target.closest('.video-item .thumb-wrap');
  if (!thumb) return;
  const cb = thumb.closest('.video-item').querySelector('input.vi-check');
  if (!cb) return;
  cb.checked = !cb.checked;
  toggleLibCheck(cb.dataset.libid, cb.checked);
});

/* 搜索栏清除按钮:点击 × 清空输入并触发过滤/退出搜索 */
document.addEventListener('click', (event) => {
  const clear = event.target.closest?.('.search-clear');
  if (!clear) return;
  const wrap = clear.closest('.search-wrap');
  const input = wrap?.querySelector('.lib-search');
  if (input) {
    input.value = '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.focus();
  }
  clear.hidden = true;
});

document.addEventListener('click', (e) => {
  const b = e.target.closest('[data-lib-retry]');
  if (!b) return;
  const ctrl = page();
  if (ctrl && ctrl.retry) ctrl.retry();
});

export function libToggleAll(checked) {
  document.querySelectorAll('.page.active .video-item').forEach(item => {
    const cb = item.querySelector('input.vi-check');
    if (!cb) return;
    const id = String(cb.dataset.libid || '');
    cb.checked = checked;
    item.classList.toggle('checked', checked);
    if (checked) state.checked.add(id); else state.checked.delete(id);
  });
  updateLibCount();
}

export function updateLibCount() {
  const n = document.querySelectorAll('.page.active input[data-libid]:checked').length;
  document.querySelectorAll('.lib-count').forEach(el => { el.textContent = n; });
  if (n === 0 && _itemExtras.onChecksEmpty) _itemExtras.onChecksEmpty();
  updateActionBar();
}

export function updateActionBar() {
  const bar = document.getElementById('lib-action-bar');
  const ctrl = page();
  const onLibPage = !!ctrl
    && (ctrl.actionBarVisible ? ctrl.actionBarVisible() : true)
    && !!document.querySelector(`.page.active[data-page="${state.mode}"]`);
  /* 勾选口径 = state.checked(唯一事实源)∩ 当前 DOM。goPage 清空后,目标页
     残留的旧卡片可能还带着 checked 属性(幽灵勾选),纯 DOM 计数会把操作条
     错误地留在屏上——勾选态/操作条/计数三态不同步(2026-11-11 复现)的根因之一。 */
  const n = [...document.querySelectorAll('.page.active input[data-libid]:checked')]
    .filter((cb) => state.checked.has(String(cb.dataset.libid || ''))).length;
  const visible = !!onLibPage && n > 0;
  bar.classList.toggle('show', visible);
  document.body.classList.toggle('action-bar-open', visible);
  const isDelete = ctrl && ctrl.actionBar === 'delete';
  const show = (id, on) => {
    const el = document.getElementById(id);
    if (el) el.style.display = on ? '' : 'none';
  };
  show('ab-quality', !isDelete);
  show('ab-download-btn', !isDelete);
  show('ab-del-rec', isDelete);
  show('ab-del-file', isDelete);
  /* 「重新下载选中」(PROD-10)只在下载页的删除式操作条里出现;换到别的
     页面时这里必须显式收起,否则它在收藏/合集的选择条里继续可见。 */
  show('ab-redownload-btn', isDelete);
  /* 本页专属控件(重新下载的启用态与数量)交给页控制器同步,lib.js
     不关心「哪些已选条目可重下」这类业务谓词。 */
  if (ctrl && typeof ctrl.actionBarSync === 'function') ctrl.actionBarSync();
}

/* ---------- 批量操作条的档位沙发 ---------- */
/* 复用自动下载档位字典 AUTO_QUALITY_SEGMENTS(与后端 up_list.QUALITY_CHOICES 绑定、
   测试锁定两侧),只滤掉「不自动下载」——批量下载是明确动作,没有不下载语义。
   所选档位存在容器 data-value 上,libDownload 从这里读;默认选中首段「最高」。 */
function renderAbQuality() {
  const host = document.getElementById('ab-quality');
  if (!host) return;
  const cur = host.dataset.value || '';
  host.innerHTML = AUTO_QUALITY_SEGMENTS
    .filter(([v]) => v !== '__off')
    .map(([v, text]) => `<button type="button" class="ab-q-seg${v === cur ? ' on' : ''}" data-q="${v}" aria-pressed="${v === cur ? 'true' : 'false'}">${text}</button>`)
    .join('');
}

/* 点选切换:document 级事件委托,与 data-lib-retry 同一套模式 */
document.addEventListener('click', (e) => {
  const seg = e.target.closest('#ab-quality .ab-q-seg');
  if (!seg) return;
  const host = seg.parentElement;
  host.dataset.value = seg.dataset.q || '';
  host.querySelectorAll('.ab-q-seg').forEach((s) => {
    const on = s === seg;
    s.classList.toggle('on', on);
    s.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
});

renderAbQuality();

/* ---------- 批量提交的自动分批(PROD-09) ----------

   后端单次批量请求的上限仍是 MAX_PLAYLIST_ITEMS(100 项;parsing.py 与
   /api/batch/* 的硬边界,**不动**)。「超过 100 项」不再让用户回去重新分批:
   一次用户操作在这里切成若干批、顺序提交,批间显示「第 i / n 批」。
   新建下载抽屉(newdl.js)与列表页批量条(pages/downloads.js)共用这一份——
   两处各抄一份,「重试哪一批」「失败怎么汇总」必然漂移。

   三个不变量:
   1. parse_busy(TECH-06 的解析并发闸排队超时,HTTP 429 + code=parse_busy)
      是「现在排不上队」,不是「这一批坏了」:读 Retry-After 退避后**重试
      同一批**,不把它计成「第 M 批失败」。重试次数(3 次)与累计等待
      (60 秒)都有上限,耗尽才计入失败。
   2. 某批失败默认停在那里并汇总「已提交几批、第几批失败、为什么」,
      不为「凑完」继续往下打——风控/容量已经出手时继续只会更糟。
   3. 提交前用 /api/tasks 做容量预检,装不下就在**开始前**说清楚,
      而不是提交到一半才失败。 */

/* 镜像后端硬边界(后端没有接口暴露这两个数,只能镜像 + 自纠正):
   - BATCH_CHUNK_SIZE ← parsing.MAX_PLAYLIST_ITEMS;
   - TASK_QUEUE_LIMIT / TASK_HISTORY_LIMIT ← taskstore.MAX_PENDING_TASKS /
     MAX_TOTAL_TASKS。
   tests/test_batch_chunking.py 会断言两侧相等:后端改了常量而这里没跟,
   测试会红,不会让镜像长期悄悄骗人。另外服务端每次容量拒绝都会在 409 里
   带回 capacity/limit/current,noteTaskCapacityError 用真实值覆盖镜像。 */
export const BATCH_CHUNK_SIZE = 100;
export const BATCH_RETRY_MAX = 3;
export const BATCH_RETRY_FALLBACK_MS = 5000;      // 没带 Retry-After 时的退避基数
export const BATCH_RETRY_WAIT_MAX_MS = 30000;     // 单次等待上限
export const BATCH_RETRY_TOTAL_WAIT_MS = 60000;   // 一批累计等待上限
export const TASK_QUEUE_LIMIT = 500;
export const TASK_HISTORY_LIMIT = 10000;

let _taskCapacityLimits = { pending: TASK_QUEUE_LIMIT, total: TASK_HISTORY_LIMIT };

/* 当前生效的容量上限(镜像值,被服务端的真实值纠正过就取真实值)。 */
export function batchCapacityLimits() {
  return { pending: _taskCapacityLimits.pending, total: _taskCapacityLimits.total };
}

/* 服务端容量拒绝(409 task_capacity_exceeded)自带 capacity/limit/current,
   比镜像值权威:收到就更新,后续预检用真实上限。 */
export function noteTaskCapacityError(error) {
  const payload = error && error.payload;
  if (!payload || typeof payload !== 'object') return;
  if (payload.code !== 'task_capacity_exceeded') return;
  const limit = Number(payload.limit);
  if (!Number.isFinite(limit) || limit <= 0) return;
  if (payload.capacity === 'pending') _taskCapacityLimits.pending = limit;
  else if (payload.capacity === 'total') _taskCapacityLimits.total = limit;
}

/* 按 size 切片,保持原顺序(批内顺序就是用户看到的顺序)。 */
export function batchChunks(items, size = BATCH_CHUNK_SIZE) {
  const list = Array.isArray(items) ? items : [];
  const step = Number.isFinite(size) && size > 0 ? Math.floor(size) : BATCH_CHUNK_SIZE;
  const chunks = [];
  for (let i = 0; i < list.length; i += step) chunks.push(list.slice(i, i + step));
  return chunks;
}

/* parse_busy:HTTP 429 + code=parse_busy(见 app.api_errors)。两个来源都认:
   HttpError 把响应体 code 拆到 error.code,兜底再看 payload.code。 */
export function batchIsParseBusy(error) {
  if (!error) return false;
  if (error.code === 'parse_busy') return true;
  const payload = error.payload;
  return !!payload && typeof payload === 'object' && payload.code === 'parse_busy';
}

/* too_many_items:后端「这一批/这个链接超过 100 项」的明确拒绝。 */
export function batchIsTooMany(error) {
  if (!error) return false;
  if (error.code === 'too_many_items') return true;
  const payload = error.payload;
  return !!payload && typeof payload === 'object' && payload.code === 'too_many_items';
}

/* 退避时长:Retry-After 是**响应头**(net.js 已读进 HttpError.retryAfter,
   秒数字符串;parse_busy 的 JSON body 里没有这个字段),按 2^attempt 放大,
   单次封顶 30 秒;没有头(或 HTTP-date 形态解析不成数字)就按 5 秒起步。 */
export function batchRetryDelayMs(error, attempt = 0, fallbackMs = BATCH_RETRY_FALLBACK_MS) {
  const raw = error && error.retryAfter != null ? Number(error.retryAfter) : NaN;
  const base = Number.isFinite(raw) && raw > 0 ? raw * 1000 : fallbackMs;
  const grown = base * (2 ** Math.max(0, attempt));
  return Math.min(BATCH_RETRY_WAIT_MAX_MS, Math.max(0, Math.round(grown)));
}

function defaultBatchSleep(ms) {
  return new Promise((resolve) => { setTimeout(resolve, Math.max(0, ms)); });
}

/* 一次请求的 parse_busy 退避重试。只吃这一种错误:
   风控(upstream_rate_limited)、容量、参数错都原样抛给调用方。 */
export async function requestWithParseBusyRetry(action, options = {}) {
  const {
    sleep = defaultBatchSleep,
    maxRetries = BATCH_RETRY_MAX,
    totalWaitCapMs = BATCH_RETRY_TOTAL_WAIT_MS,
    onRetry = null,
  } = options;
  let waited = 0;
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await action(attempt);
    } catch (error) {
      if (!batchIsParseBusy(error) || attempt >= maxRetries) throw error;
      const delay = batchRetryDelayMs(error, attempt);
      if (waited + delay > totalWaitCapMs) throw error;
      waited += delay;
      if (onRetry) onRetry(delay, attempt + 1);
      await sleep(delay);
    }
  }
}

/* 进度文案的唯一出口:「第 i / n 批」。 */
export function batchProgressText(index, count) {
  return `第 ${index} / ${count} 批`;
}

/* 失败原因:容量拒绝用服务端带回的真实数字说清,其余用服务端文案。 */
export function batchErrorText(error) {
  const payload = error && error.payload;
  if (payload && payload.code === 'task_capacity_exceeded') {
    const label = payload.capacity === 'pending' ? '等待队列' : '任务记录';
    return `${label}装不下（上限 ${payload.limit} 条，已有 ${payload.current} 条，`
      + `本批 ${payload.requested} 条）`;
  }
  const message = error && error.message ? String(error.message) : '';
  return message || '请求失败';
}

/* 单个链接解析出超过 100 项:后端 resolve_playlist 的 playlistend 就卡在
   101、也没有翻页/偏移参数,前端无法把一个链接切成两半——只能给一条
   **能走通**的出路。label 是出问题的链接(多行粘贴时指出是哪一条)。 */
export function batchParseOverflowText(label = '') {
  const which = label ? `链接「${label}」` : '这个链接';
  return `${which}一次解析出超过 100 项，单个链接无法自动分批：`
    + '请把要下的视频逐条复制、分行粘贴（每行一条），多行会自动按每 100 条分批。';
}

/* 成功文案。分多批时把批数说出来,用户知道刚才点了 250 项 = 3 批。
   count:实际入队条数(后端会把「同一视频同一档位正在下载」的重复项跳过并
   不计进 task_ids,用提交条数会虚报),缺省退回提交条数。
   「（跳过 N 个已下载）」由各入口自己拼(两个入口的过滤谓词与计数不同)。 */
export function batchSuccessText(summary, count = null) {
  const sent = Number(summary && summary.submittedCount) || 0;
  const added = count == null ? sent : Math.max(0, Number(count) || 0);
  const batches = Number(summary && summary.submittedBatches) || 0;
  return `已加入 ${added} 个下载任务${batches > 1 ? `（分 ${batches} 批提交）` : ''}`;
}

/* 失败汇总:已提交几批、第几批失败、为什么、还剩几批没提交。
   一批都没提交时不编「已提交 0 批」的废话;整次操作只有一批时也不加
   「第 1 / 1 批」——那种前缀对用户没有信息量(一条链接解析失败也走这里)。
   reasonOverride:调用方知道更具体的原因时(例如「某条链接自己就超 100 项」)
   用它替换错误原文,批数信息仍然保留。 */
export function batchFailureText(summary, reasonOverride = '') {
  const info = summary || {};
  const batchCount = Number(info.batchCount) || 0;
  const done = Number(info.submittedBatches) || 0;
  const failed = Math.max(0, Number(info.failedIndex) || 0) + 1;
  const reason = reasonOverride || batchErrorText(info.error);
  const head = batchCount <= 1 ? reason : `第 ${failed} / ${batchCount} 批失败：${reason}`;
  if (done <= 0) return head;
  const rest = Math.max(0, batchCount - done);
  return `已提交 ${done} / ${batchCount} 批（${Number(info.submittedCount) || 0} 项）；`
    + `${head}；其余 ${rest} 批未提交`;
}

/* 容量预检的判定(纯函数):tasks 是 /api/tasks 的快照。装不下就返回
   一句能照着做的说明,装得下返回空串。两道口子对齐
   taskstore.create_tasks_if_absent:总记录数封顶 + 等待队列(queued)封顶。
   这是**保守**估计:后端还会跳过「同一视频同一档位正在下载」的重复项,
   预检按全量算——宁可早说一句,也不要提交到一半才 409。 */
export function batchCapacityNotice(tasks, count, limits = _taskCapacityLimits) {
  const list = Array.isArray(tasks) ? tasks : [];
  const add = Math.max(0, Number(count) || 0);
  if (!add) return '';
  const queueLimit = Number(limits && limits.pending) || TASK_QUEUE_LIMIT;
  const historyLimit = Number(limits && limits.total) || TASK_HISTORY_LIMIT;
  if (list.length + add > historyLimit) {
    return `任务记录放不下：上限 ${historyLimit} 条，已有 ${list.length} 条，本次 ${add} 条。`
      + '请先在下载页清除已结束的记录，再回来提交。';
  }
  const queued = list.filter(task => task && task.status === 'queued').length;
  if (queued + add > queueLimit) {
    return `等待队列放不下：上限 ${queueLimit} 条，已排队 ${queued} 条，本次 ${add} 条。`
      + '请等队列消化一些，或少选一些再提交。';
  }
  return '';
}

/* 提交前预检:只打本地 /api/tasks(零上游请求)。
   读不到任务表就**跳过**预检——一次读失败不该挡住用户本来能做的下载;
   真正装不下时后端仍会 409,那条路径有 batchFailureText 兜底。 */
export async function batchPreflight(count, options = {}) {
  const { fetchTasks = () => getJSON('/api/tasks'), limits = _taskCapacityLimits } = options;
  let tasks = null;
  try {
    const response = await fetchTasks();
    tasks = response && Array.isArray(response.tasks) ? response.tasks : null;
  } catch (error) {
    tasks = null;
  }
  if (!tasks) return { ok: true, skipped: true, notice: '' };
  const notice = batchCapacityNotice(tasks, count, limits);
  return { ok: !notice, skipped: false, notice };
}

/* 顺序分批提交。options:
     submit(chunk, meta)  提交一批,返回该批结果(下载=接口响应,解析=解析响应)
     onProgress(meta)     每批开始前(用于「第 i / n 批」)
     onBatch(results, meta) 一批成功后收到**结果数组**(默认 1 项;拆分溢出后可能多项)
     splitOnOverflow      true 时,一批因 too_many_items 被拒且批内不止 1 项,
                          就拆半重试(多链接粘贴里某个合集自身超 100 条的形状)
   summary.ok 为 true 表示全部提交完;否则 failedIndex 是 0 基的失败批序号,
   已成功的批不会被回滚(任务已经入队,如实汇报比假装没发生诚实)。 */
export async function submitBatched(items, options = {}) {
  const {
    submit,
    onProgress = null,
    onBatch = null,
    splitOnOverflow = false,
    size = BATCH_CHUNK_SIZE,
    sleep = defaultBatchSleep,
    maxRetries = BATCH_RETRY_MAX,
  } = options;
  const list = Array.isArray(items) ? items : [];
  const chunks = batchChunks(list, size);
  const summary = {
    ok: false,
    total: list.length,
    batchCount: chunks.length,
    submittedBatches: 0,
    submittedCount: 0,
    failedIndex: -1,
    error: null,
    retries: 0,
  };
  if (!chunks.length) {
    summary.ok = true;
    return summary;
  }

  const retryOptions = {
    sleep,
    maxRetries,
    onRetry: () => { summary.retries += 1; },
  };

  /* 一批内部可能因为溢出被拆成多次请求:结果按顺序收集,对外仍是「一批」。 */
  const runChunk = async (chunk, meta) => {
    try {
      return [await requestWithParseBusyRetry(() => submit(chunk, meta), retryOptions)];
    } catch (error) {
      if (splitOnOverflow && chunk.length > 1 && batchIsTooMany(error)) {
        const mid = Math.ceil(chunk.length / 2);
        const left = await runChunk(chunk.slice(0, mid), meta);
        const right = await runChunk(chunk.slice(mid), meta);
        return [...left, ...right];
      }
      throw error;
    }
  };

  for (let index = 0; index < chunks.length; index += 1) {
    const chunk = chunks[index];
    const meta = { index: index + 1, count: chunks.length, size: chunk.length };
    if (onProgress) onProgress(meta);
    let results;
    try {
      results = await runChunk(chunk, meta);
    } catch (error) {
      summary.error = error;
      summary.failedIndex = index;
      noteTaskCapacityError(error);
      return summary;   // 默认停止:不在风控/容量下继续打
    }
    summary.submittedBatches = index + 1;
    summary.submittedCount += chunk.length;
    if (onBatch) onBatch(results, meta);
  }
  summary.ok = true;
  return summary;
}

