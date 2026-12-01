/* PROD-10 批量重新下载 —— 行为驱动(零 npm 依赖,Node 18+ 原生 ESM)。

   从 static/js/pages/downloads.js 里**抽真实源码**在 Node 里执行
   (不抄一份实现):资格筛选、逐条顺序提交、进度文案、错误码翻译、
   结果汇总、部分失败继续。

   覆盖清单(与 tests/test_batch_redownload.py 的断言互补):
   1. 资格:失败 / 已中断 / 已取消可选;已完成 / 排队 / 下载中 / 合并中 /
      取消中 / 重试中 / 未知状态不可选;缺 task_id 不可选;
   2. 多选 5 条:按勾选顺序逐条调用,进度 1/5 … 5/5,一条不落;
   3. 部分失败:失败项只记自己的原因,后续继续提交,汇总如实报数;
   4. 后端结构化错误码 → 可读文案(not_found / invalid_state /
      duplicate_task / parse_busy / upstream_rate_limited / 容量);
   5. 空选择与「全是不可重下项」的汇总文案。

   退出码 0 且打印「RESULT: ALL PASS」= 全部通过。 */

const fs = await import('node:fs');
const { fileURLToPath } = await import('node:url');

const SRC = process.argv[2]
  || fileURLToPath(new URL('../../static/js/pages/downloads.js', import.meta.url));

const source = fs.readFileSync(SRC, 'utf8');

