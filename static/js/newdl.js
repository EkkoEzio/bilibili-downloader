/* 新建下载抽屉：单视频/批量自动判断、多 P 选择清晰度、批量勾选下载。 */
import { postJSON, isAbortError } from './net.js';
import { escapeHtml, escapeAttr, formatDuration, pageFromUrl,
         safeHttpUrl, nonNegativeInt } from './util.js';
import { goPage, isUrlDownloaded, itemBusinessId, submitBatched, batchPreflight,
         batchIsTooMany, batchParseOverflowText, batchSuccessText, batchFailureText,
         batchProgressText } from './lib.js';
import { closeDrawer } from './drawer.js';
import { announce, setBusy, toast, withPending } from './confirm.js';
import { subscribeProgress, formatDiskSpaceMb } from './pages/downloads.js';
import { QUALITY_OPTIONS } from './quality.js';

let _singleUrl = '';
let _singleInfo = null;
let _batchItems = [];
let _batchItemById = new Map();
let _parseGeneration = 0;
let _parseController = null;
let _partGeneration = 0;
let _partController = null;

function cancelPartRequest() {
  _partGeneration++;
  if (_partController) _partController.abort();
  _partController = null;
}

function beginParseRequest() {
  _parseGeneration++;
  if (_parseController) _parseController.abort();
  cancelPartRequest();
  const controller = new AbortController();
  _parseController = controller;
  return { generation: _parseGeneration, controller };
}

function parseRequestIsCurrent(generation, controller) {
  return generation === _parseGeneration
    && controller === _parseController
    && !controller.signal.aborted;
}

function beginPartRequest() {
  cancelPartRequest();
  const controller = new AbortController();
  _partController = controller;
  return { generation: _partGeneration, controller };
}

function partRequestIsCurrent(generation, controller, select, url, page, box) {
  return generation === _partGeneration
    && controller === _partController
    && !controller.signal.aborted
    && document.getElementById('part-select') === select
    && document.getElementById('part-formats') === box
    && (select.dataset.url || _singleUrl) === url
    && select.value === page;
}

function replaceBatchItems(items) {
  const nextItems = [];
  const nextMap = new Map();
  const positions = new Map();
  for (const item of Array.isArray(items) ? items : []) {
    const id = itemBusinessId(item);
    if (positions.has(id)) nextItems[positions.get(id)] = item;
    else { positions.set(id, nextItems.length); nextItems.push(item); }
    nextMap.set(id, item);
  }
  _batchItems = nextItems;
  _batchItemById = nextMap;
}

export async function smartParse() {
  const text = document.getElementById('dl-input').value.trim();
  if (!text) {
    announce('请先粘贴 B 站链接', true);
    toast('请粘贴链接');
    document.getElementById('parse-result').innerHTML = '';
    document.getElementById('batch-result').innerHTML = '';
    return;
  }
  const lines = text.split('\n').map(s => s.trim()).filter(Boolean);
  const isList = lines.length > 1 || /favlist|medialist|watchlater|space\.bilibili/i.test(lines[0]);
  if (isList) await batchParse(lines);
  else await parseVideo(lines[0]);
}

async function parseVideo(url) {
  const { generation, controller } = beginParseRequest();
  const btn = document.getElementById('parse-btn');
  const box = document.getElementById('parse-result');
  setBusy(btn, true, '解析中…');
  box.innerHTML = '<div class="empty"><span class="spinner"></span>解析中…</div>';
  document.getElementById('batch-result').innerHTML = '';
  _singleUrl = '';
  _singleInfo = null;
  replaceBatchItems([]);
  try {
    const r = await postJSON('/api/parse', { url }, { signal: controller.signal });
    if (!parseRequestIsCurrent(generation, controller)) return;
    if (!r.ok) throw new Error(r.error || '解析失败');
    _singleUrl = url;
    _singleInfo = r.info;
    renderParseResult(r.info, url, r.logged_in);
  } catch (error) {
    if (isAbortError(error) || !parseRequestIsCurrent(generation, controller)) return;
    const message = error.message || '请求失败';
    box.innerHTML = '<div class="empty">' + escapeHtml(message) + '</div>';
    announce(message, true);
  } finally {
    if (parseRequestIsCurrent(generation, controller)) setBusy(btn, false);
  }
}

