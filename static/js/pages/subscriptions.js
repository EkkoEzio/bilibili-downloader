/* 关注 UP(自动下载订阅):站内关注 × 本地自动下载清单的合并管理页。

   与「关注动态」分开的原因:动态流是浏览行为,本页是订阅管理行为
   (加 UP / 开自动下载 / 选清晰度 / 取关回关),混在一起时两个用途互相干扰。
   合集/收藏夹的自动下载开关在各自页面(追更合集、我的收藏)。 */
import { registerPage, state, libDom, cachedLoad, getLibSearchQuery,
         upCardChunk, dismissFresh, refreshLib, maybeFillScreen, replaceItems,
         cancelCachedLoads, renderFilterQuery } from '../lib.js';
import { getJSON, isAbortError, postJSON, postEmpty } from '../net.js';
import { emptyStateHtml, loadingStateHtml } from '../lib.js';
import { icon } from '../icons.js';
import { escapeHtml, escapeAttr, safeDecimalId, safeHttpUrl, nonNegativeInt,
         formatDay } from '../util.js';
import { AUTO_QUALITY_SEGMENTS as UP_QUALITY_SEGMENTS,
         normAutoQuality as _normQuality } from '../quality.js';
import { announce, toast, withPending } from '../confirm.js';
import { syncFollowState } from '../follow.js';
import { registerSearchTarget, isSearchMode } from '../search.js';

let _mergedUps = [];
let _mergedTotal = 0;
let _mergedShown = 0;
/* 后端页数预算(10 页 × 50)耗尽仍有关注未拉到时置位,列表文案如实说明。 */
let _truncated = false;

function mergeUps(followItems, localUps) {
  const localByMid = new Map();
  for (const up of localUps) {
    const mid = safeDecimalId(up.mid);
    if (mid) localByMid.set(mid, up);
  }
  const followedMids = new Set();
  const merged = [];
  for (const it of Array.isArray(followItems) ? followItems : []) {
    const mid = safeDecimalId(it.mid);
    if (!mid || followedMids.has(mid)) continue;
    followedMids.add(mid);
    const local = localByMid.get(mid);
    merged.push({
      mid, uname: it.uname || '',
      face: safeHttpUrl(it.face, { httpsOnly: true }) || '',
      sign: String(it.sign || ''),
      followed: true, auto: !!local,
      quality: (local && local.quality) || '',
      // 站内关注用接口给的 mtime;只有手动加入、没有 mtime 时才回落到 added_at
      followedAt: nonNegativeInt(it.mtime) || (local ? nonNegativeInt(local.added_at) : 0),
      lastPubAt: local ? nonNegativeInt(local.last_pub_at) : 0,
    });
  }
  for (const [mid, up] of localByMid) {
    if (followedMids.has(mid)) continue;
    merged.push({
      mid, uname: up.uname || '',
      face: safeHttpUrl(up.face, { httpsOnly: true }) || '',
      sign: '',
      followed: false, auto: true, quality: up.quality || '',
      followedAt: nonNegativeInt(up.added_at),
      lastPubAt: nonNegativeInt(up.last_pub_at),
    });
  }
  // 排序规则(与追更合集一致):自动下载的整批在前,不下载的在后;
  // 同一组内按关注时间倒序,时间相同再按 mid 兜底,保证顺序稳定。
  return sortUps(merged);
}

/* 自动下载优先 → 组内按关注时间倒序。切换开关后也要重排,卡片才会立刻归位。
   mergeUps 里传的是还没赋给 _mergedUps 的新数组,所以显式接收目标。 */
function sortUps(list = _mergedUps) {
  list.sort((a, b) => (Number(!a.auto) - Number(!b.auto))
    || (b.followedAt - a.followedAt)
    || (Number(b.mid) - Number(a.mid)));
  return list;
}

