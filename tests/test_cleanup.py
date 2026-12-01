"""残留文件清理(PROD-13)的后端行为。

锁四件事:

1. **识别规则** —— 只有 ``.part`` / ``.part-FragN`` / ``.ytdl`` /
   ``<stem>.temp.<媒体扩展名>`` 算残留;正片与旁挂文件(``.srt`` / ``.jpg``)
   一律不算;
2. **不误删** —— manifest 引用过的文件、活跃任务正在写的中间态都不出现
   在扫描结果里;终态任务留下的 ``.part`` 恰恰要出现(那正是要清的对象);
3. **路径安全** —— 符号链接不跟随;``apply`` 拒绝绝对路径、``..``、根外文件;
4. **口径** —— 删除是**永久**的(仓库没有废纸篓依赖,与既有的
   「删除记录 + 文件」同为 unlink);确认框必须写明这一点。
"""
import os

import pytest

import cleanup


@pytest.fixture
def root(tmp_path, monkeypatch):
    """把下载根指向临时目录,并让 taskstore 认它。"""
    import config
    import taskstore

    target = tmp_path / "downloads"
    target.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(target))
    monkeypatch.setattr(taskstore, "_download_root", lambda: target)
    return target


def _touch(path, size: int = 1024):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


# ---------- 1. 识别规则 ----------

def test_residual_name_recognition():
    assert cleanup._is_residual_name("foo.mp4.part")
    assert cleanup._is_residual_name("foo.mp4.part-Frag3")
    assert cleanup._is_residual_name("foo.ytdl")
    assert cleanup._is_residual_name("foo.temp.mp4")
    assert cleanup._is_residual_name("foo.temp.mkv")
    # 正片、旁挂、非法形态都不是残留
    assert not cleanup._is_residual_name("foo.mp4")
    assert not cleanup._is_residual_name("foo.srt")
    assert not cleanup._is_residual_name("foo.jpg")
    assert not cleanup._is_residual_name("foo.temp.txt")   # 非媒体扩展名
    assert not cleanup._is_residual_name("foo.temp.")      # 空扩展名
    assert not cleanup._is_residual_name("foo.temp.mp4.x")  # 多段扩展名
    assert not cleanup._is_residual_name("foo.part.mp4")    # 形态不同
    assert not cleanup._is_residual_name("")


# ---------- 2. 扫描 ----------

def test_scan_finds_orphans_only(root):
    _touch(root / "a.mp4.part")
    _touch(root / "b.ytdl")
    _touch(root / "c.temp.mp4")
    _touch(root / "d.mp4")          # 正片:不是残留
    _touch(root / "e.srt")          # 旁挂:不是残留
    result = cleanup.scan_residual_files(tasks=[])
    names = sorted(item["name"] for item in result["files"])
    assert names == ["a.mp4.part", "b.ytdl", "c.temp.mp4"], names
    assert result["count"] == 3
    assert result["total_bytes"] == 3 * 1024


def test_scan_skips_manifest_referenced_files(root):
    _touch(root / "keep.mp4.part")
    tasks = [{
        "status": "done",
        "manifest": {"artifacts": [
            {"role": "media", "relpath": "keep.mp4.part", "size": 1024}]},
    }]
    result = cleanup.scan_residual_files(tasks=tasks)
    assert result["files"] == [], "manifest 引用的文件不能被当残留"


def test_scan_skips_active_task_partial(root):
    """活跃任务正在写的 .part 不是残留——删了会把正在下的任务打断。"""
    _touch(root / "正在下 p1.mp4.part")
    tasks = [{
        "status": "downloading",
        "title": "正在下 p1",
        "page": 1,
        "manifest": None,
    }]
    result = cleanup.scan_residual_files(tasks=tasks)
    assert result["files"] == [], "活跃任务的 .part 必须在扫描结果里缺席"


def test_scan_includes_terminal_task_partial(root):
    """终态任务留下的 .part 正是要清的对象(删记录不删文件的残留)。"""
    _touch(root / "旧视频 p1.mp4.part")
    tasks = [{"status": "failed", "title": "旧视频 p1", "page": 1}]
    result = cleanup.scan_residual_files(tasks=tasks)
    assert [item["name"] for item in result["files"]] == ["旧视频 p1.mp4.part"]


