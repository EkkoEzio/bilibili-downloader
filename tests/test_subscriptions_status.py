"""PROD-01 追更状态可见(2026-12-01)。

关注 UP 页(`data-page="subs"`)页头下方常驻一条追更状态条:上次检查
(相对时间 + 入队数)、下次检查倒计时、上轮失败数,以及 TECH-05 暴露的
风控冷却(`last_rate_limited` / `cooldown_until` → 「约 N 分钟后自动重试」)。

数据只来自本地只读接口 `/api/auto-refresh/status`,不新增任何 B 站请求。
页面打开期间每 5 秒轮询一次;切页立刻停轮询并 abort 在途请求;轮询失败
静默(不弹 toast、不清掉已有状态)。

两层断言:
- 静态契约:锁结构(常量、函数名、类名复用、textContent、静默分支);
- 行为驱动:把 subscriptions.js 里的纯函数源码抽出来,在 Node 里真实执行
  (零 npm 依赖,由 pytest 子进程驱动,照 tests/js_runner 的既有模式),
  锁「未来冷却显示分钟数 / 过期冷却不再显示风控」这条核心语义。

文件所有权:本包只新增本文件与改静态文件,不碰 tests/test_app.py。
"""
import json

from ._frontend_helpers import js_dir

SUBS_JS = js_dir() / "pages" / "subscriptions.js"


def _src() -> str:
    return SUBS_JS.read_text(encoding="utf-8")


def _js_function(source: str, name: str) -> str:
    """截出完整函数源码 `function name(...) { ... }`(含签名,供 Node 执行)。

    `_frontend_helpers.js_func_body` 只给函数体(从 `{` 起),行为驱动需要
    可执行的完整声明,所以这里按花括号配平另取一份。参数默认值里没有 `{`,
    直接取 `function name` 之后的第一个 `{` 即可。
    """
    start = source.index(f"function {name}(")
    body_start = source.index("{", start)
    depth = 0
    for index in range(body_start, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"函数 {name} 花括号不配平")


# ---------------------------------------------------------------------------
# 1. 静态契约
# ---------------------------------------------------------------------------

def test_poll_interval_is_five_seconds():
    """轮询间隔是 5 秒常量,而且真的喂给 setInterval(不是只声明不接线)。"""
    src = _src()
    assert "REFRESH_POLL_MS = 5000" in src, "轮询间隔必须是 5000ms 的常量"
    assert "setInterval(pollStatus, REFRESH_POLL_MS)" in src, \
        "setInterval 必须用这个常量驱动 pollStatus"
    assert "setTimeout(pollStatus" not in src, "用 interval 常驻轮询,不用一次性 timeout 递归"


def test_polling_only_runs_on_subs_page_and_stops_on_leave():
    """只在当前页是 subs 时轮询;离开页面立刻停并 abort 在途请求。

    页面控制器契约:goPage 调旧页 deactivate。deactivate 必须停轮询,
    pollStatus 自己也要有 state.mode 守卫(双保险,迟到响应不落地)。
    """
    src = _src()
    poll = _js_function(src, "pollStatus")
    assert "state.mode !== 'subs'" in poll, \
        "pollStatus 必须自己判断当前页,非 subs 直接停"
    assert "new AbortController()" in poll, "在途请求要可 abort"
    assert "{ signal: controller.signal }" in poll, "请求必须带上 abort 信号"
    assert "sequence !== _statusSeq" in poll, \
        "迟到响应必须被 generation 守卫丢弃"

    stop = _js_function(src, "stopStatusPolling")
    assert "clearInterval(_statusTimer)" in stop, "停轮询必须清 interval"
    assert "_statusAbort.abort()" in stop, "停轮询必须 abort 在途请求"

    deactivate = _js_function(src, "deactivateSubs")
    assert "stopStatusPolling()" in deactivate, \
        "离开 UP 页(deactivate)必须停轮询"

    load = _js_function(src, "loadSubscriptions")
    assert "startStatusPolling()" in load, "进入 UP 页加载数据时必须启动状态条轮询"
    start = _js_function(src, "startStatusPolling")
    assert "stopStatusPolling()" in start, \
        "startStatusPolling 必须幂等:重复进页/刷新不叠加 interval"


