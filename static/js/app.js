/* 入口:装配模块、建全局桥、启动初始化。

   页面拆成 ES modules 后函数不再天然是全局,而 index.html 与动态生成的
   HTML 里还有内联 onclick="xxx()"。这里统一把所有被内联引用的函数挂到
   window——桥只用于内联事件兼容,模块之间一律 import,不要新代码再走 window。 */
import * as lib from './lib.js';
import * as net from './net.js';
import * as theme from './theme.js';
import * as settings from './settings.js';
import * as drawer from './drawer.js';
import * as login from './login.js';

/* 页面模块:import 即向 lib 注册页控制器(顺序即顶栏页签顺序,仅可读性) */
import * as home from './pages/home.js';
import * as downloads from './pages/downloads.js';
import * as history from './pages/history.js';
import * as feed from './pages/feed.js';
import * as subs from './pages/subscriptions.js';
import * as seasons from './pages/seasons.js';
import * as fav from './pages/fav.js';
import * as later from './pages/later.js';

import * as newdl from './newdl.js';
/* 本地播放器:只为副作用而加载——自己挂 [data-play-task] 的点击与 Esc 关闭。 */
import './player.js';
/* 关注状态:批量查、点击关注/取关,自己挂事件。 */
import './follow.js';
/* 搜索栏:回车搜全站,自己挂输入/回车/Esc。 */
import './search.js';

/* ---------- 首帧主题(同步,不等网络) ----------
   PROD-15:init() 里的主题原先排在 settings.loadConfig() 与 /api/config
   两次串行请求之后,暗色用户开屏先看到亮色再跳暗色。模块脚本在 DOM
   解析后执行,这里先按 localStorage 的本机记忆落地;配置回来后由
   init() 再校正。放在桥与 init 之前,越早越好。 */
theme.primeTheme();

/* ---------- 全局桥(内联 onclick 兼容) ---------- */
Object.assign(window, {
  // 框架/列表公共
  goPage: lib.goPage,
  refreshLib: lib.refreshLib,
  applyLibFilter: lib.applyLibFilter,
  toggleLibView: lib.toggleLibView,
  refreshCurrentPage: lib.refreshCurrentPage,
  toggleTheme: theme.toggleTheme,
  libToggleAll: lib.libToggleAll,
  toggleLibCheck: lib.toggleLibCheck,
  scrollToTop: lib.scrollToTop,
  // 首页推荐
  loadHomeFeed: home.loadHomeFeed,
  // 抽屉 / 登录 / 设置
  openDrawer: drawer.openDrawer,
  closeDrawer: drawer.closeDrawer,
  logout: login.logout,
  showQrcode: login.showQrcode,
  useBrowser: login.useBrowser,
  uploadCookieTxt: login.uploadCookieTxt,
  saveConfigField: settings.saveConfigField,
  saveChk: settings.saveChk,
  saveDir: settings.saveDir,
  saveTheme: settings.saveTheme,
  resetConfigDir: settings.resetConfigDir,
  quitApp: settings.quitApp,
  // 新建下载
  smartParse: newdl.smartParse,
  startDownload: newdl.startDownload,
  batchToggleAll: newdl.batchToggleAll,
  batchDownload: newdl.batchDownload,
  // 观看历史 / 稍后再看
  loadHistory: history.loadHistory,
  loadWatchlater: later.loadWatchlater,
  // 我的收藏
  favLoadFolders: fav.favLoadFolders,
  favEnter: fav.favEnter,
  favBack: fav.favBack,
  favRefresh: fav.favRefresh,
  // 追更合集
  loadSeasons: seasons.loadSeasons,
  seasonEnter: seasons.seasonEnter,
  collectionAutoPick: seasons.collectionAutoPick,
  seasonBack: seasons.seasonBack,
  seasonRefresh: seasons.seasonRefresh,
  // 关注动态(只浏览投稿流)
  loadFollowBili: feed.loadFollowBili,
  // 关注 UP(自动下载订阅管理)
  loadSubscriptions: subs.loadSubscriptions,
  refreshSubs: subs.refreshSubs,
  upCheckNow: subs.upCheckNow,
  upAutoPick: subs.upAutoPick,
  upToggleFollow: subs.upToggleFollow,
  // 下载记录
  loadDownloads: downloads.loadDownloads,
  libDownload: downloads.libDownload,
  delSelected: downloads.delSelected,
  clearAllRecords: downloads.clearAllRecords,
  clearInvalidRecords: downloads.clearInvalidRecords,
  cleanupResidualFiles: downloads.cleanupResidualFiles,
  dismissFfmpegWarn: downloads.dismissFfmpegWarn,
  dismissHealthWarn: downloads.dismissHealthWarn,
  cancelTask: downloads.cancelTask,
  redownloadTask: downloads.redownloadTask,
  revealTask: downloads.revealTask,
  resolveTaskConflict: downloads.resolveTaskConflict,
});