export async function loadSubscriptions(force = false) {
  startStatusPolling();
  const forced = !!force;
  await cachedLoad({
    page: 'subs',
    api: forced ? '/api/followings?force=1' : '/api/followings',
    cacheKey: 'followings',
    // sig() 只认数组(非数组一律返回 "0",会让新旧数据永远判定相同、页面卡住);
    // 这里把关注与本地清单合成一个带业务标识的数组供比对。
    extract: (b) => [
      ...(b.items || []).map(it => ({ mid: `f:${it.mid}` })),
      ...(b.local_ups || []).map(up => ({ mid: `a:${up.mid}:${up.quality || ''}` })),
    ],
    stillValid: () => state.mode === 'subs',
    showLoading: () => {
      const d = libDom();
      d.meta.textContent = '';
      d.list.innerHTML = loadingStateHtml('加载关注与自动下载清单…');
    },
    showError: (msg) => {
      libDom().list.innerHTML = emptyStateHtml(escapeHtml(msg || '加载失败'), { retry: 'loadSubscriptions()' });
    },
    apply: (b) => {
      _mergedUps = mergeUps(b.items || [], b.local_ups || []);
      _mergedTotal = Number(b.total) || 0;
      _truncated = !!b.truncated;
      _mergedShown = 0;
      renderUps();
      maybeFillScreen();
    },
  });
}

function patchUp(mid, patch) {
  const up = _mergedUps.find(u => u.mid === mid);
  if (up) Object.assign(up, patch);
}

/* 重排后保证被操作的那张卡仍在上屏切片内。
   _mergedShown 是「已展开多少张」,卡片改开关后会换组(自动下载组在前),
   位置可能从切片内掉到切片外——用户刚点完就看不见自己刚改的那张。 */
function keepVisible(mid) {
  const idx = _mergedUps.findIndex(u => u.mid === mid);
  if (idx >= 0 && _mergedShown < idx + 1) _mergedShown = idx + 1;
}

/* ---------- UP 签名悬停气泡 ---------- */
/* 签名按 1 行截断;原生 title 提示慢且常被忽略,改成即时气泡:渲染后
   markTruncatedSigns() 只给真被截断的签名写 data-full,悬停时把全文放进
   挂在 body 上的固定定位气泡(卡片 overflow:hidden 会裁掉卡内气泡)。 */
function markTruncatedSigns() {
  document.querySelectorAll('.uc-sign').forEach((el) => {
    const clipped = el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
    if (clipped) el.dataset.full = el.textContent; else delete el.dataset.full;
  });
}

let _signTipEl = null;
let _signTipFor = null;
function signTipEl() {
  if (!_signTipEl) {
    _signTipEl = document.createElement('div');
    _signTipEl.className = 'sign-tip';
    document.body.appendChild(_signTipEl);
  }
  return _signTipEl;
}

document.addEventListener('mouseover', (event) => {
  const sign = event.target.closest('.uc-sign[data-full]');
  if (!sign || _signTipFor === sign) return;
  _signTipFor = sign;
  const tip = signTipEl();
  tip.textContent = sign.dataset.full;
  tip.classList.add('show');
  const rect = sign.getBoundingClientRect();
  const maxWidth = Math.min(420, window.innerWidth - rect.left - 16);
  tip.style.left = Math.max(8, rect.left) + 'px';
  tip.style.maxWidth = Math.max(200, maxWidth) + 'px';
  const tipH = tip.offsetHeight;
  const fitsBelow = rect.bottom + 6 + tipH <= window.innerHeight - 8;
  tip.style.top = (fitsBelow ? rect.bottom + 6 : Math.max(8, rect.top - tipH - 6)) + 'px';
});

document.addEventListener('mouseout', (event) => {
  const sign = event.target.closest('.uc-sign[data-full]');
  if (!sign || _signTipFor !== sign) return;
  const to = event.relatedTarget;
  if (to && to.closest && to.closest('.uc-sign') === sign) return;
  signTipEl().classList.remove('show');
  _signTipFor = null;
});

/* 自动下载档位:纯分辨率(""=最高)+ 仅音频的平铺分段(2026-11-17 用户定稿)。
   档位清单与旧档归一在 quality.js 的 AUTO_QUALITY_SEGMENTS/normAutoQuality——
   追更合集、我的收藏的分段与这里是同一份字典(测试绑定两侧)。 */