def test_poll_failure_is_silent_and_keeps_last_snapshot():
    """轮询失败静默:不弹 toast、不播报、不清掉已有状态。

    诊断类信息不该因为一次网络抖动就消失——用户看到状态条突然空白,
    会以为追更坏了。失败时唯一允许的动作是保留快照等下一轮。
    """
    poll = _js_function(_src(), "pollStatus")
    catch_at = poll.index("} catch (error) {")
    catch = poll[catch_at:]
    assert "toast(" not in catch, "轮询失败不得弹 toast(不是用户的写操作失败)"
    assert "announce(" not in catch, "轮询失败不得播报"
    assert "isAbortError(error)" in catch, "abort 是正常收尾,要单独识别"
    assert "_statusSnapshot = null" not in poll, \
        "失败不得清空上一份快照:一次抖动不该让诊断信息消失"


def test_status_bar_consumes_rate_limit_fields_and_templates():
    """状态条文案消费 last_rate_limited / cooldown_until,并有风控文案模板。"""
    src = _src()
    text = _js_function(src, "statusText")
    assert "throttleMinutes(" in text, "风控判定要经 throttleMinutes 统一出口"
    assert "风控中" in text, "风控态要有明确文案"
    assert "分钟后自动重试" in text, "要给出「约 N 分钟后自动重试」"
    assert "last_enqueued" in text, "上次检查要带入队条数"
    assert "last_partial_errors" in text, "上轮失败数要呈现"
    assert "next_run_at" in text, "下次检查要倒计时"

    throttle = _js_function(src, "throttleMinutes")
    assert "last_rate_limited" in throttle, "必须消费 TECH-05 的 last_rate_limited"
    assert "cooldown_until" in throttle, "必须消费 cooldown_until 算倒计时"
    minutes = _js_function(src, "minutesUntil")
    assert "Math.ceil" in minutes, "倒计时要向上取整到分钟(剩 5 秒不报 0)"
    dot = _js_function(src, "statusDotClass")
    assert "throttleMinutes(" in dot, "状态点与文案用同一份风控判定"
    render = _js_function(src, "renderStatusBar")
    assert "statusText(" in render and "statusDotClass(" in render, \
        "渲染入口必须同时更新文案与状态点"


def test_status_bar_reuses_existing_classes_without_inline_styles():
    """状态条用既有类名拼(page-warn / hint / dot),不写内联样式。

    本轮不改 CSS:条子挂在页头之后、列表之前,常驻不切 hidden,
    出现/消失不顶动列表。
    """
    src = _src()
    els = _js_function(src, "statusBarEls")
    assert "className = 'page-warn'" in els, "状态条形态复用 .page-warn"
    assert "className = 'hint'" in els, "小字灰文案复用 .hint"
    assert "className = 'dot'" in els, "状态点复用 .dot(7px,行高不变)"
    assert "insertAdjacentElement('afterend', bar)" in els, \
        "状态条插在页头之后、列表之前(页头统计区下方,不新开浮层)"
    assert ".style" not in els, "不写内联样式:契约测试会判违规"
    assert "innerHTML" not in els, "文案只用 textContent 组装"
    assert "textContent = '正在读取追更状态…'" in els, "首帧要有占位,避免空白闪动"

    assert "bar.hidden" not in src and "els.bar.hidden" not in src, \
        "状态条常驻:不得按状态切换 hidden(那会让列表跳动)"
    render = _js_function(src, "renderStatusBar")
    assert "textContent = statusText(" in render, "文案必须走 textContent"
    assert "innerHTML" not in render, "渲染函数不得拼 innerHTML"

    dot = _js_function(src, "statusDotClass")
    assert "dot warn" in dot and "dot ok" in dot, \
        "风控用 .dot.warn、运行中用 .dot.ok 表达状态(不删标记,只换颜色)"