function renderParseResult(info, url, loggedIn) {
  const box = document.getElementById('parse-result');
  let warnHtml = '';
  if (!loggedIn) {
    warnHtml = '<div class="warn">未登录，可能只能下载公开画质。如需 1080P+/4K 大会员画质，请先登录。</div>';
  }
  if (info.is_multi_part && info.parts && info.parts.length > 0) {
    const thumbnail = safeHttpUrl(info.thumbnail, { httpsOnly: true });
    const partOptions = info.parts.map(p => {
      const page = nonNegativeInt(p.page) || 1;
      return `<option value="${page}">P${page} · ${escapeHtml(p.title)} (${formatDuration(p.duration)})</option>`;
    }).join('');
    box.innerHTML = `
      ${warnHtml}
      <div class="video-card">
        <img src="${escapeAttr(thumbnail)}" alt="" onerror="this.style.visibility='hidden'">
        <div class="video-info">
          <div class="vt">${escapeHtml(info.title)} <span class="vt-part">（共 ${info.parts.length} P）</span></div>
          <div class="vm">UP主：${escapeHtml(info.uploader || '-')}</div>
          <div class="btn-row"><select id="part-select" aria-label="选择分 P"></select></div>
          <div id="part-formats" class="mt-10"><div class="hint"><span class="spinner"></span>加载清晰度…</div></div>
        </div>
      </div>`;
    const sel = document.getElementById('part-select');
    sel.innerHTML = partOptions;
    // 超长标题会把 <option> 撑到数百 px 宽,整个下拉框在窄抽屉里横向溢出
    // (2026-11-23 审查)。渲染后按可见宽度截断长项,保留完整文本在
    // dataset 里;换解析结果时随新 select 重建,窗口变化时重算。
    // 中文选项按 ~12px/字估宽(7px 是英文口径,会把中文标题截得过短)。
    const clampPartOptions = () => {
      const max = Math.max(16, Math.floor(sel.clientWidth / 12));
      for (const opt of sel.options) {
        const full = opt.dataset.fullText || opt.textContent;
        opt.dataset.fullText = full;
        opt.textContent = full.length > max ? full.slice(0, max - 1) + '…' : full;
      }
    };
    clampPartOptions();
    // 每次解析都会重建 select;select 脱离文档后自动摘除监听,不累积闭包。
    const onResize = () => {
      if (!sel.isConnected) { window.removeEventListener('resize', onResize); return; }
      clampPartOptions();
    };
    window.addEventListener('resize', onResize);
    sel.dataset.url = url;
    sel.addEventListener('change', loadPartFormats);
    loadPartFormats();
    return;
  }

  cancelPartRequest();
  const thumbnail = safeHttpUrl(info.thumbnail, { httpsOnly: true });
  box.innerHTML = `
    ${warnHtml}
    <div class="video-card">
      <img src="${escapeAttr(thumbnail)}" alt="" onerror="this.style.visibility='hidden'">
      <div class="video-info">
        <div class="vt">${escapeHtml(info.title)}</div>
        <div class="vm">UP主：${escapeHtml(info.uploader || '-')} ${info.duration ? '· 时长：' + formatDuration(info.duration) : ''}</div>
        ${qualitySelectHtml(info.formats, info.best_label)}
        <div class="btn-row mt-10">
          <button type="button" class="primary" id="single-download-btn" onclick="startDownload(this)">开始下载</button>
        </div>
      </div>
    </div>`;
}

async function loadPartFormats() {
  const select = document.getElementById('part-select');
  if (!select) return;
  const url = select.dataset.url || _singleUrl;
  const page = select.value;
  const box = document.getElementById('part-formats');
  const { generation, controller } = beginPartRequest();
  box.innerHTML = '<div class="hint"><span class="spinner"></span>加载清晰度…</div>';
  try {
    const r = await postJSON('/api/parse-part', { url, page: parseInt(page) }, {
      signal: controller.signal,
    });
    if (!partRequestIsCurrent(generation, controller, select, url, page, box)) return;
    if (!r.ok) throw new Error(r.error || '加载失败');
    _singleInfo = r.info;
    box.innerHTML = `
      ${qualitySelectHtml(r.info.formats, r.info.best_label)}
      <div class="btn-row mt-10"><button type="button" class="primary" id="single-download-btn" onclick="startDownload(this)">开始下载</button></div>`;
  } catch (error) {
    if (isAbortError(error) || !partRequestIsCurrent(generation, controller, select, url, page, box)) return;
    const message = error.message || '请求失败';
    box.innerHTML = '<div class="hint">' + escapeHtml(message) + '</div>';
    announce(message, true);
  }
}

