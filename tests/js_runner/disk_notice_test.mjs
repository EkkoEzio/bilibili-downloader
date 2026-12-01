/* PROD-12 磁盘空间文案 —— 行为驱动(零 npm 依赖,Node 18+ 原生 ESM)。

   从 static/js 里**抽真实源码**在 Node 里执行(不抄一份实现):
   - pages/downloads.js 的 formatDiskSpace / formatDiskSpaceMb:
     两段式「剩余 12.3 GB / 共 460 GB」的进位与精度;
   - newdl.js 的 estimateSelectedMb / diskShortageText:
     前端提示性估算(视频流 + 独立音轨)与「需要约 X，剩余 Y」文案。

   退出码 0 且打印「RESULT: ALL PASS」= 全部通过。 */

const fs = await import('node:fs');
const { fileURLToPath } = await import('node:url');
const assert = (await import('node:assert/strict')).default;

const BASE = new URL('../../', import.meta.url);
const DOWNLOADS_JS = process.argv[2]
  || fileURLToPath(new URL('static/js/pages/downloads.js', BASE));
const NEWDL_JS = process.argv[3]
  || fileURLToPath(new URL('static/js/newdl.js', BASE));

const downloadsSrc = fs.readFileSync(DOWNLOADS_JS, 'utf8');
const newdlSrc = fs.readFileSync(NEWDL_JS, 'utf8');

/* 截 `function <name>(...) { ... }`(含花括号);先跳过形参默认值里的括号。
   被抽的函数体内没有不平衡的花括号,朴素配平足够。 */
function functionSource(source, name, file) {
  const marker = source.indexOf('function ' + name + '(');
  if (marker < 0) throw new Error(file + ' 里找不到函数 ' + name);
  const paramsStart = source.indexOf('(', marker);
  let parens = 0;
  let paramsEnd = -1;
  for (let i = paramsStart; i < source.length; i += 1) {
    if (source[i] === '(') parens += 1;
    else if (source[i] === ')') {
      parens -= 1;
      if (parens === 0) { paramsEnd = i; break; }
    }
  }
  if (paramsEnd < 0) throw new Error(name + ' 参数括号不配平');
  const bodyStart = source.indexOf('{', paramsEnd);
  let depth = 0;
  for (let i = bodyStart; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(marker, i + 1);
    }
  }
  throw new Error(name + ' 函数体花括号不配平');
}

const bundle = [
  functionSource(downloadsSrc, 'formatDiskSpace', 'downloads.js'),
  functionSource(downloadsSrc, 'formatDiskSpaceMb', 'downloads.js'),
  functionSource(newdlSrc, 'estimateSelectedMb', 'newdl.js'),
  functionSource(newdlSrc, 'diskShortageText', 'newdl.js'),
].join('\n');

const api = new Function(`${bundle}
return { formatDiskSpace, formatDiskSpaceMb, estimateSelectedMb, diskShortageText };`)();

const GB = 1024 ** 3;
const MB = 1024 ** 2;

/* 1. 两段式文案:大数不要假精度,小数保留一位。 */
assert.equal(api.formatDiskSpace(0), '0 B');
assert.equal(api.formatDiskSpace(12.3 * GB), '12.3 GB');
assert.equal(api.formatDiskSpace(460 * GB), '460 GB');
assert.equal(api.formatDiskSpace(800 * MB), '800 MB');
assert.equal(api.formatDiskSpace(512), '512 B');
assert.equal(api.formatDiskSpaceMb(900), '900 MB');
assert.equal(api.formatDiskSpaceMb(12.3 * 1024), '12.3 GB');
assert.equal(api.formatDiskSpaceMb(0), '0 B');

/* 2. 前端估算:所选档位 + 独立音轨;缺 size_mb 返回 null(不拿 0 当估算)。 */
const formats = [
  { format_id: '120', label: '1080P60', kind: 'video', height: 1080, size_mb: 100 },
  { format_id: '80', label: '1080P', kind: 'video', height: 1080, size_mb: 60 },
  { format_id: '30280', label: '音频', kind: 'audio', size_mb: 5 },
];
assert.equal(api.estimateSelectedMb(formats, '1080P'), 65);
assert.equal(api.estimateSelectedMb(formats, '1080P60'), 105);
assert.equal(api.estimateSelectedMb(formats, '音频'), 5);
assert.equal(api.estimateSelectedMb(formats, ''), null);
assert.equal(api.estimateSelectedMb(formats, '4K'), null);
assert.equal(api.estimateSelectedMb(
  [{ format_id: '1', label: '720P', kind: 'av', size_mb: 0 }], '720P'), null);

/* 3. 磁盘不足文案:优先用后端的 needed_mb/free_mb,缺字段退回后端原文。 */
assert.equal(api.diskShortageText({ needed_mb: 900, free_mb: 500 }),
  '需要约 900 MB，剩余 500 MB');
assert.equal(api.diskShortageText({ needed_mb: 12.3 * 1024, free_mb: 512 }),
  '需要约 12.3 GB，剩余 512 MB');
assert.equal(api.diskShortageText({}, '后端原文'), '后端原文');
assert.equal(api.diskShortageText(null), '磁盘空间不足');

console.log('RESULT: ALL PASS');
