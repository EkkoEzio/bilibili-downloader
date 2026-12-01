"""全局隔离:测试绝不碰用户真实的运行时数据(data/)。

这里挡三类污染,都是真实踩过的:

1. **页面缓存**:曾因路由测试未隔离 CACHE_DIR,把单条 mock 合集写进真实
   `data/cache/`,用户每次跑完测试再打开「追更合集」必弹一次「查看最新」。

2. **任务史**:`taskstore` 是模块级全局状态,导入时就从真实 `data/tasks.json`
   恢复存量任务;任何触发 `_persist()` 的测试都会把「真实记录 + 测试残留」
   一起写回真实文件。轻则把 `merging` 改写成 `interrupted`(_load_persisted
   的正常语义,但发生在用户正下载时就是脏写),重则测试删掉了某条真实记录后
   一 persist 就永久丢失下载史——而 data/ 在 .gitignore 里,没有任何找回途径。

   所以:把 TASKS_FILE 指到临时目录,并给每个测试一张干净的任务表,
   结束后原样还回去。

3. **实例锁与导入期迁移写**:pytest 先导入 conftest 再导入测试模块,而测试
   模块一 import 就会触发 taskstore 的 `acquire_instance_lock()` 和
   `_load_persisted()`(后者会把迁移快照写回 tasks.json)。此前这要求应用
   必须先停掉才能跑测试——应用开着时整个测试套件在收集阶段就报
   AlreadyRunningError。这里在导入任何业务模块之前,把实例锁文件与任务史
   都重定向到本进程专属的沙盒目录:测试与应用可以并行,导入期迁移写也
   只会发生在沙盒里。
"""
import atexit
import shutil
import tempfile
from pathlib import Path

import pytest

import config
import instance_lock

# 每个测试进程一个独立沙盒;进程结束时尽力清理。
_TEST_SANDBOX = Path(tempfile.mkdtemp(prefix="bd-tests-sandbox-"))
atexit.register(lambda: shutil.rmtree(_TEST_SANDBOX, ignore_errors=True))

# 必须发生在任何 import taskstore 的模块之前(conftest 先于测试模块导入):
# - config.TASKS_FILE 是 taskstore `from config import TASKS_FILE` 的取值来源;
# - instance_lock._lock_path 在 acquire_instance_lock 调用时才读取,模块级
#   替换即可生效。真实 data/app.lock 与 data/tasks.json 从此与测试无关。
config.TASKS_FILE = _TEST_SANDBOX / "tasks.json"
instance_lock._lock_path = lambda: _TEST_SANDBOX / "app.lock"


# ---------------------------------------------------------------------------
# Node 行为驱动的公共入口(2026-11-30 TECH-02)
# ---------------------------------------------------------------------------
# 前端行为断言靠 Node 最小 DOM 桩(零 npm 依赖,Node 18+ 原生 ESM)执行。
# 三个地方都要跑它:test_app.py 的试点、test_player.py、test_a11y.py。
#
# 为什么要统一入口:
# 1) 缺 node 时**本地开发**应跳过而不是报错(FileNotFoundError 会让整个
#    文件红);但 CI 上 node 是 setup-node 钉死的,缺了要**失败**——那是
#    环境坏了,静默跳过等于把行为断言悄悄废掉。CI_NODE_REQUIRED=1 时
#    缺 node 直接失败。
# 2) Windows 上 subprocess 的默认编码是 cp1252,node 驱动的失败分支输出
#    含中文,解码会抛 UnicodeDecodeError 把「断言失败」变成「解码崩溃」。
#    显式用 utf-8 + errors="replace"。
import os
import shutil
import subprocess

HAS_NODE = shutil.which("node") is not None
NODE_REQUIRED = os.environ.get("CI_NODE_REQUIRED", "") == "1"


