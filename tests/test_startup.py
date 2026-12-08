"""TECH-08:启动自检与状态文件起不来的提示(2026-11-30)。

本文件覆盖三条链路:
1. ``storage.record_startup_notice`` → ``/api/health`` → 前端可读的告警;
2. tasks.json 超出安全上限时,``app`` 与 ``desktop`` 给出的是「状态文件
   无法加载」而不是「已有另一个实例在跑」——两者都是 SystemExit,类型上
   分不开,靠 ``storage.STARTUP_DATA_ERROR_MARKER`` 区分;
3. 告警内容绝不含凭据。
"""
import json
import os

import pytest

import storage


@pytest.fixture()
def client():
    """本文件自带 client fixture：不依赖 test_app.py 的定义。"""
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


@pytest.fixture(autouse=True)
def _clean_notices():
    storage.clear_startup_notices()
    yield
    storage.clear_startup_notices()


def _health(client):
    r = client.get("/api/health")
    assert r.status_code == 200, r.data[:200]
    return r.get_json()


def test_health_route_reports_notices(client):
    """/api/health 暴露启动自检条目:损坏备份要能被界面看到。"""
    storage.record_startup_notice(
        "corrupt_backup", "tasks.json 内容损坏，已备份为 tasks.json.corrupt-1",
        file="/tmp/tasks.json", backup="/tmp/tasks.json.corrupt-1")
    body = _health(client)
    assert body["ok"] is True
    assert body["notice_count"] == 1
    notice = body["notices"][0]
    assert notice["kind"] == "corrupt_backup"
    assert "corrupt" in notice["detail"]
    assert notice["at"] > 0


def test_health_route_empty_when_no_notice(client):
    """没有异常时不要制造噪音:条目为空。"""
    body = _health(client)
    assert body["notices"] == []
    assert body["notice_count"] == 0


def test_health_route_never_leaks_credentials(client):
    """健康检查绝不含 Cookie / token / 账号指纹——它会被前端展示与转发。"""
    storage.record_startup_notice("corrupt_backup", "sess.json 内容损坏")
    body = _health(client)
    raw = json.dumps(body, ensure_ascii=False)
    for secret in ("SESSDATA", "bili_jct", "Cookie:", "fingerprint", "token"):
        assert secret not in raw, f"健康检查不得包含 {secret}"


def test_health_route_reports_version_and_packaged_flag(client):
    """版本与形态供诊断展示用;版本读不到时返回空串而不是猜。"""
    body = _health(client)
    assert "version" in body
    assert isinstance(body["version"], str)
    assert isinstance(body["packaged"], bool)


def test_startup_data_error_message_mentions_path_and_next_step():
    """状态文件起不来的提示要包含:文件在哪、原文件没被改、怎么办。"""
    import app as app_module

    exc = RuntimeError("tasks.json 含 99999 条记录，超过 10000 条安全上限")
    message = app_module._startup_data_error_message(exc)
    assert storage.STARTUP_DATA_ERROR_MARKER in message, \
        "必须带标记,desktop.py 靠它与「已有实例」区分"
    assert "tasks.json" in message
    assert "未被修改" in message, "要说明原文件是安全的"
    assert "备份" in message or "清理" in message, "要给出下一步"


def _run_desktop_main_with_import_error(monkeypatch, message):
    """让 desktop.main 的 `import app` 抛 SystemExit(message),返回分支结果。

    用一个假的 `app` 模块塞进 sys.modules,import 时抛指定的 SystemExit;
    桌面壳的判定逻辑(带标记→报错,否则→开客户端窗口)由此可测。
    """
    import importlib.abc
    import importlib.machinery
    import sys

    import desktop

    calls = {"show_error": [], "client": []}

    class _RaisingFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        """在 import 阶段就抛出 SystemExit——正是 app.py 加载失败时的形状。"""

        def find_spec(self, fullname, path=None, target=None):
            if fullname != "app":
                return None
            return importlib.machinery.ModuleSpec(fullname, self)

        def create_module(self, spec):
            raise SystemExit(message)

        def exec_module(self, module):
            raise SystemExit(message)

    # app 必须不在 sys.modules 里，import 才会真的走 meta_path 查找
    monkeypatch.delitem(sys.modules, "app", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_RaisingFinder()] + list(sys.meta_path))
    monkeypatch.setattr(desktop, "prepare_environment", lambda: None)
    monkeypatch.setattr(desktop, "show_error",
                        lambda title, msg: calls["show_error"].append((title, msg)))
    monkeypatch.setattr(desktop, "_open_client_window",
                        lambda: calls["client"].append(1) or 0)
    result = desktop.main()
    return result, calls


def test_desktop_reports_data_error_instead_of_opening_client(monkeypatch):
    """状态文件起不来→弹系统提示并返回 1,不能当成「已有实例」开客户端窗口。"""
    message = f"{storage.STARTUP_DATA_ERROR_MARKER} tasks.json 超限"
    result, calls = _run_desktop_main_with_import_error(monkeypatch, message)
    assert result == 1
    assert calls["show_error"], "必须弹提示"
    assert not calls["client"], "状态文件错误不是「已有实例」,不该开客户端窗口"


def test_desktop_opens_client_when_another_instance_runs(monkeypatch):
    """已有实例在跑(无标记)→开客户端窗口,不报错——既有行为不得变。"""
    result, calls = _run_desktop_main_with_import_error(
        monkeypatch, "Already running")
    assert calls["client"], "第二次双击应当连到已有实例"
    assert not calls["show_error"], "这不是错误,不该弹提示"


