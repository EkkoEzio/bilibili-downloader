"""PROD-12 磁盘空间预检与展示。

六组断言,对应任务书的验收点:

1. **展示接口** `/api/disk-space`:只返回数字(不含路径)、8 秒短缓存、
   探测失败 `available=false` 而不是报错、换下载目录后缓存失效。
2. **单条预检**:解析缓存命中且空间不足 → 409 `insufficient_disk`
   (`needed_mb` / `free_mb`),任务不创建;缓存未命中 → 跳过预检照常提交,
   不为预检新增上游解析。
3. **前端估算**:只作提示(成功响应里的 `disk_warning`),绝不拒绝任务;
   缓存命中时以服务端估算为准。
4. **批量预检**:每一项都能从缓存拿到估算才比较;缺任一项就跳过,
   绝不因预检缺失拒绝正常提交。
5. **下载中途**:进度 hook 节流探测,低于阈值抛 `DiskSpaceAborted`
   (DownloadCancelled 子类),任务落 failed、文案稳定、不重试;
   `disk_usage` 抛异常/任务被删时一律跳过。
6. **前端文案**:formatDiskSpace / estimateSelectedMb / diskShortageText
   的真实源码在 Node 里执行(tests/js_runner/disk_notice_test.mjs)。
"""
import os
import types
from pathlib import Path

import pytest
import yt_dlp

import downloader

MB = 1024 * 1024
BASE = Path(__file__).resolve().parent.parent
JS_DRIVER = BASE / "tests" / "js_runner" / "disk_notice_test.mjs"
VIDEO_URL = "https://www.bilibili.com/video/BV1xx411c7mD"


# ---------------------------------------------------------------------------
# 公共夹具
# ---------------------------------------------------------------------------

@pytest.fixture()
def client():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


@pytest.fixture(autouse=True)
def _reset_disk_cache():
    """展示缓存是进程级状态:每个用例从干净状态开始。"""
    import app as app_module
    app_module._disk_space_cache.update(key="", at=0.0, usage=None)
    yield
    app_module._disk_space_cache.update(key="", at=0.0, usage=None)


def _usage(free_mb, total_mb=100_000):
    return types.SimpleNamespace(free=int(free_mb * MB), total=int(total_mb * MB))


def _patch_disk(monkeypatch, *, free_mb=500, total_mb=100_000):
    import app as app_module
    monkeypatch.setattr(
        app_module.shutil, "disk_usage",
        lambda path: _usage(free_mb, total_mb))


def _post_download(client, **overrides):
    body = {"url": VIDEO_URL, "label": "1080P", "page": 1}
    body.update(overrides)
    return client.post("/api/download", json=body)


def _post_batch(client, count=1, label=""):
    items = [{"url": f"https://www.bilibili.com/video/BV1xx411c7m{i}"}
             for i in range(count)]
    return client.post("/api/batch/download", json={"items": items, "label": label})


def _mk_task(tid, **kw):
    task = {
        "task_id": tid, "status": "downloading", "progress": 0, "speed": 0,
        "eta": 0, "title": "测试视频", "url": VIDEO_URL, "label": "1080P",
        "page": 1, "error": "", "cancel": False,
    }
    task.update(kw)
    downloader._tasks[tid] = task
    return task


# ---------------------------------------------------------------------------
# 1. 展示接口与短缓存
# ---------------------------------------------------------------------------

def test_disk_space_endpoint_returns_numbers_without_path(client, monkeypatch,
                                                          tmp_path):
    import app as app_module
    download_dir = tmp_path / "下载"
    download_dir.mkdir()
    monkeypatch.setattr(app_module.config, "DOWNLOAD_DIR", str(download_dir))
    _patch_disk(monkeypatch, free_mb=12_626, total_mb=471_040)

    response = client.get("/api/disk-space")
    assert response.status_code == 200
    data = response.get_json()
    assert data == {
        "ok": True,
        "available": True,
        "free_bytes": 12_626 * MB,
        "total_bytes": 471_040 * MB,
    }
    raw = response.get_data(as_text=True)
    assert str(download_dir) not in raw, "响应不得带下载目录路径"
    assert str(Path.home()) not in raw, "响应不得带家目录路径"