def test_status_bar_replaces_legacy_one_line_without_editing_settings():
    """旧的一行状态(#auto-refresh-subs-status)让位给状态条,但不改模板。

    settings.loadAutoRefreshStatus 写的是绝对时间,且与本条内容重复。
    本页接管展示后 hide 旧元素(不占布局),也不再把本页的进入/检查
    耦合到 settings 模块的读取上。
    """
    src = _src()
    assert "loadAutoRefreshStatus" not in src, \
        "本页不再调用 settings 的一行状态读取:状态条是唯一来源"
    els = _js_function(src, "statusBarEls")
    assert "getElementById('auto-refresh-subs-status')" in els, \
        "要按既有 id 找到旧元素"
    assert "legacy.hidden = true" in els, "旧元素让位(hidden 不占布局)"


def test_status_polling_adds_no_new_upstream_requests():
    """轮询只打本地只读接口,且是唯一的请求点(不新增任何 B 站请求)。"""
    poll = _js_function(_src(), "pollStatus")
    assert "/api/auto-refresh/status" in poll, "数据源是本地状态接口"
    assert poll.count("getJSON(") == 1, "一次轮询只发一个请求"
    for marker in ("/api/followings", "arc/search", "/api/relation"):
        assert marker not in poll, f"轮询不得触碰上游接口: {marker}"


# ---------------------------------------------------------------------------
# 2. 行为驱动:真实函数源码在 Node 里执行
# ---------------------------------------------------------------------------

