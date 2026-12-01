/* PROD-15 主题跟随与首帧同步应用 —— 行为驱动(零 npm 依赖,Node 18+ 原生 ESM)。

   在 Node 里以最小 DOM 桩真实执行 static/js/theme.js,覆盖:

     1. primeTheme() 同步读 localStorage 立即应用(不需要 await;驱动把
        fetch 换成抛错桩,首帧期间任何网络请求都会让用例失败);
     2. auto 跟随系统切换:change 监听只注册一次,系统明→暗→明都改外观;
     3. 非 auto(light / dark)不被系统切换拉走;
     4. 切回 auto 立即按系统当前值应用;
     5. app.js 的启动顺序:primeTheme 在模块顶层、先于唯一一次 /api/config
        与 init();init 不再重复调用 settings.loadConfig()。

   由 pytest(tests/test_theme_auto.py)以 node 子进程驱动:退出码 0 =
   全部断言通过,stdout 逐行打印场景结果。 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const jsRoot = path.resolve(here, '..', '..', 'static', 'js');

/* ---------- 最小 DOM / 环境桩 ---------- */

function makeClassList() {
  const set = new Set();
  return {
    add(...names) { names.forEach((n) => set.add(n)); },
    remove(...names) { names.forEach((n) => set.delete(n)); },
    contains: (name) => set.has(name),
    toggle(name, force) {
      const on = force === undefined ? !set.has(name) : !!force;
      if (on) set.add(name); else set.delete(name);
      return on;
    },
  };
}

const mediaQuery = {
  matches: false,
  registrations: 0,
  handlers: [],
  addEventListener(type, handler) {
    if (type !== 'change') return;
    this.registrations += 1;
    this.handlers.push(handler);
  },
  addListener(handler) {
    this.registrations += 1;
    this.handlers.push(handler);
  },
  set(matches) { this.matches = !!matches; return this; },
  emit() { this.handlers.forEach((handler) => handler({ matches: this.matches })); },
};

const body = { classList: makeClassList() };
const themeBtn = {
  innerHTML: '', title: '', attributes: {},
  setAttribute(name, value) { this.attributes[name] = value; },
};

let fetchCalls = 0;
globalThis.document = {
  body,
  getElementById: (id) => (id === 'tb-theme' ? themeBtn : null),
};
globalThis.window = {
  matchMedia: (query) => mediaQuery,
};
const store = new Map();
globalThis.localStorage = {
  getItem: (key) => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => { store.set(key, String(value)); },
  removeItem: (key) => { store.delete(key); },
};
globalThis.fetch = () => {
  fetchCalls += 1;
  throw new Error('首帧主题不应发出网络请求');
};

/* ---------- 场景执行 ---------- */

const results = [];
function record(name, pass, detail) {
  results.push({ name, pass, detail });
  console.log('[case] ' + name + ' -> ' + (pass ? 'PASS' : 'FAIL') + (pass ? '' : ' :: ' + detail));
}

const themeUrl = pathToFileURL(path.join(jsRoot, 'theme.js')).href;
const theme = await import(themeUrl);

const isDark = () => body.classList.contains('dark');

function casePrimeDefaultsToAuto() {
  mediaQuery.set(true);
  localStorage.removeItem('bd_theme');
  fetchCalls = 0;
  // 不 await:primeTheme 必须在模块顶层同步完成首帧应用
  const applied = theme.primeTheme();
  if (fetchCalls !== 0) {
    return record('prime_theme_sync', false, '首帧应用前发出了 fetch 请求');
  }
  if (applied !== 'auto' || !isDark()) {
    return record('prime_theme_sync', false,
      '无存储值时应同步按 auto 应用系统暗色,实际 applied=' + applied + ' dark=' + isDark());
  }
  if (mediaQuery.registrations !== 1) {
    return record('prime_theme_sync', false,
      'auto 的 change 监听应注册一次,实际 ' + mediaQuery.registrations);
  }
  record('prime_theme_sync', true, '无存储值:同步按 auto 应用且只注册一次系统监听');
}

function casePrimeUsesStoredTheme() {
  mediaQuery.set(false);           // 系统亮色
  localStorage.setItem('bd_theme', 'dark');
  fetchCalls = 0;
  const applied = theme.primeTheme();
  if (fetchCalls !== 0 || applied !== 'dark' || !isDark()) {
    return record('prime_theme_stored', false,
      '存储为 dark 时必须同步应用,实际 applied=' + applied
      + ' dark=' + isDark() + ' fetch=' + fetchCalls);
  }
  if (themeBtn.title !== '切换为亮色' || themeBtn.attributes['aria-label'] !== '切换为亮色') {
    return record('prime_theme_stored', false,
      '昼夜按钮文案应跟随暗色状态,实际 title=' + themeBtn.title);
  }
  record('prime_theme_stored', true, '存储为 dark:同步应用,按钮文案同步');
}