def test_disk_space_endpoint_caches_for_short_window(client, monkeypatch,
                                                      tmp_path):
    import app as app_module
    assert 5 <= app_module._DISK_SPACE_CACHE_SECONDS <= 10, \
        "展示缓存应是 5–10 秒的短缓存"
    download_dir = tmp_path / "dl"
    download_dir.mkdir()
    monkeypatch.setattr(app_module.config, "DOWNLOAD_DIR", str(download_dir))
    calls = []
    values = [1000, 2000]

    def fake(path):
        calls.append(path)
        return _usage(values[min(len(calls) - 1, len(values) - 1)])

    monkeypatch.setattr(app_module.shutil, "disk_usage", fake)

    first = client.get("/api/disk-space").get_json()
    second = client.get("/api/disk-space").get_json()
    assert first["free_bytes"] == 1000 * MB
    assert second["free_bytes"] == 1000 * MB, "8 秒内应命中缓存"
    assert len(calls) == 1, "短缓存期内不重复 statvfs"
    # 预检(max_age=0)必须拿当下事实,不吃展示缓存。
    fresh = app_module._download_disk_usage(max_age=0.0)
    assert fresh["free_bytes"] == 2000 * MB


def test_disk_space_cache_is_keyed_by_download_dir(client, monkeypatch, tmp_path):
    import app as app_module
    first_dir = tmp_path / "a"
    second_dir = tmp_path / "b"
    first_dir.mkdir()
    second_dir.mkdir()
    monkeypatch.setattr(app_module.config, "DOWNLOAD_DIR", str(first_dir))

    def fake(path):
        return _usage(111 if str(first_dir) in str(path) else 222)

    monkeypatch.setattr(app_module.shutil, "disk_usage", fake)
    assert client.get("/api/disk-space").get_json()["free_bytes"] == 111 * MB
    # 换目录可能换了盘:即使还在缓存期内也要按新目录重查。
    monkeypatch.setattr(app_module.config, "DOWNLOAD_DIR", str(second_dir))
    assert client.get("/api/disk-space").get_json()["free_bytes"] == 222 * MB


def test_disk_space_endpoint_is_silent_when_probe_fails(client, monkeypatch):
    import app as app_module

    def boom(path):
        raise OSError("disk unreadable")

    monkeypatch.setattr(app_module.shutil, "disk_usage", boom)
    response = client.get("/api/disk-space")
    assert response.status_code == 200, "探测失败不是服务端错误"
    assert response.get_json() == {"ok": True, "available": False}


# ---------------------------------------------------------------------------
# 2. 单条 /api/download 预检
# ---------------------------------------------------------------------------

def test_single_download_rejects_when_cached_estimate_exceeds_free(
        client, monkeypatch):
    _patch_disk(monkeypatch, free_mb=500)
    started = []
    monkeypatch.setattr(downloader, "cached_estimated_size_mb",
                        lambda *args, **kwargs: 900.0)
    monkeypatch.setattr(downloader, "start_download",
                        lambda *args, **kwargs: started.append(args) or "t1")

    response = _post_download(client)
    assert response.status_code == 409
    data = response.get_json()
    assert data["ok"] is False
    assert data["code"] == "insufficient_disk"
    assert data["needed_mb"] == 900.0
    assert data["free_mb"] == 500.0
    assert "需要约" in data["error"] and "剩余" in data["error"]
    assert started == [], "空间不足时不得创建任务"


def test_single_download_passes_when_cached_estimate_fits(client, monkeypatch):
    _patch_disk(monkeypatch, free_mb=500)
    started = []
    monkeypatch.setattr(downloader, "cached_estimated_size_mb",
                        lambda *args, **kwargs: 100.0)
    monkeypatch.setattr(downloader, "start_download",
                        lambda *args, **kwargs: started.append(args) or "t1")

    response = _post_download(client)
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "task_id": "t1"}
    assert len(started) == 1