/* Cmd/Ctrl+R 刷新当前页,不整页重载(整页重载会回到首页,2026-11-21 用户要求)。
   走顶栏同款「刷新当前页」分发:当前页自己的刷新语义优先(订阅页绕缓存、
   收藏/追更兼顾详情态)。Cmd/Ctrl+Shift+R 不拦,保留硬刷新逃生口。 */
window.addEventListener('keydown', (event) => {
  if ((event.metaKey || event.ctrlKey) && !event.shiftKey && !event.altKey
      && (event.key === 'r' || event.key === 'R')) {
    event.preventDefault();
    lib.refreshCurrentPage();
  }
});

/* ---------- 账号代际与静态可访问名称 ---------- */
const ACCOUNT_BOUND_PAGES = new Set(['home', 'history', 'feed', 'subs', 'seasons', 'fav', 'later']);

function syncStaticButtonLabels() {
  document.querySelectorAll('button[title]:not([aria-label])').forEach((button) => {
    const label = button.getAttribute('title');
    if (label) button.setAttribute('aria-label', label);
  });
}

function clearAccountBoundViews() {
  const activePage = lib.state.mode;
  for (const name of ACCOUNT_BOUND_PAGES) {
    const list = document.getElementById(`list-${name}`);
    const meta = document.getElementById(`meta-${name}`);
    if (list) list.replaceChildren();
    if (meta) meta.textContent = '';
  }
  for (const id of ['season-overview', 'fav-folder-list']) {
    const element = document.getElementById(id);
    if (element) element.replaceChildren();
  }
  if (ACCOUNT_BOUND_PAGES.has(activePage)) {
    lib.goPage(activePage);
    lib.updateLibCount();
  }
}

document.addEventListener('auth:changed', clearAccountBoundViews);
syncStaticButtonLabels();

/* ---------- 启动 ---------- */
(async function init() {
  /* 一次 /api/config 同时供下载目录与主题校正。原先 settings.loadConfig()
     自己打一次、这里再打一次拿 theme,两次串行请求既重复又推迟首屏主题;
     settings.loadConfig() 不返回配置体,所以把这一次请求提到这里复用。 */
  const cfg = await net.getJSON('/api/config').catch(() => null);
  if (cfg && cfg.ok && cfg.download_dir) settings.setDlDir(cfg.download_dir);
  settings.refreshAppExitRow();   // 桌面版才显示「退出应用」
  // 本机记忆优先(与设置抽屉一致),没有才用后端配置,最后默认 auto。
  const stored = localStorage.getItem('bd_theme');
  theme.applyTheme(stored || (cfg && cfg.theme) || 'auto');
  lib.updateLibViewBtn();
  await login.refreshLogin();
  lib.goPage('home');
  downloads.startTaskUpdates();
  // 窗口宽度变化 → 每页条数自适应重算
  let _resizeT = null;
  window.addEventListener('resize', () => {
    clearTimeout(_resizeT);
    _resizeT = setTimeout(() => { if (lib.LIB_PAGES.includes(lib.state.mode)) lib.renderPage(); }, 200);
  });
  // 内容区独立滚动:滚过 500 显示回顶按钮;接近底部触发无限流追加
  const _scroller = document.querySelector('.content');
  _scroller.addEventListener('scroll', () => {
    document.getElementById('back-top').classList.toggle('show', _scroller.scrollTop > 500);
    if (_scroller.scrollTop + _scroller.clientHeight < _scroller.scrollHeight - 600) return;
    lib.maybeLoadMore();
  }, { passive: true });
})();
