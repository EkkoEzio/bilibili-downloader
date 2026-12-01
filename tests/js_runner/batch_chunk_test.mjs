/* PROD-09 批量上限的出路 —— 行为驱动(零 npm 依赖,Node 18+ 原生 ESM)。

   从 static/js/lib.js 里**抽真实源码**在 Node 里执行(不抄一份实现):
   分批切分、parse_busy 退避重试、失败汇总、容量预检、多链接溢出拆分。

   覆盖清单(与 tests/test_batch_chunking.py 的断言一一对应):
   1. 100 / 101 / 250 的边界分批,批内顺序与总数不变;
   2. parse_busy(429 + Retry-After: 5)退避后重试**同一批**,不记成失败;
   3. 重试耗尽才计入失败,且单次等待/累计等待都有上限;
   4. 中途某批失败:停在那一批,汇总「已提交 N 批、第 M 批失败、原因」;
   5. 提交前容量预检(队列满 / 任务史满 / 读不到任务表就跳过);
   6. 多链接粘贴里「某个合集自己就超 100 项」:先拆批、再拆半,拆到单条
      还超就点名那条链接并给出路。

   退出码 0 且打印「RESULT: ALL PASS」= 全部通过。 */

const fs = await import('node:fs');
const { fileURLToPath } = await import('node:url');

/* 默认按驱动自身位置找 lib.js(pytest 直接 `node 驱动` 即可);也接受 argv[2]。 */
const SRC = process.argv[2]
  || fileURLToPath(new URL('../../static/js/lib.js', import.meta.url));

const source = fs.readFileSync(SRC, 'utf8');

