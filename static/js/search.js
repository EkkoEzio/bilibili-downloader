/* 搜索栏:把顶栏的输入框变成真正的站内搜索(2026-11-21 起全站唯一一只)。

   原来那行输入框只是本地过滤当前列表(输入什么就筛这一页的条目),
   想要「搜整个 B 站」是做不到的。现在:
     · 边打字仍然本地过滤,响应即时、不打网络;
     · 回车 → 调 /api/search 拿站内结果,直接铺进同一个列表;
     · 清空输入 或 按 Esc → 退出搜索模式,回到原来的列表。

   同一个模块服务两个页面:首页推荐搜视频、关注 UP 搜用户。
   目标页只需通过 registerSearchTarget 提供两个能力:进入/退出搜索模式。
*/

const targets = new Map();

/* pageName → { kind, apply(items, q), exit() } */
export function registerSearchTarget(pageName, target) {
  targets.set(pageName, target);
}

/* 会话内结果缓存:同页同词直接复用上次结果,连后端的 5 分钟缓存都不用打。
   典型场景:搜过「傅立叶」清空换词,再改回来——0ms 上屏。 */
const searchCache = new Map();
const SEARCH_CACHE_MAX = 30;

function cacheKey(pageName, kind, q) {
  return pageName + ':' + kind + ':' + q;
}

function cacheGet(key) {
  return searchCache.get(key) || null;
}

function cacheSet(key, items) {
  if (searchCache.has(key)) searchCache.delete(key);
  searchCache.set(key, items);
  if (searchCache.size > SEARCH_CACHE_MAX) {
    searchCache.delete(searchCache.keys().next().value);
  }
}

/* 每页条数与后端 page_size 一致(bilibili_api._search_raw 固定 20)。
   用它判断「还有没有下一页」:满页=可能有,不满页=到底了。
   搜索接口不返回总数/has_more,这是唯一可靠的信号。 */
const SEARCH_PAGE_SIZE = 20;

let active = null;          // { page, q, pageNo, loaded, exhausted } 当前搜索态
let inflight = null;
let searchSeq = 0;          // 2026-11-23 审查(遗留项 25):每轮搜索自增,响应只认发起它的那一轮

/* 该页是否处于站内搜索结果态(结果已由 /api/search 铺进列表)。
   渲染层用它跳过本地过滤:B 站搜索自带纠错/模糊匹配,搜「傅立叶」
   返回的标题是「傅里叶」,再用原文 includes 过滤会把结果筛空
   (2026-11-17 首页实测 18 条命中被筛成「匹配 0」)。 */
export function isSearchMode(pageName) {
  return !!active && active.page === pageName;
}
let _searchTimer = null;

function currentPage() {
  const page = document.querySelector('.page.active');
  return page ? page.dataset.page : '';
}

function inputFor() {
  // 搜索框已收进顶栏(全站唯一):调用方都只服务当前页,直接返回顶栏输入框。
  return document.getElementById('tb-search');
}

function setHint(pageName, text, options = {}) {
  const page = document.querySelector(`.page[data-page="${pageName}"]`);
  if (!page) return;
  let bar = page.querySelector('.search-hint');
  if (!text) {
    if (bar) bar.remove();
    return;
  }
  if (!bar) {
    bar = document.createElement('div');
    bar.className = 'search-hint';
    (page.querySelector('.sub-info') || page.querySelector('.page-head')).after(bar);
  }
  // text 是用户输入(搜索词)或上游错误文案,绝不能拼进标记字符串:
  // 搜 <img src=x onerror=...> 会在同源上下文执行脚本、调用本机 API。
  const label = document.createElement('span');
  label.textContent = text;
  const children = [label];
  // 「加载更多」只在还有下一页时出现;请求中显示不可点的「加载中…」,
  // 避免连点叠页(页码只在响应成功后推进)。
  if (options.more || options.loading) {
    const more = document.createElement('button');
    more.className = 'quiet';
    more.type = 'button';
    more.setAttribute('data-search-more', '');
    more.disabled = !!options.loading;
    more.textContent = options.loading ? '加载中…' : '加载更多';
    children.push(more);
  }
  const exit = document.createElement('button');
  exit.className = 'quiet';
  exit.type = 'button';
  exit.setAttribute('data-search-exit', '');
  exit.textContent = '退出搜索';
  children.push(exit);
  bar.replaceChildren(...children);
}