function functionSource(name) {
  const marker = source.indexOf('function ' + name + '(');
  if (marker < 0) throw new Error('downloads.js 里找不到函数 ' + name);
  const start = source.slice(marker - 6, marker) === 'async ' ? marker - 6 : marker;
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

function constSource(name) {
  const pattern = new RegExp('(?:export\\s+)?const\\s+' + name + '\\s*=\\s*([^;]+);');
  const match = pattern.exec(source);
  if (!match) throw new Error('downloads.js 里找不到常量 ' + name);
  return `const ${name} = ${match[1]};`;
}

const CONST_NAMES = ['TASK_ACTIVE', 'REDOWNLOADABLE_STATUS', 'REDOWNLOAD_ERROR_TEXT'];

const FUNCTION_NAMES = [
  'canRedownload',
  'redownloadSkipReason',
  'redownloadErrorText',
  'redownloadProgressText',
  'redownloadSummaryText',
  'runRedownloadBatch',
];

const build = new Function(`
  ${CONST_NAMES.map(constSource).join('\n')}
  ${FUNCTION_NAMES.map(functionSource).join('\n')}
  return {
    REDOWNLOADABLE_STATUS,
    ${FUNCTION_NAMES.join(', ')},
  };
`);

const lib = build();
const {
  canRedownload, redownloadSkipReason, redownloadErrorText,
  redownloadProgressText, redownloadSummaryText, runRedownloadBatch,
} = lib;

const failures = [];
function check(name, ok, detail) {
  if (!ok) failures.push(`${name}: ${detail}`);
}

function item(taskId, status) {
  return { task_id: taskId, status };
}

function httpError(status, code, message, payload = null) {
  const error = new Error(message);
  error.name = 'HttpError';
  error.status = status;
  error.code = code;
  error.payload = payload;
  return error;
}

/* ---------- 1. 资格筛选 ---------- */
{
  const statuses = ['queued', 'downloading', 'merging', 'cancelling', 'retrying',
    'done', 'failed', 'cancelled', 'interrupted', 'unknown'];
  const picked = statuses.filter((status) => canRedownload(item('t', status)));
  check('只有失败/中断/取消可选', JSON.stringify(picked)
    === JSON.stringify(['failed', 'cancelled', 'interrupted']), JSON.stringify(picked));
  check('进行中一律不可选', !['queued', 'downloading', 'merging', 'cancelling', 'retrying']
    .some((status) => canRedownload(item('t', status))), '有进行中状态被放行');
  check('已完成不可选', canRedownload(item('t', 'done')) === false, 'done 被放行');
  check('缺 task_id 不可选', canRedownload({ status: 'failed' }) === false, '空 task_id 被放行');
  check('空条目不可选', canRedownload(null) === false && canRedownload({}) === false, '空值被放行');
  check('可重下状态常量只三档',
    JSON.stringify(lib.REDOWNLOADABLE_STATUS) === JSON.stringify(['failed', 'interrupted', 'cancelled']),
    JSON.stringify(lib.REDOWNLOADABLE_STATUS));

  check('跳过原因:已完成', redownloadSkipReason(item('t', 'done')) === '已完成',
    redownloadSkipReason(item('t', 'done')));
  check('跳过原因:进行中', redownloadSkipReason(item('t', 'downloading')) === '进行中',
    redownloadSkipReason(item('t', 'downloading')));
  check('跳过原因:未知', redownloadSkipReason(item('t', 'unknown')) === '状态不支持',
    redownloadSkipReason(item('t', 'unknown')));
}

/* ---------- 2. 多选 5 条:顺序与进度 ---------- */
{
  const five = ['a', 'b', 'c', 'd', 'e'].map((id, i) => item(id, i === 4 ? 'cancelled' : 'interrupted'));
  const calls = [];
  const progress = [];
  const results = await runRedownloadBatch(five, [], {
    submit: async (taskId) => { calls.push(taskId); },
    onProgress: (index, count) => progress.push(redownloadProgressText(index, count)),
  });
  check('5 条按勾选顺序逐条提交', JSON.stringify(calls) === JSON.stringify(['a', 'b', 'c', 'd', 'e']),
    JSON.stringify(calls));
  check('进度 1/5 … 5/5', JSON.stringify(progress) === JSON.stringify([
    '重下中…（第 1 / 5 条）', '重下中…（第 2 / 5 条）', '重下中…（第 3 / 5 条）',
    '重下中…（第 4 / 5 条）', '重下中…（第 5 / 5 条）',
  ]), JSON.stringify(progress));
  check('5 条全部成功', results.filter((r) => r.ok).length === 5, JSON.stringify(results));
  check('全成功汇总', redownloadSummaryText(results) === '成功 5 条，已重新加入下载队列',
    redownloadSummaryText(results));
  check('顺序提交(非并发)', calls.length === 5, String(calls.length));

  /* 逐条 await:注入的 submit 若被并发调用,前一个还没返回就会进入下一个。
     用 inFlight 计数直接证明串行。 */
  let inFlight = 0;
  let maxInFlight = 0;
  await runRedownloadBatch(five, [], {
    submit: async () => {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await Promise.resolve();
      inFlight -= 1;
    },
  });
  check('提交严格串行', maxInFlight === 1, String(maxInFlight));
}

/* ---------- 3. 部分失败:一条失败不中断后续 ---------- */
{
  const five = ['a', 'b', 'c', 'd', 'e'].map((id) => item(id, 'interrupted'));
  const calls = [];
  const results = await runRedownloadBatch(five, [], {
    submit: async (taskId) => {
      calls.push(taskId);
      if (taskId === 'b') throw httpError(409, 'duplicate_task', '该视频相同清晰度正在下载中');
      if (taskId === 'd') throw httpError(502, 'parse_failed', '重新解析失败：稿件可能已被删除');
    },
  });
  check('失败后仍继续提交剩余项', JSON.stringify(calls) === JSON.stringify(['a', 'b', 'c', 'd', 'e']),
    JSON.stringify(calls));
  const text = redownloadSummaryText(results);
  check('部分成功如实报数', text === '成功 3 条 / 跳过 2 条（同一视频相同清晰度已在下载 1 条，'
    + '重新解析失败：稿件可能已被删除 1 条）', text);
  check('失败项带原因', results.filter((r) => !r.ok).every((r) => r.reason), JSON.stringify(results));

  const allFail = await runRedownloadBatch(five, [], {
    submit: async () => { throw httpError(404, 'not_found', '任务不存在'); },
  });
  check('全失败也如实汇总', redownloadSummaryText(allFail) === '成功 0 条 / 跳过 5 条（任务不存在 5 条）',
    redownloadSummaryText(allFail));
}

/* ---------- 4. 混选:可重下 + 不可重下 ---------- */
{
  const eligible = [item('a', 'failed'), item('b', 'interrupted')];
  const skipped = [item('c', 'done'), item('d', 'downloading'), item('e', 'done')];
  const calls = [];
  const results = await runRedownloadBatch(eligible, skipped, {
    submit: async (taskId) => { calls.push(taskId); },
  });
  check('不可重下项不发给后端', JSON.stringify(calls) === JSON.stringify(['a', 'b']),
    JSON.stringify(calls));
  check('混选汇总按原因分组',
    redownloadSummaryText(results) === '成功 2 条 / 跳过 3 条（已完成 2 条，进行中 1 条）',
    redownloadSummaryText(results));
}

/* ---------- 5. 结构化错误码 → 可读文案 ---------- */
{
  const cases = [
    [404, 'not_found', '任务不存在'],
    [400, 'invalid_state', '任务状态已变化，不能重新下载'],
    [409, 'duplicate_task', '同一视频相同清晰度已在下载'],
    [429, 'parse_busy', '解析请求排队已满，请稍后重试'],
    [429, 'upstream_rate_limited', 'B 站风控中，请稍后重试'],
    [401, 'auth_required', '未登录或登录已失效'],
    [409, 'auth_context_changed', '登录状态已变化，请重试'],
  ];
  for (const [status, code, expected] of cases) {
    const got = redownloadErrorText(httpError(status, code, '后端原文'));
    check(`错误码 ${code} 翻译成可读文案`, got === expected, got);
  }
  const capacity = redownloadErrorText(httpError(409, 'task_capacity_exceeded', '任务历史容量不足', {
    ok: false, code: 'task_capacity_exceeded', capacity: 'total', limit: 10000, current: 9990,
  }));
  check('容量拒绝带真实数字', capacity === '任务记录容量不足（上限 10000 条，已有 9990 条）', capacity);
  const queue = redownloadErrorText(httpError(409, 'task_capacity_exceeded', 'x', {
    ok: false, code: 'task_capacity_exceeded', capacity: 'pending', limit: 500, current: 500,
  }));
  check('等待队列容量说清是哪一种', queue === '等待队列容量不足（上限 500 条，已有 500 条）', queue);
  check('parse_failed 保留后端原文',
    redownloadErrorText(httpError(502, 'parse_failed', '重新解析失败：稿件已被删除'))
      === '重新解析失败：稿件已被删除',
    redownloadErrorText(httpError(502, 'parse_failed', '重新解析失败：稿件已被删除')));
  check('未知错误回后端原文',
    redownloadErrorText(httpError(500, 'internal_error', '服务器处理失败')) === '服务器处理失败',
    redownloadErrorText(httpError(500, 'internal_error', '服务器处理失败')));
  check('完全没消息时有兜底文案',
    redownloadErrorText({}) === '重新下载失败', redownloadErrorText({}));
}

/* ---------- 6. 空选择 ---------- */
{
  check('空结果汇总', redownloadSummaryText([]) === '没有可重新下载的任务',
    redownloadSummaryText([]));
  check('空入参也安全', redownloadSummaryText(null) === '没有可重新下载的任务',
    redownloadSummaryText(null));
  const results = await runRedownloadBatch([], [], { submit: async () => { throw new Error('不该调用'); } });
  check('空批次不提交', results.length === 0, JSON.stringify(results));
  const onlySkipped = await runRedownloadBatch([], [item('x', 'done')], {
    submit: async () => { throw new Error('不该调用'); },
  });
  check('只有跳过项时汇总指出原因',
    redownloadSummaryText(onlySkipped) === '成功 0 条 / 跳过 1 条（已完成 1 条）',
    redownloadSummaryText(onlySkipped));
}

if (failures.length) {
  console.error('FAIL:\n' + failures.join('\n'));
  process.exit(1);
}
console.log('RESULT: ALL PASS');