function functionSource(name) {
  const marker = source.indexOf('function ' + name + '(');
  if (marker < 0) throw new Error('lib.js 里找不到函数 ' + name);
  /* async 在 `function` 之前,必须一起抄进来,否则 new Function 里 await 非法。 */
  const start = source.slice(marker - 6, marker) === 'async ' ? marker - 6 : marker;
  /* 先跳过形参列表:默认值里可能有花括号(options = {}),直接找第一个 '{'
     会把函数体截在默认参数上。 */
  const paramsStart = source.indexOf('(', start);
  let parens = 0;
  let paramsEnd = -1;
  for (let i = paramsStart; i < source.length; i += 1) {
    if (source[i] === '(') parens += 1;
    else if (source[i] === ')') {
      parens -= 1;
      if (parens === 0) { paramsEnd = i; break; }
    }
  }
  if (paramsEnd < 0) throw new Error('函数 ' + name + ' 参数括号不配平');
  const bodyStart = source.indexOf('{', paramsEnd);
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

/* 常量也读真实值(export const NAME = ...),避免驱动里再抄一份数字。 */
function constSource(name) {
  const pattern = new RegExp('(?:export\\s+)?const\\s+' + name + '\\s*=\\s*([^;]+);');
  const match = pattern.exec(source);
  if (!match) throw new Error('lib.js 里找不到常量 ' + name);
  return `const ${name} = ${match[1]};`;
}

const CONST_NAMES = [
  'BATCH_CHUNK_SIZE',
  'BATCH_RETRY_MAX',
  'BATCH_RETRY_FALLBACK_MS',
  'BATCH_RETRY_WAIT_MAX_MS',
  'BATCH_RETRY_TOTAL_WAIT_MS',
  'TASK_QUEUE_LIMIT',
  'TASK_HISTORY_LIMIT',
];

const FUNCTION_NAMES = [
  'defaultBatchSleep',
  'batchCapacityLimits',
  'noteTaskCapacityError',
  'batchChunks',
  'batchIsParseBusy',
  'batchIsTooMany',
  'batchRetryDelayMs',
  'requestWithParseBusyRetry',
  'batchProgressText',
  'batchErrorText',
  'batchParseOverflowText',
  'batchSuccessText',
  'batchFailureText',
  'batchCapacityNotice',
  'batchPreflight',
  'submitBatched',
];

const build = new Function(`
  ${CONST_NAMES.map(constSource).join('\n')}
  let _taskCapacityLimits = { pending: TASK_QUEUE_LIMIT, total: TASK_HISTORY_LIMIT };
  const getJSON = () => { throw new Error('驱动不应发出真实请求'); };
  ${FUNCTION_NAMES.map(functionSource).join('\n')}
  return {
    BATCH_CHUNK_SIZE, BATCH_RETRY_MAX,
    num: {
      fallback: BATCH_RETRY_FALLBACK_MS,
      waitMax: BATCH_RETRY_WAIT_MAX_MS,
      totalMax: BATCH_RETRY_TOTAL_WAIT_MS,
      queue: TASK_QUEUE_LIMIT,
      history: TASK_HISTORY_LIMIT,
    },
    ${FUNCTION_NAMES.join(', ')},
  };
`);

const lib = build();
const {
  batchChunks, batchIsParseBusy, batchIsTooMany, batchRetryDelayMs,
  requestWithParseBusyRetry, batchProgressText, batchErrorText,
  batchParseOverflowText, batchSuccessText, batchFailureText,
  batchCapacityNotice, batchPreflight, noteTaskCapacityError,
  batchCapacityLimits, submitBatched,
} = lib;

const failures = [];
function check(name, ok, detail) {
  if (!ok) failures.push(`${name}: ${detail}`);
}

function range(count) {
  return Array.from({ length: count }, (_v, i) => ({ id: i + 1 }));
}

function parseBusy(retryAfter = '5') {
  const error = new Error('解析请求过多，请稍后重试（等待超过 30 秒）');
  error.name = 'HttpError';
  error.status = 429;
  error.code = 'parse_busy';
  error.retryAfter = retryAfter;
  return error;
}

function tooMany() {
  const error = new Error('累计解析结果超过 100 项，请分批处理');
  error.name = 'HttpError';
  error.status = 400;
  error.code = 'too_many_items';
  return error;
}

function instantSleep() {
  const waits = [];
  const sleep = (ms) => { waits.push(ms); return Promise.resolve(); };
  sleep.waits = waits;
  return sleep;
}

/* ---------- 1. 边界分批:100 / 101 / 250 ---------- */
{
  const sizes = (chunks) => chunks.map((c) => c.length);

  const c100 = batchChunks(range(100));
  check('100 项 = 1 批', c100.length === 1 && c100[0].length === 100, JSON.stringify(sizes(c100)));

  const c101 = batchChunks(range(101));
  check('101 项 = 2 批 100+1', JSON.stringify(sizes(c101)) === JSON.stringify([100, 1]),
    JSON.stringify(sizes(c101)));

  const c250 = batchChunks(range(250));
  check('250 项 = 3 批 100+100+50', JSON.stringify(sizes(c250)) === JSON.stringify([100, 100, 50]),
    JSON.stringify(sizes(c250)));

  check('批内顺序不变', c250[0][0].id === 1 && c250[2][49].id === 250,
    `${c250[0][0].id} / ${c250[2][49].id}`);

  check('空输入不分批', batchChunks([]).length === 0, String(batchChunks([]).length));
  check('批大小确实取自后端镜像常量', lib.BATCH_CHUNK_SIZE === 100, String(lib.BATCH_CHUNK_SIZE));
  check('进度文案唯一出口', batchProgressText(2, 3) === '第 2 / 3 批', batchProgressText(2, 3));
}

/* ---------- 2. submitBatched:250 项顺序提交,进度从 1 到 3 ---------- */
{
  const submitted = [];
  const progress = [];
  const batches = [];
  const sleep = instantSleep();
  const summary = await submitBatched(range(250), {
    sleep,
    submit: async (chunk, meta) => {
      submitted.push(chunk.length);
      return { ok: true, ids: chunk.map((it) => it.id), meta };
    },
    onProgress: (meta) => progress.push(meta.index + '/' + meta.count),
    onBatch: (results) => batches.push(results.length),
  });
  check('250 项全部提交成功', summary.ok === true, JSON.stringify(summary));
  check('提交顺序 100/100/50', JSON.stringify(submitted) === JSON.stringify([100, 100, 50]),
    JSON.stringify(submitted));
  check('进度 1/3 2/3 3/3', JSON.stringify(progress) === JSON.stringify(['1/3', '2/3', '3/3']),
    JSON.stringify(progress));
  check('已提交批数与项数', summary.submittedBatches === 3 && summary.submittedCount === 250,
    `${summary.submittedBatches}/${summary.submittedCount}`);
  check('成功文案带批数', batchSuccessText(summary).includes('分 3 批提交'), batchSuccessText(summary));
  check('成功文案默认用提交条数', batchSuccessText(summary).includes('已加入 250'),
    batchSuccessText(summary));
  check('实际入队条数可覆盖(重复项被后端跳过时不虚报)',
    batchSuccessText(summary, 240).includes('已加入 240'), batchSuccessText(summary, 240));
  check('每批回调一次', JSON.stringify(batches) === JSON.stringify([1, 1, 1]), JSON.stringify(batches));
  check('无重试', summary.retries === 0, String(summary.retries));
}

/* ---------- 3. parse_busy 退避后重试同一批 ---------- */
{
  let attempts = 0;
  const progress = [];
  const sleep = instantSleep();
  const summary = await submitBatched(range(150), {
    sleep,
    submit: async (chunk) => {
      attempts += 1;
      if (attempts <= 2) throw parseBusy('5');
      return { ok: true, size: chunk.length };
    },
    onProgress: (meta) => progress.push(meta.index),
  });
  check('撞 429 后重试成功', summary.ok === true, JSON.stringify(summary));
  check('重试 2 次', summary.retries === 2, String(summary.retries));
  check('退避读 Retry-After(5s→10s)', JSON.stringify(sleep.waits) === JSON.stringify([5000, 10000]),
    JSON.stringify(sleep.waits));
  check('429 不计成「第 M 批失败」', summary.failedIndex === -1, String(summary.failedIndex));
  check('重试不推进批次进度', JSON.stringify(progress) === JSON.stringify([1, 2]),
    JSON.stringify(progress));
  check('最终两批都算提交', summary.submittedBatches === 2 && summary.submittedCount === 150,
    `${summary.submittedBatches}/${summary.submittedCount}`);
}

/* 没有 Retry-After 头时按 5s 起步退避 */
{
  const sleep = instantSleep();
  let attempts = 0;
  const summary = await submitBatched(range(1), {
    sleep,
    submit: async () => {
      attempts += 1;
      if (attempts === 1) throw parseBusy(null);
      return { ok: true };
    },
  });
  check('缺 Retry-After 用 5s 基数', JSON.stringify(sleep.waits) === JSON.stringify([5000]),
    JSON.stringify(sleep.waits));
  check('缺头也能重试成功', summary.ok === true, JSON.stringify(summary));
}

/* 只有 parse_busy 重试:风控/容量/参数错原样失败 */
{
  const sleep = instantSleep();
  const throttle = new Error('B 站风控中');
  throttle.code = 'upstream_rate_limited';
  throttle.status = 429;
  throttle.retryAfter = '30';
  const summary = await submitBatched(range(10), {
    sleep,
    submit: async () => { throw throttle; },
  });
  check('upstream_rate_limited 不重试', sleep.waits.length === 0 && summary.ok === false,
    `${sleep.waits.length}/${summary.ok}`);
  check('风控原因原样带出', summary.error === throttle, String(summary.error));
  check('batchIsParseBusy 只认 parse_busy',
    batchIsParseBusy(parseBusy()) === true && batchIsParseBusy(throttle) === false,
    'hasParseBusy 判定错');
}

/* ---------- 4. 重试耗尽 → 计入失败 ---------- */
{
  const sleep = instantSleep();
  const summary = await submitBatched(range(150), {
    sleep,
    submit: async () => { throw parseBusy('5'); },
  });
  check('重试耗尽后失败', summary.ok === false, JSON.stringify(summary));
  check('重试上限 3 次', summary.retries === 3, String(summary.retries));
  check('三次退避 5/10/20s', JSON.stringify(sleep.waits) === JSON.stringify([5000, 10000, 20000]),
    JSON.stringify(sleep.waits));
  check('累计等待 35s 未超 60s 上限', sleep.waits.reduce((a, b) => a + b, 0) === 35000,
    String(sleep.waits.reduce((a, b) => a + b, 0)));
  const text = batchFailureText(summary);
  check('失败汇总指出第 1 / 2 批', text.includes('第 1 / 2 批失败'), text);
  check('失败汇总是 parse_busy 的原因', text.includes('解析请求过多'), text);
  check('一批都没提交时不编「已提交 0 批」', !text.includes('已提交'), text);
}

/* 累计等待上限:Retry-After 25s 时第二次退避就顶到 60s 上限 */
{
  const sleep = instantSleep();
  const summary = await submitBatched(range(10), {
    sleep,
    submit: async () => { throw parseBusy('25'); },
  });
  check('单次等待封顶 30s', JSON.stringify(sleep.waits) === JSON.stringify([25000, 30000]),
    JSON.stringify(sleep.waits));
  check('累计等待上限挡住第三次', summary.retries === 2, String(summary.retries));
  check('等待上限后仍然失败', summary.ok === false, JSON.stringify(summary));
}

/* ---------- 5. 中途某批失败:停在那里并汇总 ---------- */
{
  const sleep = instantSleep();
  const submitted = [];
  const summary = await submitBatched(range(250), {
    sleep,
    submit: async (chunk, meta) => {
      submitted.push(chunk.length);
      if (meta.index === 2) {
        const error = new Error('服务器处理失败，请查看应用日志');
        error.status = 500;
        error.code = 'internal_error';
        throw error;
      }
      return { ok: true };
    },
  });
  check('第二批失败后停止', submitted.length === 2, JSON.stringify(submitted));
  check('已提交批数/项数', summary.submittedBatches === 1 && summary.submittedCount === 100,
    `${summary.submittedBatches}/${summary.submittedCount}`);
  check('失败批序号(0 基)', summary.failedIndex === 1, String(summary.failedIndex));
  const text = batchFailureText(summary);
  check('汇总含已提交批数', text.includes('已提交 1 / 3 批（100 项）'), text);
  check('汇总含失败批与原因', text.includes('第 2 / 3 批失败：服务器处理失败'), text);
  check('汇总含未提交批数', text.includes('其余 2 批未提交'), text);
}

/* 容量拒绝:用服务端带回的真实数字说清 */
{
  const error = new Error('任务历史已达上限');
  error.status = 409;
  error.code = 'task_capacity_exceeded';
  error.payload = {
    ok: false, code: 'task_capacity_exceeded',
    capacity: 'total', limit: 10000, current: 9990, requested: 100,
  };
  check('容量原因带真实数字',
    batchErrorText(error) === '任务记录装不下（上限 10000 条，已有 9990 条，本批 100 条）',
    batchErrorText(error));
}

/* ---------- 6. 提交前预检 ---------- */
{
  const queued = (n, status = 'queued') => Array.from({ length: n }, () => ({ status }));
  const limits = { pending: 500, total: 10000 };

  check('队列装得下不提示',
    batchCapacityNotice(queued(480), 20, limits) === '', batchCapacityNotice(queued(480), 20, limits));

  const queueNotice = batchCapacityNotice(queued(480), 250, limits);
  check('队列装不下有明确说明', queueNotice.includes('等待队列放不下'), queueNotice);
  check('说明里有上限/已排队/本次', queueNotice.includes('500') && queueNotice.includes('480')
    && queueNotice.includes('250'), queueNotice);

  const historyTasks = [...queued(9990, 'done')];
  const historyNotice = batchCapacityNotice(historyTasks, 50, limits);
  check('任务史满有明确说明', historyNotice.includes('任务记录放不下'), historyNotice);

  /* 预检走 /api/tasks(本地接口),读成功即按快照判定 */
  let calls = 0;
  const pre = await batchPreflight(250, {
    fetchTasks: async () => { calls += 1; return { ok: true, tasks: queued(480) }; },
  });
  check('预检发一次本地请求', calls === 1, String(calls));
  check('预检拦截超量提交', pre.ok === false && pre.notice.includes('等待队列放不下'),
    JSON.stringify(pre));

  const ok = await batchPreflight(20, {
    fetchTasks: async () => ({ ok: true, tasks: queued(480) }),
  });
  check('预检放行装得下的量', ok.ok === true && ok.notice === '', JSON.stringify(ok));

  const skipped = await batchPreflight(250, {
    fetchTasks: async () => { throw new Error('网络抖动'); },
  });
  check('读不到任务表就跳过预检', skipped.ok === true && skipped.skipped === true,
    JSON.stringify(skipped));
}

/* 服务端容量拒绝会纠正镜像上限(镜像漂移自愈) */
{
  check('镜像默认值 = 后端常量', batchCapacityLimits().pending === lib.num.queue
    && batchCapacityLimits().total === lib.num.history, JSON.stringify(batchCapacityLimits()));
  noteTaskCapacityError({
    payload: { code: 'task_capacity_exceeded', capacity: 'pending', limit: 800, current: 200, requested: 700 },
  });
  check('容量拒绝更新队列上限', batchCapacityLimits().pending === 800,
    String(batchCapacityLimits().pending));
  const pre = await batchPreflight(600, {
    fetchTasks: async () => ({ ok: true, tasks: Array.from({ length: 200 }, () => ({ status: 'queued' })) }),
  });
  check('预检改用服务端上限', pre.ok === true, JSON.stringify(pre));
}

/* ---------- 7. 文件夹/合集链接超过 100 项 ---------- */
{
  /* 模拟后端:一条链接展开成 60 项;一批里累计超 100 项就 400 too_many_items。
     5 条链接 = 300 项 —— 正是「粘贴一批合集链接」的形状。 */
  const perLink = 60;
  const requests = [];
  const accepted = [];
  const merged = [];

  const summary = await submitBatched(['f1', 'f2', 'f3', 'f4', 'f5'], {
    splitOnOverflow: true,
    sleep: instantSleep(),
    submit: async (chunk) => {
      requests.push(chunk.length);
      if (chunk.length * perLink > 100) throw tooMany();
      accepted.push(chunk.length);
      return {
        ok: true,
        items: Array.from({ length: perLink }, (_v, i) => ({ id: chunk[0] + '#' + i })),
      };
    },
    onBatch: (results) => {
      merged.push(...results.flatMap((r) => r.items));
    },
  });

  check('多链接溢出:整体成功', summary.ok === true, JSON.stringify(summary));
  check('被接受的请求展开后都 ≤ 100 项', accepted.every((n) => n * perLink <= 100),
    JSON.stringify(accepted));
  check('请求条目数不超原始批次', requests.every((n) => n <= 5), JSON.stringify(requests));
  check('拆出来的项一条不少', merged.length === 300, String(merged.length));
  check('拆分不改变批次总数', summary.batchCount === 1 && summary.submittedBatches === 1,
    `${summary.batchCount}/${summary.submittedBatches}`);
  check('拆分不产生额外重试计数', summary.retries === 0, String(summary.retries));
}

/* 单个链接自己就超 100 项:拆无可拆 → 点名那条链接并给出去路 */
{
  const link = 'https://space.bilibili.com/123456/favlist?fid=987654&ftype=create';
  const summary = await submitBatched([link], {
    splitOnOverflow: true,
    sleep: instantSleep(),
    submit: async () => { throw tooMany(); },
  });
  check('单链接超限明确失败', summary.ok === false, JSON.stringify(summary));
  check('单链接不再尝试拆分', summary.retries === 0 && summary.failedIndex === 0,
    `${summary.retries}/${summary.failedIndex}`);
  const overflowText = batchParseOverflowText(link.slice(0, 41) + '…');
  check('溢出文案指出是哪条链接', overflowText.includes('favlist'), overflowText);
  check('溢出文案给出多行粘贴的出路', overflowText.includes('分行粘贴'), overflowText);
  const text = batchFailureText(summary, overflowText);
  check('单批失败不加「第 1 / 1 批」前缀', !text.includes('第 1 / 1 批'), text);
  check('失败汇总带出可执行出路', text.includes('分行粘贴'), text);
}

if (failures.length) {
  console.error('FAIL:\n' + failures.join('\n'));
  process.exit(1);
}
console.log('RESULT: ALL PASS');