def test_single_download_skips_precheck_on_cache_miss(client, monkeypatch):
    """缓存未命中 → 跳过预检照常提交;不为预检新增一次上游解析。"""
    _patch_disk(monkeypatch, free_mb=1)
    started = []
    monkeypatch.setattr(downloader, "cached_estimated_size_mb",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(downloader, "start_download",
                        lambda *args, **kwargs: started.append(args) or "t1")

    response = _post_download(client)
    assert response.status_code == 200, "预检缺失绝不能拦正常提交"
    assert response.get_json()["task_id"] == "t1"
    assert len(started) == 1


def test_single_download_client_estimate_only_warns(client, monkeypatch):
    """前端估算只影响警告:空间不足也照常创建任务,响应带 disk_warning。"""
    _patch_disk(monkeypatch, free_mb=500)
    started = []
    monkeypatch.setattr(downloader, "cached_estimated_size_mb",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(downloader, "start_download",
                        lambda *args, **kwargs: started.append(args) or "t1")

    response = _post_download(client, estimated_mb=900)
    assert response.status_code == 200
    data = response.get_json()
    assert data["task_id"] == "t1"
    assert data["disk_warning"] == {"needed_mb": 900.0, "free_mb": 500.0}
    assert len(started) == 1, "前端估算不得阻止任务创建"

    # 空间充足时没有警告。
    _patch_disk(monkeypatch, free_mb=5000)
    data = _post_download(client, estimated_mb=900).get_json()
    assert "disk_warning" not in data


def test_single_download_prefers_cached_estimate_over_client_hint(
        client, monkeypatch):
    """缓存命中时以服务端估算为准:不因前端估算给出警告/拒绝。"""
    _patch_disk(monkeypatch, free_mb=500)
    monkeypatch.setattr(downloader, "cached_estimated_size_mb",
                        lambda *args, **kwargs: 100.0)
    monkeypatch.setattr(downloader, "start_download", lambda *a, **k: "t1")

    data = _post_download(client, estimated_mb=900).get_json()
    assert data == {"ok": True, "task_id": "t1"}


def test_single_download_skips_precheck_when_disk_probe_raises(
        client, monkeypatch):
    import app as app_module

    def boom(path):
        raise OSError("disk unreadable")

    monkeypatch.setattr(app_module.shutil, "disk_usage", boom)
    started = []
    monkeypatch.setattr(downloader, "cached_estimated_size_mb",
                        lambda *args, **kwargs: 900.0)
    monkeypatch.setattr(downloader, "start_download",
                        lambda *args, **kwargs: started.append(args) or "t1")

    response = _post_download(client)
    assert response.status_code == 200
    assert len(started) == 1, "探测失败只能跳过检查,不能把正常下载变成失败"


def test_single_download_skips_precheck_when_estimate_raises(client, monkeypatch):
    """估算环节自己出错也不能拦正常下载(预检是提示性保护)。"""
    _patch_disk(monkeypatch, free_mb=500)
    started = []

    def boom(*args, **kwargs):
        raise RuntimeError("parse cache exploded")

    monkeypatch.setattr(downloader, "cached_estimated_size_mb", boom)
    monkeypatch.setattr(downloader, "start_download",
                        lambda *args, **kwargs: started.append(args) or "t1")

    response = _post_download(client)
    assert response.status_code == 200
    assert len(started) == 1


def test_cached_estimate_uses_parse_cache_and_never_parses(monkeypatch):
    """缓存命中键:先 video、再 part;两个解析入口一次都不许调用。"""
    calls = []

    def fake_cache_get(url, context=None, kind="video"):
        calls.append((url, kind))
        if kind == "video":
            return None
        return {"formats": [
            {"format_id": "80", "label": "1080P", "kind": "av", "size_mb": 42},
        ]}

    def boom(*args, **kwargs):
        raise AssertionError("预检不得触发上游解析")

    monkeypatch.setattr(downloader, "cache_get", fake_cache_get)
    monkeypatch.setattr(downloader, "parse_video", boom)
    monkeypatch.setattr(downloader, "parse_part", boom)

    assert downloader.cached_estimated_size_mb(
        "https://www.bilibili.com/video/BV1xx411c7mD?p=3", "1080P", 3) == 42
    assert calls == [
        ("https://www.bilibili.com/video/BV1xx411c7mD?p=3", "video"),
        ("https://www.bilibili.com/video/BV1xx411c7mD?p=3", "part"),
    ]


def test_estimate_download_size_adds_audio_track():
    formats = [
        {"format_id": "120", "label": "1080P60", "kind": "video",
         "height": 1080, "size_mb": 100},
        {"format_id": "80", "label": "1080P", "kind": "video",
         "height": 1080, "size_mb": 60},
        {"format_id": "30280", "label": "音频", "kind": "audio", "size_mb": 5},
    ]
    assert downloader.estimate_download_size_mb(formats, "1080P") == 65.0
    assert downloader.estimate_download_size_mb(formats, "1080P60") == 105.0
    assert downloader.estimate_download_size_mb(formats, "音频") == 5.0
    assert downloader.estimate_download_size_mb(formats, "") == 105.0
    # 缺 size_mb 一律 None(跳过预检),不能当 0 MB 放行。
    assert downloader.estimate_download_size_mb(
        [{"format_id": "1", "label": "720P", "kind": "av", "size_mb": 0}],
        "720P") is None
    assert downloader.estimate_download_size_mb([], "1080P") is None


# ---------------------------------------------------------------------------
# 3. 批量 /api/batch/download 预检
# ---------------------------------------------------------------------------

def test_batch_download_rejects_only_with_full_cached_coverage(
        client, monkeypatch):
    _patch_disk(monkeypatch, free_mb=500)
    started = []
    monkeypatch.setattr(downloader, "cached_batch_estimated_size_mb",
                        lambda *args, **kwargs: 900.0)
    monkeypatch.setattr(downloader, "start_batch",
                        lambda *args, **kwargs: started.append(args) or ["t1"])

    response = _post_batch(client, count=2)
    assert response.status_code == 409
    data = response.get_json()
    assert data["code"] == "insufficient_disk"
    assert data["needed_mb"] == 900.0
    assert data["free_mb"] == 500.0
    assert started == []


def test_batch_download_skips_precheck_without_estimate(client, monkeypatch):
    _patch_disk(monkeypatch, free_mb=1)
    started = []
    monkeypatch.setattr(downloader, "cached_batch_estimated_size_mb",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(downloader, "start_batch",
                        lambda *args, **kwargs: started.append(args) or ["t1"])

    response = _post_batch(client, count=2)
    assert response.status_code == 200
    assert response.get_json()["count"] == 1
    assert len(started) == 1, "缺预检数据时绝不拒绝正常提交"


def test_batch_estimate_requires_every_item(monkeypatch):
    values = {"a": 10.0, "b": None}
    monkeypatch.setattr(
        downloader, "cached_estimated_size_mb",
        lambda url, label="", page=1, context=None: values[url])
    assert downloader.cached_batch_estimated_size_mb(
        [{"url": "a"}, {"url": "b"}], "1080") is None
    assert downloader.cached_batch_estimated_size_mb(
        [{"url": "a"}], "1080") == 10.0
    assert downloader.cached_batch_estimated_size_mb([], "1080") is None


# ---------------------------------------------------------------------------
# 4. 下载中途:进度 hook + 失败不重试
# ---------------------------------------------------------------------------

def test_progress_hook_aborts_when_disk_below_threshold(monkeypatch, tmp_path):
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader.shutil, "disk_usage",
                        lambda path: _usage(free_mb=50))
    _mk_task("disk1")
    try:
        hook = downloader._progress_hook("disk1", 1, disk_guard=True)
        with pytest.raises(downloader.DiskSpaceAborted) as info:
            hook({"status": "downloading",
                  "downloaded_bytes": 5, "total_bytes": 10})
        assert isinstance(info.value, yt_dlp.utils.DownloadCancelled), \
            "必须走 yt-dlp 的取消通道才能立即中止"
        assert str(info.value) == "磁盘空间不足（剩余 50 MB），已停止下载"
        assert info.value.free_bytes == 50 * MB
    finally:
        downloader._tasks.pop("disk1", None)


def test_progress_hook_disk_check_is_throttled(monkeypatch, tmp_path):
    assert downloader.DISK_MIN_FREE_BYTES == 200 * MB, "中途阈值 200 MB"
    assert downloader.DISK_CHECK_INTERVAL_SECONDS >= 10, "磁盘探测节流 ≥10 秒"
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    calls = []
    monkeypatch.setattr(
        downloader.shutil, "disk_usage",
        lambda path: calls.append(path) or _usage(free_mb=10_000))
    clock = [1000.0]
    monkeypatch.setattr(downloader.time, "monotonic", lambda: clock[0])
    _mk_task("disk2")
    try:
        hook = downloader._progress_hook("disk2", 1, disk_guard=True)
        payload = {"status": "downloading",
                   "downloaded_bytes": 5, "total_bytes": 10}
        hook(payload)
        assert len(calls) == 1, "首个下载回调应立即检查一次"
        clock[0] += 5
        hook(payload)
        assert len(calls) == 1, "10 秒内的回调不再探测"
        clock[0] += 6
        hook(payload)
        assert len(calls) == 2, "超过节流窗口再探测一次"
    finally:
        downloader._tasks.pop("disk2", None)


def test_progress_hook_skips_when_disk_probe_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)

    def boom(path):
        raise OSError("disk unreadable")

    monkeypatch.setattr(downloader.shutil, "disk_usage", boom)
    _mk_task("disk3")
    try:
        hook = downloader._progress_hook("disk3", 1, disk_guard=True)
        # 不抛异常,进度照常更新 —— 探测失败只能跳过检查。
        hook({"status": "downloading", "downloaded_bytes": 5, "total_bytes": 10})
        assert downloader._tasks["disk3"]["progress"] == 50.0
    finally:
        downloader._tasks.pop("disk3", None)


def test_progress_hook_without_guard_never_probes(monkeypatch, tmp_path):
    """直接构造 hook(单元测试/非下载用途)默认不碰磁盘。"""
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    calls = []
    monkeypatch.setattr(
        downloader.shutil, "disk_usage",
        lambda path: calls.append(path) or _usage(free_mb=10_000))
    _mk_task("disk4")
    try:
        hook = downloader._progress_hook("disk4", 1)
        hook({"status": "downloading", "downloaded_bytes": 5, "total_bytes": 10})
        assert calls == []
    finally:
        downloader._tasks.pop("disk4", None)


def test_run_download_disk_full_fails_without_retry(monkeypatch, tmp_path):
    """中途不足:任务 failed、文案稳定、只创建一次 YoutubeDL(不重试)。"""
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "governor",
                        type("G", (), {"wait": staticmethod(lambda *a, **k: None)})())
    monkeypatch.setattr(downloader, "_ydl_opts",
                        lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(downloader.shutil, "disk_usage",
                        lambda path: _usage(free_mb=50))

    created = []

    class _DiskFullYDL:
        def __init__(self, opts):
            created.append(opts)
            self.hooks = list(opts.get("progress_hooks") or [])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            for hook in self.hooks:
                hook({"status": "downloading",
                      "downloaded_bytes": 1, "total_bytes": 10})
            return "done"  # hook 未中止的话会走到「成功」收尾

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _DiskFullYDL)
    task = _mk_task("diskfull1", status="queued")
    try:
        downloader._run_download(
            "diskfull1", task["url"], "1080P",
            [{"format_id": "80", "label": "1080P", "kind": "video",
              "height": 1080, "size_mb": 10},
             {"format_id": "30280", "label": "音频", "kind": "audio",
              "size_mb": 1}], 1)
        assert task["status"] == "failed"
        assert task["error"] == "磁盘空间不足（剩余 50 MB），已停止下载"
        assert len(created) == 1, "磁盘不足是确定性失败:不得进入重试"
        assert "finished_at" in task
    finally:
        downloader._tasks.pop("diskfull1", None)