_DRIVER = r"""
/* PROD-01 追更状态条:从 subscriptions.js 抽出的纯函数在 Node 里真实执行。 */
const SRC = __SRC_PATH__;
const fs = await import('node:fs');
const source = fs.readFileSync(SRC, 'utf8');

function fn(name) {
  const start = source.indexOf('function ' + name + '(');
  if (start < 0) throw new Error('找不到函数 ' + name);
  const bodyStart = source.indexOf('{', start);
  let depth = 0;
  for (let i = bodyStart; i < source.length; i += 1) {
    const ch = source[i];
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error('函数 ' + name + ' 花括号不配平');
}

const declarations = [
  fn('formatRelativeTime'),
  fn('minutesUntil'),
  fn('throttleMinutes'),
  fn('statusText'),
  fn('statusDotClass'),
  fn('statusBarEls'),
  fn('renderStatusBar'),
].join('\n');

/* 模块级闭包变量:抽出来的函数引用它们,这里按原文件声明最小复刻。 */
const build = new Function('nonNegativeInt', 'formatDay', `
  let _statusEls = null;
  let _statusSnapshot = null;
  ${declarations}
  return {
    formatRelativeTime, minutesUntil, throttleMinutes, statusText, statusDotClass,
    statusBarEls, renderStatusBar,
    setSnapshot(value) { _statusSnapshot = value; },
  };
`);

/* util.js 的两个纯函数(get_status 的计数与日期口径),照原实现最小复刻。 */
const nonNegativeInt = (value) => {
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? Math.trunc(number) : 0;
};
const formatDay = (ts) => {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '';
  const d = new Date(n * 1000);
  const md = `${d.getMonth() + 1}月${d.getDate()}日`;
  return d.getFullYear() === new Date().getFullYear() ? md : `${d.getFullYear()}年${md}`;
};

const api = build(nonNegativeInt, formatDay);
const { statusText, statusDotClass, minutesUntil, formatRelativeTime } = api;

const now = 1700000000000;          // 固定毫秒时间戳:驱动不依赖墙上时钟
const nowS = now / 1000;
const failures = [];
function check(name, ok, detail) {
  if (!ok) failures.push(`${name}: ${detail}`);
}

/* 1. 风控中:未来 12 分钟的冷却 → 明确文案 + 分钟数,且不再显示下次检查 */
const throttled = statusText({
  last_rate_limited: true,
  cooldown_until: nowS + 12 * 60,
  last_finished_at: nowS - 60,
  last_enqueued: 0,
  next_run_at: nowS + 1800,
}, now);
check('风控文案', throttled.includes('B 站风控中'), throttled);
check('风控分钟数', throttled.includes('约 12 分钟后自动重试'), throttled);
check('风控时不再显示下次检查', !throttled.includes('下次检查'), throttled);

/* 2. 冷却已过期(缓存里的旧快照):按 now 判一次,不再显示风控 */
const expired = statusText({
  last_rate_limited: true,
  cooldown_until: nowS - 30,
  last_finished_at: nowS - 300,
  last_enqueued: 2,
  next_run_at: nowS + 600,
}, now);
check('过期冷却不显示风控', !expired.includes('风控'), expired);
check('过期后恢复下次检查', expired.includes('下次检查'), expired);

/* 3. 向上取整:剩 20 秒报「约 1 分钟」,不是 0 */
const soon = statusText({ last_rate_limited: true, cooldown_until: nowS + 20 }, now);
check('冷却向上取整', soon.includes('约 1 分钟后自动重试'), soon);
check('minutesUntil 向上取整', minutesUntil(nowS + 20, now) === 1,
  String(minutesUntil(nowS + 20, now)));
check('minutesUntil 过期归零', minutesUntil(nowS - 1, now) === 0,
  String(minutesUntil(nowS - 1, now)));

/* 4. 正常态:相对时间 + 入队数 + 下次检查倒计时 + 上轮失败数 */
const normal = statusText({
  running: false,
  scheduler_running: true,
  last_rate_limited: false,
  cooldown_until: null,
  last_finished_at: nowS - 180,
  last_enqueued: 2,
  last_partial_errors: 1,
  next_run_at: nowS + 7 * 60,
}, now);
check('上次检查相对时间', normal.includes('3 分钟前'), normal);
check('入队条数', normal.includes('入队 2 条'), normal);
check('下次检查倒计时', normal.includes('约 7 分钟后'), normal);
check('上轮失败数', normal.includes('上轮 1 项失败'), normal);
check('失败计数为 0 时不显示', !statusText({
  last_finished_at: nowS - 60, last_enqueued: 0, last_partial_errors: 0,
  next_run_at: nowS + 60,
}, now).includes('项失败'), '不应出现 0 项失败');

/* 4b. 到点却没在跑:调度线程可能被系统节流,必须如实说,不能静默省略
       (2026-12-01 浏览器实测:nohup 起的后台进程定时器被延迟 5 分钟,
       旧文案把「下次检查」整段吞掉,用户看不出异常)。 */
const overdue = statusText({
  running: false,
  scheduler_running: true,
  last_rate_limited: false,
  last_finished_at: nowS - 35 * 60,
  last_enqueued: 0,
  next_run_at: nowS - 5 * 60,
}, now);
check('已到点未执行要明说', overdue.includes('已到点，等待执行'), overdue);
check('已到点仍显示上次检查', overdue.includes('35 分钟前'), overdue);
check('未到点不出现已到点文案', !normal.includes('已到点'), normal);

/* 5. 正在检查:给出进行中文案,不假装「没有新视频」 */
const running = statusText({ running: true, scheduler_running: true,
  last_finished_at: nowS - 3600, last_enqueued: 5 }, now);
check('运行中文案', running.includes('正在检查新视频'), running);

/* 6. 从没检查过:如实说,不显示假时间 */
const fresh = statusText({ scheduler_running: true }, now);
check('未检查文案', fresh.includes('还没有完成过一轮检查'), fresh);

/* 7. 状态点:风控 amber / 运行 green / 其余静息 */
check('风控状态点', statusDotClass({ last_rate_limited: true, cooldown_until: nowS + 60 }, now) === 'dot warn',
  statusDotClass({ last_rate_limited: true, cooldown_until: nowS + 60 }, now));
check('过期风控点回落', statusDotClass({ last_rate_limited: true, cooldown_until: nowS - 60 }, now) === 'dot',
  statusDotClass({ last_rate_limited: true, cooldown_until: nowS - 60 }, now));
check('运行中状态点', statusDotClass({ running: true }, now) === 'dot ok',
  statusDotClass({ running: true }, now));

/* 8. 相对时间分档 */
check('刚刚', formatRelativeTime(nowS - 10, now) === '刚刚', formatRelativeTime(nowS - 10, now));
check('小时档', formatRelativeTime(nowS - 7200, now) === '2 小时前', formatRelativeTime(nowS - 7200, now));

/* 9. DOM 组装:状态条只建一次、插在页头之后、文案走 textContent,
      风控态只换字和状态点(不切 hidden,不顶动列表)。 */
function makeEl(tag) {
  const el = {
    tag, className: '', id: '', textContent: '', hidden: false, isConnected: true,
    children: [],
    append(...nodes) { this.children.push(...nodes); },
    setAttribute(name, value) { this[name] = value; },
    querySelector(sel) {
      if (!sel.startsWith('#')) return null;
      const id = sel.slice(1);
      for (const child of this.children) {
        if (child.id === id) return child;
        const nested = child.querySelector ? child.querySelector(sel) : null;
        if (nested) return nested;
      }
      return null;
    },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return ''; },
    set() { throw new Error('状态条不得使用 innerHTML'); },
  });
  return el;
}

const pageEl = makeEl('div');
const head = makeEl('div');
head.insertAdjacentElement = (position, el) => {
  check('状态条插在页头之后', position === 'afterend', position);
  pageEl.children.push(el);
};
pageEl.querySelector = (sel) => {
  if (sel === '.page-head') return head;
  if (sel === '#subs-refresh-bar') {
    return pageEl.children.find((el) => el.id === 'subs-refresh-bar') || null;
  }
  return null;
};
const legacy = { hidden: false };
globalThis.document = {
  querySelector: (sel) => (sel === '.page[data-page="subs"]' ? pageEl : null),
  getElementById: (id) => (id === 'auto-refresh-subs-status' ? legacy : null),
  createElement: (tag) => makeEl(tag),
};

const els = api.statusBarEls();
check('状态条已创建', !!els && !!els.bar, 'statusBarEls 返回空');
const bar = els.bar;
const dot = els.dot;
const text = els.text;
check('状态条形态', bar.className === 'page-warn', bar.className);
check('状态点复用 .dot', dot.className === 'dot', dot.className);
check('文案复用 .hint', text.className === 'hint', text.className);
check('首帧占位', text.textContent === '正在读取追更状态…', text.textContent);
check('旧的一行状态让位', legacy.hidden === true, String(legacy.hidden));

api.statusBarEls();
check('状态条只建一次', pageEl.children.length === 1, String(pageEl.children.length));

api.setSnapshot({
  last_rate_limited: true,
  cooldown_until: nowS + 12 * 60,
  last_finished_at: nowS - 60,
  last_enqueued: 0,
});
api.renderStatusBar(now);
check('风控态文案', text.textContent.includes('约 12 分钟后自动重试'), text.textContent);
check('风控态状态点', dot.className === 'dot warn', dot.className);
check('风控态不切 hidden', bar.hidden === false, String(bar.hidden));

api.setSnapshot({
  last_rate_limited: true,
  cooldown_until: nowS - 5,
  last_finished_at: nowS - 60,
  last_enqueued: 1,
  next_run_at: nowS + 600,
});
api.renderStatusBar(now);
check('过期冷却后文案恢复', !text.textContent.includes('风控'), text.textContent);
check('过期冷却后状态点回落', dot.className === 'dot', dot.className);

if (failures.length) {
  console.error('FAIL:\n' + failures.join('\n'));
  process.exit(1);
}
console.log('RESULT: ALL PASS');
"""


def test_status_bar_behavior(node_driver, tmp_path):
    """行为级:风控态渲染(未来冷却显示分钟数 / 过期冷却不再显示)。

    驱动把 subscriptions.js 里 statusText / minutesUntil / statusDotClass
    等纯函数的**真实源码**抽出来在 Node 里执行(不是抄一份),退出码 0 =
    全部断言通过。零 npm 依赖,Node 18+ 原生。
    """
    driver = tmp_path / "subs_status_test.mjs"
    driver.write_text(_DRIVER.replace("__SRC_PATH__", json.dumps(str(SUBS_JS))),
                      encoding="utf-8")
    proc = node_driver(str(driver), timeout=60)
    assert proc.returncode == 0, (
        f"追更状态条行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-2000:]}\n{proc.stderr[-1200:]}")
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"
