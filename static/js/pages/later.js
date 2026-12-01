/* 稍后再看：快数据源，缓存优先 + 后台无感替换。 */
import { registerPage, state, libDom, renderPage, cachedLoad, replaceItems } from '../lib.js';
import { emptyStateHtml, loadingStateHtml } from '../lib.js';
import { icon } from '../icons.js';
import { escapeHtml } from '../util.js';

export async function loadWatchlater() {
  await cachedLoad({
    page: 'later',
    api: '/api/watchlater',
    cacheKey: 'watchlater',
    extract: (b) => b.items || [],
    stillValid: () => state.mode === 'later',
    showLoading: () => {
      const d = libDom();
      d.meta.textContent = '';
      d.list.innerHTML = loadingStateHtml('加载稍后再看…');
    },
    showError: (msg) => {
      const d = libDom();
      d.list.innerHTML = emptyStateHtml(escapeHtml(msg || '加载失败'), { retry: 'loadWatchlater()' });
    },
    apply: (b) => {
      replaceItems(b.items || []);
      // 统计行由 renderPage → renderDefaultList 统一写(见 feed.js 同处说明)。
      renderPage();
    },
  });
}

registerPage('later', {
  load: loadWatchlater,
  retry: loadWatchlater,
  // 空态按文案规范给「为什么空 + 下一步」:说清可能限流/未登录,
  // 并给一条能走的路(点「重试」重拉,或先去 B 站把视频加入稍后再看)。
  emptyHint: (q) => q ? '没有匹配结果（试试其他关键词）'
    : '稍后再看里还没有内容。可能是 B 站限流或账号无数据，可点「重试」重新加载；也可以先在 B 站网页端把视频加入「稍后再看」',
});