def test_run_download_detects_wrapped_disk_abort(monkeypatch, tmp_path):
    """即使磁盘不足被上游异常包了一层,也按「不重试的确定性失败」处理。"""
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "governor",
                        type("G", (), {"wait": staticmethod(lambda *a, **k: None)})())
    monkeypatch.setattr(downloader, "_ydl_opts",
                        lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: True)
    created = []

    class _WrappedYDL:
        def __init__(self, opts):
            created.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            try:
                raise downloader.DiskSpaceAborted(50 * MB)
            except downloader.DiskSpaceAborted as inner:
                raise RuntimeError("wrapped by yt-dlp") from inner

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _WrappedYDL)
    task = _mk_task("diskwrapped", status="queued")
    try:
        downloader._run_download(
            "diskwrapped", task["url"], "1080P",
            [{"format_id": "80", "label": "1080P", "kind": "video",
              "height": 1080, "size_mb": 10}], 1)
        assert task["status"] == "failed"
        assert task["error"] == "磁盘空间不足（剩余 50 MB），已停止下载"
        assert len(created) == 1, "包装后的磁盘失败也不得重试"
    finally:
        downloader._tasks.pop("diskwrapped", None)


# ---------------------------------------------------------------------------
# 5. 前端文案:真实源码在 Node 里执行
# ---------------------------------------------------------------------------