function upAutoControlHtml(u) {
  const mid = u.mid;
  const label = u.uname || ('UP ' + mid);
  // 「不下载 + 各分辨率」平铺成同一排分段胶囊,点哪个切哪个,当前档高亮。
  // 「不下载」固定第一项;「最高画质」已更名「最高」。
  const segments = UP_QUALITY_SEGMENTS.map(([value, text]) => {
    const on = value === '__off' ? !u.auto : (u.auto && _normQuality(u.quality) === value);
    const title = value === '__off'
      ? (u.auto ? '停止自动下载' : '当前不自动下载')
      : (value === '' ? '新投稿自动下载' : `${text}新投稿自动下载`);
    return `<button type="button" class="uc-auto-pill${on ? ' on' : ''}${value === '__off' ? ' off' : ''}"`
      + ` data-mid="${escapeAttr(mid)}" data-value="${escapeAttr(value)}" title="${escapeAttr(title)}"`
      + ` aria-pressed="${on ? 'true' : 'false'}" onclick="upAutoPick(this)">${escapeHtml(text)}</button>`;
  }).join('');
  return `<div class="uc-auto-row" role="group" aria-label="${escapeAttr(label)}的自动下载档位">${segments}</div>`;
}

function upCardHtml(u) {
  const mid = u.mid;
  const name = escapeHtml(u.uname || ('UP ' + mid));
  const nameHtml = `<a href="https://space.bilibili.com/${mid}" target="_blank" rel="noopener">${name}</a>`;
  // 关注胶囊挪到 UP 名后面,与视频卡元信息行的关注胶囊同一枚样式(类名用 uc-follow:
  // follow.js 以 .vi-follow 全局接管视频卡的关注状态,UP 卡有自己的换组/幽灵卡
  // 语义走 upToggleFollow,不能被它扫到,所以复用样式、类名分开)。
  const followChip = u.followed
    ? `<button class="uc-follow on" type="button" data-mid="${escapeAttr(mid)}" aria-pressed="true" title="取消关注该 UP" onclick="upToggleFollow(this.dataset.mid, true, this)">已关注</button>`
    : `<button class="uc-follow" type="button" data-mid="${escapeAttr(mid)}" aria-pressed="false" title="关注该 UP" onclick="upToggleFollow(this.dataset.mid, false, this)">关注</button>`;
  const sign = String(u.sign || '').trim();
  // 时间行:站内关注给「关注于」,手动加入给「加入于」;没扫过投稿就明说,
  // 不显示一个空白让用户以为是加载失败。
  const whenParts = [];
  if (u.followedAt) {
    whenParts.push(`${u.followed ? '关注于' : '加入于'} ${formatDay(u.followedAt)}`);
  }
  whenParts.push(u.lastPubAt ? `最近投稿 ${formatDay(u.lastPubAt)}` : '尚未检查投稿');
  return `
  <div class="up-card">
    <div class="uc-thumb">
      <div class="uc-cover">
        <img class="uc-face" src="${escapeAttr(u.face)}" alt="" onerror="this.style.visibility='hidden'">
      </div>
      <div class="uc-actions">${upAutoControlHtml(u)}</div>
    </div>
    <div class="uc-text">
      <div class="uc-name" title="${escapeAttr(u.uname || '')}">${nameHtml}${followChip}</div>
      <div class="uc-sign">${sign ? escapeHtml(sign) : '暂无个性签名'}</div>
      <div class="uc-meta">${whenParts.map(part => `<span>${escapeHtml(part)}</span>`).join('')}</div>
    </div>
  </div>`;
}

