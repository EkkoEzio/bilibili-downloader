/* 卡片上的关注状态与关注/取关。

   为什么要批量、为什么要缓存:
   B 站 /x/relation 是逐个 UP 查的接口,一张列表十几张卡连打会把上游打成
   412 风控(实测触发过一次,冷却 10 分钟)。所以:
     · 状态一次性问后端(/api/relation/status?mids=...),后端自己复用
       关注列表的 10 分钟缓存做本地匹配,不额外发请求;
     · 前端按「这一批没查过的 mid」分页取,合并成一次;
     · 结果记在模块里,同一 UP 在所有页面/所有卡片共用一份状态。 */

import { postJSON } from './net.js';
import { toast } from './confirm.js';

const statusByMid = new Map();     // mid -> true / false
const pending = new Set();         // 已在途的 mid,防止重复请求
let flushTimer = null;
let queue = new Set();

/* 当前认证代际:incarnation:generation(与 login.js 的 _authVersion 同一口径,
   docs/architecture/02-frontend.md §10)。

   来源:login.js 的 auth:changed 事件 detail 带 incarnation + generation。
   事件只在**版本变化**时派发,所以本模块记的是「上一次看到的版本」。

   为什么放在本模块里而不是读 login.js 的私有变量:login.js 的
   _authVersion 是模块私有,跨模块读不到;而 auth:changed 已经是全站
   唯一的账号代际广播。为此新增全局可变状态(哪怕挂在 window 上)会把
   「谁是当前账号」变成第二份事实源——本模块自己记一份版本串就够了。

   初值 'unknown:0' 表示「还没见过任何版本」。它与真实版本(32 位十六进制
   incarnation + 数字代际)不可能相等,所以第一次 auth:changed 之后,
   在途批次必然与新版本对不上——正好是要丢弃的方向。 */
let authVersion = 'unknown:0';
let authUnknownSeq = 0;

function authVersionFromEvent(event) {
  const detail = (event && event.detail) || {};
  const incarnation = String(detail.incarnation || '');
  const generation = Number(detail.generation);
  if (!incarnation || !Number.isFinite(generation)) return '';
  return `${incarnation}:${generation}`;
}

/* 缓存只属于当前登录账号:切换账号/登出后必须清空,否则 A 已关注/B 未关注
   的 UP 会显示 A 的状态,点击胶囊就把取关请求发出去了(2026-11-23 审查)。

   在途批次无法撤回:所以每批请求在**发起时**记下认证版本,响应回来时版本
   不一致就整批丢弃(不入缓存、不改 DOM)——否则旧账号的关注态会被写回
   statusByMid 与卡片胶囊(2026-12-01 TECH-15)。 */
function clearAuthBoundCache() {
  statusByMid.clear();
  queue.clear();
  if (flushTimer) { clearTimeout(flushTimer); flushTimer = null; }
  document.querySelectorAll('.vi-follow').forEach((chip) => {
    delete chip.dataset.followed;
    delete chip.dataset.loggedOut;
    setChipState(chip, false);
  });
}
document.addEventListener('auth:changed', (event) => {
  const version = authVersionFromEvent(event);
  // 拿不到版本也必须换成一个**与旧值不同**的串:在途批次一律丢弃
  // (安全方向)。连着两次都拿不到版本时用自增序号区分,免得两个相同
  // 的哨兵值让在途批次「碰巧匹配」。
  authVersion = version || `unknown:${++authUnknownSeq}`;
  clearAuthBoundCache();
});

function setChipState(chip, followed) {
  chip.dataset.followed = followed ? '1' : '0';
  chip.setAttribute('aria-pressed', followed ? 'true' : 'false');
  chip.textContent = followed ? '已关注' : '关注';
  chip.classList.toggle('on', followed);
}

/* 一次收集 mid → 关注胶囊列表。原先每个 mid 都单独做一次全文档
   querySelectorAll,一张列表 N 个 UP 就是 N 次全页扫描(2026-11-22)。 */
function collectChipsByMid() {
  const map = new Map();
  for (const chip of document.querySelectorAll('.vi-follow[data-mid]')) {
    const mid = String(chip.dataset.mid || '');
    if (!mid) continue;
    let list = map.get(mid);
    if (!list) { list = []; map.set(mid, list); }
    list.push(chip);
  }
  return map;
}

function applyToDom(mid, followed, chipMap = null) {
  const chips = chipMap
    ? (chipMap.get(mid) || [])
    : document.querySelectorAll(`.vi-follow[data-mid="${mid}"]`);
  chips.forEach((chip) => setChipState(chip, followed));
}

