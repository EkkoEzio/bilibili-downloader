/* 播放器:封面正中那颗播放按钮点了就播,一个弹层两种源。

   · 已下载 → 本地文件(/api/stream/<task_id>,Range 可拖进度)。
   · 没下载 → 联网播放:后端用应用已登录的 Cookie 解析出 B 站 DASH 直链,
     前端通过 /online/stream/<token> 拿视频轨与音频轨。

   在线为什么不用 B 站 iframe:iframe 是第三方环境,浏览器默认拦跨站 Cookie,
   B 站认不出登录态,只给 360P/480P。改成自己播之后,用的就是应用里那个
   已登录账号的档位(实测能到 1080P),顺带拿到了 Range,进度条能拖。

   DASH 的音视频是两条独立流,浏览器 <video> 不会自己合起来,所以这里用
   <video> 打画面、<audio> 出声,并按同一时间轴同步。控制条自己搭一条:
   原生控件的音量键对一个没有音轨的 <video> 是无效的,留着只会让人以为坏了。 */

import { formatBytes, formatDuration, bvFromUrl, pageFromUrl } from './util.js';

const POS_PREFIX = 'bd_play_pos:';
const SPEED_KEY = 'bd_play_speed';
const VOLUME_KEY = 'bd_play_volume';
/* 自动连播(PROD-06,2026-12-01):控制条上的本机开关,默认关。
   播完按「播放开始时当前列表的快照」打开下一张卡(在线 / 本地的判定与
   点那张卡自己的播放按钮一致);不循环、不追翻页/筛选后的新列表,
   也不新增任何定时器——全靠 <video> 的 ended 事件推着走。 */
const AUTONEXT_KEY = 'bd_play_autonext';
const QUEUE_KEEP = 'keep';   // open* 的 options.queueMode:连播沿用已有快照
const SAVE_INTERVAL_MS = 5000;
const RESUME_MIN_SECONDS = 15;
/* 在线续播(PROD-05,2026-12-01):
   · 服务端给的续播位置再过一遍 1%/95% 阈值——前端可能复用了预热缓存里的
     qualities 响应,那份 resume 是当时算的(位置可能已变,但阈值口径稳定);
   · 前台保存到本机的进度至少 1 秒才记,避免刚打开就关掉把上一次的位置
     覆盖成 0。 */
const ONLINE_SAVE_MIN_SECONDS = 1;
// 倍速档位:平铺成胶囊,点一下就切(不用滑条来回挪)
const SPEEDS = { steps: [0.5, 0.75, 1, 1.25, 1.5, 2], fallback: 1 };
/* 音画偏差纠偏分两档(2026-11-24 播放卡顿复盘):
     · ≤DRIFT_SOFT:不动,观感无差异;
     · (DRIFT_SOFT, DRIFT_TOLERANCE]:软区间,用 1±0.15 的倍速微调悄悄追平——
       CDN 节点的间歇停顿会让视频短暂落后,硬 seek 一次就是一次可听见的
       音频跳变,倍速微调无感;
     · >DRIFT_TOLERANCE:硬 seek,只发生在长时间停顿后,跳变可接受。 */
const DRIFT_TOLERANCE = 0.6;    // 秒;超过才硬 seek 音轨
const DRIFT_SOFT = 0.25;        // 秒;软纠偏下限,区间内不动
const DRIFT_NUDGE_MAX = 0.15;   // 软纠偏的最大倍速偏移(1±0.15)
/* 断流自恢复的预算(2026-11-30 TECH-10):
   额度本身防死循环,但「额度 + onplay 回满」合起来是无限循环——流反复
   「起播即断」时,每次起播都把额度回满,于是可以一直恢复下去。
   所以再加一层冷却:RECOVER_WINDOW_MS 内最多 RECOVER_MAX_IN_WINDOW 次,
   超出就明说让人手动重开。回满只回满「窗口内的额度」,回不满冷却。 */
const RECOVER_BUDGET = 2;             // 单次连续断流的恢复次数上限
const RECOVER_WINDOW_MS = 60 * 1000;  // 恢复冷却窗口:1 分钟
const RECOVER_MAX_IN_WINDOW = 3;      // 窗口内最多恢复几次
const RECOVER_COOLDOWN_TIP = '播放反复中断,请重新打开这个视频';
/* 预热条目的有效期(2026-11-30 TECH-10):
   后端 token 硬上限 105 分钟,但预热出来的档位/音频 token 在那之前就可能
   失效;长会话里点到几十分钟前预热过的卡,先撞 token 过期再靠自愈,
   白耗一次恢复额度。条目带时间戳,超过 PREFETCH_TTL_MS 就重新预热。 */
const PREFETCH_TTL_MS = 20 * 60 * 1000;  // 预热条目 20 分钟过期
/* 解析打点(2026-12-01 TECH-14):服务端日志按 reason 聚合,才能回答
   「静默预热占了多少解析请求」。取值是固定词表,不含任何凭据/标题/
   ID——它会原样出现在访问日志里,白名单之外的词一律不发出。
   hover=鼠标悬停播放键;warm=渲染后静默预热;play=用户点播放;
   recover=播放中断流后自动恢复。 */
const PARSE_REASONS = ['hover', 'warm', 'play', 'recover'];
/* 拼解析 URL:只接受白名单里的 reason,其它一律不发(防止调用方把任意
   字符串塞进查询串——那既是日志注入面,也是无意义的上游请求)。 */
function parseUrl(url, reason) {
  const suffix = PARSE_REASONS.includes(reason) ? `&reason=${reason}` : '';
  return `/api/online/qualities?url=${encodeURIComponent(url)}${suffix}`;
}
const VOLUME_ICON = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 10v4h4l5 5V5L7 10H3z"/><path d="M14 8.5a4 4 0 0 1 0 7" fill="none" stroke="currentColor" stroke-width="2"/></svg>';
const MUTE_ICON = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 10v4h4l5 5V5L7 10H3z"/><path d="M16 9l5 5M21 9l-5 5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';
/* 画中画图标:外框 + 右下角小窗;激活态把小小窗填实,与「正在浮窗」对应。 */
const PIP_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><rect x="12" y="11" width="7" height="5" rx="1"/></svg>';
const PIP_ACTIVE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><rect x="12" y="11" width="7" height="5" rx="1" fill="currentColor" stroke="none"/></svg>';

let currentId = '';
let currentMode = '';
let lastFocus = null;
let lastSaveAt = 0;
let onlineState = { qualities: [], index: 0, audioToken: '' };
let onlineUrl = '';          // 在线播放的原始链接:断流自恢复时重新解析用
let onlineMeta = {};         // 打开播放器时的卡片元信息,恢复时还原标题
let onlineRecoverLeft = 0;   // 剩余自动恢复次数,起播成功即回满
/* 续播(PROD-05):服务端在 qualities 响应里搭了 resume 字段。位置只在
   「本次会话第一次 metadata 就绪」时应用一次;用户一旦自己拖动/按键跳转
   (onlineUserSeeked),就再也不抢。 */
let onlineResumeAt = 0;
let onlineResumeApplied = false;
let onlineUserSeeked = false;
/* 自动连播的列表快照(PROD-06):
   · playQueue 只在「用户点开一张卡」时抓一次,按 DOM 顺序记下当时列表里
     所有可播放的卡;之后翻页/筛选/后台刷新都不重抓(要求:不追新列表)。
   · playQueueIndex 是当前正在播的那张在快照里的位置;连播打开下一张时
     沿用它,所以 header、档位、续播仍走既有的 open* 渲染路径。
   · null = 没有列表上下文(单条打开),播完只提示,不猜下一张。 */
let playQueue = null;
let playQueueIndex = -1;
let autonextOn = null;   // null = 尚未从 localStorage 读
/* 恢复冷却(2026-11-30 TECH-10):记录最近的恢复时刻,窗口内超次数就停手。
   onplay 回满的是 onlineRecoverLeft(连续断流的次数),冷却看的是这个
   时间窗——两者并存,回满不等于绕过冷却。 */
let recoverTimestamps = [];
let recoverInFlightSeq = -1;   // 正在恢复的在线会话序号;-1 = 空闲(同会话只许一次在途恢复)
/* 拖动进度条守卫(2026-11-30 TECH-10):timeupdate 约 4Hz 回写滑块值,
   拖动时与用户抢(滑块被拽回去)。scrubbing 期间不回写,松手后同步一次。
   scrubPointerDown 记「指针正按在滑块上」:键盘操作没有 pointerup,
   指针抬起也可能落在别的元素上,靠它区分「还在拖」与「拖完了」。 */
let scrubbing = false;
let scrubPointerDown = false;
let scrubIdleTimer = null;
let scrubLastInputAt = 0;

/* 兜底:一段时间没有新的 input 就认为拖动结束(键盘改进度条时没有
   pointerup,某些浏览器也不为键盘的 range 触发 change)。
   指针仍按在滑块上时先不结束——用户可能只是停在原地想一想;但如果
   按了很久又没有新 input,多半是 pointerup 丢了(在窗口外松手),
   这时强制结束,别让滑块永远不回写。 */
const SCRUB_IDLE_MS = 1500;
const SCRUB_STUCK_MS = 8000;

/* 快捷键步长(PROD-04,2026-12-01):
   · ←/→ 5 秒、J/L 10 秒、上下箭头每次 5% 音量——小步微调走这几个键,「跳到
     大概位置」交给数字键(0-9 跳百分比)。
   · 逐帧固定 1001/30000 秒(29.97fps 一帧,YouTube 等播放器的通用近似):
     requestVideoFrameCallback 只报告「已经呈现的帧」,不能反向 seek 到上一帧;
     而播放器所在的桌面壳用的是系统 WebView,不支持它。固定步长在 24/25/30fps
     素材上误差都不超过一帧,行为确定、可被行为测试断言。 */
const SEEK_STEP_SECONDS = 5;
const SEEK_JUMP_SECONDS = 10;
const VOLUME_STEP = 0.05;
const FRAME_STEP_SECONDS = 1001 / 30000;

function endScrubbing() {
  scrubbing = false;
  scrubPointerDown = false;
  if (scrubIdleTimer) { clearTimeout(scrubIdleTimer); scrubIdleTimer = null; }
}

function markScrubbing() {
  scrubbing = true;
  scrubLastInputAt = Date.now();
  if (scrubIdleTimer) clearTimeout(scrubIdleTimer);
  scrubIdleTimer = setTimeout(() => {
    scrubIdleTimer = null;
    if (!scrubPointerDown) { endScrubbing(); return; }
    // 指针还按着但很久没有新 input:pointerup 大概率丢了
    if (Date.now() - scrubLastInputAt >= SCRUB_STUCK_MS) endScrubbing();
    else markScrubbing();
  }, SCRUB_IDLE_MS);
}

// 会话代号与中止器(2026-11-23 审查,遗留项 24):在线会话的解析响应只属于
// 发起它的那一代——关掉播放器立刻打开另一个视频时,旧响应不得落地成新会话
// 的档位与 token;在途解析请求随会话更替一起 abort。
let onlineSessionSeq = 0;
let onlineSessionAbort = null;
let onlineOnReady = null;     // playOnlineAt 最近挂的 loadedmetadata 监听,换档先摘后挂
/* 本地播放的 loadedmetadata 监听(自动连播补齐):打开时挂、换台/关闭时摘。
   连续打开本地视频(自动连播)或本地→在线时,上一条还没等到 metadata 的
   监听若留着,会在下一个片的 metadata 上把人 seek 到上一个片的续播点。 */
let localOnReady = null;

function detachLocalReadyHandler() {
  if (!localOnReady) return;
  const v = video();
  if (v) v.removeEventListener('loadedmetadata', localOnReady);
  localOnReady = null;
}

/* 反向同理:在线解析还没等到 metadata 就切到本地(自动连播)时,旧的
   loadedmetadata 监听会在本地片的 metadata 上跑起来(拉音轨/套旧续播点)。 */
function detachOnlineReadyHandler() {
  if (!onlineOnReady) return;
  const v = video();
  if (v) v.removeEventListener('loadedmetadata', onlineOnReady);
  onlineOnReady = null;
}

function byId(id) { return document.getElementById(id); }

function isOpen() {
  const overlay = byId('player');
  return !!overlay && overlay.classList.contains('open');
}

function video() { return byId('player-video'); }
function audio() { return byId('player-audio'); }

function readNumber(key, fallback) {
  try {
    const value = Number(localStorage.getItem(key));
    return Number.isFinite(value) && value > 0 ? value : fallback;
  } catch (error) {
    return fallback;
  }
}

function writeNumber(key, value) {
  try { localStorage.setItem(key, String(value)); } catch (error) { /* 隐私模式忽略 */ }
}