async function runSearch(pageName) {
  const target = targets.get(pageName);
  const input = inputFor();
  if (!target || !input) return;
  const q = (input.value || '').trim();
  if (!q) { exitSearch(pageName); return; }

  // 会话内同词秒回:命中缓存直接上屏,不再发请求。
  const cached = cacheGet(cacheKey(pageName, target.kind, q));
  if (cached) {
    const nowInput = inputFor();
    if (nowInput && (nowInput.value || '').trim() === q) {
      // 缓存只有第一页;exhausted 仍按满页推断,让「加载更多」可继续翻。
      active = searchState(pageName, q, 1, cached.length);
      target.apply(cached, q);
      setHint(pageName, `搜索「${q}」· 命中 ${cached.length} 个结果`,
              moreOptions(active));
      return;
    }
  }

  if (inflight) inflight.abort();
  const controller = new AbortController();
  inflight = controller;
  const seq = ++searchSeq;
  setHint(pageName, `搜索「${q}」中…`);

  try {
    const url = `/api/search?type=${encodeURIComponent(target.kind)}`
      + `&q=${encodeURIComponent(q)}&page=1`;
    const response = await fetch(url, {
      headers: { Accept: 'application/json' },
      signal: controller.signal,
    });
    const payload = await response.json();
    if (!response.ok || !payload || !payload.ok) {
      setHint(pageName, payload && payload.error ? payload.error : '搜索失败');
      return;
    }
    // 用户可能已清空输入或换了关键词,旧结果不覆盖
    const currentInput = inputFor();
    if (!currentInput || (currentInput.value || '').trim() !== q) return;
    // 落地时人已经不在发起页(切到不清空顶栏输入的页面):结果绝不能铺。
    // home 的 apply 会写全局列表再渲染当前活动页,跨页落地就是把首页搜索
    // 结果铺到别的页(2026-11-23 审查,遗留项 25)。
    if (seq !== searchSeq || pageName !== currentPage()) return;
    const items = payload.items || [];
    active = searchState(pageName, q, 1, items.length);
    cacheSet(cacheKey(pageName, target.kind, q), items);
    target.apply(items, q);
    setHint(pageName, `搜索「${q}」· 命中 ${items.length} 个结果`,
            moreOptions(active));
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    setHint(pageName, '搜索失败,请稍后再试');
  } finally {
    if (inflight === controller) inflight = null;
  }
}

/* 一轮搜索的分页状态。满页才认为「可能还有下一页」——
   搜索接口不返回总数,不满页就是到底了。 */
function searchState(pageName, q, pageNo, loaded) {
  const total = Math.max(0, Number(loaded) || 0);
  return {
    page: pageName,
    q,
    pageNo: Math.max(1, Number(pageNo) || 1),
    loaded: total,
    exhausted: total < SEARCH_PAGE_SIZE,
  };
}

function moreOptions(state) {
  if (!state || state.exhausted) return {};
  const target = targets.get(state.page);
  // 目标没实现 append 就不给按钮,避免「加载更多」点了却替换掉已有结果。
  if (!target || typeof target.append !== 'function') return {};
  return { more: true };
}

/* 加载下一页搜索结果。只在当前页、当前词、未在途时执行;
   页码只在成功后推进,失败保留按钮可重试。 */