function qualitySelectHtml(formats, bestLabel) {
  const list = Array.isArray(formats) ? formats : [];
  const videoOnly = list.filter(f => f.kind === 'video' || f.kind === 'av');
  let options = videoOnly.map(f => {
    const label = String(f.label ?? '');
    const selected = f.label === bestLabel ? 'selected' : '';
    const size = Number(f.size_mb);
    const sizeTxt = Number.isFinite(size) && size > 0 ? ` (${size} MB)` : '';
    return `<option value="${escapeAttr(label)}" ${selected}>${escapeHtml(label)}${sizeTxt}</option>`;
  }).join('');
  const audio = list.find(f => f.kind === 'audio');
  if (audio) {
    const size = Number(audio.size_mb);
    const sizeTxt = Number.isFinite(size) && size > 0 ? ` (${size} MB)` : '';
    options += `<option value="音频">仅音频${sizeTxt}</option>`;
  }
  if (!options) return '<div class="hint">无可用清晰度</div>';
  return `<div class="btn-row mt-8"><select id="quality-select" aria-label="下载清晰度">${options}</select></div>`;
}

/* 按当前所选档位估算需要多少 MB(视频流 + 独立音轨),作为**提示性**数据
   传给 /api/download:后端优先用自己的解析缓存,前端数字不参与拒绝。
   缺 size_mb 就返回 null(不拿 0 当估算)。 */
function estimateSelectedMb(formats, label) {
  const list = Array.isArray(formats) ? formats : [];
  if (!list.length || !label) return null;
  const chosen = list.find(f => String(f.label ?? '') === label);
  if (!chosen) return null;
  const size = Number(chosen.size_mb);
  if (!Number.isFinite(size) || size <= 0) return null;
  let total = size;
  if (chosen.kind === 'video') {
    const audio = list.find(f => f.kind === 'audio');
    const audioSize = audio ? Number(audio.size_mb) : 0;
    if (Number.isFinite(audioSize) && audioSize > 0) total += audioSize;
  }
  return Math.round(total * 10) / 10;
}

/* 磁盘不足的两段式文案:优先用后端给的 needed_mb / free_mb;
   拿不到就退回后端 error.message(它本身已含「需要约 X，剩余 Y」)。 */
function diskShortageText(payload, fallback = '磁盘空间不足') {
  const needed = Number(payload && payload.needed_mb);
  const free = Number(payload && payload.free_mb);
  if (Number.isFinite(needed) && needed > 0 && Number.isFinite(free) && free >= 0) {
    return `需要约 ${formatDiskSpaceMb(needed)}，剩余 ${formatDiskSpaceMb(free)}`;
  }
  return fallback || '磁盘空间不足';
}

/* 单条下载被预检拦下时,在解析结果上方留一条常驻警示(复用 .warn 形态),
   而不是只闪 3 秒 toast——用户需要看着这条去清理空间后重试。 */
function showDiskShortageNotice(text) {
  const box = document.getElementById('parse-result');
  if (!box) return;
  let el = document.getElementById('dl-disk-shortage');
  if (!el) {
    el = document.createElement('div');
    el.id = 'dl-disk-shortage';
    el.className = 'warn';
    el.setAttribute('role', 'status');
    box.insertBefore(el, box.firstChild);
  }
  el.textContent = `磁盘空间不足：${text}`;
}