function renderUps() {
  const d = libDom();
  // 搜索态用有效过滤词:站内搜到的 UP 由 B 站匹配返回,名字未必包含
  // 搜索原文,再用原文 includes 会把结果筛空(与首页同源问题)。
  const q = renderFilterQuery();
  let ups = _mergedUps;
  if (q) ups = _mergedUps.filter(u =>
    (u.uname || '').toLowerCase().includes(q) || String(u.mid).includes(q));
  d.list.className = 'lib-list';
  if (ups.length === 0) {
    d.list.innerHTML = emptyStateHtml(
      q || isSearchMode('subs') ? '没有匹配结果（试试其他关键词）'
        : '还没有关注的 UP。搜索 UP 主后点清晰度档位即可开启自动下载，或到 B 站关注后刷新。');
  } else {
    if (!_mergedShown) _mergedShown = upCardChunk();
    const shown = q ? ups : ups.slice(0, _mergedShown);
    d.list.innerHTML = `<div class="${state.view === 'grid' ? 'up-grid' : 'up-list'}">`
      + shown.map(upCardHtml).join('') + '</div>';
  }
  markTruncatedSigns();
  if (d.meta) {
    const autoCount = _mergedUps.filter(u => u.auto).length;
    const totalText = `站内关注 ${_mergedTotal} 个 UP${_truncated ? '（关注太多，仅加载了前 500 个）' : ''}`;
    d.meta.textContent = q
      ? `${totalText} · 匹配 ${ups.length}`
      : `${totalText} · 自动下载 ${autoCount} 个`;
  }
}

function advanceUps() {
  if (getLibSearchQuery()) return false;
  if (_mergedShown >= _mergedUps.length) return false;
  _mergedShown += upCardChunk();
  renderUps();
  return true;
}

/* ---------- 卡片动作 ---------- */