async function flush() {
  flushTimer = null;
  const mids = [...queue].filter((mid) => !statusByMid.has(mid) && !pending.has(mid));
  queue = new Set();
  if (!mids.length) return;
  for (const mid of mids) pending.add(mid);

  // 发起时记下认证版本:这批请求是用哪个账号发的,响应回来时必须还是它。
  // 账号切换后 authVersion 变化 → 整批丢弃(不入缓存、不改 DOM)。
  const requestVersion = authVersion;

  // 一批最多 200 个(后端也有同样的上限);一张列表页远达不到
  const chunks = [];
  for (let i = 0; i < mids.length; i += 100) chunks.push(mids.slice(i, i + 100));
  for (const chunk of chunks) {
    try {
      const response = await fetch(
        `/api/relation/status?mids=${encodeURIComponent(chunk.join(','))}`,
        { headers: { Accept: 'application/json' } });
      const payload = await response.json();
      // 失败响应(ok:false 的 JSON,如 mids 超上限的 400)statuses 为空:
      // 不检查就把整批缓存成「未关注」,比不缓存更糟(2026-11-23 审查)。
      // 非法 JSON/网络错误走 catch 保持未知。
      //
      // 账号已切换时请求是旧账号发的,结果也绝不入缓存、更不改 DOM:
      // 逐块核对发起时的认证版本,不一致就整批丢弃
      // (2026-12-01 TECH-15;此前只有注释声称如此,代码里没有代际判断)。
      if (authVersion !== requestVersion) {
        // 丢弃后把这些 mid 放回队列:新账号下要重新查一次。
        // 必须显式放回——clearAuthBoundCache 清了缓存,页面重绘虽会重新排队,
        // 但 flush 的 pending 过滤器会把「上一批还在途」的 mid 吃掉,那次排队
        // 就丢了(结果是关注态永远停在未知)。
        for (const mid of chunk) queue.add(mid);
        continue;
      }
      const payloadOk = response.ok && payload && payload.ok !== false;
      const statuses = payloadOk && payload.statuses ? payload.statuses : {};
      const chipMap = collectChipsByMid();
      for (const mid of chunk) {
        const followed = !!statuses[mid];
        if (payloadOk) statusByMid.set(mid, followed);
        applyToDom(mid, followed, chipMap);
      }
      // 未登录时后端 logged_in=false,按钮保持「关注」,点了会提示
      if (payload && payload.logged_in === false) {
        document.querySelectorAll('.vi-follow').forEach((chip) => {
          chip.dataset.loggedOut = '1';
        });
      }
    } catch (error) {
      /* 查不到就保持未知,不影响卡片其它信息 */
    } finally {
      for (const mid of chunk) pending.delete(mid);
    }
  }
  // 上面丢弃的批次把 mid 放回了队列:必须再排一次定时器,否则这些 mid
  // 永远停在「未知」(下一次 refreshFollowChips 才会重新排队,可能不来)。
  if (queue.size && !flushTimer) {
    flushTimer = setTimeout(flush, 60);
  }
}

/* 渲染完一页后调用:把这一页还没查过的 UP 主攒成一批去问。 */
export function refreshFollowChips() {
  const chipMap = collectChipsByMid();
  if (!chipMap.size) return;
  for (const [mid, chips] of chipMap) {
    if (statusByMid.has(mid)) {
      const followed = statusByMid.get(mid);
      for (const chip of chips) setChipState(chip, followed);
      continue;
    }
    queue.add(mid);
  }
  if (!queue.size || flushTimer) return;
  flushTimer = setTimeout(flush, 60);   // 同一批渲染合并成一次请求
}

async function toggleFollow(chip) {
  const mid = String(chip.dataset.mid || '');
  if (!mid) return;
  if (chip.dataset.loggedOut === '1') {
    toast('请先在「账号」里登录,才能关注 UP 主');
    return;
  }
  const current = chip.dataset.followed === '1';
  const next = !current;
  chip.disabled = true;
  try {
    // requestJSON 在非 2xx 时抛 HttpError,失败走下面的 catch
    await postJSON('/api/relation/modify',
      { mid: Number(mid), action: next ? 'follow' : 'unfollow' });
    statusByMid.set(mid, next);
    applyToDom(mid, next);
    toast(next ? `已关注 ${chip.dataset.name || ''}` : `已取消关注 ${chip.dataset.name || ''}`);
  } catch (error) {
    toast(error.message || '关注操作失败');
  } finally {
    chip.disabled = false;
  }
}

document.addEventListener('click', (event) => {
  const chip = event.target.closest('.vi-follow');
  if (!chip) return;
  event.preventDefault();
  event.stopPropagation();
  toggleFollow(chip);
});

/* 关注 UP 页(或任何别处)改了关注关系后调这里,把卡片上的状态一起对上,
   否则同一 UP 在视频卡上还显示旧的「已关注」。 */
export function syncFollowState(mid, followed) {
  const key = String(mid || '');
  if (!key) return;
  statusByMid.set(key, !!followed);
  applyToDom(key, !!followed);
}