export async function startDownload(button = null) {
  const url = _singleUrl;
  const label = document.getElementById('quality-select')?.value || '';
  const partSel = document.getElementById('part-select');
  const page = partSel ? parseInt(partSel.value) : 1;
  if (!url || !label) return;
  const submitButton = button || document.getElementById('single-download-btn');
  const estimatedMb = estimateSelectedMb(_singleInfo && _singleInfo.formats, label);
  try {
    await withPending(submitButton, '提交中…', async () => {
      const body = {
        url, label, page,
        uploader_mid: (_singleInfo && _singleInfo.uploader_mid) || 0,
      };
      if (estimatedMb) body.estimated_mb = estimatedMb;
      const r = await postJSON('/api/download', body);
      if (!r.ok) {
        const message = r.task_id
          ? `${r.error || '启动下载失败'}，请在「下载」查看该任务`
          : (r.error || '启动下载失败');
        throw new Error(message);
      }
      subscribeProgress(r.task_id);
      closeDrawer();
      goPage('downloads');
      // 缓存未命中时后端只能用前端估算给警告(不影响任务创建)。
      if (r.disk_warning) {
        toast(`磁盘空间可能不足：${diskShortageText(r.disk_warning, '')}`);
      }
    });
    announce('下载任务已加入队列');
  } catch (error) {
    let message = error.message || '启动下载失败';
    // 重复任务走 HTTP 409,net.js 抛 HttpError,payload 里带 task_id:
    // 这里补上指向下载记录的引导(200+ok:false 形态已不存在,别只看 r.task_id)。
    const dupTaskId = error && error.payload && error.payload.task_id;
    if (dupTaskId && error.code === 'duplicate_task') {
      message += '，请在「下载」查看该任务';
    }
    if (error.code === 'insufficient_disk') {
      message = `磁盘空间不足：${diskShortageText(error.payload, error.message)}`;
      showDiskShortageNotice(diskShortageText(error.payload, error.message));
    }
    announce(message, true);
    toast(message);
  }
}

/* 失败说明里只放链接的前半段:收藏夹/合集链接带长长的查询串,
   整条塞进提示会把「怎么解决」挤出可视区。 */
function shortLink(url, max = 42) {
  const text = String(url || '');
  return text.length > max ? text.slice(0, max - 1) + '…' : text;
}

/* 批量解析:多行粘贴超过 100 条链接时自动分批(PROD-09)。
   单个链接解析出 >100 项(合集/收藏夹/多 P 视频)是后端的硬边界
   (resolve_playlist 的 playlistend 卡在 101、没有翻页参数),前端切不开,
   只能给一条能走通的出路(batchParseOverflowText)。
   解析并发闸排队超时(parse_busy)由 submitBatched 退避后重试同一批。 */
async function batchParse(lines) {
  const { generation, controller } = beginParseRequest();
  const box = document.getElementById('batch-result');
  const btn = document.getElementById('parse-btn');
  setBusy(btn, true, '解析中…');
  document.getElementById('parse-result').innerHTML = '';
  box.innerHTML = '<div class="empty"><span class="spinner"></span>解析中…（收藏夹/合集可能需要一点时间）</div>';
  _singleUrl = '';
  _singleInfo = null;
  replaceBatchItems([]);
  const isSingleList = lines.length === 1;
  const collected = [];
  let title = '';
  let summary = null;
  try {
    summary = await submitBatched(lines, {
      splitOnOverflow: true,
      submit: async (chunk) => {
        // 单链接模式带上 url(后端会展开成整个合集并回标题);
        // 多链接模式走 urls,批内条目数由这里保证 ≤ 100。
        const body = isSingleList && chunk.length === 1 ? { url: chunk[0] } : { urls: chunk };
        try {
          const r = await postJSON('/api/batch/parse', body, { signal: controller.signal });
          if (!r.ok) throw new Error(r.error || '解析失败');
          // 成功即收:一批因溢出被拆半时,前半的成功结果不能因为后半失败丢掉。
          // 重复项由 replaceBatchItems 按业务 ID 去重,不必在这里判重。
          if (r.title) title = r.title;
          if (Array.isArray(r.items)) collected.push(...r.items);
          return r;
        } catch (error) {
          // 批内只剩一条链接还报「超过 100 项」,就是**这条链接自己**超了:
          // 记下来,失败汇总才能指名道姓(否则 100 行粘贴里用户无从下手)。
          if (chunk.length === 1 && batchIsTooMany(error)) error.overflowLink = chunk[0];
          throw error;
        }
      },
      onProgress: (meta) => {
        if (!parseRequestIsCurrent(generation, controller)) return;
        if (meta.count <= 1) return;
        const label = '解析中… ' + batchProgressText(meta.index, meta.count);
        if (btn) btn.textContent = label;
        box.innerHTML = `<div class="empty"><span class="spinner"></span>${escapeHtml(label)}</div>`;
      },
    });
  } catch (error) {
    if (isAbortError(error) || !parseRequestIsCurrent(generation, controller)) return;
    const message = error.message || '请求失败';
    box.innerHTML = '<div class="empty">' + escapeHtml(message) + '</div>';
    announce(message, true);
    return;
  } finally {
    if (parseRequestIsCurrent(generation, controller)) setBusy(btn, false);
  }
  if (!parseRequestIsCurrent(generation, controller)) return;
  replaceBatchItems(collected);
  /* 失败说明:链接自己超 100 项时点名那条链接(这是唯一走不通的形状);
     其余按「已提交几批 / 第几批 / 为什么」汇总。 */
  const overflowLink = summary.error && summary.error.overflowLink;
  const notice = summary.ok ? '' : batchFailureText(
    summary,
    overflowLink ? batchParseOverflowText(shortLink(overflowLink)) : '',
  );
  if (!_batchItems.length && notice) {
    // 一项都没解析出来:沿用既有「错误占位」形态,不留一张空列表。
    box.innerHTML = '<div class="empty">' + escapeHtml(notice) + '</div>';
    announce(notice, true);
    return;
  }
  renderBatchList(title || (isSingleList ? '收藏夹/合集' : '多链接'), notice);
  if (notice) announce(notice, true);
}