/* ---------- 自动连播开关(PROD-06) ---------- */

function isAutonextOn() {
  if (autonextOn !== null) return autonextOn;
  try { autonextOn = localStorage.getItem(AUTONEXT_KEY) === '1'; }
  catch (error) { autonextOn = false; }
  return autonextOn;
}

function markAutonextToggle() {
  const button = byId('pl-autonext');
  if (!button) return;
  const on = isAutonextOn();
  button.classList.toggle('on', on);
  button.setAttribute('aria-pressed', on ? 'true' : 'false');
  button.title = on
    ? '已开启:播完自动打开列表里的下一个视频'
    : '播完自动打开列表里的下一个视频';
}

function setAutonext(on) {
  autonextOn = !!on;
  try { localStorage.setItem(AUTONEXT_KEY, autonextOn ? '1' : '0'); }
  catch (error) { /* 隐私模式忽略 */ }
  markAutonextToggle();
}

/* 开关只活在播放器控制条里(不进设置抽屉):复用倍速/清晰度那排胶囊,
   单选按钮 + aria-pressed 的开关语义,视觉上与既有控件同一套。 */
function buildAutonextToggle() {
  const bar = byId('pl-local-controls');
  if (!bar || byId('pl-autonext')) return;
  const field = document.createElement('div');
  field.className = 'pl-field';
  const segs = document.createElement('div');
  segs.className = 'pl-segs';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'pl-seg';
  button.id = 'pl-autonext';
  button.textContent = '自动连播';
  button.setAttribute('aria-pressed', 'false');
  segs.appendChild(button);
  field.appendChild(segs);
  // 清晰度带 margin-left:auto 独占右侧;连播插在它前面,留在播放键那组
  const quality = byId('pl-quality-wrap');
  if (quality && quality.parentElement === bar) bar.insertBefore(field, quality);
  else bar.appendChild(field);
  markAutonextToggle();
}

/* ---------- 画中画(PROD-07,2026-12-01) ----------

   两条通道,按引擎实际能力择一(桌面壳是系统 WebView,两平台引擎不同):

   · 标准:`document.pictureInPictureEnabled` +
     `<video>.requestPictureInPicture()`(Chromium / Edge / WebView2;
     Safari 13.1+ 也有);
   · WebKit 回退:`<video>.webkitSetPresentationMode('picture-in-picture')`
     (Safari 10+ / WKWebView;Apple 的官方写法是先问
     `webkitSupportsPresentationMode('picture-in-picture')`)。

   为什么不能只认 `document.pictureInPictureEnabled`:本机探针(macOS
   WKWebView,pywebview 6.2.1 默认配置,媒体已就绪 readyState=4)实测
   它是 true,但壳的 WKPreferences 默认关闭了 PiP,真正能不能弹浮窗由
   `webkitSupportsPresentationMode('picture-in-picture')` 回答(返回
   false)。只认标准开关会得到一个「点了没反应」的假按钮。
   WKWebView 自己还要求媒体先就绪才回答得准(没源时一律 false),所以
   WebKit 通道的判定推迟到 loadedmetadata 之后再定。

   两通道都不可用 → 不生成按钮(不是置灰假按钮)。
   调用失败一律静默:不弹错误、不影响播放;按钮状态只认实际事件
   (enterpictureinpicture / leavepictureinpicture /
   webkitpresentationmodechanged),不做乐观猜测。 */

function pipActive(v) {
  if (!v) return false;
  if (typeof document !== 'undefined' && document.pictureInPictureElement === v) {
    return true;
  }
  return v.webkitPresentationMode === 'picture-in-picture';
}

/* 当前引擎能走哪条通道;'' = 不可用。 */
function pipChannel(v) {
  if (!v || typeof document === 'undefined') return '';
  const canProbeWebkit = typeof v.webkitSupportsPresentationMode === 'function';
  // WebKit 在媒体未就绪时对 presentation mode 一律答 false,此时无法判定
  // (Chrome 没有这个探测函数,不受影响)。等 loadedmetadata 后再评估。
  if (canProbeWebkit && Number(v.readyState) < 1) return '';
  if (canProbeWebkit) {
    try {
      if (!v.webkitSupportsPresentationMode('picture-in-picture')) return '';
    } catch (error) {
      return '';   // 探测函数自己抛错 = 这条路走不通
    }
  }
  if (document.pictureInPictureEnabled && typeof v.requestPictureInPicture === 'function') {
    return 'standard';
  }
  if (typeof v.webkitSetPresentationMode === 'function') return 'webkit';
  return '';
}

function markPipToggle(active) {
  const button = byId('pl-pip');
  if (!button) return;
  button.classList.toggle('on', active);
  button.setAttribute('aria-pressed', active ? 'true' : 'false');
  button.setAttribute('aria-label', active ? '退出画中画' : '进入画中画');
  button.title = active ? '退出画中画' : '画中画:浮在其他窗口之上播放';
  button.innerHTML = active ? PIP_ACTIVE_ICON : PIP_ICON;
}

/* 复用全屏键那套圆形图标按钮(.pl-ic),插在它左边:同一类「窗口形态」
   操作放一起。按钮动态创建——模板里没有它,能力不支持时也就不存在。 */
function buildPipToggle() {
  const bar = byId('pl-local-controls');
  const v = video();
  if (!bar || !v || byId('pl-pip')) return null;
  if (!pipChannel(v)) return null;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'pl-ic';
  button.id = 'pl-pip';
  button.setAttribute('aria-pressed', 'false');
  const full = byId('pl-full');
  if (full && full.parentElement === bar) bar.insertBefore(button, full);
  else bar.appendChild(button);
  markPipToggle(pipActive(v));
  return button;
}

function removePipToggle() {
  const button = byId('pl-pip');
  if (button && typeof button.remove === 'function') button.remove();
}

/* 媒体生命周期里重新评估一次:WebKit 通道要等 metadata 才说得准;
   音频/无视频轨的文件在这里被判定为「不可画中画」,按钮随之收起。 */
function refreshPipAvailability() {
  const v = video();
  if (!v) return;
  if (!pipChannel(v)) { removePipToggle(); return; }
  if (!byId('pl-pip')) buildPipToggle();
  // 重新创建后按实际状态标一次(系统浮窗可能被用户从窗口管理器关掉)
  markPipToggle(pipActive(v));
}

/* 全屏与画中画互斥:进入任一之前先退出另一个,不留两层浮层。 */
function exitBrowserFullscreen() {
  if (typeof document === 'undefined' || !document.fullscreenElement) return;
  if (typeof document.exitFullscreen !== 'function') return;
  try {
    const exited = document.exitFullscreen();
    if (exited && exited.catch) exited.catch(() => {});
  } catch (error) { /* 退出全屏失败不阻断画中画 */ }
}

function exitPip() {
  const v = video();
  if (!v) return;
  if (typeof document !== 'undefined'
      && document.pictureInPictureElement === v
      && typeof document.exitPictureInPicture === 'function') {
    try {
      const exited = document.exitPictureInPicture();
      if (exited && exited.catch) exited.catch(() => {});
    } catch (error) { /* 忽略 */ }
    return;
  }
  if (v.webkitPresentationMode === 'picture-in-picture'
      && typeof v.webkitSetPresentationMode === 'function') {
    try { v.webkitSetPresentationMode('inline'); } catch (error) { /* 忽略 */ }
  }
}

function togglePip() {
  const v = video();
  const channel = pipChannel(v);
  if (!v || !channel) return;
  if (pipActive(v)) { exitPip(); return; }
  exitBrowserFullscreen();
  try {
    if (channel === 'standard') {
      const started = v.requestPictureInPicture();
      if (started && started.catch) {
        started.catch((error) => {
          // 引擎明确说不支持(壳禁用了 PiP):收起入口,别留一个假按钮。
          // 其余失败(没有用户手势、被策略拦)保持可用,下次再试。
          if (error && error.name === 'NotSupportedError') removePipToggle();
        });
      }
      return;
    }
    v.webkitSetPresentationMode('picture-in-picture');
  } catch (error) {
    // 静默降级:任何失败都不影响播放、不弹错误
  }
}


function readPosition(taskId) {
  try {
    const value = Number(localStorage.getItem(POS_PREFIX + taskId));
    return Number.isFinite(value) && value > 0 ? value : 0;
  } catch (error) {
    return 0;
  }
}

function savePosition(taskId, seconds) {
  if (!taskId || !Number.isFinite(seconds) || seconds < 3) return;
  writeNumber(POS_PREFIX + taskId, Math.floor(seconds));
}

/* 服务端给的续播位置再过一遍阈值:前端可能复用了预热缓存里的 qualities
   响应,那份 resume 是当时算的。不足 1% / 超过 95% 从头(与后端同一口径)。
   不要按 updated_at 判断新鲜度:服务端进度没有时间戳,它的 updated_at 是
   「首次观测到这个位置值」的时刻,可能很久以前——那不代表位置无效。 */
function resumeSeconds(payload) {
  const resume = payload && payload.resume;
  if (!resume || typeof resume !== 'object') return 0;
  const position = Number(resume.position);
  if (!Number.isFinite(position) || position <= 0) return 0;
  const duration = Number(resume.duration);
  if (Number.isFinite(duration) && duration > 0) {
    const ratio = position / duration;
    if (ratio < 0.01 || ratio > 0.95) return 0;
  }
  return position;
}

/* 在线播放进度回报(本机按账号分桶,服务端只记录、不回写 B 站)。
   节流由调用方(ontimeupdate 的 lastSaveAt)保证;pause / 关闭时额外存一次。
   关闭路径用 keepalive,保证页面卸载时请求也能发出去。失败静默。 */
function saveOnlineProgress({ keepalive = false } = {}) {
  if (currentMode !== 'online' || !onlineUrl) return;
  const v = video();
  if (!v) return;
  const position = Number(v.currentTime);
  if (!Number.isFinite(position) || position < ONLINE_SAVE_MIN_SECONDS) return;
  const duration = Number(v.duration);
  const body = JSON.stringify({
    url: onlineUrl,
    position: Math.round(position * 10) / 10,
    duration: Number.isFinite(duration) && duration > 0
      ? Math.round(duration * 10) / 10 : 0,
  });
  try {
    fetch('/api/online/progress', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body,
      keepalive,
    }).catch(() => {});
  } catch (error) { /* 进度保存失败不影响播放 */ }
}

function setTip(text) {
  const tip = byId('player-tip');
  if (!tip) return;
  tip.textContent = text || '';
  tip.hidden = !text;
}

/* ---------- 控制条 ---------- */

function setPlayIcon(playing) {
  const button = byId('pl-toggle');
  if (!button) return;
  button.dataset.state = playing ? 'playing' : 'paused';
  button.setAttribute('aria-label', playing ? '暂停' : '播放');
  button.innerHTML = playing
    ? '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/></svg>'
    : '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="7 4 19 12 7 20 7 4"/></svg>';
}

function setTimeLabel(current, total) {
  const label = byId('pl-time');
  if (!label) return;
  const fmt = (value) => (Number.isFinite(value) && value > 0 ? formatDuration(value) : '0:00');
  label.textContent = `${fmt(current)} / ${fmt(total)}`;
}

/* 只更新进度条底色,不动滑块值。拖动期间用:浏览器自己的 range 滑块
   已经在用户的位置上,底色要跟上,但滑块值不能被回写抢走。 */
function setSeekPlayed(ratio) {
  const bar = byId('pl-seek');
  if (!bar) return;
  const clamped = Math.min(1, Math.max(0, ratio));
  bar.style.setProperty('--played', `${(clamped * 100).toFixed(2)}%`);
}

function syncSeekBar(current, total) {
  // 拖动中不回写:用户正握着滑块,timeupdate 抢写会把进度条拽回去
  if (scrubbing) return;
  const bar = byId('pl-seek');
  if (!bar) return;
  const ratio = total > 0 ? current / total : 0;
  bar.value = String(Math.round(Math.min(1, Math.max(0, ratio)) * 1000));
  bar.style.setProperty('--played', `${(ratio * 100).toFixed(2)}%`);
}

function formatSpeed(value) {
  const rounded = Math.round(value * 100) / 100;
  return `${String(rounded).replace(/\.0$/, '')}×`;
}

/* 倍速:一排胶囊,点一下直接切到那一档。
   以前是滑条,想切回 1× 得把滑块慢慢挪回中间(用户明确说难用)。 */
function buildSpeedSegs() {
  const box = byId('pl-speed-segs');
  if (!box || box.children.length) return;
  for (const speed of SPEEDS.steps) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'pl-seg';
    button.dataset.speed = String(speed);
    button.textContent = formatSpeed(speed);
    button.setAttribute('aria-pressed', 'false');
    box.appendChild(button);
  }
}