function caseAutoFollowsSystem() {
  mediaQuery.set(false);
  theme.applyTheme('auto');
  if (isDark()) {
    return record('auto_follows_system', false, '系统亮色时 auto 不应是暗色');
  }
  mediaQuery.set(true);
  mediaQuery.emit();
  if (!isDark()) {
    return record('auto_follows_system', false, '系统切暗后 auto 未跟随');
  }
  mediaQuery.set(false);
  mediaQuery.emit();
  if (isDark()) {
    return record('auto_follows_system', false, '系统切亮后 auto 未跟随');
  }
  theme.applyTheme('auto');
  theme.applyTheme('auto');
  if (mediaQuery.registrations !== 1) {
    return record('auto_follows_system', false,
      '反复 applyTheme(auto) 不应重复注册监听,实际 ' + mediaQuery.registrations);
  }
  record('auto_follows_system', true, '明→暗→明跟随,监听保持一次');
}

function caseExplicitThemeDoesNotFollow() {
  mediaQuery.set(true);
  theme.applyTheme('light');
  if (isDark()) {
    return record('explicit_not_followed', false, '显式 light 时不应是暗色');
  }
  mediaQuery.emit();               // 系统仍是暗色:light 用户不该被拽走
  if (isDark()) {
    return record('explicit_not_followed', false, '系统切换把显式 light 改成了暗色');
  }
  mediaQuery.set(false);
  theme.applyTheme('dark');
  mediaQuery.emit();
  if (!isDark()) {
    return record('explicit_not_followed', false, '系统切换把显式 dark 改成了亮色');
  }
  record('explicit_not_followed', true, '显式 light/dark 不被系统切换改变');
}

function caseSwitchBackToAutoAppliesNow() {
  mediaQuery.set(false);
  theme.applyTheme('dark');
  theme.applyTheme('auto');        // 切回 auto:立即按系统值(亮)落地
  if (isDark()) {
    return record('auto_switch_applies_now', false, '切回 auto 未立即按系统亮色应用');
  }
  mediaQuery.set(true);
  mediaQuery.emit();
  if (!isDark()) {
    return record('auto_switch_applies_now', false, '切回 auto 后系统暗色未跟随');
  }
  record('auto_switch_applies_now', true, '切回 auto 立即应用并继续跟随');
}

function caseAppStartupOrder() {
  const raw = fs.readFileSync(path.join(jsRoot, 'app.js'), 'utf8');
  // 注释里会提到 settings.loadConfig()(解释为什么删掉),按代码断言前先剥注释
  const appSource = raw.replace(/\/\*[\s\S]*?\*\//g, '');
  const primeAt = appSource.indexOf('theme.primeTheme()');
  const initAt = appSource.indexOf('(async function init()');
  const configAt = appSource.indexOf("'/api/config'");
  if (primeAt < 0) return record('app_startup_order', false, 'app.js 没有调用 theme.primeTheme()');
  if (initAt < 0) return record('app_startup_order', false, 'app.js 找不到 init()');
  if (primeAt > initAt) {
    return record('app_startup_order', false, 'primeTheme 不在模块顶层(落在 init 之后)');
  }
  if (configAt < 0 || primeAt > configAt) {
    return record('app_startup_order', false, 'primeTheme 排在 /api/config 之后,首帧仍会闪白');
  }
  const configCount = appSource.split("'/api/config'").length - 1;
  if (configCount !== 1) {
    return record('app_startup_order', false,
      '启动期应只请求一次 /api/config,实际出现 ' + configCount + ' 次');
  }
  if (appSource.includes('settings.loadConfig(')) {
    return record('app_startup_order', false,
      'init 仍在调用 settings.loadConfig(),与 /api/config 请求重复');
  }
  const initBody = appSource.slice(initAt);
  if (!initBody.includes("theme.applyTheme(stored || (cfg && cfg.theme) || 'auto')")) {
    return record('app_startup_order', false, '配置回来后的主题校正缺失');
  }
  if (!initBody.includes('settings.setDlDir(cfg.download_dir)')) {
    return record('app_startup_order', false, '复用的配置没有写回下载目录');
  }
  record('app_startup_order', true,
    'primeTheme 在顶层且先于唯一一次 /api/config;配置回来按存储值校正');
}

const cases = [
  casePrimeDefaultsToAuto,
  casePrimeUsesStoredTheme,
  caseAutoFollowsSystem,
  caseExplicitThemeDoesNotFollow,
  caseSwitchBackToAutoAppliesNow,
  caseAppStartupOrder,
];
for (const run of cases) {
  try { run(); } catch (error) {
    record(run.name, false,
      '异常: ' + (error && error.stack ? error.stack.split('\n').slice(0, 4).join(' | ') : String(error)));
  }
}

const failed = results.filter((r) => !r.pass);
console.log(failed.length ? 'RESULT: FAIL ' + failed.length : 'RESULT: ALL PASS');
process.exit(failed.length ? 1 : 0);