function renderBatchList(title, notice = '') {
  const box = document.getElementById('batch-result');
  if (_batchItems.length === 0) {
    /* 空态按文案规范给「为什么空 + 下一步」:说清多半是链接形态不对
       (不是 B 站视频页/合集页),并给一条能走的路(只贴一条视频页地址)。
       沿用既有 .empty 形态,不新造控件;上方若有失败说明(notice),
       由 batchParse 的错误占位承担,这里不重复。 */
    box.innerHTML = '<div class="empty">没有解析出可下载的视频。'
      + '请检查链接是否为 B 站视频页 / 合集页地址；'
      + '也可以只粘贴一条视频页地址试试</div>';
    return;
  }
  const itemRows = _batchItems.map((it) => {
    const id = itemBusinessId(it);
    const itemTitle = it.title || '未命名视频';
    return `
    <label class="batch-check-row">
      <input type="checkbox" data-bid="${escapeAttr(id)}" aria-label="选择 ${escapeAttr(itemTitle)}" checked>
      <span class="bc-title">${escapeHtml(itemTitle)}</span>
      ${it.duration ? `<span class="bc-meta">${formatDuration(it.duration)}</span>` : ''}
      ${it.error ? `<span class="bc-meta" style="color:var(--red);">${escapeHtml(it.error)}</span>` : ''}
    </label>`;
  }).join('');
  /* notice:部分批次失败时的常驻说明(不参与列表重建,放在列表上方)。
     用既有 .warn 形态,不新造浮层。 */
  box.innerHTML = `
    ${notice ? `<div class="warn">${escapeHtml(notice)}</div>` : ''}
    <div class="batch-head">「${escapeHtml(title)}」共 ${_batchItems.length} 项</div>
    <div class="toolbar tight">
      <button type="button" class="quiet" onclick="batchToggleAll(true)">全选</button>
      <button type="button" class="quiet" onclick="batchToggleAll(false)">全不选</button>
      <span class="tb-note">已选 <b id="batch-count">0</b> 项</span>
    </div>
    <div class="batch-scroll">
      ${itemRows}
    </div>
    <div class="btn-row mt-10">
      <select id="batch-quality" aria-label="批量下载清晰度">${QUALITY_OPTIONS.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select>
      <button type="button" class="primary" id="batch-download-btn" onclick="batchDownload(this)">批量下载</button>
    </div>
    <div class="hint">批量下载按设置的并发数同时进行，其余排队；已下载过的项会自动跳过。超过 100 项时自动分批提交。</div>`;
  document.querySelectorAll('input[data-bid]').forEach(cb => cb.addEventListener('change', updateBatchCount));
  updateBatchCount();
}

export function batchToggleAll(checked) {
  document.querySelectorAll('input[data-bid]').forEach(cb => { cb.checked = checked; });
  updateBatchCount();
}

