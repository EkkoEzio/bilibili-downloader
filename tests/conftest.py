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