async function loadMoreSearch(pageName) {
  const target = targets.get(pageName);
  const input = inputFor();
  if (!active || active.page !== pageName || !target
      || typeof target.append !== 'function') return;
  if (active.exhausted || inflight) return;
  const q = (input && (input.value || '').trim()) || '';
  if (q !== active.q) return;   // 词变了:让 runSearch 重新开始

  const controller = new AbortController();
  inflight = controller;
  const seq = ++searchSeq;
  const nextPage = active.pageNo + 1;
  setHint(pageName, `搜索「${q}」· 已加载 ${active.loaded} 条`, { loading: true });

  try {
    const url = `/api/search?type=${encodeURIComponent(target.kind)}`
      + `&q=${encodeURIComponent(q)}&page=${nextPage}`;
    const response = await fetch(url, {
      headers: { Accept: 'application/json' },
      signal: controller.signal,
    });
    const payload = await response.json();
    const currentInput = inputFor();
    if (seq !== searchSeq || pageName !== currentPage()
        || !currentInput || (currentInput.value || '').trim() !== q) return;
    if (!response.ok || !payload || !payload.ok) {
      setHint(pageName, payload && payload.error ? payload.error : '加载更多失败',
              moreOptions(active));
      return;
    }
    const items = payload.items || [];
    if (!items.length) {
      active.exhausted = true;
      active.pageNo = nextPage;
      setHint(pageName, `搜索「${q}」· 已加载 ${active.loaded} 条（没有更多）`);
      return;
    }
    active.pageNo = nextPage;
    active.loaded += items.length;
    active.exhausted = items.length < SEARCH_PAGE_SIZE;
    target.append(items, q);
    // 不满一页 = 已经到底:同一次就把「没有更多」说出来,别让用户再点一次
    // 才发现按钮消失。
    setHint(pageName,
            `搜索「${q}」· 已加载 ${active.loaded} 条`
            + (active.exhausted ? '（没有更多）' : ''),
            moreOptions(active));
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    const currentInput = inputFor();
    if (seq !== searchSeq || pageName !== currentPage()
        || !currentInput || (currentInput.value || '').trim() !== q) return;
    setHint(pageName, '加载更多失败，请稍后再试', moreOptions(active));
  } finally {
    if (inflight === controller) inflight = null;
  }
}

export function exitSearch(pageName = active?.page) {
  if (!pageName) return;
  const target = targets.get(pageName);
  setHint(pageName, '');
  // 退出搜索态时中止在途请求并作废其轮次:落地检查兜底之外,别让旧请求
  // 继续占带宽,更不能让迟到结果把刚退出的搜索态重新打开(2026-11-23 审查,
  // 遗留项 25;行为由 tests/js_runner/pilot_session_test.mjs 锁定)。
  searchSeq += 1;
  if (inflight) { inflight.abort(); inflight = null; }
  if (active && active.page === pageName) {
    active = null;
    if (target && target.exit) target.exit();
  }
}

/* 回车触发搜索;Esc 退出;清空输入也退出 */
document.addEventListener('keydown', (event) => {
  const input = event.target.closest?.('.lib-search');
  if (!input) return;
  const pageName = currentPage();
  if (event.key === 'Escape') {
    // 统一(2026-11-17 用户要求):任何页面的搜索框 Esc 都清空并还原列表。
    // 没注册搜索目标的页面(观看历史等)由 input 事件走内联 applyLibFilter 复位过滤;
    // 有目标的页面照旧退出站内搜索态。清空按钮(lib.js 委托)走同一条 input 路径。
    input.value = '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    if (targets.has(pageName)) exitSearch(pageName);
    return;
  }
  if (!targets.has(pageName)) return;
  if (event.key === 'Enter') {
    event.preventDefault();
    runSearch(pageName);
  }
});

function onSearchInput(event) {
  const input = event.target.closest?.('.lib-search');
  if (!input) return;
  const pageName = currentPage();
  const q = (input.value || '').trim();

  // 清除按钮显隐
  const wrap = input.closest('.search-wrap');
  if (wrap) {
    const clear = wrap.querySelector('.search-clear');
    if (clear) clear.hidden = !input.value;
  }

  if (!q) {
    window._bdSearchActive = false;
    exitSearch(pageName);
    return;
  }

  // 有搜索目标的页面:防抖自动搜索(不用等回车)。250ms 是打字停顿与
  // 出结果速度的折中:再大感知明显变慢,再小连续拼音上屏会打出多余请求。
  if (targets.has(pageName)) {
    window._bdSearchActive = true;
    clearTimeout(_searchTimer);
    _searchTimer = setTimeout(() => {
      window._bdSearchActive = false;
      runSearch(pageName);
    }, 250);
  }
}

/* 输入监听必须用捕获阶段:输入框的内联 oninput="applyLibFilter()" 在目标
   阶段先于 document 冒泡监听执行。捕获置位 _bdSearchActive 之后,
   applyLibFilter 才会让位给站内搜索;否则第一个按键仍会按原文调度
   一次本地过滤重绘,输入过程中列表先闪一次空。 */
document.addEventListener('input', onSearchInput, true);

document.addEventListener('click', (event) => {
  if (event.target.closest('[data-search-more]')) {
    loadMoreSearch(currentPage());
    return;
  }
  if (!event.target.closest('[data-search-exit]')) return;
  const pageName = currentPage();
  const input = inputFor();
  if (input) input.value = '';
  exitSearch(pageName);
});
