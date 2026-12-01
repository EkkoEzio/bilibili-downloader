/* 关注动态页:只保留关注 UP 的投稿流(浏览行为)。
   UP 订阅管理(加 UP / 自动下载开关 / 取关回关)已独立到「关注 UP」页。 */
import { registerPage, state, libDom, renderDefaultList, renderPage, cachedLoad,
         dismissFresh, replaceItems } from '../lib.js';
import { emptyStateHtml, loadingStateHtml } from '../lib.js';
import { icon } from '../icons.js';
import { escapeHtml } from '../util.js';

export async function loadFollowBili() {
  await cachedLoad({
    page: 'feed',
    api: '/api/follow-updates',
    cacheKey: 'follow_updates',
    extract: (b) => b.items || [],
    stillValid: () => state.mode === 'feed',
    showLoading: () => {
      const d = libDom();
      d.meta.textContent = '';
      d.list.innerHTML = loadingStateHtml('正在后台拉取关注 UP 的近期投稿（串行防限流，约需数十秒），完成后自动展示。');
    },
    showError: (msg) => {
      libDom().list.innerHTML = emptyStateHtml(escapeHtml(msg || '加载失败'), { retry: 'loadFollowBili()' });
    },
    apply: (b) => {
      replaceItems(b.items || []);
      // 统计行由 renderPage → renderDefaultList 统一写(共用口径:
      // 搜索过滤时是「共 N 条 · 匹配 M」)。此前这里再写一遍「共 N 条」,
      // 会把过滤态的「匹配 M」覆盖掉。
      renderPage();
    },
  });
}

function deactivateFeed() {
  dismissFresh('feed');
}

registerPage('feed', {
  load: loadFollowBili,
  retry: loadFollowBili,
  render: (d) => renderDefaultList(d),
  infinite: 'items',
  actionBar: 'download',
  // 空态按文案规范给「为什么空 + 下一步」:说清可能限流/未登录,
  // 并给一条能走的路(点「重试」重拉,或先去「UP」页关注 UP 主)。
  emptyHint: (q) => q ? '没有匹配结果（试试其他关键词）'
    : '关注动态里还没有内容。可能是 B 站限流或账号无数据，可点「重试」重新加载；也可以先去「UP」页关注喜欢的 UP 主',
  deactivate: deactivateFeed,
});