def test_frontend_wiring_uses_existing_controls():
    """模板复用既有页头统计行/设置行,样式只补 [hidden],不新造浮层。"""
    template = (BASE / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="dl-disk-line"' in template
    assert 'id="config-disk-row"' in template
    assert 'id="config-disk-space"' in template
    downloads_js = (BASE / "static" / "js" / "pages" / "downloads.js").read_text(
        encoding="utf-8")
    assert "export function formatDiskSpace" in downloads_js
    assert "loadDiskSpaceNotice" in downloads_js
    settings_js = (BASE / "static" / "js" / "settings.js").read_text(encoding="utf-8")
    assert "loadDiskSpace" in settings_js
    newdl_js = (BASE / "static" / "js" / "newdl.js").read_text(encoding="utf-8")
    assert "estimated_mb" in newdl_js
    assert "insufficient_disk" in newdl_js
    css = (BASE / "static" / "css" / "main.css").read_text(encoding="utf-8")
    assert ".set-row[hidden]{display:none}" in css


def test_disk_notice_frontend_behavior(node_driver):
    assert os.path.isfile(JS_DRIVER), \
        "行为驱动 tests/js_runner/disk_notice_test.mjs 要存在"
    proc = node_driver(str(JS_DRIVER), timeout=60)
    assert proc.returncode == 0, (
        f"磁盘文案行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-2000:]}\n{proc.stderr[-1000:]}")
    assert "RESULT: ALL PASS" in proc.stdout