def test_scan_does_not_follow_symlinks(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    _touch(outside / "secret.mp4.part")
    link = root / "link"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持符号链接")
    result = cleanup.scan_residual_files(tasks=[])
    assert result["files"] == [], "符号链接目录不得被跟进"
    assert not any("secret" in item["relpath"] for item in result["files"])


def test_scan_returns_relative_paths_only(root):
    _touch(root / "sub" / "x.mp4.part")
    result = cleanup.scan_residual_files(tasks=[])
    assert result["files"][0]["relpath"] == "sub/x.mp4.part"
    assert "relpath" in result["files"][0]
    assert "path" not in result["files"][0], "不得下发绝对路径字段"


def test_scan_of_empty_dir_is_empty_result(root):
    result = cleanup.scan_residual_files(tasks=[])
    assert result == {"files": [], "count": 0, "total_bytes": 0,
                      "truncated": False}


# ---------- 3. 删除 ----------

def test_delete_removes_only_residual(root):
    _touch(root / "a.mp4.part")
    keep = _touch(root / "b.mp4")
    result = cleanup.delete_residual_files(["a.mp4.part"], tasks=[])
    assert result["deleted"] == 1
    assert result["failed"] == 0
    assert result["freed_bytes"] == 1024
    assert not (root / "a.mp4.part").exists()
    assert keep.exists(), "正片不能被删"


def test_delete_rejects_paths_outside_root(root, tmp_path):
    outside = _touch(tmp_path / "outside.mp4.part")
    result = cleanup.delete_residual_files([str(outside)], tasks=[])
    assert result["deleted"] == 0
    assert result["skipped"] == 1
    assert outside.exists(), "根外文件绝不能被删"


def test_delete_rejects_parent_traversal(root):
    _touch(root / "..escaped.mp4.part")
    result = cleanup.delete_residual_files(["../escaped.mp4.part"], tasks=[])
    assert result["deleted"] == 0
    assert result["skipped"] == 1


def test_delete_rejects_normal_file(root):
    media = _touch(root / "real.mp4")
    result = cleanup.delete_residual_files(["real.mp4"], tasks=[])
    assert result["deleted"] == 0
    assert result["skipped"] == 1
    assert media.exists()


def test_delete_skips_vanished_file(root):
    result = cleanup.delete_residual_files(["gone.mp4.part"], tasks=[])
    assert result["deleted"] == 0
    assert result["skipped"] == 1
    assert result["failed"] == 0, "文件已消失是跳过,不是失败"


def test_delete_skips_active_task_partial(root):
    target = _touch(root / "在下的 p1.mp4.part")
    tasks = [{"status": "downloading", "title": "在下的 p1", "page": 1}]
    result = cleanup.delete_residual_files(["在下的 p1.mp4.part"], tasks=tasks)
    assert result["deleted"] == 0
    assert target.exists(), "活跃任务的中间态不能被删"


def test_delete_skips_manifest_referenced(root):
    target = _touch(root / "keep.mp4.part")
    tasks = [{"status": "done", "manifest": {"artifacts": [
        {"role": "media", "relpath": "keep.mp4.part", "size": 1024}]}}]
    result = cleanup.delete_residual_files(["keep.mp4.part"], tasks=tasks)
    assert result["deleted"] == 0
    assert target.exists()


def test_delete_counts_mixed_outcomes(root):
    _touch(root / "good.mp4.part")
    result = cleanup.delete_residual_files(
        ["good.mp4.part", "missing.mp4.part", "real.mp4"], tasks=[])
    assert result["deleted"] == 1
    assert result["skipped"] == 2
    assert result["failed"] == 0


# ---------- 4. 路由 ----------

def test_cleanup_routes(client, tmp_path, monkeypatch):
    import config
    import taskstore

    target = tmp_path / "downloads"
    target.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(target))
    monkeypatch.setattr(taskstore, "_download_root", lambda: target)
    _touch(target / "残留.mp4.part")

    scan = client.get("/api/cleanup/scan")
    assert scan.status_code == 200
    body = scan.get_json()
    assert body["ok"] is True
    assert body["count"] == 1
    assert body["files"][0]["relpath"] == "残留.mp4.part"
    assert "path" not in body["files"][0]

    apply_resp = client.post("/api/cleanup/apply",
                              json={"names": ["残留.mp4.part"]})
    assert apply_resp.status_code == 200
    result = apply_resp.get_json()
    assert result["ok"] is True
    assert result["deleted"] == 1
    assert not (target / "残留.mp4.part").exists()

    # 再扫一次:空了
    assert client.get("/api/cleanup/scan").get_json()["count"] == 0


def test_cleanup_apply_rejects_bad_payload(client):
    resp = client.post("/api/cleanup/apply", json={"names": "not-a-list"})
    assert resp.status_code == 400
    payload = resp.get_json()
    assert payload.get("ok") is False
    assert payload.get("code") == "invalid_field"
    assert payload.get("field") == "names"


def test_cleanup_apply_rejects_absolute_path(client, tmp_path, monkeypatch):
    import config
    import taskstore

    target = tmp_path / "downloads"
    target.mkdir()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(target))
    monkeypatch.setattr(taskstore, "_download_root", lambda: target)
    outside = _touch(tmp_path / "outside.mp4.part")

    resp = client.post("/api/cleanup/apply", json={"names": [str(outside)]})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["deleted"] == 0
    assert body["skipped"] == 1
    assert outside.exists()


def test_cleanup_apply_caps_batch_size(client):
    resp = client.post("/api/cleanup/apply",
                       json={"names": [f"x{i}.mp4.part" for i in range(501)]})
    assert resp.status_code == 400


# ---------- 5. 前端契约 ----------

def test_frontend_has_cleanup_entry_and_confirms_before_deleting():
    """前端必须有入口、必须先确认、确认文案要写明「永久删除」。"""
    import os

    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(base, "static", "js", "pages", "downloads.js"),
              encoding="utf-8") as handle:
        src = handle.read()
    assert "cleanupResidualFiles" in src, "前端要有清理入口"
    body = src[src.index("export async function cleanupResidualFiles"):
               src.index("export async function revealTask")]
    assert "/api/cleanup/scan" in body, "先扫描再确认"
    assert "/api/cleanup/apply" in body, "确认后调删除接口"
    assert "confirmAction" in body, "删除前必须走原生确认框"
    assert "永久删除" in body, "确认文案必须写明是永久删除"
    # 确认返回 false 时不调删除接口
    assert body.index("confirmAction") < body.index("/api/cleanup/apply")
    assert "if (!accepted) return;" in body, "取消就停手,什么都不删"


def test_template_has_cleanup_button():
    import os

    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(base, "templates", "index.html"),
              encoding="utf-8") as handle:
        html = handle.read()
    assert 'id="cleanup-residual-btn"' in html, "下载页页头要有清理按钮"
    assert "cleanupResidualFiles()" in html, "按钮要接到前端函数"