function updateBatchCount() {
  const count = document.querySelectorAll('input[data-bid]:checked').length;
  const el = document.getElementById('batch-count');
  if (el) el.textContent = count;
}

/* 抽屉内的一次失败/部分失败说明:常驻在批量列表上方(不靠 3 秒 toast)。
   重新解析会整块重建列表(自然清掉),下一次提交开始时也显式清一次。 */
function setBatchNotice(text) {
  const box = document.getElementById('batch-result');
  if (!box) return;
  let el = document.getElementById('batch-notice');
  if (!text) { if (el) el.remove(); return; }
  if (!el) {
    el = document.createElement('div');
    el.id = 'batch-notice';
    el.className = 'warn';
    box.insertBefore(el, box.firstChild);
  }
  el.textContent = text;
}

export async function batchDownload(button = null) {
  const checked = [...document.querySelectorAll('input[data-bid]:checked')];
  if (checked.length === 0) {
    announce('请至少勾选一项', true);
    toast('请至少勾选一项');
    return;
  }
  const label = document.getElementById('batch-quality')?.value || '';
  let items = checked.map((cb) => {
    const it = _batchItemById.get(String(cb.dataset.bid || ''));
    if (!it) return null;
    return { url: it.url, title: it.title, page: pageFromUrl(it.url),
             thumbnail: it.thumbnail || '', uploader: it.uploader || '',
             uploader_mid: it.uploader_mid || 0, duration: it.duration || 0 };
  }).filter(Boolean);
  const skipped = items.filter(it => isUrlDownloaded(it.url)).length;
  items = items.filter(it => !isUrlDownloaded(it.url));
  if (items.length === 0) {
    announce('所选项均已下载过');
    toast('所选项均已下载过');
    return;
  }
  const submitButton = button || document.getElementById('batch-download-btn');
  let created = 0;
  setBatchNotice('');
  setBusy(submitButton, true, '提交中…');
  try {
    /* 提交前预检队列/任务史容量:装不下就在**开始前**说清,不提交到一半才失败。 */
    const pre = await batchPreflight(items.length);
    if (!pre.ok) {
      setBatchNotice(pre.notice);
      announce(pre.notice, true);
      toast(pre.notice);
      return;
    }
    const summary = await submitBatched(items, {
      submit: async (chunk) => {
        const result = await postJSON('/api/batch/download', { items: chunk, label });
        if (!result.ok) throw new Error(result.error || '启动失败');
        return result;
      },
      onProgress: (meta) => {
        if (!submitButton || meta.count <= 1) return;
        submitButton.textContent = `提交中…（${batchProgressText(meta.index, meta.count)}）`;
      },
      onBatch: (results) => {
        for (const result of results) {
          const ids = result.task_ids || [];
          created += ids.length;
          ids.forEach(subscribeProgress);
        }
      },
    });
    if (summary.ok) {
      const message = batchSuccessText(summary, created)
        + (skipped ? `（跳过 ${skipped} 个已下载）` : '');
      announce(message);
      toast(message);
      return;
    }
    // 部分失败:如实告知「已提交几批、第几批失败、为什么」,不静默停止。
    const message = batchFailureText(summary);
    setBatchNotice(message);
    announce(message, true);
    toast(message);
  } catch (error) {
    let message = error.message || '启动失败';
    if (error.code === 'insufficient_disk') {
      message = `磁盘空间不足：${diskShortageText(error.payload, error.message)}`;
    }
    setBatchNotice(message);
    announce(message, true);
    toast(message);
  } finally {
    setBusy(submitButton, false);
  }
}

/* 抽屉关闭时立即释放解析请求；代际仍会阻止已进入微任务队列的旧响应提交。 */
document.addEventListener('drawer:closed', () => {
  _parseGeneration++;
  if (_parseController) _parseController.abort();
  _parseController = null;
  cancelPartRequest();
  // 解析在途时关抽屉:代际已变,parseVideo / batchParse 的 finally 只认当前
  // 代际,不会再来复位按钮。不在这里复位的话,「解析」带着「解析中…」永久
  // 禁用,下次打开抽屉点不动(2026-12-07 审查)。
  const parseBtn = document.getElementById('parse-btn');
  if (parseBtn) setBusy(parseBtn, false);
});
