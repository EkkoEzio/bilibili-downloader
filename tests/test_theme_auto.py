"""PROD-15 主题:auto 跟随系统 + 首帧同步应用(2026-12-01)。

本文件锁两件事:

1. **前端行为**——Node 最小 DOM 桩真实执行 ``static/js/theme.js``
   (``tests/js_runner/theme_auto_test.mjs``):auto 跟随系统明暗切换、
   change 监听只注册一次、显式 light/dark 不被系统切换拉走、切回 auto
   立即按系统值应用;``primeTheme()`` 同步读 localStorage 落地(首帧期间
   零网络请求);
2. **启动顺序**——app.js 的 ``theme.primeTheme()`` 在模块顶层、先于
   唯一一次 ``/api/config`` 与 ``init()``;init 不再重复调用
   ``settings.loadConfig()``,配置回来后按「存储值优先」校正。

``tests/test_app.py`` 是单写者文件(其它工作包也在改),所以本包的断言
写在这里,不去碰 test_app.py。
"""
import os

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(BASE, "static", "js")
DRIVER = os.path.join(BASE, "tests", "js_runner", "theme_auto_test.mjs")


def _src(name: str) -> str:
    with open(os.path.join(JS_DIR, name), encoding="utf-8") as handle:
        return handle.read()


def _code(name: str) -> str:
    """去掉 /* */ 注释后的源码:解释「为什么删掉某调用」的注释里会出现
    被删除的调用字面量,结构断言必须只看代码。"""
    import re
    return re.sub(r"/\*[\s\S]*?\*/", "", _src(name))


@pytest.fixture(scope="module")
def driver_run(node_driver_factory):
    """跑一次 Node 行为驱动,结果在模块内共享。"""
    assert os.path.isfile(DRIVER), "主题行为驱动要存在"
    return node_driver_factory(DRIVER, timeout=60)


# ---------- 1. Node 行为驱动 ----------

def test_theme_auto_behavior(driver_run):
    """auto 跟随系统 + 首帧同步应用:Node 最小 DOM 桩真实执行 theme.js。"""
    proc = driver_run
    assert proc.returncode == 0, (
        f"主题行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}"
    )
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"


@pytest.mark.parametrize("case_name", [
    "prime_theme_sync",
    "prime_theme_stored",
    "auto_follows_system",
    "explicit_not_followed",
    "auto_switch_applies_now",
    "app_startup_order",
])
def test_theme_auto_case_ran(driver_run, case_name):
    """每个场景都要真的跑到(防止驱动被改成空跑也报 ALL PASS)。"""
    proc = driver_run
    assert proc.returncode == 0, f"驱动失败:\n{proc.stdout[-2000:]}"
    assert f"[case] {case_name} -> PASS" in proc.stdout, (
        f"场景 {case_name} 没有跑过(可能被跳过或改名):\n{proc.stdout[-2000:]}"
    )


# ---------- 2. 启动顺序(README / 前端架构文档会写这一条) ----------

def test_app_primes_theme_before_any_config_request():
    """首帧主题必须在任何 /api/config 请求之前同步落地。

    回归(PROD-15):init() 先 await settings.loadConfig()、再 await
    /api/config,主题排在两次串行请求之后——暗色用户开屏先看到亮色。
    修法=模块顶层先 primeTheme(),配置回来后再校正。
    """
    app_js = _code("app.js")
    prime_at = app_js.index("theme.primeTheme()")
    init_at = app_js.index("(async function init()")
    config_at = app_js.index("'/api/config'")
    assert prime_at < init_at, "primeTheme 必须在模块顶层,不能回到 init 里"
    assert prime_at < config_at, "primeTheme 必须早于 /api/config,否则首帧仍闪白"


def test_app_config_request_is_not_duplicated():
    """启动期只请求一次 /api/config:settings.loadConfig() 不返回配置体,
    再单独请求一次就是两次串行请求(同时推迟首屏主题)。"""
    app_js = _code("app.js")
    assert app_js.count("'/api/config'") == 1, \
        "启动期应只请求一次 /api/config(下载目录 + 主题共用)"
    assert "settings.loadConfig(" not in app_js, \
        "重复的 settings.loadConfig() 调用应移除,由复用的配置写回下载目录"
    assert "settings.setDlDir(cfg.download_dir)" in app_js, \
        "复用的配置必须写回下载目录(原 loadConfig 的职责)"


def test_theme_auto_registers_change_listener_once():
    """auto 的 change 监听只注册一次,且非 auto 时不动外观。"""
    theme_js = _src("theme.js")
    assert "export function primeTheme()" in theme_js, "首帧同步入口要导出"
    assert "export function applyTheme(theme)" in theme_js
    watch = theme_js[theme_js.index("function watchSystemTheme()"):]
    watch = watch[:watch.index("\n}")]
    assert "change" in watch and "addEventListener" in watch, \
        "auto 必须监听 prefers-color-scheme 的 change"
    assert "_systemBound" in watch, "监听只注册一次(幂等),不能每次 applyTheme 都加一遍"
    assert "_current !== 'auto'" in watch, "非 auto 时系统切换不得改外观"