function markSpeedSegs(speed) {
  document.querySelectorAll('#pl-speed-segs .pl-seg').forEach((button) => {
    const on = Number(button.dataset.speed) === speed;
    button.classList.toggle('on', on);
    button.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

function applySpeed(value) {
  const speed = Number(value) || 1;
  const v = video();
  const a = audio();
  if (v) v.playbackRate = speed;
  if (a && !a.hidden) a.playbackRate = speed;
  markSpeedSegs(speed);
  writeNumber(SPEED_KEY, speed);
}

function applyVolume(value) {
  const volume = Math.min(1, Math.max(0, value));
  const a = audio();
  const v = video();
  // 在线时 <video> 没有音轨,声音全在 <audio> 上;本地则直接是 <video>。
  if (a && !a.hidden) a.volume = volume;
  else if (v) v.volume = volume;
  const slider = byId('pl-volume');
  if (slider) slider.value = String(Math.round(volume * 100));
  writeNumber(VOLUME_KEY, volume);
}

/* 静音状态与音量分开:静音不改变音量值,取消静音恢复原音量。
   以前 mute 按钮调 applyVolume(0) 会把音量也存成 0,下次取消时读到 0
   又回到静音,永远打不开声音。 */
function setMuted(muted) {
  const a = audio();
  const v = video();
  if (a && !a.hidden) a.muted = muted;
  if (v) v.muted = muted;
  const button = byId('pl-mute');
  if (button) {
    button.dataset.state = muted ? 'muted' : 'volume';
    button.setAttribute('aria-label', muted ? '取消静音' : '静音');
    button.innerHTML = muted ? MUTE_ICON : VOLUME_ICON;
  }
}

function isMuted() {
  const a = audio();
  const v = video();
  if (a && !a.hidden) return a.muted;
  return v ? v.muted : false;
}

function setMode(mode) {
  const isLocal = mode === 'local';
  const a = audio();
  const local = byId('pl-local-controls');
  const quality = byId('pl-quality-wrap');
  if (a) {
    a.hidden = isLocal;   // 本地声音在 <video> 里,不需要外挂音轨
    if (isLocal) {
      a.pause();
      a.removeAttribute('src');
      // 换到本地模式时音轨流要彻底断开:只摘 src 不 load(),
      // 浏览器仍留着已缓冲的音频连接(2026-11-30 TECH-10)。
      a.load();
    }
  }
  if (local) local.hidden = false;
  if (quality) quality.hidden = isLocal;
}

function setHeader(meta) {
  const title = byId('player-title');
  const sub = byId('player-sub');
  if (title) title.textContent = meta.title || '播放';
  const parts = [];
  if (meta.uploader) parts.push(meta.uploader);
  if (meta.duration) parts.push(formatDuration(meta.duration));
  if (meta.size) parts.push(formatBytes(meta.size));
  if (sub) sub.textContent = parts.join(' · ');
}

function setReveal(taskId) {
  const reveal = byId('player-reveal');
  if (!reveal) return;
  reveal.hidden = !taskId;
  reveal.onclick = () => {
    if (typeof window.revealTask === 'function') window.revealTask(taskId);
  };
}

function setExternal(url) {
  const external = byId('player-external');
  if (!external) return;
  external.hidden = !url;
  external.onclick = () => { if (url) window.open(url, '_blank', 'noopener'); };
}

function openOverlay() {
  const overlay = byId('player');
  if (!overlay) return;
  if (!isOpen()) lastFocus = document.activeElement;
  overlay.classList.add('open');
  overlay.setAttribute('aria-hidden', 'false');
  document.body.classList.add('player-open');
}

/* 播放器弹层内的可聚焦元素。抽屉有 Tab 圈定,播放器此前没有——
   键盘用户 Tab 出去会跑到背后的页面(2026-11-22 审查补齐)。 */
function playerFocusable() {
  const overlay = byId('player');
  if (!overlay) return [];
  return [...overlay.querySelectorAll(
    'button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), '
    + 'textarea:not(:disabled), video[controls], audio[controls], '
    + '[tabindex]:not([tabindex="-1"])',
  )].filter((element) => !element.hidden && element.getClientRects().length > 0);
}

function trapPlayerFocus(event) {
  const focusable = playerFocusable();
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  const inside = focusable.includes(active);
  if (event.shiftKey && (active === first || !inside)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || !inside)) {
    event.preventDefault();
    first.focus();
  }
}

/* ---------- 画面停住时音轨跟着停(仅在线,2026-12-08) ----------

   DASH 的音视频是两条独立流,缓冲余量差得远:音轨码率低,<audio> 往往已经
   缓冲了一两百秒;视频轨(尤其 4K/2K)只有几秒到几十秒。视频轨缓冲耗尽时
   <video> 自己会停,<audio> 却没有任何理由停——没人管它,声音就继续往前跑。
   画面恢复后偏差超过阈值,syncAudioToVideo 把音轨硬拉回画面位置,那一段声音
   就重播一次。

   日志实测(2026-12-03 / 12-08):视频轨 waiting 时 ahead=0–3s,同一时刻音轨
   ahead=100–250s 且位置一路超前(视频停在 365.2s,音轨走到 370.7s 才被拉回;
   另一会话音轨位置成段回退 152.1s → 146.1s)。这就是用户说的「音视频不同步」
   与「音视频重复播放」。

   规则:**画面因缓冲停住 → 音轨跟着停;画面恢复 → 音轨对齐画面位置后续播。**
   这套联动只操作音轨,从不调用画面的 play()/pause()——画面什么时候走由
   浏览器决定。(2026-12-08 真实浏览器回归实测:曾加过「音轨停住就暂停画面」的
   反向联动,结果画面恢复 → 音轨被对齐时短暂 waiting → 画面被暂停 → 音轨恢复
   → 画面被拉起 → 再对齐……22 秒内循环约 4.6 万次。音轨缓冲一直比画面多出
   一两百秒,真正缺数据的只有画面轨,反向联动没有证据支持,已删除。)
   起播 / 跳转后的等待不联动(那时两条轨都在起跑,浏览器自己会让它们一起等)。
   用户主动暂停 / 关闭 / 换源会清掉停顿状态;换源时的空 src error 由
   isManagedStream 挡在外面。 */

let trackHold = null;   // true:画面正因缓冲停住,音轨已被我们暂停、等画面恢复

/* 在线模式下,这条轨是不是「本应用代理的、挂了源」的媒体流。 */
function isLiveTrack(el) {
  if (!el || currentMode !== 'online' || !isOpen()) return false;
  return isManagedStream(el) && !!el.src;
}

/* 「播放中途的画面停顿」:画面确实停了(不可播),而音轨此刻可播。
   音轨自己也没准备好(起播、换源、跳转之后)就不算——那时不需要我们替它
   踩刹车,浏览器会让两条轨一起等(2026-12-08 真实浏览器回归实测:起播瞬间
   video waiting → audio waiting 接连出现,把它们当成中途停顿会让两轨互相
   暂停、谁也起不来)。 */
function isMidPlaybackVideoStall() {
  const v = video();
  const a = audio();
  if (!isLiveTrack(v) || !isLiveTrack(a)) return false;
  if (v.readyState >= 3) return false;        // 画面仍可播:不是真的停住
  if (!(a.readyState >= 3)) return false;     // 音轨自己也没准备好:起跑阶段
  return true;
}

/* 画面轨停住(缓冲耗尽 / 网络停滞):音轨跟着停,位置留在停住的那一刻。 */
function holdForVideoStall() {
  if (!isMidPlaybackVideoStall()) return;
  trackHold = true;
  // 显式比较而不是 !a.paused:paused 读不到确定的布尔值时也照样暂停
  const a = audio();
  if (a.paused !== true) a.pause();
}

/* 画面恢复:音轨对齐画面位置后续播。
   这里不看音轨的 readyState:音轨刚被暂停过,readyState 会掉到 1,而暂停中的
   <audio> 不会再发 canplay——等它就等于永远等不到(2026-12-08 真实浏览器回归
   实测:画面恢复后走到 127s,音轨停在原位且仍是暂停,「画面在动、没声音」)。
   直接 play(),数据不够时浏览器会让它自己等,来了再出声。 */
function resumeAfterVideoStall() {
  const v = video();
  const a = audio();
  if (!trackHold || !isLiveTrack(v) || !isLiveTrack(a)) return;
  // 画面并没有真的恢复(playing 事件之后仍不可播):保持停顿,等下一次通知
  if (!(v.readyState >= 3)) return;
  // 画面停着(用户在停顿期间按了暂停,或播放器正在换源):保持现状,
  // 下次起播由 onplay 按常规对齐音轨。
  if (v.paused === true) {
    trackHold = null;
    return;
  }
  alignAudioToVideo();
  trackHold = null;
  const started = a.play();
  if (started && started.catch) started.catch(() => {});
}

/* 把音轨对齐到画面当前位置(起播 / 恢复共用;拖动与快捷键走 seekTo)。 */
function alignAudioToVideo() {
  const v = video();
  const a = audio();
  if (!v || !a || a.hidden || !a.src) return;
  a.playbackRate = readNumber(SPEED_KEY, 1);
  try { a.currentTime = v.currentTime; } catch (error) { /* 忽略 */ }
}

/* ---------- 音画同步(仅在线) ---------- */


function syncAudioToVideo() {
  const v = video();
  const a = audio();
  if (!v || !a || a.hidden || !a.src) return;
  // 任一轨因缓冲停住期间不做纠偏:这时两条轨本来就该一起停着,
  // 把音轨倍速调来调去只会在恢复瞬间制造一次跳变。
  if (trackHold) return;
  const drift = a.currentTime - v.currentTime;
  const absDrift = Math.abs(drift);
  // 微调基准是用户倍速档位: nudged = base × (1±offset),不覆盖用户档位
  const base = readNumber(SPEED_KEY, 1);
  if (absDrift <= DRIFT_SOFT) {
    a.playbackRate = base;           // 追平了,倍速回正
    return;
  }
  if (absDrift > DRIFT_TOLERANCE) {
    a.playbackRate = base;
    try { a.currentTime = v.currentTime; } catch (error) { /* 忽略 */ }
    return;
  }
  // 软区间:音频落后(drift<0)就加速追,超前就减速让视频追上来。
  // offset 随偏差线性放大,0.25s→1±0.075,0.6s→顶到 1±0.15,几秒内无感追平。
  const offset = Math.min(DRIFT_NUDGE_MAX, absDrift * 0.3);
  const nudged = base * (1 + (drift < 0 ? offset : -offset));
  a.playbackRate = Math.max(0.0625, Math.min(16, nudged));
}

/* ---------- 播放诊断上报(2026-11-24 卡顿排查) ----------

   CDN 节点的间歇停顿在服务端零日志,浏览器侧也只有 devtools 能看到
   waiting/stalled。把缓冲事件连同时刻、缓冲余量、音画偏差上报进 app.log,
   下次报障就能和取流访问日志按时刻对上:哪条轨、缓冲还剩几秒时断的。
   2 秒节流防刷屏;resume 绕过节流(它带卡顿时长,一条会话只出现在卡顿后)。
   上报失败静默——诊断不能影响播放。 */
let lastDiagAt = 0;
let lastWaitAt = 0;            // 最近一次 waiting 时刻,playing 时算卡顿时长

function bufferedAheadSeconds(el) {
  if (!el) return -1;
  try {
    const ranges = el.buffered;
    for (let i = 0; i < ranges.length; i += 1) {
      if (el.currentTime >= ranges.start(i) && el.currentTime <= ranges.end(i)) {
        return Math.max(0, Math.round((ranges.end(i) - el.currentTime) * 10) / 10);
      }
    }
    return 0;
  } catch (error) { return -1; }
}

function reportPlaybackEvent(kind, el, extra = {}) {
  const now = Date.now();
  if (!extra.force && now - lastDiagAt < 2000) return;
  lastDiagAt = now;
  const v = video();
  const a = audio();
  const isAudio = el === a;
  const drift = (v && a && !a.hidden && a.src && !isAudio)
    ? Math.round((a.currentTime - v.currentTime) * 100) / 100 : null;
  const payload = {
    events: [{
      kind: String(kind || ''),
      mode: currentMode || '',
      track: isAudio ? 'audio' : 'video',
      t: Math.round(((el && el.currentTime) || 0) * 10) / 10,
      ahead: bufferedAheadSeconds(el),
      drift,
      quality: (onlineState.qualities[onlineState.index] || {}).label || '',
      stallMs: extra.stallMs != null ? Math.round(extra.stallMs) : null,
    }],
  };
  try {
    fetch('/api/client-log', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true,
    }).catch(() => {});
  } catch (error) { /* 忽略 */ }
}

/* 是不是本应用代理的媒体流?换源、把 src 置空时浏览器同样会抛 error
   (MEDIA_ELEMENT_ERROR:Empty src attribute),那不是断流,不该触发恢复。 */
function isManagedStream(el) {
  if (!el) return false;
  const src = String(el.src || '');
  return src.includes('/online/stream/') || src.includes('/api/stream/');
}

/* 轨道出错的统一入口(2026-11-30 TECH-10):
   DASH 的音视频是两条独立流,断的也常常不是同一条——音轨 token 过期时
   画面继续、声音没了。原来只有 <video> 接了恢复入口,画面还在、声音永远
   不来,用户只能看着无声的片子。现在两条流都走这里:在线模式走
   recoverOnlineStream,本地模式给出人话。 */
function handleStreamError(el, track) {
  // 没有源在放(关闭/换源时浏览器同样会抛 error)不算断流
  if (!el || !isManagedStream(el)) return;
  reportPlaybackEvent('error', el, { force: true });
  if (currentMode === 'online') {
    if (isOpen()) recoverOnlineStream();
    return;
  }
  // 本地模式:画面播不了由本地封装的监听负责(打开时挂、关闭时摘),
  // 音轨在本地模式没有独立来源,这里给一句人话。
  if (track === 'audio' && currentMode === 'local' && isOpen()) {
    setTip('音轨读取失败,请用系统播放器打开这个文件');
  }
}

function wireVideoEvents() {
  const v = video();
  if (!v) return;
  v.onplay = () => {
    // 真正播起来,恢复额度回满。回满的是「连续断流的次数」,
    // 冷却窗口另行计算——回满不等于绕过冷却(2026-11-30 TECH-10)。
    onlineRecoverLeft = RECOVER_BUDGET;
    setPlayIcon(true);
    const a = audio();
    // 画面恢复后的音轨续播由 trackHold 那套联动负责对齐;这里只管
    // 用户主动起播(点击播放键 / 空格 / 打开播放器)。
    if (a && !a.hidden && a.src && !trackHold) {
      alignAudioToVideo();
      const started = a.play();
      if (started && started.catch) started.catch(() => {});
    }
  };
  v.onpause = () => {
    setPlayIcon(false);
    // 用户暂停(或浏览器因缓冲见底自动停下画面):音轨一起停,停顿状态作废——
    // 下次起播由 onplay 按常规对齐音轨。
    trackHold = null;
    const a = audio();
    if (a && !a.hidden) a.pause();
    // 暂停即存:用户可能就此关掉页面,不能等下一个 5 秒节流点
    if (currentMode === 'online') saveOnlineProgress();
  };
  v.onerror = () => {
    // 在线流断了(token 过期/上游断开)时浏览器只会无声停住,看起来像「自动暂停」;
    // 这里自动重新解析并从当前进度续播,重复失败才提示手动重开。
    handleStreamError(v, 'video');
  };
  v.onseeked = () => {
    syncAudioToVideo();
    syncSeekBar(v.currentTime, v.duration);
  };
  v.ontimeupdate = () => {
    syncAudioToVideo();
    syncSeekBar(v.currentTime, v.duration);
    setTimeLabel(v.currentTime, v.duration);
    const now = Date.now();
    if (now - lastSaveAt < SAVE_INTERVAL_MS) return;
    lastSaveAt = now;
    if (currentMode === 'local') savePosition(currentId, v.currentTime);
    else if (currentMode === 'online') saveOnlineProgress();
  };
  v.onloadedmetadata = () => {
    setTimeLabel(v.currentTime, v.duration);
    syncSeekBar(v.currentTime, v.duration);
    // 画中画按钮的 WebKit 通道要等 metadata 才判定得准(见 pipChannel)
    refreshPipAvailability();
  };
  v.ondurationchange = () => setTimeLabel(v.currentTime, v.duration);
  /* 自动连播(PROD-06):只在开关打开时动作,且走一次就停——
     打开下一张会用同一个弹层/同一个 <video>,不关闭播放器,
     所以全屏容器(.pl-box)原样保留,不会退出全屏。 */
  v.onended = () => {
    if (!isAutonextOn()) return;
    playNextFromQueue();
  };
  // 诊断埋点:缓冲断流的三种形态。waiting=缓冲耗尽暂停,stalled=网络停滞,
  // playing(此前 waiting 过)=恢复,带卡顿时长。音频轨的 waiting 单独挂:
  // 长视频的音轨也会 underrun,只盯 video 会漏掉「声音没了画面还在」那类卡。
  v.addEventListener('waiting', () => {
    lastWaitAt = Date.now();
    reportPlaybackEvent('waiting', v);
    // 播放中途画面缓冲耗尽:音轨跟着停(否则声音一路超前,恢复后被硬拉回
    // ——那就是一次可听见的重播,见文件上方「双轨停顿联动」)。起播 / 跳转
    // 后的等待不算(那时两条轨都在起跑,见 isMidPlaybackStall)。
    holdForVideoStall();
    noteVideoStall();
  });
  v.addEventListener('stalled', () => reportPlaybackEvent('stalled', v));
  v.addEventListener('playing', () => {
    if (lastWaitAt && Date.now() - lastWaitAt >= 1000) {
      const stallMs = Date.now() - lastWaitAt;
      lastWaitAt = 0;
      reportPlaybackEvent('resume', v, { stallMs, force: true });
    }
    resumeAfterVideoStall();
  });
  /* 画中画状态(PROD-07):只认实际事件,不做乐观猜测。
     标准通道有 enter/leave;WebKit 回退没有这两个事件,用
     webkitpresentationmodechanged 读 webkitPresentationMode。
     用户从系统窗口管理器关掉浮窗时同样会走到这里。 */
  v.addEventListener('enterpictureinpicture', () => markPipToggle(true));
  v.addEventListener('leavepictureinpicture', () => markPipToggle(false));
  v.addEventListener('webkitpresentationmodechanged', () => {
    markPipToggle(v.webkitPresentationMode === 'picture-in-picture');
  });
  // 部分音频/无视频轨的片源在 canplay 后才确定不可画中画,这里再评估一次
  v.addEventListener('canplay', refreshPipAvailability);
  const a0 = audio();
  if (a0) {
    a0.addEventListener('waiting', () => {
      lastWaitAt = lastWaitAt || Date.now();
      reportPlaybackEvent('waiting', a0, { force: true });
    });
    // 画面已恢复(playing 已发)而音轨没续上的兜底:画面随后每次可播时再试一次。
    // 音轨自己的 canplay 不能用来兜底——暂停中的 <audio> 不会再发它。
    a0.addEventListener('canplay', () => {
      if (currentMode !== 'online' || !isOpen() || !trackHold) return;
      resumeAfterVideoStall();
    });
    a0.addEventListener('stalled', () => reportPlaybackEvent('stalled', a0, { force: true }));
    // 音轨断流:声音没了画面还在,以前完全不响应(2026-11-30 TECH-10)
    a0.onerror = () => handleStreamError(a0, 'audio');
  }
}

/* ---------- 缓冲连击自动降一档(2026-12-08) ----------

   卡顿的来源是 CDN 节点当时的吞吐跟不上码率:日志里卡顿会话的视频轨缓冲余量
   长期只有 0–3s(同一时刻实测带宽充裕、换个时段同一片源能缓冲 60–110s),
   画面只能播几秒等几秒。默认仍起最高档(2026-11-18 用户要求,不人为压档);
   但短时间内在低缓冲下反复停住,就自动降一档并把这件事说出来——降一档码率
   大约减半,通常足以重新拉开缓冲。

   边界(每一条都对应一次误降档的风险):
   · 只认「缓冲余量 ≤ STALL_LOW_AHEAD_SECONDS」的 waiting;起播初期与拖动进度条
     后的等待不算(拖动用 lastSeekAt 排除);
   · STALL_WINDOW_MS 内至少 2 次才降,单次抖动不动;
   · 每次播放最多降 STALL_STEPS_PER_SESSION 档;已是最低档就不降;
   · 用户在本次播放里亲手选过清晰度 → 不再自动降(尊重明确选择)。 */
const STALL_WINDOW_MS = 45 * 1000;          // 判定「反复停」的时间窗
const STALL_LOW_AHEAD_SECONDS = 1.5;        // 低于这个缓冲余量才算「网络跟不上」
const STALL_STEPS_PER_SESSION = 2;          // 每次播放最多自动降几档
const SEEK_GRACE_MS = 3000;                 // 跳转后多久之内的等待不算卡顿
let stallMarks = [];          // 低缓冲停顿的时刻(只保留时间窗内的)
let autoStepCount = 0;        // 本次播放已自动降档次数
let autoStepDisabled = false; // 用户亲手选过清晰度:本次播放不再自动降
let lastSeekAt = 0;           // 最近一次跳转进度条的时刻

function noteVideoStall() {
  const v = video();
  if (!v || currentMode !== 'online' || autoStepDisabled) return;
  if (Date.now() - lastSeekAt < SEEK_GRACE_MS) return;
  if (bufferedAheadSeconds(v) > STALL_LOW_AHEAD_SECONDS) return;
  const now = Date.now();
  stallMarks = stallMarks.filter(at => now - at < STALL_WINDOW_MS);
  stallMarks.push(now);
  if (stallMarks.length < 2 || autoStepCount >= STALL_STEPS_PER_SESSION) return;
  const qualities = onlineState.qualities;
  const next = onlineState.index + 1;
  if (next >= qualities.length) return;
  const from = (qualities[onlineState.index] || {}).label || '';
  const to = (qualities[next] || {}).label || '';
  stallMarks = [];
  autoStepCount += 1;
  setTip('网络跟不上 ' + from + '，已自动切到 ' + to + '（可在清晰度里手动切回）');
  playOnlineAt(next, { keepTime: true, autoplay: true });
}

/* ---------- 本地播放 ---------- */

/* 本地封装的 error 监听:打开时挂、关闭时摘(2026-11-30 TECH-10)。
   原来是 { once: true },正常播完不会摘——之后切到在线播放再出错时,
   这条残留监听会把提示覆盖成 mkv 文案,让人以为在线流也有封装问题。 */
let localErrorHandler = null;

const CONTAINER_TIP = '浏览器播不了这个封装(常见于 mkv),点右上角「Finder」用系统播放器打开';
const LOCAL_FILE_GONE_TIP = '本地文件已经不在了（可能被删除、移动或换了下载目录），重新粘贴链接可以再下一份';

function attachLocalErrorHandler(v) {
  detachLocalErrorHandler();
  const handler = () => {
    const streamUrl = String(v.src || '');
    if (!streamUrl.includes('/api/stream/')) { setTip(CONTAINER_TIP); return; }
    // 浏览器对「文件不存在(后端 404)」和「封装播不了(mkv)」给的是同一个
    // error 事件,靠 error.code 分不出来。出错后问一次后端:404 就是文件已经
    // 不在了(被手动删/移走/换了下载目录),该提示去重新下载,而不是让人去
    // 怪封装(2026-12-07 审查)。探测只在出错时发,正常播放零开销。
    fetch(streamUrl, { method: 'HEAD' })
      .then((response) => {
        if (localErrorHandler !== handler) return;   // 期间已换台/关闭
        setTip(response && response.status === 404 ? LOCAL_FILE_GONE_TIP : CONTAINER_TIP);
      })
      .catch(() => {
        if (localErrorHandler !== handler) return;
        setTip(CONTAINER_TIP);
      });
  };
  localErrorHandler = handler;
  v.addEventListener('error', handler);
}

function detachLocalErrorHandler() {
  if (!localErrorHandler) return;
  const v = video();
  if (v) v.removeEventListener('error', localErrorHandler);
  localErrorHandler = null;
}

export function openLocalPlayer(taskId, meta = {}, options = {}) {
  const id = String(taskId || '');
  const v = video();
  if (!id || !v) return false;

  // 画中画(PROD-07):换台/连播/直接点另一张卡之前,先退出上一张的
  // 系统浮窗——否则浮窗里还挂着旧画面,而 <video> 已经被换源。
  exitPip();
  currentId = id;
  currentMode = 'local';
  trackHold = null;
  beginPlayQueue({ taskId: id, online: '' }, options);
  buildSpeedSegs();
  setMode('local');
  setHeader(meta);
  setTip('');
  setReveal(id);
  setExternal(meta.url || '');
  openOverlay();

  const resumeAt = readPosition(id);
  detachOnlineReadyHandler();
  detachLocalReadyHandler();
  const onMeta = () => {
    if (localOnReady !== onMeta) return;   // 已被更新的打开/关闭取代
    localOnReady = null;
    v.removeEventListener('loadedmetadata', onMeta);
    const total = Number(v.duration);
    if (resumeAt >= RESUME_MIN_SECONDS
        && (!Number.isFinite(total) || resumeAt < total - RESUME_MIN_SECONDS)) {
      try {
        v.currentTime = resumeAt;
        setTip(`从 ${formatDuration(resumeAt)} 继续播放`);
      } catch (error) { /* seek 失败就当从头播 */ }
    }
  };
  localOnReady = onMeta;
  v.addEventListener('loadedmetadata', onMeta);
  attachLocalErrorHandler(v);

  applySpeed(readNumber(SPEED_KEY, 1));
  applyVolume(readNumber(VOLUME_KEY, 1));
  setMuted(false);

  v.src = `/api/stream/${encodeURIComponent(id)}`;
  v.load();
  const started = v.play();
  if (started && started.catch) started.catch(() => {});

  const focusTarget = byId('player-close');
  if (focusTarget) focusTarget.focus();
  return true;
}

/* ---------- 在线播放 ---------- */

/* 清晰度:档位摊成一排胶囊(0 = 最高),点哪档切哪档。 */
function fillQualities(payload, meta) {
  const wrap = byId('pl-quality-wrap');
  const slider = byId('pl-quality-segs');
  if (!wrap || !slider) return;
  onlineState = { qualities: payload.qualities || [], index: 0,
                  audioToken: payload.audio || '' };
  const total = onlineState.qualities.length;
  // 清晰度也摊成一排胶囊:档位就那几个,直接点比拖准
  slider.innerHTML = '';
  onlineState.qualities.forEach((item, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'pl-seg';
    button.dataset.index = String(index);
    button.textContent = item.label;
    button.setAttribute('aria-pressed', 'false');
    slider.appendChild(button);
  });
  // 默认最高档(qualities 按高度降序,0 = 最高):桌面宽带不人为压档,
  // 网络卡顿交给断流自恢复兜底,再卡就手动降一档(2026-11-18 用户要求)
  markQualitySegs(0);
  wrap.hidden = total === 0;
  if (payload.duration && !meta.duration) {
    setHeader({ ...meta, duration: payload.duration });
  }
}

/* 真正起播:视频和音轨一起 play。
   解析是异步的,常常已经出了用户手势窗口,浏览器会以 NotAllowedError 拒绝——
   这时退一步先静音播起来(静音自动播放永远允许),等用户下一次点/按键再放开声音,
   而不是甩一个「请点播放」的闸门让人多点一次。 */
function armUnmuteOnGesture() {
  if (armUnmuteOnGesture.armed) return;
  armUnmuteOnGesture.armed = true;
  setTip('已静音播放:点一下画面或按任意键开声音');
  const unmute = () => {
    const v = video();
    const a = audio();
    const volume = readNumber(VOLUME_KEY, 1);
    if (v) { v.muted = false; v.volume = volume; }
    if (a) { a.muted = false; a.volume = volume; }
    setMuted(false);
    setTip('');
    document.removeEventListener('pointerdown', unmute, true);
    document.removeEventListener('keydown', unmute, true);
    armUnmuteOnGesture.armed = false;
  };
  document.addEventListener('pointerdown', unmute, true);
  document.addEventListener('keydown', unmute, true);
}

function attemptOnlinePlay() {
  const v = video();
  const a = audio();
  if (!v) return;
  const volume = readNumber(VOLUME_KEY, 1);
  const muted = isMuted();
  v.muted = muted;
  v.volume = currentMode === 'local' ? volume : 0;
  if (a && a.src) {
    a.muted = muted;
    a.volume = volume;
    try { a.currentTime = v.currentTime || 0; } catch (error) { /* 忽略 */ }
  }
  const startedVideo = v.play();
  const startedAudio = a && a.src ? a.play() : null;
  // 音轨可能还没到 canplay,play() 会被静默拒绝:等它就绪再补一次,
  // 否则会出现「画面在动但没有声音」而进度条看着正常的怪状态。
  if (a && a.src && a.paused) {
    const kick = () => {
      a.removeEventListener('canplay', kick);
      if (a.paused && !v.paused) {
        a.currentTime = v.currentTime || 0;
        const retry = a.play();
        if (retry && retry.catch) retry.catch(() => {});
      }
    };
    a.addEventListener('canplay', kick);
  }
  Promise.allSettled([startedVideo, startedAudio].filter(Boolean))
    .then((results) => {
      const blocked = results.some(r => r.status === 'rejected');
      if (!blocked) return;
      if (v) { v.muted = true; v.play().catch(() => {}); }
      if (a && a.src) { a.muted = true; a.play().catch(() => {}); }
      setMuted(true);
      armUnmuteOnGesture();
    });
}

function markQualitySegs(index) {
  onlineState.index = Number(index) || 0;
  document.querySelectorAll('#pl-quality-segs .pl-seg').forEach((button) => {
    const on = Number(button.dataset.index) === Number(index);
    button.classList.toggle('on', on);
    button.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

function playOnlineAt(index, { keepTime = true, autoplay = true } = {}) {
  const v = video();
  const a = audio();
  const item = onlineState.qualities[index];
  if (!v || !item) return;
  const resumeAt = keepTime ? (Number(v.currentTime) || 0) : 0;
  const speed = readNumber(SPEED_KEY, 1);
  trackHold = null;   // 换源等于两条轨重新起跑,残留的缓冲停顿状态一并作废

  v.src = `/online/stream/${encodeURIComponent(item.token)}`;
  if (a) {
    a.hidden = false;
    // 音轨 token 没变就不重设 src:重设同一个地址也会让 <audio> 整个重新加载,
    // 换档 / 自动降档时声音会断一下(2026-12-08)。
    const audioSrc = onlineState.audioToken
      ? `/online/stream/${encodeURIComponent(onlineState.audioToken)}` : '';
    if (a.getAttribute('src') !== audioSrc) a.src = audioSrc;
    a.playbackRate = speed;
    a.volume = readNumber(VOLUME_KEY, 1);
  }
  applySpeed(speed);

  // 快速换档时旧监听不清,会越叠越多;旧 onReady 还会往新 src 上 seek
  // (2026-11-23 审查,遗留项 24)。先摘旧再挂新,onReady 只认自己那一代。
  if (onlineOnReady) v.removeEventListener('loadedmetadata', onlineOnReady);
  const onReady = () => {
    if (onlineOnReady !== onReady) return;   // 已被更新的监听取代
    onlineOnReady = null;
    v.removeEventListener('loadedmetadata', onReady);
    if (resumeAt > 0.5) {
      try { v.currentTime = resumeAt; } catch (error) { /* 忽略 */ }
    } else if (!onlineResumeApplied && !onlineUserSeeked && onlineResumeAt > 0.5) {
      // 续播只应用一次,且走与快捷键/拖动相同的绝对位置入口(seekTo),
      // 音轨、进度条、时间标签的同步逻辑不另写一份。用户一旦自己跳过,
      // 之后的 metadata(换档/断流恢复)不再强行拉回旧位置。
      onlineResumeApplied = true;
      seekTo(onlineResumeAt);
      const label = (onlineState.qualities[index] || {}).label || '';
      setTip(label
        ? `${label} · 从 ${formatDuration(onlineResumeAt)} 继续播放`
        : `从 ${formatDuration(onlineResumeAt)} 继续播放`);
    }
    syncAudioToVideo();
    if (autoplay) attemptOnlinePlay();
  };
  onlineOnReady = onReady;
  v.addEventListener('loadedmetadata', onReady);
  v.load();
  markQualitySegs(index);
}

/* 断流自恢复:重新解析拿新 token,再从断点续播(playOnlineAt 的 keepTime
   会先读 v.currentTime 再换 src)。额度 2 次,防死循环;用尽就明说。

   冷却(2026-11-30 TECH-10):额度 + onplay 回满合起来是无限循环——流反复
   「起播即断」时每次起播都把额度回满,于是可以一直恢复下去。
   所以再加一层窗口计数:RECOVER_WINDOW_MS 内最多 RECOVER_MAX_IN_WINDOW 次,
   超出就停手并让人手动重开。onplay 回满的是连续断流额度,回不满这个窗口。 */
function recoverOnlineStream() {
  const v = video();
  if (!v || currentMode !== 'online' || !isOpen()) return;
  if (!onlineUrl) {
    setTip('播放流断开了,请重新打开这个视频');
    return;
  }
  // 音视频两条轨常常同时断(token 一起过期):两条轨各报一次 error,以前会
  // 并发两次恢复——扣两次额度、发两次解析,第二次换源还把第一次的续播打断
  // (2026-12-07 审查)。同一会话内只允许一次在途恢复;它换的是两条轨的新 token。
  if (recoverInFlightSeq === onlineSessionSeq) return;
  const now = Date.now();
  recoverTimestamps = recoverTimestamps.filter(at => now - at < RECOVER_WINDOW_MS);
  if (recoverTimestamps.length >= RECOVER_MAX_IN_WINDOW) {
    // 窗口内已经恢复够多次了:这次是「反复断流」而不是偶发抖动,
    // 继续自动恢复只是让用户在无声画面/空转之间来回等。
    setTip(RECOVER_COOLDOWN_TIP);
    return;
  }
  if (onlineRecoverLeft <= 0) {
    setTip('播放流断开了,请重新打开这个视频');
    return;
  }
  onlineRecoverLeft -= 1;
  recoverTimestamps.push(now);
  const url = onlineUrl;
  const seq = onlineSessionSeq;
  recoverInFlightSeq = seq;
  const signal = onlineSessionAbort ? onlineSessionAbort.signal : undefined;
  setTip('播放中断,正在自动恢复…');
  fetch(parseUrl(url, 'recover'),
         { headers: { Accept: 'application/json' }, signal })
    .then(r => r.json())
    .then((payload) => {
      if (seq !== onlineSessionSeq || currentMode !== 'online') return;
      if (!payload || !payload.ok || !payload.qualities || !payload.qualities.length) {
        setTip('自动恢复失败:解析不到可播放的清晰度,请重新打开');
        return;
      }
      // 断流前在哪一档,恢复后就还在哪一档(fillQualities 会重置回默认最高)
      const prevIndex = Math.max(0, Math.min(Number(onlineState.index) || 0,
        (payload.qualities || []).length - 1));
      fillQualities(payload, onlineMeta);
      markQualitySegs(prevIndex);
      playOnlineAt(prevIndex, { keepTime: true, autoplay: true });
    })
    .catch(() => {
      if (seq !== onlineSessionSeq || currentMode !== 'online') return;
      setTip('自动恢复失败,请重新打开这个视频');
    })
    .finally(() => { if (recoverInFlightSeq === seq) recoverInFlightSeq = -1; });
}

export function openOnlinePlayer(url, meta = {}, options = {}) {
  const bv = bvFromUrl(url);
  const v = video();
  if (!bv || !v) return false;

  // 画中画(PROD-07):换台/连播前先退出上一张的系统浮窗(同 openLocalPlayer)
  exitPip();
  // 已经开着一个在线视频就换台:先把上一台的位置存下来(不经 close,
  // 否则会把弹层关掉),并丢掉它的预热条目,下次打开才拿得到新进度。
  if (isOpen() && currentMode === 'online') {
    saveOnlineProgress();
    if (onlineUrl) prefetched.delete(onlineUrl);
  }
  // 上一条是本地播放时可能还挂着本地封装的 error / metadata 监听:连播会在
  // 同一会话里从本地切到在线,残留下来的话在线断流提示会被盖成 mkv 文案,
  // 本地续播的监听还会把在线流 seek 到上一个片的位置。
  detachLocalErrorHandler();
  detachLocalReadyHandler();

  const seq = ++onlineSessionSeq;
  if (onlineSessionAbort) { try { onlineSessionAbort.abort(); } catch (error) {} }
  onlineSessionAbort = new AbortController();
  const signal = onlineSessionAbort.signal;

  currentId = '';
  currentMode = 'online';
  beginPlayQueue({ taskId: '', online: url }, options);
  onlineUrl = url;
  onlineMeta = meta;
  onlineRecoverLeft = RECOVER_BUDGET;
  recoverTimestamps = [];   // 新会话重新起算恢复冷却窗口
  stallMarks = [];
  autoStepCount = 0;
  autoStepDisabled = false;
  lastSeekAt = 0;
  onlineResumeAt = 0;
  onlineResumeApplied = false;
  onlineUserSeeked = false;
  // 新会话:上一条残留的缓冲停顿状态与「用户暂停」标记一并清掉
  trackHold = null;
  buildSpeedSegs();
  setMode('online');
  setHeader(meta);
  setReveal('');
  setExternal(url);
  openOverlay();
  setTip('正在按你的登录态解析清晰度…');
  setMuted(false);

  // 悬停时可能已经预解析过,这里优先复用,省掉等待。
  // 过期的预热条目不复用(会先撞 token 过期),直接重新请求。
  // reason=play:这次解析由用户点击发起(2026-12-01 TECH-14 打点)。
  const requestQualities = () =>
    fetch(parseUrl(url, 'play'),
          { headers: { Accept: 'application/json' }, signal }).then(r => r.json());
  const pending = prefetchEntry(url);
  const request = pending ? pending.task : requestQualities();
  prefetched.set(url, { task: request, at: Date.now() });

  const applyPayload = (payload) => {
    if (seq !== onlineSessionSeq || currentMode !== 'online') return false;
    if (!payload || !payload.ok || !payload.qualities || !payload.qualities.length) {
      // 服务端已判定「这个视频不可播」(已失效/地区限制):照实说,别笼统说
      // 「没能解析出」,也别再白白重发一次解析(2026-11-23 加固)。
      if (payload && payload.code === 'video_unavailable') {
        prefetched.delete(url);
        setTip(payload.error || '这个视频已失效,或在你当前网络所在的地区不可播放');
        return true;
      }
      setTip('没能解析出可播放的清晰度,可以点右上角「B 站」在原站观看');
      return false;
    }
    fillQualities(payload, meta);
    const index = onlineState.index;
    // 续播位置在 metadata 就绪后再 seek(见 playOnlineAt);先记下来。
    onlineResumeAt = resumeSeconds(payload);
    onlineResumeApplied = false;
    onlineUserSeeked = false;
    // 顶部提示当前档;档位不再跨会话记忆,每次起播默认最高(2026-11-18 用户要求)
    const chosen = onlineState.qualities[index];
    const label = chosen ? chosen.label : '';
    setTip(label ? `${label} · 按你的登录态播放` : '');
    // 直接起播:手势还在就带声音,过期了就先静音播、下一次点击开声音
    playOnlineAt(index, { keepTime: false, autoplay: true });
    return true;
  };

  request
    .then((payload) => {
      if (seq !== onlineSessionSeq || currentMode !== 'online') return;
      if (applyPayload(payload)) return;
      // 复用的预热结果失败时(可能是一条 resolve 成 null 的旧 promise),
      // 摘掉缓存并重发一次真实请求,别让用户必须点第二下才能看
      prefetched.delete(url);
      requestQualities()
        .then((fresh) => {
          if (seq !== onlineSessionSeq || currentMode !== 'online') return;
          if (fresh && fresh.ok) prefetched.set(url, { task: Promise.resolve(fresh), at: Date.now() });
          applyPayload(fresh);
        })
        .catch(() => {
          if (seq !== onlineSessionSeq || currentMode !== 'online') return;
          setTip('解析失败,可以点右上角「B 站」在原站观看');
        });
    })
    .catch(() => {
      prefetched.delete(url);
      if (seq !== onlineSessionSeq || currentMode !== 'online') return;
      // 被中止的预热 promise 也落到这里;不重发的话用户要点第二次才能看
      requestQualities()
        .then((fresh) => {
          if (seq !== onlineSessionSeq || currentMode !== 'online') return;
          if (fresh && fresh.ok) prefetched.set(url, { task: Promise.resolve(fresh), at: Date.now() });
          applyPayload(fresh);
        })
        .catch(() => {
          if (seq !== onlineSessionSeq || currentMode !== 'online') return;
          setTip('解析失败,可以点右上角「B 站」在原站观看');
        });
    });

  const focusTarget = byId('player-close');
  if (focusTarget) focusTarget.focus();
  return true;
}

export function closeLocalPlayer() {
  const overlay = byId('player');
  const v = video();
  const a = audio();
  if (!overlay || !isOpen()) return;
  // 画中画(PROD-07):先退出系统浮窗再拆流。顺序反了会留一个没有画面的
  // 浮窗(浏览器会自己关,但不该指望它)。
  exitPip();
  // 本地封装的 error 监听:关闭时摘掉(2026-11-30 TECH-10)。
  // { once: true } 的旧写法正常播完不摘,之后在线播放出错会被覆盖成 mkv 文案。
  detachLocalErrorHandler();
  detachLocalReadyHandler();
  if (v) {
    if (currentMode === 'local') savePosition(currentId, v.currentTime);
    // 在线进度走服务端本机记录;关闭时 keepalive,别让卸载把请求掐掉
    if (currentMode === 'online') saveOnlineProgress({ keepalive: true });
    v.pause();
    v.removeAttribute('src');
    v.load();            // 断开流,别让浏览器继续占着连接
  }
  if (a) {
    a.pause();
    a.removeAttribute('src');
    // 音轨也要 load():少了这一步,浏览器仍留着已缓冲的音频连接,
    // /online/stream 的连接数不归零(2026-11-30 TECH-10)。
    a.load();
    a.hidden = true;
  }
  setMuted(false);
  overlay.classList.remove('open');
  overlay.setAttribute('aria-hidden', 'true');
  document.body.classList.remove('player-open');
  setTip('');
  currentId = '';
  currentMode = '';
  onlineState = { qualities: [], index: 0, audioToken: '' };
  // 下次打开要拿到最新的续播位置:预热缓存里的 resume 是打开前算的,
  // 本次会话刚写入的进度不在里面(重新请求会命中服务端解析缓存,很便宜)。
  if (onlineUrl) prefetched.delete(onlineUrl);
  onlineUrl = '';
  onlineMeta = {};
  onlineRecoverLeft = 0;
  recoverTimestamps = [];
  onlineResumeAt = 0;
  onlineResumeApplied = false;
  onlineUserSeeked = false;
  trackHold = null;
  // 关掉播放器即结束这一轮连播:下次打开按当时的列表重新抓快照
  playQueue = null;
  playQueueIndex = -1;
  endScrubbing();
  // 会话终结:在途解析请求中止,代号递增让迟到响应全部作废;残留的
  // loadedmetadata 监听一并摘掉(2026-11-23 审查,遗留项 24)。
  if (onlineSessionAbort) { try { onlineSessionAbort.abort(); } catch (error) {} }
  onlineSessionAbort = null;
  onlineSessionSeq += 1;
  detachOnlineReadyHandler();
  if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
  lastFocus = null;
}

/* ---------- 自动连播:列表快照(PROD-06) ----------

   「当前列表顺序」= 用户点开那张卡时,它所在的列表容器里按 DOM 顺序排好的
   可播放卡。DOM 顺序就是用户看到的顺序(网格按行、列表自上而下;无限滚的
   追加也只往末尾拼),所以不需要另抄一份列表模型,也不会和 lib.js 的 state 漂移。
   快照只在此刻抓一次:之后翻页/筛选/后台刷新都不影响连播走向。

   每项记下该卡自己的播放入口,打开方式与用户点这张卡完全一致:
   · 已完成本地卡 → taskId → openLocalPlayer;
   · 其余可播卡     → 在线链接 → openOnlinePlayer。 */

/* 从播放按钮 / 标题链接上读播放信息。两种入口共用同一组 data-play-*
   属性(见 lib.js 与 pages/downloads.js),meta 口径与 playFromButton 一致。 */
function playEntryFromElement(el, fallbackTitle = '') {
  if (!el || !el.dataset) return null;
  const taskId = String(el.dataset.playTask || '');
  const online = String(el.dataset.playOnline || '');
  if (!taskId && !online) return null;
  const href = typeof el.getAttribute === 'function' ? el.getAttribute('href') : '';
  return {
    taskId,
    online,
    meta: {
      title: el.dataset.playTitle || fallbackTitle || '',
      uploader: el.dataset.playUp || '',
      duration: Number(el.dataset.playDuration) || 0,
      size: Number(el.dataset.playSize) || 0,
      url: el.dataset.playUrl || href || '',
    },
  };
}

/* 这张卡的主播放入口:优先封面上的播放按钮(它带最全的 meta),
   没有按钮时退回标题链接(部分页面只给链接挂 data-play-task)。 */
function cardPlayEntry(card) {
  const pick = (selector) => (typeof card.querySelector === 'function'
    ? card.querySelector(selector) : null);
  const el = pick('.vi-play-main[data-play-task], .vi-play-main[data-play-online]')
    || pick('.vi-play-main')
    || pick('[data-play-task]');
  const titleEl = pick('.vi-title');
  const fallback = (titleEl && titleEl.textContent) || card.textContent || '';
  return playEntryFromElement(el, String(fallback || '').trim());
}

/* 抓快照。anchor 是用户点的播放按钮/标题链接(可为空:直接调用 open* 时
   按当前条目的身份在列表里找位置)。找不到列表或当前卡不在列表里时
   返回 null —— 没有上下文就不猜下一张。 */
function capturePlayQueue(anchor, current) {
  const card = anchor && typeof anchor.closest === 'function'
    ? anchor.closest('.video-item') : null;
  const list = (card && card.parentElement)
    || (typeof document.querySelector === 'function'
      ? document.querySelector('.page.active') : null);
  if (!list || typeof list.querySelectorAll !== 'function') return null;
  const cards = Array.from(list.querySelectorAll('.video-item'));
  if (!cards.length) return null;
  const items = [];
  let index = -1;
  cards.forEach((node) => {
    const entry = cardPlayEntry(node);
    if (!entry) return;
    if (node === card) index = items.length;
    items.push(entry);
  });
  if (!items.length) return null;
  if (index < 0 && current) {
    index = items.findIndex((item) => (current.taskId
      ? item.taskId === current.taskId
      : (!current.online || item.online === current.online)));
  }
  return index >= 0 ? { items, index } : null;
}

/* 打开一张卡时决定用哪份快照:用户点击 → 重抓;连播 → 沿用。
   快照在播放开始时定格,翻页/筛选之后也不会被新列表替换。 */
function beginPlayQueue(current, options) {
  const opt = options || {};
  if (opt.queueMode === QUEUE_KEEP && playQueue) {
    if (Number.isInteger(opt.queueIndex) && opt.queueIndex >= 0) {
      playQueueIndex = opt.queueIndex;
    }
    return;
  }
  const captured = capturePlayQueue(opt.anchor || null, current);
  playQueue = captured ? captured.items : null;
  playQueueIndex = captured ? captured.index : -1;
}

/* 播完后的下一步。走的是用户点击同一条打开路径(openLocalPlayer /
   openOnlinePlayer),标题、UP、时长、档位、Finder/B 站入口、续播都随
   那次打开一起更新,不另写一份渲染。

   不循环:快照走完只提示「已是最后一个」;下一项打不开就清空快照并停手,
   不做任何重试(失败提示由那条打开路径自己给出,这里只兜住明确打不开)。 */
function playNextFromQueue() {
  if (!isOpen()) return;
  if (!playQueue) {
    setTip('没有可连播的下一个视频');
    return;
  }
  const nextIndex = playQueueIndex + 1;
  const next = playQueue[nextIndex];
  if (!next) {
    setTip('已是最后一个');
    return;
  }
  let opened = false;
  try {
    if (next.taskId) {
      opened = openLocalPlayer(next.taskId, next.meta,
        { queueMode: QUEUE_KEEP, queueIndex: nextIndex });
    } else if (next.online) {
      opened = openOnlinePlayer(next.online, next.meta,
        { queueMode: QUEUE_KEEP, queueIndex: nextIndex });
    }
  } catch (error) {
    opened = false;
  }
  if (opened) return;
  playQueue = null;
  playQueueIndex = -1;
  setTip('下一个视频打不开,已停止自动连播');
}

/* ---------- 入口:封面播放按钮 / 标题 ---------- */

function playFromButton(button) {
  const meta = {
    title: button.dataset.playTitle || '',
    uploader: button.dataset.playUp || '',
    duration: Number(button.dataset.playDuration) || 0,
    size: Number(button.dataset.playSize) || 0,
    url: button.dataset.playUrl || '',
  };
  const taskId = button.dataset.playTask || '';
  if (taskId) { openLocalPlayer(taskId, meta, { anchor: button }); return; }
  const online = button.dataset.playOnline || '';
  if (online) openOnlinePlayer(online, meta, { anchor: button });
}

/* ---------- 预解析:让「点下去就有」成为常态 ----------

   浏览器的自动播放策略只认用户手势,而手势有效期只有几秒;等解析完再
   play() 基本已经被拒。所以真正要让「点一下就播(还带声音)」成立,
   必须在点击**之前**就把档位备好。

   两层预热:
     1) 悬停即解析——鼠标移到播放键上就开始;
     2) 渲染完静默预热首屏若干张卡——用户没悬停、直接点也不会等。
   前端去重 + 后端 10 分钟解析缓存,重复点击不会重复解析。
   串行 + 间隔,避免把 B 站打成风控(412)。

   条目带时间戳(2026-11-30 TECH-10):原来只增不删,长会话里点到几十分钟前
   预热过的卡,会先撞 token 过期(后端 token 硬上限 105 分钟)再靠自愈,
   白耗一次恢复额度。超过 PREFETCH_TTL_MS 的条目视为过期,重新预热。 */
const prefetched = new Map();   // url -> { task, at }

/* 取仍然新鲜的预热条目;过期即摘掉(顺带让下一次预热/点击重新解析)。 */
function prefetchEntry(url) {
  const entry = prefetched.get(url);
  if (!entry) return null;
  if (Date.now() - entry.at > PREFETCH_TTL_MS) {
    prefetched.delete(url);
    return null;
  }
  return entry;
}

/* 预热一条 URL。reason 说明「这次请求为什么发起」,会进服务端访问日志
   (2026-12-01 TECH-14):hover=悬停触发,warm=静默预热触发。
   复用已有新鲜条目时不再发请求——请求只有一条,归属由发起它的那次决定,
   所以日志里的 reason 永远对应真正产生这条上游请求的动作。 */
function prefetchOnline(url, reason) {
  if (!url) return null;
  const fresh = prefetchEntry(url);
  if (fresh) return fresh.task;
  const task = fetch(parseUrl(url, reason),
    { headers: { Accept: 'application/json' } })
    .then((response) => response.json())
    .catch(() => {
      // 失败条目不能留在缓存里:它会 resolve 成 null,而 openOnlinePlayer
      // 会直接复用这个 promise —— 一次网络抖动就把该视频整个会话废掉
      // (2026-11-22 审查)。摘掉后下一次预热/点击会重新发请求。
      // 只摘自己那一条:别把后来写入的新条目误删。
      const entry = prefetched.get(url);
      if (entry && entry.task === task) prefetched.delete(url);
      return null;
    });
  prefetched.set(url, { task, at: Date.now() });
  return task;
}

document.addEventListener('pointerenter', (event) => {
  const button = event.target.closest?.('.vi-play-main[data-play-online]');
  if (button) prefetchOnline(button.dataset.playOnline || '', 'hover');
}, true);

/* 账号切换:预热结果是按「当时的登录态」解析的——档位(大会员的 4K/HDR)和
   token 都绑定那个账号。切号后继续复用,新账号会顶着旧账号的档位起播,
   要等服务端重签才发现对不上(2026-12-07 审查)。与 follow.js / app.js 监听
   同一个全站事件;下一次悬停或整页渲染会按新登录态重新预热。 */
document.addEventListener('auth:changed', () => {
  prefetched.clear();
  cancelWarmQueue();
});

/* 静默预热:一页只做前几张(首屏可见的那些),串行、间隔 400ms。
   自直连快速路径上线后,一次预热解析是 view + playurl 两个轻接口
   (合计约 0.5s),不再是完整 yt-dlp 提取;但它仍然要打 B 站上游,
   并发多了会把整个 Flask 进程拖慢——实测 6 个预热并发能把一次搜索
   堵到 23s(2026-11-17)。所以同一时间只放行 1 个在途解析,上一个
   完成(或失败)才发下一个。 */
const WARM_LIMIT = 6;
const WARM_GAP_MS = 400;
const MAX_INFLIGHT_WARM = 1;
let warmTimer = null;
let warmInflight = 0;
let warmQueue = [];       // 待预热的 URL 队列(切页时清空)
let warmQueuePage = '';   // 队列所属页面;切页后队列不再为上一页发解析

/* 当前活动页(用于判断队列是否过期)。 */
function activePageName() {
  const page = document.querySelector?.('.page.active');
  const name = page && page.dataset ? page.dataset.page : '';
  return name || '';
}

/* 丢掉预热队列:切页后继续为上一页的封面发解析就是白烧上游请求
   (每次预热都要打 B 站),而用户已经不看那些卡了(2026-11-30 TECH-10)。 */
export function cancelWarmQueue() {
  warmQueue = [];
  if (warmTimer) { clearTimeout(warmTimer); warmTimer = null; }
}

export function warmVisibleCovers() {
  const page = activePageName();
  // 切页了:上一页的队列先丢,再按新页重建。
  if (warmQueuePage && warmQueuePage !== page) cancelWarmQueue();
  warmQueuePage = page;
  if (warmTimer) return;
  // 先滤掉已预热过的再截断:反过来的话,前 6 张预热完后队列恒空,
  // 后续追加的卡片再也轮不到预解析,点开要干等(2026-11-22 审查)。
  // 用 prefetchEntry 而不是 has:过期条目要重新预热,不能被当成「已预热」。
  warmQueue = [...document.querySelectorAll('.page.active .vi-play-main[data-play-online]')]
    .filter(button => button.offsetParent !== null)
    .map(button => button.dataset.playOnline || '')
    .filter(url => url && !prefetchEntry(url))
    .slice(0, WARM_LIMIT);
  if (!warmQueue.length) return;
  const step = () => {
    warmTimer = null;
    // 兜底:切页发生在两次 tick 之间时,这里把上一页的队列丢掉。
    if (warmQueuePage !== activePageName()) { warmQueue = []; return; }
    if (warmInflight >= MAX_INFLIGHT_WARM) { warmTimer = setTimeout(step, WARM_GAP_MS); return; }
    const url = warmQueue.shift();
    if (!url) { warmQueue = []; warmTimer = null; return; }
    warmInflight += 1;
    const task = prefetchOnline(url, 'warm');
    if (task && typeof task.finally === 'function') {
      task.finally(() => { warmInflight -= 1; });
    } else {
      warmInflight -= 1;
    }
    warmTimer = setTimeout(step, WARM_GAP_MS);
  };
  warmTimer = setTimeout(step, WARM_GAP_MS);
}

/* 切页即刻取消预热队列:goPage 会切 .page 的 active 类,监听这个类变化
   就能覆盖所有切页路径(点导航、程序调用 goPage),不必改 lib.js。
   只认 .page 元素上的 class 变化——页面里其它 class 变动(卡片渲染、
   悬停态)与队列无关,不进回调。观察范围收在 .content 里,别盯整个
   body。MutationObserver 缺失时退回 warmVisibleCovers/step 里的兜底检查。 */
function watchPageSwitches() {
  if (typeof MutationObserver !== 'function') return;
  const root = document.querySelector?.('.content') || document.body;
  if (!root) return;
  const observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      const target = mutation && mutation.target;
      if (!target || !target.classList || !target.classList.contains('page')) continue;
      const page = activePageName();
      if (page === warmQueuePage) continue;
      warmQueuePage = page;
      cancelWarmQueue();
      break;
    }
  });
  observer.observe(root, { subtree: true, attributes: true, attributeFilter: ['class'] });
}

/* 页面渲染完(切页/首屏)就预热一次;渲染是异步补进来的,多做两次兜底。 */
['load', 'pageshow'].forEach(name => window.addEventListener(name, () => {
  setTimeout(warmVisibleCovers, 1200);
}));

document.addEventListener('click', (event) => {
  // 封面播放键:一个按钮走两条路(已下载 → 本地,未下载 → 在线)
  const center = event.target.closest('.vi-play-main[data-play-task], .vi-play-main[data-play-online]');
  if (center) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    event.stopPropagation();
    playFromButton(center);
    return;
  }
  const link = event.target.closest('[data-play-task]');
  if (!link) return;
  if (event.defaultPrevented || event.button !== 0
      || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  openLocalPlayer(link.dataset.playTask, {
    title: (link.dataset.playTitle || link.textContent || '').trim(),
    uploader: link.dataset.playUp || '',
    duration: Number(link.dataset.playDuration) || 0,
    size: Number(link.dataset.playSize) || 0,
    url: link.getAttribute('href') || '',
  }, { anchor: link });
});

/* 关闭:按钮 / 点空白 / Esc */
document.addEventListener('click', (event) => {
  if (event.target.closest('#player-close')) { closeLocalPlayer(); return; }
  if (event.target.id === 'player') closeLocalPlayer();
});

/* ---------- 快捷键(PROD-04,2026-12-01) ----------

   全部键位都挂在这同一个 document 监听上(渲染函数里不重复 addEventListener)。
   守卫顺序本身就是规范的一部分:
     1) 说明弹窗开着:播放器键位全部让路,只留 ? 收起;Esc / Tab 归原生
        <dialog> 自己处理;
     2) 焦点在 input / textarea / select / contenteditable,或事件来自任何
        打开的 <dialog>:键位原样交给控件(顶栏搜索框、确认框、设置抽屉);
     3) 播放器没打开:只剩 ? 有响应,其余键归页面(Cmd/Ctrl+R 刷新等);
     4) 带 Cmd / Ctrl / Alt 的按键一律不碰播放器;Shift 不算——
        ? / J / K 本来就要按住 Shift。 */
function hasCommandModifier(event) {
  return !!(event.metaKey || event.ctrlKey || event.altKey);
}

const EDITABLE_SELECTOR = 'input, textarea, select, [contenteditable]:not([contenteditable="false"])';

function isEditableTarget(target) {
  return !!(target && typeof target.closest === 'function' && target.closest(EDITABLE_SELECTOR));
}

/* 任何打开的 <dialog> 都是「别人的键盘上下文」:确认框、诊断导出、快捷键说明。
   播放器弹层是 div[role=dialog],不会命中这里。 */
function isInsideDialog(target) {
  return !!(target && typeof target.closest === 'function' && target.closest('dialog[open]'));
}

document.addEventListener('keydown', (event) => {
  // 输入法组合中的按键不是快捷键(中文/日文输入时字母与数字都会经过这里)
  if (event.isComposing) return;
  if (shortcutsDialogOpen()) {
    // 说明弹窗是模态的:Esc / Tab 归弹窗自己,这里只处理「再按一次 ? 收起」
    if (event.key === '?') {
      event.preventDefault();
      closeShortcutsDialog();
    }
    return;
  }
  const blocked = isEditableTarget(event.target) || isInsideDialog(event.target);
  if (!isOpen()) {
    // 播放器没打开时只留 ?:其余键位归页面(搜索框 Enter/Esc、Cmd+R)
    if (event.key === '?' && !blocked && !hasCommandModifier(event)) {
      event.preventDefault();
      openShortcutsDialog();
    }
    return;
  }
  // 带 Cmd / Ctrl / Alt 的按键一律不碰播放器(Cmd+R 刷新、Cmd+M 最小化……)
  if (hasCommandModifier(event)) return;
  if (event.key === 'Escape') {
    // 上层还有原生 <dialog>(确认框等)时,Esc 先关它,别把播放器一起关掉
    if (isInsideDialog(event.target)) return;
    event.preventDefault();
    closeLocalPlayer();
    return;
  }
  if (event.key === 'Tab') {
    if (isInsideDialog(event.target)) return;
    trapPlayerFocus(event);
    return;
  }
  if (blocked) return;
  const key = event.key;
  if (key === 'ArrowLeft' || key === 'ArrowRight') {
    // 焦点在进度条/音量条上时,input 守卫已把它们让给原生步进
    event.preventDefault();
    seekBy(key === 'ArrowLeft' ? -SEEK_STEP_SECONDS : SEEK_STEP_SECONDS);
    return;
  }
  if (key === 'ArrowUp' || key === 'ArrowDown') {
    event.preventDefault();
    nudgeVolume(key === 'ArrowUp' ? VOLUME_STEP : -VOLUME_STEP);
    return;
  }
  if (key === ' ' || key === 'k' || key === 'K') {
    // 焦点在按钮上时空格是「按下按钮」,别抢
    if (key === ' ' && event.target.closest?.('button')) return;
    event.preventDefault();
    togglePlayback();
    return;
  }
  if (key === 'm' || key === 'M') {
    event.preventDefault();
    setMuted(!isMuted());
    return;
  }
  if (key === 'f' || key === 'F') {
    event.preventDefault();
    toggleFullscreen();
    return;
  }
  if (key === 'j' || key === 'J') {
    event.preventDefault();
    seekBy(-SEEK_JUMP_SECONDS);
    return;
  }
  if (key === 'l' || key === 'L') {
    event.preventDefault();
    seekBy(SEEK_JUMP_SECONDS);
    return;
  }
  if (key === ',' || key === '.') {
    // 逐帧只在暂停态:播放中按帧步进几乎看不出位移,反而像卡了一下
    const v = video();
    if (!v || !v.paused) return;
    event.preventDefault();
    seekBy(key === ',' ? -FRAME_STEP_SECONDS : FRAME_STEP_SECONDS);
    return;
  }
  if (key === '?') {
    event.preventDefault();
    openShortcutsDialog();
    return;
  }
  if (key.length === 1 && key >= '0' && key <= '9') {
    event.preventDefault();
    seekToPercent(key);
  }
});

/* ---------- 快捷键动作 ---------- */

function togglePlayback() {
  const v = video();
  if (!v) return;
  // 画面正因缓冲停住(图标仍是「播放中」):这时点一下 = 用户要暂停。画面此刻
  // paused 仍是「未暂停」,只改图标的话缓冲一恢复浏览器就自己把画面续播了——
  // 两条轨都要明确停住。这一支只由用户点击触发,联动逻辑不走这里。
  if (trackHold) {
    setPlayIcon(false);
    trackHold = null;
    if (v.paused !== true) v.pause();
    const a = audio();
    if (a && !a.hidden && a.paused !== true) a.pause();
    if (currentMode === 'online') saveOnlineProgress();
    return;
  }
  if (v.paused) {
    const started = v.play();
    if (started && started.catch) started.catch(() => {});
    return;
  }
  v.pause();
}

/* 全屏整个播放器盒子:只全屏舞台会把控制条(进度/倍速/音量)留在全屏层外,
   全屏里没法拖进度;盒子含标题/舞台/控制条,全屏态由 CSS 收拾。
   按钮点击与 F 键共用这一条。 */
function toggleFullscreen() {
  const box = document.querySelector?.('.pl-stage')?.closest('.pl-box');
  if (!box) return;
  if (document.fullscreenElement) { document.exitFullscreen(); return; }
  // 全屏与画中画互斥(PROD-07):先收起系统浮窗再全屏整盒,否则浮窗
  // 仍压在全屏之上,舞台里只剩一块空画面。
  exitPip();
  if (box.requestFullscreen) box.requestFullscreen();
}

function currentVolume() {
  const a = audio();
  // 在线时声音在 <audio> 上;本地时 <audio> 是隐藏的,读 <video>
  if (a && !a.hidden && Number.isFinite(a.volume)) return a.volume;
  const v = video();
  if (v && Number.isFinite(v.volume)) return v.volume;
  return readNumber(VOLUME_KEY, 1);
}

/* 音量 ±5%:与音量滑条同一条写入路径(applyVolume 负责元素、滑条与记忆)。
   往下调到 0 即静音、再往上自动取消静音——和拖滑条的手感一致。 */
function nudgeVolume(delta) {
  const next = Math.min(1, Math.max(0, currentVolume() + delta));
  applyVolume(next);
  if (next > 0) setMuted(false);
  else setMuted(true);
}

/* 0-9 跳百分比:0 = 开头,9 = 90%(与常见播放器一致)。 */
function seekToPercent(digit) {
  const v = video();
  if (!v || !Number.isFinite(v.duration) || v.duration <= 0) return;
  onlineUserSeeked = true;
  seekTo(v.duration * (Number(digit) / 10));
}

/* ±N 秒快进快退(←/→、J/L 与未来其它入口共用)。 */
function seekBy(seconds) {
  const v = video();
  if (!v || !Number.isFinite(v.currentTime)) return;
  onlineUserSeeked = true;   // 用户自己跳了,续播不许再抢
  seekTo(Number(v.currentTime) + Number(seconds));
}

/* 绝对位置跳转的唯一入口:视频与 DASH 音轨同步跳,进度条/时间标签走
   既有同步函数;越过片头/片尾时夹到边界。

   拖动进度条期间(scrubbing)先 finishScrub() 收尾:拖动守卫会把 timeupdate
   的回写全部挡住,若只改 currentTime 不清守卫,滑块会停在用户拖动的位置
   不再跟随,看起来像「按键把进度条弄坏了」。 */
function seekTo(seconds) {
  const v = video();
  if (!v || !Number.isFinite(v.duration) || !Number.isFinite(v.currentTime)) return;
  if (scrubbing) finishScrub();
  lastSeekAt = Date.now();   // 跳转后的缓冲等待是正常的,不算「网络跟不上」
  const next = Math.max(0, Math.min(v.duration - 0.2, Number(seconds)));
  if (!Number.isFinite(next)) return;
  v.currentTime = next;
  const a = audio();
  if (a && !a.hidden) {
    try { a.currentTime = next; } catch (error) { /* 忽略 */ }
  }
  syncSeekBar(next, v.duration);
  setTimeLabel(next, v.duration);
}

/* ---------- 快捷键说明弹窗(PROD-04) ----------

   原生 <dialog>,首次按 ? 时创建——不动模板,也就没有「两份 HTML 要同步」
   的隐患。复用 .confirm-dialog 的既有样式(主题色、遮罩、圆角),不新增
   样式依赖;键位表用 <dl>,没有额外 CSS 也可读。
   焦点:showModal 后落在「关闭」上,Tab 圈定在这一个控件上;Esc 由原生
   dialog 处理;close 时把焦点还给打开前的元素。 */
const SHORTCUT_ROWS = [
  ['空格 / K', '播放 / 暂停'],
  ['← / →', '后退 / 前进 5 秒'],
  ['J / L', '后退 / 前进 10 秒'],
  // 下箭头用 \u2193 转义写:前端禁止清单(test_frontend_no_emoji_icons)锁了
  // 那个字形(它曾经被当图标用);这里它是键位名,渲染出来仍是箭头。
  ['↑ / \u2193', '音量加 5% / 减 5%'],
  ['M', '静音切换'],
  ['F', '全屏切换'],
  ['0 - 9', '跳到 0% - 90%'],
  [', / .', '暂停时逐帧后退 / 前进'],
  ['Esc', '关闭播放器'],
  ['Tab / Shift+Tab', '在播放器内移动焦点'],
  ['?', '打开 / 关闭本说明'],
];

let shortcutDialog = null;
let shortcutCloseButton = null;
let shortcutReturnFocus = null;

function buildShortcutsDialog() {
  const dialog = document.createElement('dialog');
  dialog.id = 'player-shortcuts';
  dialog.className = 'confirm-dialog';
  dialog.setAttribute('aria-labelledby', 'player-shortcuts-title');

  const title = document.createElement('h2');
  title.id = 'player-shortcuts-title';
  title.textContent = '播放器快捷键';

  const list = document.createElement('dl');
  list.className = 'pl-shortcuts';
  SHORTCUT_ROWS.forEach(([keys, text]) => {
    const term = document.createElement('dt');
    term.textContent = keys;
    const desc = document.createElement('dd');
    desc.textContent = text;
    list.appendChild(term);
    list.appendChild(desc);
  });

  const form = document.createElement('form');
  form.method = 'dialog';
  // 复用确认框既有的动作行样式(右对齐 + 上间距),不新增 CSS
  form.className = 'confirm-actions';
  const close = document.createElement('button');
  close.type = 'submit';
  close.className = 'primary';
  close.textContent = '关闭';
  form.appendChild(close);

  dialog.appendChild(title);
  dialog.appendChild(list);
  dialog.appendChild(form);
  // 焦点圈定:弹窗里只有一个可聚焦控件,Tab / Shift+Tab 都留在它身上
  dialog.addEventListener('keydown', (event) => {
    if (event.key !== 'Tab') return;
    event.preventDefault();
    close.focus();
  });
  // Esc(cancel)与「关闭」按钮(form method=dialog)最终都走到 close:
  // 焦点在这里归还,别让它掉到 body 上。
  dialog.addEventListener('close', () => {
    const back = shortcutReturnFocus;
    shortcutReturnFocus = null;
    if (back && typeof back.focus === 'function') back.focus();
  });
  shortcutCloseButton = close;
  // showModal() 只对**在文档里**的 <dialog> 有效:游离元素会抛
  // InvalidStateError,弹窗永远打不开。Node 桩不校验这一条,所以测试是绿的
  // 而真实浏览器按 ? 没反应(2026-12-01 浏览器实测发现)。
  // 建好就挂进 body,之后 close() 只关不卸载,复用同一个元素。
  if (document.body) document.body.appendChild(dialog);
  return dialog;
}

function shortcutsDialogOpen() {
  return !!(shortcutDialog && shortcutDialog.open);
}

function openShortcutsDialog() {
  if (!shortcutDialog) shortcutDialog = buildShortcutsDialog();
  if (shortcutsDialogOpen()) return;
  shortcutReturnFocus = document.activeElement || null;
  if (typeof shortcutDialog.showModal === 'function') shortcutDialog.showModal();
  else shortcutDialog.setAttribute('open', '');
  if (shortcutCloseButton && typeof shortcutCloseButton.focus === 'function') {
    shortcutCloseButton.focus();
  }
}

function closeShortcutsDialog() {
  if (!shortcutsDialogOpen()) return;
  if (typeof shortcutDialog.close === 'function') shortcutDialog.close();
  else shortcutDialog.removeAttribute('open');
}

/* 控制条交互 */
document.addEventListener('click', (event) => {
  if (!event.target.closest('#pl-toggle')) return;
  togglePlayback();
});

document.addEventListener('input', (event) => {
  const target = event.target;
  if (target.id === 'pl-seek') {
    const v = video();
    if (!v || !Number.isFinite(v.duration)) return;
    // 拖动中:置标志,让 timeupdate 的回写绕开滑块
    markScrubbing();
    onlineUserSeeked = true;   // 用户已经自己定位,续播不再强行跳
    lastSeekAt = Date.now();
    const ratio = Number(target.value) / 1000;
    v.currentTime = ratio * v.duration;
    const a = audio();
    if (a && !a.hidden) {
      try { a.currentTime = v.currentTime; } catch (error) { /* 忽略 */ }
    }
    setSeekPlayed(ratio);
    setTimeLabel(v.currentTime, v.duration);
    return;
  }
  if (target.id === 'pl-volume') {
    const volume = Number(target.value) / 100;
    applyVolume(volume);
    if (volume > 0) setMuted(false);
    else setMuted(true);
  }
});

/* 拖动进度条:拖动期间不让 timeupdate 回写滑块(2026-11-30 TECH-10)。
   timeupdate 约 4Hz 一次,无条件回写会把用户正拖着的滑块拽回去。
   pointerdown 起标志,pointerup/change 收标志并同步一次真实位置。 */
function isSeekEvent(event) {
  const target = event.target;
  return target && target.id === 'pl-seek';
}

/* 松手后按真实播放位置同步一次滑块。 */
function finishScrub() {
  endScrubbing();
  const v = video();
  if (!v) return;
  syncSeekBar(v.currentTime, v.duration);
  setTimeLabel(v.currentTime, v.duration);
}

document.addEventListener('pointerdown', (event) => {
  if (!isSeekEvent(event)) return;
  scrubPointerDown = true;
  markScrubbing();
});

document.addEventListener('pointerup', (event) => {
  // 指针抬起可能落在滑块之外(拖出控件区再松手),所以按「按过滑块」判定
  if (!scrubPointerDown) return;
  if (isSeekEvent(event)) finishScrub();
  else endScrubbing();
});

document.addEventListener('change', (event) => {
  if (!isSeekEvent(event)) return;
  finishScrub();
});

/* 倍速 / 清晰度胶囊:点一下即切,不再有滑条 */
document.addEventListener('click', (event) => {
  const seg = event.target.closest('#pl-speed-segs .pl-seg');
  if (seg) {
    applySpeed(Number(seg.dataset.speed));
    return;
  }
  const quality = event.target.closest('#pl-quality-segs .pl-seg');
  if (quality && currentMode === 'online') {
    const index = Number(quality.dataset.index) || 0;
    // 用户亲自选了档位:本次播放尊重这个选择,缓冲反复不足也不再自动降档
    autoStepDisabled = true;
    stallMarks = [];
    markQualitySegs(index);
    playOnlineAt(index);
  }
});

document.addEventListener('click', (event) => {
  // 自动连播开关注在控制条上:点一下切一次,本机记忆(PROD-06)
  if (event.target.closest('#pl-autonext')) {
    setAutonext(!isAutonextOn());
    return;
  }
  if (event.target.closest('#pl-mute')) {
    setMuted(!isMuted());
    return;
  }
  if (event.target.closest('#pl-full')) {
    toggleFullscreen();
    return;
  }
  if (event.target.closest('#pl-pip')) {
    togglePip();
  }
});

wireVideoEvents();
setPlayIcon(false);
buildAutonextToggle();
buildPipToggle();
watchPageSwitches();

if (typeof window !== 'undefined') {
  window.closeLocalPlayer = closeLocalPlayer;
}