def _run_node_driver(driver_path: str, *, timeout: int = 120):
    """跑一个 Node 行为驱动脚本,返回 CompletedProcess(缺 node 时 None)。"""
    if not HAS_NODE:
        if NODE_REQUIRED:
            raise RuntimeError(
                "CI 上找不到 node——前端行为断言无法运行。"
                "ci.yml 里有 setup-node 步骤,缺它说明环境有问题,必须暴露。")
        return None
    return subprocess.run(
        ["node", str(driver_path)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


@pytest.fixture(scope="session")
def node_driver_factory():
    """跑 Node 行为驱动的工厂:node_driver_factory(脚本路径) -> CompletedProcess。

    缺 node 时:CI(``CI_NODE_REQUIRED=1``)让用例失败——CI 上 node 是
    setup-node 钉死的,缺它说明环境坏了,静默跳过等于把行为断言悄悄废掉;
    本地开发则 skip(该机器没装 Node 不是代码问题)。
    输出按 utf-8 解码:Windows 默认 cp1252 解不了中文失败信息。

    做成 session 级:module 级 fixture 也能安全依赖它。
    """
    def _run(driver_path, *, timeout: int = 120):
        proc = _run_node_driver(driver_path, timeout=timeout)
        if proc is None:
            pytest.skip("需要 Node 18+(驱动前端行为断言)")
        return proc
    return _run


@pytest.fixture
def node_driver(node_driver_factory):
    """单次跑 Node 行为驱动的便捷入口。"""
    return node_driver_factory


@pytest.fixture(autouse=True)
def _isolate_pagecache(tmp_path, monkeypatch):
    import pagecache
    monkeypatch.setattr(pagecache, "CACHE_DIR", tmp_path)


@pytest.fixture(autouse=True)
def _isolate_taskstore(tmp_path, monkeypatch):
    """任务史落盘重定向到 tmp,任务表每个用例独立。"""
    import taskstore
    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    saved = dict(taskstore._tasks)
    taskstore._tasks.clear()
    try:
        yield
    finally:
        taskstore._tasks.clear()
        taskstore._tasks.update(saved)


@pytest.fixture(autouse=True)
def _isolate_up_list(tmp_path, monkeypatch):
    """UP/合集订阅落盘重定向到 tmp:测试绝不读写真实 data/up_list.json。

    第 4 类污染,2026-10-31 补。`auto_refresh.refresh_once` 现在会读
    `up_list.list_collections()`:不隔离时测试会拿真实订阅里的合集去打 B 站
    请求(实测把一轮检查拖到秒级),并可能把 `seen_bvids`/`checked_at` 写回
    真实文件——那条订阅属于用户,写坏了没有找回途径。

    注意必须打在 `up_list` 模块上:`up_list` 是 `from config import
    UP_LIST_FILE`,改 config 的常量对它无效。
    """
    import up_list
    monkeypatch.setattr(up_list, "UP_LIST_FILE", tmp_path / "up_list.json")


# ---------------------------------------------------------------------------
# TECH-16:真实等待的隔离(2026-12-01)
# ---------------------------------------------------------------------------
# 这一组 fixture 只动**测试进程内的等待与读取**,不改任何产品代码的行为。
# 三条真实等待曾把全量测试拖到 41 秒(基线 e953225):
#
#   1. `request_governor` 的接口间隔:sensitive 1.5s / media 0.5s。
#      测试里连打三次「关注」就等于付两次 1.5 秒间隔(实测 4.9s)。
#   2. 浏览器 Cookie 提取:yt-dlp 真的去读本机 Edge 的 Cookies 库并解密
#      (实测单次 2.1s)。测试凭什么读用户浏览器的凭据?
#   3. 媒体闸门 / 静默屏障的秒级预算。
#
# 隔离方式都是「把等待换成 0、把外部读取换成桩」,**不删断言、不放宽阈值**:
# 被测语义(调用顺序、重试次数、终态、缓存命中)一条不少。

@pytest.fixture(autouse=True)
def _collapse_governor_spacing(monkeypatch):
    """把 governor 的接口间隔与抖动压到 0,保留全部治理语义。

    保留的:并发槽(`_slots`)、账号级冷却(`trip`/`note_api_code`)、
    `call`/`wait` 的准入顺序、`reset_spacing` 的行为。
    压掉的:按 kind 的最小间隔(`_INTERVALS`)与抖动(`_JITTER`)。

    为什么安全:间隔是**防风控的等待**,不是被测行为。测试里把间隔设成 0
    之后,「第二次调用要等 1.5 秒」这个事实照旧成立(间隔表没被改),
    只是不再真的睡。真正断言间隔数值的测试在
    `tests/test_auto_refresh.py::test_serial_interval_between_ups`
    (那是 auto_refresh 的 UP_INTERVAL,不走 governor,不受影响)。
    """
    import request_governor
    governor = request_governor.governor
    # 打在**类**上,不是实例上:monkeypatch 撤销实例属性后会在实例 __dict__
    # 里留一个同名影子属性(值已还原,但属性从此常驻),后续任何
    # `self._INTERVALS` 读到的都是那个影子。改类属性则撤销后彻底回到原状。
    monkeypatch.setattr(request_governor.RequestGovernor, "_INTERVALS", {
        kind: 0.0 for kind in request_governor.RequestGovernor._INTERVALS})
    monkeypatch.setattr(request_governor.RequestGovernor, "_JITTER", {
        kind: 0.0 for kind in request_governor.RequestGovernor._JITTER})
    # 冷却状态是跨用例的模块级残留:不重置的话,某个用例 trip() 之后
    # 后续用例会一直撞冷却(表现为莫名其妙的 UpstreamRateLimitError)。
    with governor._lock:
        governor._cooldown_until_mono = 0.0
        governor._cooldown_until_wall = 0.0
        governor._rate_limit_events = 0
        governor._last_status = 0
    governor.reset_spacing()


@pytest.fixture(autouse=True)
def _isolate_browser_cookies(monkeypatch, tmp_path):
    """测试绝不读本机浏览器的 Cookie 库,也不写真实 data/ 下的认证文件。

    三处污染一起挡:

    1. `browser_cookies._extract` 会真的让 yt-dlp 去解密本机 Edge 的
       Cookies 库(实测单次 1.8 秒,而且读到的是**用户的真实登录态**——
       测试读用户凭据本身就是问题)。
    2. `bilibili_auth` 的 `SESSION_COOKIE_FILE` / `COOKIE_FILE` 指向真实
       `data/`,测试里解析上下文会写 `data/auth-context.json`
       (真实机器上实测把用户的 `generation` 推进了)。
    3. `_legacy_context` 在拿不到状态时回落 `source="browser"`,于是每次
       `get_auth_context()` 都会触发一次浏览器探测。

    桩打在 `_extract`(**解密**那一步)而不是 `extract_cookies`:
    `extract_cookies` 本身是**被测对象**(tests/test_browser_cookies.py
    逐条锁它的 profile 选择逻辑),把它桩掉等于把被测行为换成了桩行为。
    `_extract` 才是真正的外部读取(yt-dlp + 钥匙串 + 用户 Cookies 库),
    桩掉它之后:profile 枚举、多 profile 挑选、SESSDATA 判定、
    兜底策略全都照原逻辑跑,只是不再真的去解密磁盘上的凭据。

    桩返回一个**没有任何登录态**的空 jar:认证上下文因此是「有 source、
    无登录态」,与「未登录」同义。**不改变被测语义**——被测的从来不是
    「用户浏览器里登没登录」。
    """
    import bilibili_auth
    import browser_cookies
    import yt_dlp

    monkeypatch.setattr(bilibili_auth, "SESSION_COOKIE_FILE",
                        tmp_path / "sess.json")
    monkeypatch.setattr(bilibili_auth, "COOKIE_FILE", tmp_path / "cookies.txt")

    # 记下真实的解密实现与 stock 的 YoutubeDL 类:某些用例(如
    # test_logout_during_cookie_extract_no_stale_writeback)会自己换一个
    # 假的 YoutubeDL 来测「提取期间登出」的竞态——那时要放行真实解密路径,
    # 让它们的假实现生效。
    real_extract = browser_cookies._extract
    stock_ydl_cls = yt_dlp.YoutubeDL

    def _isolated_extract(browser, profile):
        """浏览器 Cookie 解密的桩:空 jar(没有任何登录态)。"""
        if yt_dlp.YoutubeDL is not stock_ydl_cls:
            # 本用例自己接管了 YoutubeDL → 它要测的就是这一层,放行。
            return real_extract(browser, profile)
        return []

    monkeypatch.setattr(browser_cookies, "_extract", _isolated_extract)
    # profile 缓存也别指向真实探测结果(它只是 profile 名,不是凭据,
    # 但留着会让「已解析到 profile」这个假状态跨用例串味)。
    # ts 用「明确的过去」而不是 0.0:resolved_profile 判的是
    # `time.monotonic() - ts < _PROFILE_TTL`,monotonic 基准是开机时间,
    # CI runner 刚开机时它可能小于 TTL,0.0 会被误判成「刚解析过」。
    monkeypatch.setattr(browser_cookies, "_profile_cache",
                        {"profile": "", "ts": float("-inf")})
    # 认证上下文的模块级缓存同样按用例清一次:缓存里的 context 绑定着
    # 真实路径下的 auth-context.json,不重置会跨用例串味。
    with bilibili_auth._session_lock:
        bilibili_auth._auth_state_cache.update(path=None, context=None)
        bilibili_auth._cj_cache = {"cj": None, "ts": 0.0, "context": None}