def test_capacity_exceeded_records_startup_notice(tmp_path, monkeypatch):
    """tasks.json 超限时:先记启动自检,再抛 TaskStoreLoadError。"""
    import taskstore

    big = tmp_path / "tasks.json"
    big.write_text(json.dumps([{"task_id": f"t{i}"} for i in range(3)]),
                   encoding="utf-8")
    monkeypatch.setattr(taskstore, "TASKS_FILE", big)
    monkeypatch.setattr(taskstore, "MAX_TOTAL_TASKS", 2)

    with pytest.raises(taskstore.TaskStoreLoadError):
        taskstore._load_persisted()

    kinds = [n["kind"] for n in storage.get_startup_notices()]
    assert "capacity_exceeded" in kinds, \
        "容量超限必须留下可展示的自检条目"


def test_schema_migration_records_startup_notice(tmp_path, monkeypatch):
    """schema 归一写回后记一条自检:「记录被改写过」不该只存在于日志。"""
    import taskstore

    src = tmp_path / "tasks.json"
    src.write_text(json.dumps([{"task_id": "t1", "url": "u"}]),
                   encoding="utf-8")
    monkeypatch.setattr(taskstore, "TASKS_FILE", src)

    taskstore._load_persisted()

    notices = storage.get_startup_notices()
    kinds = [n["kind"] for n in notices]
    assert "schema_migrated" in kinds, "迁移必须留痕"
    entry = next(n for n in notices if n["kind"] == "schema_migrated")
    assert entry.get("count") == 1
    assert not src.exists() or json.loads(src.read_text(encoding="utf-8")), \
        "写回后文件仍是合法 JSON"


@pytest.mark.parametrize("payload", [
    {"not": "a list"},                             # 顶层不是 list
    [1, 2],                                        # 条目不是 dict
    [{"task_id": "dup"}, {"task_id": "dup"}],      # 重复 task_id
])
def test_semantic_corruption_records_startup_notice(tmp_path, monkeypatch,
                                                    payload):
    """tasks.json 是合法 JSON 但语义不对:备份后同样要进启动自检。

    语法损坏(storage.read_json)早就补录 corrupt_backup;语义损坏在 taskstore
    层按同一 .corrupt-* 契约备份,却只写了日志——下载历史「凭空消失」时,
    /api/health 的启动自检里没有任何线索(2026-12-07 审查)。
    """
    import taskstore

    src = tmp_path / "tasks.json"
    src.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(taskstore, "TASKS_FILE", src)

    taskstore._load_persisted()

    assert not src.exists(), "语义损坏的原文件必须改名备份"
    backups = list(tmp_path.glob("tasks.json.corrupt-*"))
    assert len(backups) == 1, backups
    notices = [n for n in storage.get_startup_notices()
               if n["kind"] == "corrupt_backup"]
    assert len(notices) == 1, "语义损坏备份必须留下可展示的自检条目"
    assert "tasks.json" in notices[0]["detail"]
    assert backups[0].name in notices[0]["detail"]
    assert notices[0].get("backup") == str(backups[0])


def test_fsync_failure_still_reports_success(tmp_path, monkeypatch):
    """fsync 失败不等于写入失败:内容已落盘,只失去断电保护。

    macOS 上 _full_fsync 走 F_FULLFSYNC,普通 fsync 只在降级路径被调用——
    两条路径都要覆盖,所以这里直接把 _full_fsync 打成抛错,而不是桩 os.fsync。
    """
    monkeypatch.setattr(storage, "_full_fsync",
                        lambda fd: (_ for _ in ()).throw(OSError("simulated")))
    monkeypatch.setattr(storage, "_fsync_directory", lambda d: None)
    f = tmp_path / "tasks.json"
    assert storage.write_json(f, {"a": 1}, fsync=True) is True, \
        "fsync 失败不得把成功的写入报成失败"
    assert f.exists() and json.loads(f.read_text(encoding="utf-8")) == {"a": 1}
    kinds = [n["kind"] for n in storage.get_startup_notices()]
    assert "fsync_failed" in kinds, "fsync 失败要留痕"


def test_full_fsync_falls_back_when_platform_lacks_it(tmp_path, monkeypatch):
    """没有 F_FULLFSYNC 的平台(Windows/老内核)走普通 fsync 降级,不报错。"""
    calls = []

    def counting(fd):
        calls.append(fd)

    monkeypatch.setattr(storage, "_fcntl", None)
    monkeypatch.setattr(storage, "_F_FULLFSYNC", None)
    monkeypatch.setattr(os, "fsync", counting)
    f = tmp_path / "tasks.json"
    assert storage.write_json(f, {"a": 1}, fsync=True) is True
    assert calls, "降级路径必须真的调用 os.fsync"


def test_full_fsync_falls_back_when_volume_rejects_it(tmp_path, monkeypatch):
    """卷不支持 F_FULLFSYNC(外置盘/网络盘)时退回普通 fsync,写入不失败。"""
    calls = []
    real_fsync = os.fsync

    def rejecting_fcntl(fd, cmd):
        raise OSError("EINVAL: operation not supported")

    class _FakeFcntl:
        F_FULLFSYNC = 51

        @staticmethod
        def fcntl(fd, cmd):
            return rejecting_fcntl(fd, cmd)

    monkeypatch.setattr(storage, "_fcntl", _FakeFcntl)
    monkeypatch.setattr(storage, "_F_FULLFSYNC", 51)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd) or real_fsync(fd))
    monkeypatch.setattr(storage, "_fsync_directory", lambda d: None)
    f = tmp_path / "tasks.json"
    assert storage.write_json(f, {"a": 1}, fsync=True) is True, \
        "卷不支持强屏障时写入仍要成功"
    assert calls, "必须退回普通 fsync"
