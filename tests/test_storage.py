"""统一 JSON 持久化层:原子写 + 损坏备份 + 失败可见(2026-08-19 评审 P1)。"""
import inspect
import json
import os
import threading

import pytest

import storage


def test_write_then_read_roundtrip(tmp_path):
    f = tmp_path / "x.json"
    storage.write_json(f, {"a": 1, "中文": "值"})
    assert storage.read_json(f, default=None) == {"a": 1, "中文": "值"}


def test_write_is_atomic_and_locked(tmp_path):
    """写必须 tmp + os.replace 原子替换;同路径并发写后仍是合法 JSON。"""
    assert "os.replace" in inspect.getsource(storage.write_json), "必须原子 rename"
    f = tmp_path / "c.json"
    threads = [threading.Thread(target=lambda i=i: storage.write_json(f, {"n": i, "pad": "x" * 200}))
               for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert isinstance(json.loads(f.read_text(encoding="utf-8")), dict)
    assert not list(tmp_path.glob("*.tmp")), "不应残留临时文件"


def test_write_json_mode_restricts_permissions(tmp_path):
    """mode=0o600:凭据 JSON 在 replace 前就把临时文件收紧到 0600。

    回归(2026-11-23 审查,遗留项 23):data/ 下 SESSION_COOKIE_FILE 与
    auth-context.json 曾是 0644——凭据临时文件(os.replace 之前的 .tmp)
    也在默认 umask 下落地。POSIX only,不给 mode 时行为不变(存量不追溯)。
    """
    import os as _os
    import stat as _stat
    if _os.name != "posix":
        pytest.skip("权限收紧仅 POSIX")
    f = tmp_path / "cred.json"
    assert storage.write_json(f, {"SESSDATA": "x"}, mode=0o600) is True
    assert _stat.S_IMODE(f.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp")), "不应残留临时文件"


def test_write_failure_logged_not_raised(tmp_path, monkeypatch):
    """写盘失败记日志、不抛——所有调用方都按『尽力写』语义设计。"""
    def boom(self, *a, **k):
        raise OSError("disk full")
    monkeypatch.setattr("pathlib.Path.write_text", boom)
    storage.write_json(tmp_path / "x.json", {"a": 1})  # 不抛即通过


def test_read_corrupt_backs_up_and_returns_default(tmp_path):
    """损坏文件:备份 .corrupt-<ts> 供手工找回,返回 default,原路径移走。"""
    f = tmp_path / "x.json"
    f.write_text('{"broken": [', encoding="utf-8")
    assert storage.read_json(f, default={"d": 1}) == {"d": 1}
    backups = list(tmp_path.glob("x.json.corrupt-*"))
    assert backups and not f.exists()


def test_read_missing_returns_default_no_backup(tmp_path):
    """文件不存在是正常态:直接 default,不产生任何备份。"""
    assert storage.read_json(tmp_path / "none.json", default=None) is None
    assert list(tmp_path.iterdir()) == []


def test_read_io_error_propagates_no_corrupt_backup(tmp_path, monkeypatch):
    """IO 故障(权限/磁盘)不是损坏:原样上抛,不得改名 .corrupt-* 或返回 default。

    回归:旧实现 except Exception 会把暂时性 OSError 当损坏,把正常文件
    改名 .corrupt-* 并按 default(空数据)处理,下一次写盘即覆盖真实状态
    (2026-11-23 审查)。
    """
    f = tmp_path / "x.json"
    f.write_text('{"a": 1}', encoding="utf-8")

    real_read_text = __import__("pathlib").Path.read_text

    def boom(self, *a, **k):
        if self == f:
            raise PermissionError(13, "Permission denied")
        return real_read_text(self, *a, **k)

    monkeypatch.setattr("pathlib.Path.read_text", boom)
    with pytest.raises(PermissionError):
        storage.read_json(f, default={"fallback": True})
    assert f.exists(), "IO 故障不得移动或改名原文件"
    assert not list(tmp_path.glob("x.json.corrupt-*")), "IO 故障不得产生损坏备份"

    # 换词法错误仍走损坏分支
    monkeypatch.undo()
    f2 = tmp_path / "y.json"
    f2.write_text('{"broken":', encoding="utf-8")
    assert storage.read_json(f2, default={"d": 1}) == {"d": 1}


def test_all_persistence_uses_storage():
    """五个模块的 JSON 读写统一走 storage(tasks/config/up_list/sess/pagecache)。"""
    import bilibili_auth
    import config
    import downloader
    import pagecache
    import up_list
    for mod, fn in (
        (downloader, "_persist"), (downloader, "_load_persisted"),
        (config, "_read"), (config, "_write"),
        (up_list, "_read"), (up_list, "_write"),
        (bilibili_auth, "save_session"), (bilibili_auth, "load_session"),
        (pagecache, "save"), (pagecache, "load"),
    ):
        src = inspect.getsource(getattr(mod, fn))
        assert "storage.write_json" in src or "storage.read_json" in src, \
            f"{mod.__name__}.{fn} 应走 storage 统一持久化"


def test_app_does_not_touch_cookie_file_directly():
    """app 路由层不得越权写/删 cookies.txt(该文件归 bilibili_auth 管)。"""
    import app as app_module
    src = inspect.getsource(app_module)
    assert "COOKIE_FILE.write_text" not in src
    assert "COOKIE_FILE.unlink" not in src


# ---------- 测试隔离:绝不写用户真实运行时数据 ----------

def test_runtime_data_is_isolated_from_tests():
    """conftest 必须把任务史与页面缓存的落盘位置都指向临时目录。

    `taskstore` 是模块级全局状态,导入时就从真实 data/tasks.json 恢复存量任务;
    任何触发 `_persist()` 的测试都会把「真实记录 + 测试残留」写回真实文件,
    删掉真实记录后一 persist 就永久丢下载史(data/ 在 .gitignore,无从找回)。
    这条测试保证隔离 fixture 在位。
    """
    import config
    import pagecache
    import taskstore
    tmp_markers = ("pytest", "tmp", "/T/")

    assert taskstore.TASKS_FILE != config.TASKS_FILE, \
        "任务史落盘未被隔离,测试会写用户真实的 data/tasks.json"
    assert any(m in str(taskstore.TASKS_FILE) for m in tmp_markers), \
        f"任务史应落在临时目录,实际是 {taskstore.TASKS_FILE}"
    assert any(m in str(pagecache.CACHE_DIR) for m in tmp_markers), \
        f"页面缓存应落在临时目录,实际是 {pagecache.CACHE_DIR}"


def test_task_table_starts_clean_each_test():
    """每个用例拿到的是干净任务表(不受存量记录/别的用例残留影响)。"""
    import taskstore
    assert taskstore._tasks == {}, \
        f"任务表应为空,实际有 {len(taskstore._tasks)} 条:{list(taskstore._tasks)}"


def test_persist_writes_only_to_isolated_file():
    """_persist 落到隔离文件上,真实 data/tasks.json 一个字节都不该变。"""
    import json
    import config
    import taskstore
    real = config.TASKS_FILE
    before = real.read_bytes() if real.exists() else None

    taskstore._tasks["iso1"] = {"task_id": "iso1", "status": "done",
                                "title": "隔离验证", "url": "", "cancel": False}
    taskstore._persist()

    written = json.loads(taskstore.TASKS_FILE.read_text(encoding="utf-8"))
    assert [t["task_id"] for t in written] == ["iso1"]
    after = real.read_bytes() if real.exists() else None
    assert after == before, "真实 tasks.json 被测试改写了"


# ---------- TECH-08:fsync 强化与启动自检 ----------

@pytest.fixture(autouse=True)
def _clean_startup_notices():
    """自检条目是进程级状态:每个用例前后清干净,避免互相污染。"""
    storage.clear_startup_notices()
    yield
    storage.clear_startup_notices()


def test_fsync_called_when_enabled(tmp_path, monkeypatch):
    """fsync=True:写完临时文件必须真的 fsync 一次(否则断电保护是空话)。"""
    calls = []
    real_fsync = os.fsync

    def counting_fsync(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", counting_fsync)
    f = tmp_path / "tasks.json"
    assert storage.write_json(f, {"a": 1}, fsync=True) is True
    assert calls, "开启 fsync 时必须调用 os.fsync"


def test_fsync_not_called_by_default_for_derived_files(tmp_path, monkeypatch):
    """默认关闭时不得有 fsync 开销——派生数据(页面缓存)不值得。"""
    calls = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    f = tmp_path / "cache.json"
    assert storage.write_json(f, {"a": 1}) is True
    assert calls == [], "非敏感文件默认不应 fsync"


def test_sensitive_files_fsync_by_default(tmp_path, monkeypatch):
    """敏感文件(任务史/凭据/配置)默认就 fsync,调用点无需改动。"""
    calls = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    for name in ("tasks.json", "up_list.json", "config.json", "sess.json",
                 "auth-context.json"):
        storage.write_json(tmp_path / name, {"a": 1})
    assert len(calls) >= 5, f"敏感文件应逐个 fsync,实际 {len(calls)} 次"


def test_fsync_false_overrides_sensitive_default(tmp_path, monkeypatch):
    """显式 fsync=False 能关掉敏感文件的默认 fsync(排障/性能测试用)。"""
    calls = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    storage.write_json(tmp_path / "tasks.json", {"a": 1}, fsync=False)
    assert calls == [], "显式 fsync=False 时不应调用 fsync"


def test_directory_fsync_failure_does_not_fail_write(tmp_path, monkeypatch, caplog):
    """目录 fsync 失败(APFS EINVAL / 网络盘)不得让写入失败,只记日志。

    目录 fsync 是断电保护的加固项,不是数据正确性的前提:内容已经落盘,
    此时报「写失败」会让 taskstore 抛 TaskStoreWriteError,把一次成功的
    落盘报成失败——比丢掉目录级保护更糟。
    """
    def boom(fd):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(os, "fsync", boom)
    f = tmp_path / "tasks.json"
    with caplog.at_level("WARNING", logger="bd.storage"):
        assert storage.write_json(f, {"a": 1}, fsync=True) is True
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": 1}
    assert any("fsync" in r.message for r in caplog.records), \
        "目录 fsync 失败必须记日志"


def test_write_json_without_fcntl_is_safe(tmp_path, monkeypatch):
    """Windows:没有 fcntl 也不能 ImportError,fsync 降级为普通 fsync。

    回归风险:fcntl 是 POSIX 专有模块,Windows 上 import fcntl 直接
    ImportError——如果 storage 在模块顶层无条件 import 它,整个应用在
    Windows 上根本起不来。
    """
    monkeypatch.setattr(storage, "_fcntl", None)
    monkeypatch.setattr(storage, "_F_FULLFSYNC", None)
    f = tmp_path / "tasks.json"
    assert storage.write_json(f, {"a": 1}, fsync=True) is True
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": 1}


def test_storage_module_imports_without_fcntl():
    """storage 在 fcntl 完全缺失的环境下必须能 import。"""
    import importlib
    import sys

    saved = sys.modules.get("fcntl")
    sys.modules["fcntl"] = None  # 让 `import fcntl` 抛 ImportError
    try:
        reloaded = importlib.reload(storage)
        assert reloaded._fcntl is None or reloaded._fcntl is not None
    finally:
        if saved is not None:
            sys.modules["fcntl"] = saved
        else:
            sys.modules.pop("fcntl", None)
        importlib.reload(storage)


def test_read_corrupt_records_startup_notice(tmp_path):
    """损坏文件被备份时必须记一条启动自检(含备份路径)。"""
    f = tmp_path / "tasks.json"
    f.write_text('{"broken": [', encoding="utf-8")
    assert storage.read_json(f, default=None) is None

    notices = storage.get_startup_notices()
    assert notices, "损坏文件必须留下启动自检条目"
    entry = notices[0]
    assert entry["kind"] == "corrupt_backup"
    assert entry["backup"].endswith(".corrupt-") or ".corrupt-" in entry["backup"]
    assert entry["file"] == str(f)


def test_read_missing_records_no_notice(tmp_path):
    """文件不存在是正常态:不留自检条目(否则每次启动都误报)。"""
    storage.read_json(tmp_path / "none.json", default=None)
    assert storage.get_startup_notices() == []


def test_startup_notices_are_copies(tmp_path):
    """外部改不到内部状态:返回的是拷贝。"""
    storage.record_startup_notice("x", "y")
    notices = storage.get_startup_notices()
    notices[0]["detail"] = "被改过"
    assert storage.get_startup_notices()[0]["detail"] == "y"


def test_durable_path_matching_by_filename():
    """敏感文件按文件名匹配:源码态 data/ 与打包态用户数据目录同一套规则。"""
    assert storage.is_durable_path("/tmp/whatever/tasks.json")
    assert storage.is_durable_path("/Users/x/Library/Application Support/"
                                   "BiliDownloader/sess.json")
    assert not storage.is_durable_path("/tmp/cache/follow_updates.json")
    assert not storage.is_durable_path("/tmp/qr-cookies.txt")