/* 就地同步一行分段的高亮(切档收尾用,不整页重渲染)。 */
function syncUpRow(row, mid) {
  if (!row) return;
  const up = _mergedUps.find(u => u.mid === mid);
  if (!up) return;
  row.querySelectorAll('.uc-auto-pill').forEach((el) => {
    const value = String(el.dataset.value || '');
    const on = value === '__off' ? !up.auto
      : (up.auto && _normQuality(up.quality || '') === value);
    el.classList.toggle('on', on);
    el.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

export async function upAutoPick(btn) {
  const mid = safeDecimalId(btn.dataset.mid);
  const value = String(btn.dataset.value || '');
  if (!mid) { renderUps(); return; }
  const up = _mergedUps.find(u => u.mid === mid);
  const wasAuto = !!(up && up.auto);
  const turnOff = value === '__off';
  // 点的就是当前档:不重复请求(不能写 turnOff === !wasAuto:订阅状态点画质档
  // 会把换档点击也吞掉,同合集卡守卫修复)
  if (!wasAuto && turnOff) { return; }
  if (wasAuto && (up.quality || '') === value) { return; }
  const row = btn.closest('.uc-auto-row');
  if (row && row.dataset.busy) { return; }   // 上一发还在路上,不叠加
  if (row) row.dataset.busy = '1';
  const prev = { auto: wasAuto, quality: up ? (up.quality || '') : '' };
  // 乐观先亮(2026-11-18:换档本身 3ms,卡的是「订阅/重订阅」分支要打 B 站;
  // 高亮先落,失败回滚,视觉上永远即时响应)
  patchUp(mid, turnOff ? { auto: false, quality: '' } : { auto: true, quality: value });
  keepVisible(mid);
  syncUpRow(row, mid);
  btn.disabled = true;
  try {
    if (turnOff) {
      const r = await postJSON('/api/up-list/remove', { mid: parseInt(mid, 10) });
      if (!r.ok) throw new Error(r.error || '移除失败');
      // 位置不跳、卡片不立刻消失:停用后本地清单已移除,刷新后卡片自然消失。
      announce('已停止自动下载');
    } else if (!wasAuto) {
      const r = await postJSON('/api/up-list/add', { input: mid });
      if (!r.ok) throw new Error(r.error || '添加失败');
      if (value) {
        const q = await postJSON('/api/up-list/set-quality',
                                 { mid: parseInt(mid, 10), quality: value });
        if (!q.ok) {
          // 后端拒绝了该档位(归一成最高画质):本地回落到「最高」,
          // 不能让分段停在用户选的那档(否则提示与高亮互相矛盾)。
          patchUp(mid, { quality: '' });
          syncUpRow(row, mid);
          announce('已开启自动下载，但清晰度设置失败（当前为最高）', true);
          return;
        }
      }
      announce('已开启自动下载');
    } else {
      const r = await postJSON('/api/up-list/set-quality',
                               { mid: parseInt(mid, 10), quality: value });
      if (!r.ok) throw new Error(r.error || '设置失败');
      announce('已更新自动下载清晰度');
    }
  } catch (error) {
    // 回滚到操作前的状态,高亮跟手
    patchUp(mid, prev);
    announce(error.message || '操作失败', true);
    toast(error.message || '操作失败');
  } finally {
    btn.disabled = false;
    if (row) delete row.dataset.busy;
    syncUpRow(row, mid);
  }
}

export async function upToggleFollow(mid, followedNow, button = null) {
  const normalizedMid = safeDecimalId(mid);
  if (!normalizedMid) { toast('UP ID 无效'); return; }
  const action = followedNow ? 'unfollow' : 'follow';
  // 不弹确认:取关后卡片立即翻转为「关注」,反悔成本为零。
  try {
    await withPending(button, '处理中…', async () => {
      const r = await postJSON('/api/relation/modify', { mid: normalizedMid, action });
      if (!r.ok) throw new Error(r.error || '操作失败');
    });
    patchUp(normalizedMid, { followed: !followedNow });
    renderUps();
    // 视频卡上的关注胶囊与这里共用一份状态,改完要同步过去
    syncFollowState(normalizedMid, !followedNow);
    announce(followedNow ? '已取消关注' : '已关注');
  } catch (error) {
    announce(error.message || '操作失败', true);
    toast(error.message || '操作失败');
  }
}

export async function upCheckNow(btn) {
  try {
    await withPending(btn, '检查中…', async () => {
      const r = await postEmpty('/api/up-list/check');
      const message = r && r.started === false
        ? '已有检查在进行中，本次未启动新一轮。稍后队列会自动带回新任务。'
        : '已在后台开始检查，新视频会自动进入下载队列。';
      announce(message);
      toast(message);
    });
    window.setTimeout(refreshStatusNow, 300);
  } catch (error) {
    announce(error.message || '检查启动失败', true);
    toast(error.message);
  }
}

export function refreshSubs() {
  return loadSubscriptions(true);
}

/* ---------- 追更状态条(PROD-01) ---------- */
/* 关注 UP 页头下方的常驻状态条:上次检查(相对时间 + 入队数)、下次检查
   倒计时、上轮失败数,以及 TECH-05 暴露的风控冷却(last_rate_limited /
   cooldown_until)。数据只来自本地只读接口 /api/auto-refresh/status,
   不新增任何 B 站请求。

   三条硬约束(改动时别绕开):
   - 只在当前页是 UP 页时轮询:切页 deactivate 立刻 clearInterval + abort,
     在途响应还有 generation 守卫,离页后不可能再改 DOM;
   - 轮询失败静默:一次网络抖动不该让诊断信息消失,更不该弹 toast——
     失败时保留上一份快照,从不把 _statusSnapshot 清空;
   - 状态条常驻(不切 hidden):只换文字,不出现/消失,列表不会被顶动。
     风控/运行态用一枚 7px 的 .dot 变色表达,行高不变。
   逐 UP 结果要后端扩展 get_status(当前没有该字段),本轮不做展开。 */
const REFRESH_POLL_MS = 5000;

let _statusTimer = null;      // setInterval 句柄
let _statusAbort = null;      // 在途请求;切页/重载时 abort
let _statusSeq = 0;           // generation:迟到响应无权落地
let _statusSnapshot = null;   // 最近一次成功快照(轮询失败时保留)
let _statusEls = null;        // { bar, dot, text }
let _statusBaseline = false;  // 首个快照只建立播报基线,不播报
let _statusSeen = { finishedAt: 0, throttled: false };

function formatRelativeTime(seconds, nowMs = Date.now()) {
  const ts = Number(seconds);
  if (!Number.isFinite(ts) || ts <= 0) return '';
  const diff = Math.floor(nowMs / 1000 - ts);
  if (diff < 60) return '刚刚';
  const minutes = Math.floor(diff / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days} 天前`;
  return formatDay(ts);
}

/* 剩余时间向上取整到分钟:剩 5 秒也报「约 1 分钟」,不报 0(0 会让用户
   以为马上就好);截止时间已过返回 0。 */
function minutesUntil(deadlineSeconds, nowMs = Date.now()) {
  const deadline = Number(deadlineSeconds);
  if (!Number.isFinite(deadline) || deadline <= 0) return 0;
  const remainMs = deadline * 1000 - nowMs;
  return remainMs > 0 ? Math.ceil(remainMs / 60000) : 0;
}

function throttleMinutes(status, nowMs = Date.now()) {
  const s = status && typeof status === 'object' ? status : {};
  return s.last_rate_limited ? minutesUntil(s.cooldown_until, nowMs) : 0;
}

/* 状态条文案(纯函数,now 显式传入好让契约测试锁定冷却倒计时)。
   风控优先:冷却中先说「约 N 分钟后自动重试」——用户看到「没有新视频」
   时最需要知道的正是「还在风控里,不是没更新」。 */
function statusText(status, nowMs = Date.now()) {
  const s = status && typeof status === 'object' ? status : {};
  // 后端 get_status 已把过期冷却翻回 False/None;前端再按 now 判一次,
  // 防止缓存里的旧快照把「已解除」显示成「仍在风控」。
  const cooldown = throttleMinutes(s, nowMs);
  const throttled = cooldown > 0;
  const parts = [];
  if (throttled) parts.push(`B 站风控中，约 ${cooldown} 分钟后自动重试`);
  else if (s.running) parts.push('正在检查新视频…');

  const finishedAt = Number(s.last_finished_at) || Number(s.last_success_at) || 0;
  if (finishedAt > 0) {
    const enqueued = nonNegativeInt(s.last_enqueued);
    parts.push(`上次检查：${formatRelativeTime(finishedAt, nowMs)}，入队 ${enqueued} 条`);
  } else if (!throttled) {
    parts.push('还没有完成过一轮检查');
  }
  const failed = nonNegativeInt(s.last_partial_errors);
  // 这个计数同时包含 UP 与合集/收藏夹订阅的失败,文案不写死「UP」。
  if (failed > 0) parts.push(`上轮 ${failed} 项失败`);
  const nextIn = minutesUntil(s.next_run_at, nowMs);
  const nextAt = Number(s.next_run_at) || 0;
  if (!throttled && nextIn > 0) parts.push(`下次检查：约 ${nextIn} 分钟后`);
  else if (!throttled && !s.running && !s.scheduler_running) parts.push('后台定时检查未启动');
  // 到点却没在跑:调度线程可能被系统节流/拖住了。以前这里什么都不显示,
  // 用户看到的是「上次检查 34 分钟前」却不知道下一轮早该开始了——
  // 如实说出来(2026-12-01 浏览器实测:nohup 起的后台进程定时器被延迟)。
  else if (!throttled && !s.running && nextAt > 0 && nextIn <= 0) {
    parts.push('下次检查：已到点，等待执行');
  }
  return parts.join(' · ');
}

function statusDotClass(status, nowMs = Date.now()) {
  if (throttleMinutes(status, nowMs) > 0) return 'dot warn';
  if (status && status.running) return 'dot ok';
  return 'dot';
}

/* 状态条只建一次(插在页头之后、列表之前),文案只用 textContent 写,
   不拼 innerHTML。类名全部复用既有样式:page-warn(页内条)、hint(小字灰)、
   dot(7px 状态点)。 */
function statusBarEls() {
  if (_statusEls && _statusEls.bar.isConnected) return _statusEls;
  const pageEl = document.querySelector('.page[data-page="subs"]');
  const head = pageEl ? pageEl.querySelector('.page-head') : null;
  if (!head) return null;
  let bar = pageEl.querySelector('#subs-refresh-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.className = 'page-warn';
    bar.id = 'subs-refresh-bar';
    const dot = document.createElement('span');
    dot.className = 'dot';
    dot.id = 'subs-refresh-dot';
    dot.setAttribute('aria-hidden', 'true');
    const text = document.createElement('span');
    text.className = 'hint';
    text.id = 'subs-refresh-text';
    text.textContent = '正在读取追更状态…';
    bar.append(dot, text);
    head.insertAdjacentElement('afterend', bar);
  }
  // settings.js 的一行旧状态(#auto-refresh-subs-status,绝对时间)与本条
  // 内容重复;PROD-01 起由状态条接管展示。hidden 不占布局,settings 模块
  // 的写入落到隐藏元素上无副作用(不改模板,也不改 settings.js)。
  const legacy = document.getElementById('auto-refresh-subs-status');
  if (legacy) legacy.hidden = true;
  _statusEls = {
    bar,
    dot: bar.querySelector('#subs-refresh-dot'),
    text: bar.querySelector('#subs-refresh-text'),
  };
  return _statusEls;
}

function renderStatusBar(nowMs = Date.now()) {
  const els = statusBarEls();
  if (!els || !els.text) return;
  if (!_statusSnapshot) return;   // 没读到过:保留占位,失败也不清
  els.text.textContent = statusText(_statusSnapshot, nowMs);
  const dotClass = statusDotClass(_statusSnapshot, nowMs);
  if (els.dot && els.dot.className !== dotClass) els.dot.className = dotClass;
}

/* 只有「状态发生变化」才播报:live region 不播报每 5 秒都会变的倒计时。
   首个快照只建立基线。风控开始/解除优先于「检查完成」。 */
function announceStatusChange(status, nowMs) {
  const cooldown = throttleMinutes(status, nowMs);
  const throttled = cooldown > 0;
  const finishedAt = Number(status.last_finished_at) || 0;
  const previous = _statusSeen;
  _statusSeen = { finishedAt, throttled };
  if (!_statusBaseline) { _statusBaseline = true; return; }
  if (throttled && !previous.throttled) {
    announce(`B 站风控中，约 ${cooldown} 分钟后自动重试`);
    return;
  }
  if (!throttled && previous.throttled) {
    announce('B 站风控已解除，追更恢复正常');
    return;
  }
  if (finishedAt > previous.finishedAt) {
    const enqueued = nonNegativeInt(status.last_enqueued);
    announce(enqueued > 0 ? `检查完成，新入队 ${enqueued} 条下载` : '检查完成，暂无新视频');
  }
}

function stopStatusPolling() {
  if (_statusTimer) {
    window.clearInterval(_statusTimer);
    _statusTimer = null;
  }
  if (_statusAbort) {
    _statusAbort.abort();
    _statusAbort = null;
  }
  _statusSeq += 1;
}

async function pollStatus() {
  // 切页兜底:即使 deactivate 没跑到,也绝不继续打本地接口。
  if (state.mode !== 'subs') { stopStatusPolling(); return; }
  const sequence = ++_statusSeq;
  if (_statusAbort) _statusAbort.abort();
  const controller = new AbortController();
  _statusAbort = controller;
  try {
    const status = await getJSON('/api/auto-refresh/status', { signal: controller.signal });
    if (sequence !== _statusSeq || state.mode !== 'subs') return;
    if (!status || status.ok === false) return;
    _statusSnapshot = status;
    const nowMs = Date.now();
    renderStatusBar(nowMs);
    announceStatusChange(status, nowMs);
  } catch (error) {
    // 静默分支:诊断信息不因一次抖动消失,也不弹轻提示(这不是用户的写操作)。
    if (isAbortError(error)) return;
  } finally {
    if (_statusAbort === controller) _statusAbort = null;
  }
}

function startStatusPolling() {
  stopStatusPolling();            // 幂等:重复进页/刷新不叠加 interval
  _statusBaseline = false;        // 每次进页重新建基线,不播报上次离开期间的变化
  if (!statusBarEls()) return;
  renderStatusBar();              // 缓存优先:先用上一份快照立刻出字
  if (state.mode !== 'subs') return;
  pollStatus();
  _statusTimer = window.setInterval(pollStatus, REFRESH_POLL_MS);
}

function refreshStatusNow() {
  if (state.mode !== 'subs') return;
  pollStatus();
}

function deactivateSubs() {
  cancelCachedLoads('subs');
  stopStatusPolling();
}

/* 搜索结果里的 UP 卡:后端搜索接口不带关注态(followed 恒 false)。
   逐卡调 /x/relation 会撞风控,这里复用**批量**状态接口:它读关注列表的
   10 分钟缓存做本地匹配,最多一次上游请求。
   失败就保持「关注」文案——点下去仍走 upToggleFollow 的真实写接口。 */
let _searchFollowSeq = 0;

async function hydrateSearchFollowState(users) {
  // safeDecimalId 返回的是**字符串**(已校验为正十进制),不要再做
  // Number.isInteger 过滤——那会把整批 mids 全滤掉,关注态永远不回填。
  const mids = (Array.isArray(users) ? users : [])
    .map(u => safeDecimalId(u && u.mid))
    .filter(Boolean);
  if (!mids.length) return;
  const seq = ++_searchFollowSeq;
  // 请求在途期间用户可能自己点了关注/取关:只回填「没被本地改过」的条目,
  // 否则慢响应会把用户的点击撤销掉。
  const baseline = new Map();
  for (const u of users) {
    const mid = safeDecimalId(u && u.mid);
    if (mid) baseline.set(String(mid), !!u.followed);
  }
  try {
    const statuses = {};
    for (let i = 0; i < mids.length; i += 200) {
      const chunk = mids.slice(i, i + 200);
      const result = await getJSON('/api/relation/status?mids=' + chunk.join(','));
      if (!result || !result.ok || !result.logged_in) continue;
      Object.assign(statuses, result.statuses || {});
    }
    if (seq !== _searchFollowSeq || !isSearchMode('subs')) return;
    let changed = false;
    for (const u of _mergedUps) {
      const key = String(u.mid);
      if (!(key in statuses)) continue;
      if (baseline.has(key) && baseline.get(key) !== Boolean(u.followed)) continue;
      const next = !!statuses[key];
      if (u.followed !== next) { u.followed = next; changed = true; }
    }
    if (changed) renderUps();
  } catch (error) {
    /* 关注态查不到不打断搜索:卡片仍是可用状态(点了会走真实写接口) */
  }
}

/* 搜索栏:回车搜全站 UP 主,点卡片上的「关注」即可直接关注(走同一套写接口)。 */
registerSearchTarget('subs', {
  kind: 'user',
  apply: (users, q) => {
    _mergedUps = users.map(u => ({ ...u, auto: false, local: false }));
    _mergedTotal = users.length;
    _truncated = false;
    _mergedShown = users.length;
    renderUps();
    const d = libDom();
    if (d.meta) d.meta.textContent = `搜索「${q}」· 命中 ${users.length} 个 UP 主`;
    hydrateSearchFollowState(_mergedUps);
  },
  /* 搜索结果翻页:去重后追加(同一个 UP 不重复出卡),再补这批的关注态。 */
  append: (users) => {
    const seen = new Set(_mergedUps.map(u => String(u.mid)));
    const fresh = (Array.isArray(users) ? users : [])
      .filter(u => u && !seen.has(String(u.mid)))
      .map(u => ({ ...u, auto: false, local: false }));
    if (!fresh.length) return;
    _mergedUps = _mergedUps.concat(fresh);
    _mergedTotal = _mergedUps.length;
    _mergedShown = _mergedUps.length;
    renderUps();
    hydrateSearchFollowState(fresh);
  },
  exit: () => loadSubscriptions(true),
});

registerPage('subs', {
  load: loadSubscriptions,
  retry: loadSubscriptions,
  // 顶栏刷新走这里:订阅是慢源,刷新必须绕过缓存(refreshSubs=force)
  refresh: refreshSubs,
  render: () => { renderUps(); maybeFillScreen(); },
  infinite: 'own',
  advanceChunk: advanceUps,
  chunk: () => upCardChunk(),
  actionBarVisible: () => false,
  emptyHint: (q) => q ? '没有匹配结果（试试其他关键词）' : '还没有订阅任何 UP',
  // 搜索态切视图时结果集是全量命中,直接整集展示;常态才走分块推进。
  onViewToggle: () => { _mergedShown = isSearchMode('subs') ? _mergedUps.length : 0; },
  deactivate: deactivateSubs,
});
