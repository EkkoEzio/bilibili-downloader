"""TECH-01:ffmpeg 依赖的检测、可见失败与内置。

三组断言:
  1. **检测与可见失败**:缺 ffmpeg 时任务直接 failed、**不重试**,
     错误文案是稳定中文(不是 yt-dlp 的英文原文)。
  2. **ffmpeg_location**:只在打包态(有 bundle bin 目录)时传给 yt-dlp,
     源码形态不传一个不存在的路径。
  3. **scripts/fetch_ffmpeg.py 的纯逻辑**:从假 wheel 里定位二进制、
     校验哈希、选对平台 wheel——不需要真下载。

为什么要有第 3 组:内置部分最危险的不是「下载失败」(那会立刻暴露),
而是「**下到了错的架构/错的哈希**」——那种错要等到用户在装了
Windows 版的 Mac 上下载时才炸。所以平台选择与哈希校验必须有单测。
"""
import hashlib
import importlib.util
import inspect
import os
import zipfile
from pathlib import Path

import pytest
import yt_dlp

import downloader
import taskstore

BASE = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 公共脚手架
# ---------------------------------------------------------------------------

def _mk_task(tid, **kw):
    t = {
        "task_id": tid, "status": "downloading", "progress": 0,
        "speed": 0, "eta": 0, "title": "测试视频", "url": "https://b23.tv/x",
        "label": "", "page": 1, "error": "", "cancel": False,
    }
    t.update(kw)
    downloader._tasks[tid] = t
    return t


def _reset_dl_config(monkeypatch):
    monkeypatch.setattr(downloader.config, "SORT_BY_UP", False)
    monkeypatch.setattr(downloader.config, "SAVE_COVER", False)
    monkeypatch.setattr(downloader.config, "SAVE_SUBTITLE", False)
    monkeypatch.setattr(downloader.config, "SAVE_DANMAKU", False)
    monkeypatch.setattr(downloader.config, "NOTIFY", False)


class _FakeTime:
    """把退避 sleep 变成空操作(否则失败重试用例会真等十几秒)。"""

    def sleep(self, _seconds):
        return None

    def monotonic(self):
        return 0.0

    def time(self):
        return 0.0


def _failing_ydl(calls, exc):
    """返回一个 YoutubeDL 替身:每次调用记录一次,然后抛给定的异常。"""

    class _FailYDL:
        def __init__(self, opts):
            calls.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            raise exc

    return _FailYDL


def _load_fetch_ffmpeg():
    """按文件路径加载 scripts/fetch_ffmpeg.py(它不是包模块)。"""
    path = BASE / "scripts" / "fetch_ffmpeg.py"
    spec = importlib.util.spec_from_file_location("fetch_ffmpeg", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. 缺 ffmpeg:直接失败,不重试
# ---------------------------------------------------------------------------

def test_missing_ffmpeg_fails_without_retry(monkeypatch, tmp_path):
    """缺 ffmpeg 时任务直接 failed,yt-dlp 一次都不跑。

    回归(2026-11-30 TECH-01):缺 ffmpeg 是**确定性失败**——重试 3 次的
    结果完全一样,只会让用户多等二十几秒还看到同一条英文原文。
    """
    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "time", _FakeTime())
    _reset_dl_config(monkeypatch)

    calls = []
    monkeypatch.setattr(yt_dlp, "YoutubeDL", _failing_ydl(calls, AssertionError(
        "缺 ffmpeg 时不该创建 YoutubeDL")))
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: False)

    t = _mk_task("fm1", title="缺 ffmpeg 的视频")
    try:
        downloader._run_download(
            "fm1", t["url"], "",
            [{"format_id": "30016", "label": "720P", "kind": "video",
              "tbr": 100, "height": 720},
             {"format_id": "30280", "label": "音频", "kind": "audio",
              "tbr": 100}], 1)
    finally:
        downloader._tasks.pop("fm1", None)

    assert calls == [], f"缺 ffmpeg 时 yt-dlp 不该被调用,实际 {len(calls)} 次"
    assert t["status"] == "failed", f"应为 failed,实际 {t['status']}"


def test_missing_ffmpeg_error_message_is_chinese_and_three_part(monkeypatch,
                                                               tmp_path):
    """错误文案是中文,且包含三段信息:发生了什么 / 影响 / 怎么办。"""
    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "time", _FakeTime())
    _reset_dl_config(monkeypatch)

    calls = []
    monkeypatch.setattr(yt_dlp, "YoutubeDL", _failing_ydl(calls, AssertionError(
        "缺 ffmpeg 时不该创建 YoutubeDL")))
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: False)

    t = _mk_task("fm2", title="缺 ffmpeg 的视频")
    try:
        downloader._run_download(
            "fm2", t["url"], "",
            [{"format_id": "30016", "label": "720P", "kind": "video",
              "tbr": 100, "height": 720},
             {"format_id": "30280", "label": "音频", "kind": "audio",
              "tbr": 100}], 1)
    finally:
        downloader._tasks.pop("fm2", None)

    error = t["error"]
    assert error, "缺 ffmpeg 时必须给出错误文案"
    # 不是 yt-dlp 的英文原文
    assert "ffmpeg not found" not in error, "不得把 yt-dlp 的英文原文当用户文案"
    assert "--ffmpeg-location" not in error, "不得提示 GUI 用户用不了的参数"
    # 三段信息:发生了什么 / 影响 / 怎么办
    assert "ffmpeg" in error, "要说清缺的是什么"
    assert "合并" in error, "要说清影响(合并音视频)"
    assert ("安装" in error or "PATH" in error), "要说清怎么办"
    # 稳定文案:两条路径(前置检查 / yt-dlp 报错)给的是同一条
    assert error == downloader.FFMPEG_MISSING_MESSAGE


def test_pure_audio_download_does_not_require_ffmpeg(monkeypatch, tmp_path):
    """纯音频(单体格式)不需要 ffmpeg:缺 ffmpeg 不该把任务判死。

    缺 ffmpeg 只影响**合并**。纯音频档位没有合并步骤,yt-dlp 只是把流
    存成一个文件——把它一起判死是误伤。
    """
    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "time", _FakeTime())
    _reset_dl_config(monkeypatch)

    calls = []

    class _OkYDL:
        def __init__(self, opts):
            calls.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            return "ok"

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _OkYDL)
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: False)
    monkeypatch.setattr(downloader, "_align_task_file", lambda task_id: None)
    # manifest_ok=True:产物已被确认落盘(否则终态会被判成
    # 「无法确认安全落盘媒体」,那与本用例要验证的「缺 ffmpeg」无关)。
    monkeypatch.setattr(downloader, "_collect_download_artifacts",
                        lambda task_id, url, page, aligned: ([], True, False))

    t = _mk_task("fm3", title="纯音频视频")
    try:
        downloader._run_download(
            "fm3", t["url"], "音频",
            [{"format_id": "30280", "label": "音频", "kind": "audio",
              "tbr": 100}], 1)
    finally:
        downloader._tasks.pop("fm3", None)

    assert len(calls) == 1, f"纯音频应当照常下载,实际 {len(calls)} 次"
    assert t["status"] != "failed", "纯音频不该因为缺 ffmpeg 而失败"


def test_ytdlp_ffmpeg_not_found_maps_to_the_same_chinese_message(monkeypatch,
                                                                 tmp_path):
    """yt-dlp 抛 ffmpeg not found 时,映射成同一条中文文案且不重试。"""
    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "time", _FakeTime())
    _reset_dl_config(monkeypatch)

    # 前置检查放行(模拟「检测到了但实际调用失败」的情况),让流程走到
    # yt-dlp 那一段,由异常映射兜底。
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: True)

    calls = []
    monkeypatch.setattr(
        yt_dlp, "YoutubeDL",
        _failing_ydl(calls, RuntimeError(
            "ERROR: Postprocessing: ffmpeg not found. Please install or "
            "provide the path using --ffmpeg-location")))

    t = _mk_task("fm4", title="yt-dlp 报缺 ffmpeg 的视频")
    try:
        downloader._run_download(
            "fm4", t["url"], "",
            [{"format_id": "30016", "label": "720P", "kind": "video",
              "tbr": 100, "height": 720},
             {"format_id": "30280", "label": "音频", "kind": "audio",
              "tbr": 100}], 1)
    finally:
        downloader._tasks.pop("fm4", None)

    assert len(calls) == 1, f"缺 ffmpeg 是确定性失败,不该重试,实际 {len(calls)} 次"
    assert t["status"] == "failed"
    assert t["error"] == downloader.FFMPEG_MISSING_MESSAGE
    assert "ffmpeg not found" not in t["error"]


def test_other_ytdlp_errors_are_not_mapped_to_ffmpeg_message(monkeypatch,
                                                             tmp_path):
    """别的下载错误不能被误判成「缺 ffmpeg」——那会掩盖真实原因。"""
    monkeypatch.setattr(taskstore, "TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(downloader, "_ydl_opts", lambda extra=None: dict(extra or {}))
    monkeypatch.setattr(downloader, "time", _FakeTime())
    _reset_dl_config(monkeypatch)
    monkeypatch.setattr(downloader, "ffmpeg_available", lambda: True)

    calls = []
    monkeypatch.setattr(
        yt_dlp, "YoutubeDL",
        _failing_ydl(calls, RuntimeError("HTTP Error 403: 访问被拒")))

    t = _mk_task("fm5", title="普通失败的视频")
    try:
        downloader._run_download(
            "fm5", t["url"], "",
            [{"format_id": "30016", "label": "720P", "kind": "video",
              "tbr": 100, "height": 720},
             {"format_id": "30280", "label": "音频", "kind": "audio",
              "tbr": 100}], 1)
    finally:
        downloader._tasks.pop("fm5", None)

    assert len(calls) == 3, f"普通失败仍走 3 次重试,实际 {len(calls)} 次"
    assert t["error"] != downloader.FFMPEG_MISSING_MESSAGE
    assert "403" in t["error"]


# ---------------------------------------------------------------------------
# 2. ffmpeg_location:只在打包态传
# ---------------------------------------------------------------------------

def test_source_mode_does_not_pass_ffmpeg_location(monkeypatch, tmp_path):
    """源码形态没有 bundle bin 目录:不得传一个不存在的路径。

    yt-dlp 见到不存在的 ffmpeg_location 会直接放弃找 ffmpeg
    (「Continuing without ffmpeg」),反而把源码形态下 PATH 上有的
    ffmpeg 也弄坏。
    """
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    _reset_dl_config(monkeypatch)
    monkeypatch.setattr(downloader, "ffmpeg_location", lambda: None)

    opts = downloader._base_opts("30016+30280", 1, "src1")
    assert "ffmpeg_location" not in opts, \
        "源码形态不得传 ffmpeg_location(那个目录不存在)"


def test_packaged_mode_passes_bundled_bin_as_ffmpeg_location(monkeypatch,
                                                             tmp_path):
    """打包态:把内置 ffmpeg 的目录显式交给 yt-dlp。"""
    monkeypatch.setattr(downloader.config, "DOWNLOAD_DIR", tmp_path)
    _reset_dl_config(monkeypatch)
    monkeypatch.setattr(downloader, "ffmpeg_location",
                        lambda: str(tmp_path / "bundle" / "bin"))

    opts = downloader._base_opts("30016+30280", 1, "src2")
    assert opts.get("ffmpeg_location") == str(tmp_path / "bundle" / "bin")


def test_ffmpeg_location_follows_the_bundle_bin_dir(monkeypatch, tmp_path):
    """打包态下 ffmpeg_location 指向 bundle_root()/bin。

    桌面壳的 prepare_environment 把同一个目录补进 PATH,两边一致。
    """
    bundle_bin = tmp_path / "bundle" / "bin"
    bundle_bin.mkdir(parents=True)

    import runtime_paths

    monkeypatch.setattr(runtime_paths, "bundle_root", lambda: tmp_path / "bundle")
    assert downloader.ffmpeg_location() == str(bundle_bin)


def test_ffmpeg_location_is_empty_when_there_is_no_bundle_bin(monkeypatch,
                                                               tmp_path):
    """没有内置目录时返回 None(不是空串,也不是一个不存在的路径)。"""
    import runtime_paths

    monkeypatch.setattr(runtime_paths, "bundle_root", lambda: tmp_path / "empty")
    assert downloader.ffmpeg_location() is None


def test_needs_ffmpeg_matches_the_merge_formats():
    """哪些格式要合并:只有组合轨与 best 需要 ffmpeg。"""
    assert downloader._needs_ffmpeg("30016+30280") is True
    assert downloader._needs_ffmpeg("best") is True
    assert downloader._needs_ffmpeg("30280") is False
    assert downloader._needs_ffmpeg("30016") is False
    assert downloader._needs_ffmpeg("") is False


# ---------------------------------------------------------------------------
# 3. 判定口径:接口与下载前置检查走同一个函数
# ---------------------------------------------------------------------------

def test_app_info_and_download_share_one_ffmpeg_verdict(monkeypatch):
    """/api/app/info 的 ffmpeg.ok 与下载前置检查必须一致。

    两边各判一次就会出现「界面说有 ffmpeg、下载却失败」的裂缝。
    """
    import app as app_module

    monkeypatch.setattr(downloader, "ffmpeg_status",
                        lambda refresh=False: {"ok": True, "version": "9.0"})

    body = app_module.app.test_client().get("/api/app/info").get_json()
    assert body["ffmpeg"]["ok"] is True
    assert body["ffmpeg"]["version"] == "9.0"
    assert downloader.ffmpeg_available() is True


def test_app_info_reports_missing_ffmpeg(monkeypatch):
    """缺 ffmpeg 时接口如实说缺(不假装有)。"""
    import app as app_module

    monkeypatch.setattr(downloader, "ffmpeg_status",
                        lambda refresh=False: {"ok": False, "version": ""})

    body = app_module.app.test_client().get("/api/app/info").get_json()
    assert body["ffmpeg"]["ok"] is False
    assert downloader.ffmpeg_available() is False


def test_app_has_no_subprocess_use():
    """app.py 不得直接起子进程(路由层不碰系统命令的既有约定)。

    ffmpeg 检测放在桌面壳,app.py 只取结果——这条是
    tests/test_filename_alignment.py 的契约,这里再钉一遍。
    """
    source = (BASE / "app.py").read_text(encoding="utf-8")
    assert "subprocess" not in source, "app.py 不应再直接调 subprocess"


# ---------------------------------------------------------------------------
# 4. scripts/fetch_ffmpeg.py 的纯逻辑(不需要真下载)
# ---------------------------------------------------------------------------

def _make_fake_wheel(path: Path, binary_name: str,
                     binary_bytes: bytes = b"fake-ffmpeg-binary") -> Path:
    """造一个形状与上游一致的假 wheel。"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("imageio_ffmpeg/__init__.py", "")
        archive.writestr("imageio_ffmpeg/binaries/README.md", "readme")
        archive.writestr("imageio_ffmpeg/binaries/__init__.py", "")
        archive.writestr(
            f"imageio_ffmpeg/binaries/{binary_name}", binary_bytes)
        archive.writestr(
            "imageio_ffmpeg-0.8.2.dist-info/licenses/LICENSE",
            "BSD 2-Clause License\n")
    return path


def test_fetch_ffmpeg_locates_the_binary_in_a_fake_wheel(tmp_path):
    """从假 wheel 里定位对应架构的二进制。"""
    module = _load_fetch_ffmpeg()
    wheel = _make_fake_wheel(
        tmp_path / "fake.whl", "ffmpeg-macos-aarch64-v9.0")

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()

    member = module.find_binary_member("macosx_12_0_arm64", names)
    assert member == "imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0"


def test_fetch_ffmpeg_picks_the_right_platform_wheel(tmp_path):
    """不同平台要选不同的 wheel(不能把 arm64 的包打进 x86_64 的产物)。"""
    module = _load_fetch_ffmpeg()

    mac_arm = _make_fake_wheel(
        tmp_path / "mac-arm.whl", "ffmpeg-macos-aarch64-v9.0")
    win = _make_fake_wheel(
        tmp_path / "win.whl", "ffmpeg-win-x86_64-v9.0.2.exe")

    with zipfile.ZipFile(mac_arm) as archive:
        mac_names = archive.namelist()
    with zipfile.ZipFile(win) as archive:
        win_names = archive.namelist()

    assert module.find_binary_member("macosx_12_0_arm64", mac_names) == \
        "imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0"
    assert module.find_binary_member("win_amd64", win_names) == \
        "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe"


def test_fetch_ffmpeg_raises_when_the_platform_binary_is_absent(tmp_path):
    """wheel 里没有该平台的二进制时必须报错,不能默默拿别的架构。"""
    module = _load_fetch_ffmpeg()
    wheel = _make_fake_wheel(
        tmp_path / "mac-only.whl", "ffmpeg-macos-aarch64-v9.0")

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()

    with pytest.raises(ValueError):
        module.find_binary_member("win_amd64", names)


def test_fetch_ffmpeg_verifies_the_sha256(tmp_path):
    """哈希对不上必须报错(文件被替换过就不能用)。"""
    module = _load_fetch_ffmpeg()
    target = tmp_path / "ffmpeg.whl"
    target.write_bytes(b"content")

    expected = hashlib.sha256(b"content").hexdigest()
    module.verify_hash(target, expected)  # 一致时不抛

    with pytest.raises(ValueError):
        module.verify_hash(target, "0" * 64)


def test_fetch_ffmpeg_locks_every_platform_with_a_sha256():
    """每个平台都要锁定哈希——没锁的等于没锁。"""
    module = _load_fetch_ffmpeg()
    for platform_key, (filename, digest) in module.WHEELS.items():
        assert filename.startswith("imageio_ffmpeg-"), platform_key
        assert len(digest) == 64, f"{platform_key} 的 sha256 不完整"
        assert all(c in "0123456789abcdef" for c in digest), \
            f"{platform_key} 的 sha256 不是十六进制"


def test_fetch_ffmpeg_wheel_names_match_the_locked_hashes():
    """wheel 文件名里的版本号必须与 WHEEL_VERSION 一致。"""
    module = _load_fetch_ffmpeg()
    for platform_key, (filename, _digest) in module.WHEELS.items():
        assert module.WHEEL_VERSION in filename, \
            f"{platform_key} 的 wheel 文件名与锁定版本不符"


def test_fetch_ffmpeg_extracts_binary_and_license(tmp_path):
    """从假 wheel 里取出二进制与许可文本;二进制要带可执行位。"""
    module = _load_fetch_ffmpeg()
    wheel = _make_fake_wheel(
        tmp_path / "fake.whl", "ffmpeg-macos-aarch64-v9.0")
    dest = tmp_path / "out"

    binary = module.extract_binary(wheel, "macosx_12_0_arm64", dest)
    assert binary.name == "ffmpeg"
    assert binary.read_bytes() == b"fake-ffmpeg-binary"
    # Windows 没有 POSIX 权限位(st_mode 的 0o111 恒为 0),可执行性靠
    # 扩展名/文件系统属性表达——该平台不存在这个能力,只查 POSIX。
    if os.name == "posix":
        assert binary.stat().st_mode & 0o111, "二进制必须带可执行位"

    license_file = module.extract_license(wheel, dest)
    assert "BSD" in license_file.read_text(encoding="utf-8")


def test_fetch_ffmpeg_writes_the_gpl_license_text(tmp_path):
    """ffmpeg 自己的许可文本要写出来(GPL 二进制随包分发的义务)。"""
    module = _load_fetch_ffmpeg()
    target = module.write_ffmpeg_license(tmp_path, "macosx_12_0_arm64")
    text = target.read_text(encoding="utf-8")
    assert "GNU General Public License" in text
    # GPL 第 2 版要求随包附完整许可文本,不只是给个链接
    assert "Preamble" in text, "许可文本里要含 GPL 正文"
    assert "NO WARRANTY" in text, "许可文本里要含 GPL 正文"
    # 对应源码的获取方式也要写清楚
    assert "ffmpeg.org" in text


def test_fetch_ffmpeg_binary_name_is_exe_on_windows():
    """Windows 的可执行文件要带 .exe 后缀。"""
    module = _load_fetch_ffmpeg()
    assert module.binary_name_for("win_amd64") == "ffmpeg.exe"
    assert module.binary_name_for("macosx_12_0_arm64") == "ffmpeg"
    assert module.binary_name_for("manylinux_2_28_x86_64") == "ffmpeg"


def test_fetch_ffmpeg_current_platform_is_supported():
    """当前机器的平台必须在支持列表里(否则本机构建拿不到 ffmpeg)。"""
    module = _load_fetch_ffmpeg()
    platform_key = module.current_platform()
    assert platform_key, "当前平台不在支持列表里"
    assert platform_key in module.WHEELS


# ---------------------------------------------------------------------------
# 5. 打包链路的契约
# ---------------------------------------------------------------------------

def test_build_script_fetches_ffmpeg_before_staging():
    """构建脚本必须在暂存之前取 ffmpeg,且拿不到就明确失败。"""
    source = (BASE / "scripts" / "build_local.sh").read_text(encoding="utf-8")
    assert "fetch_ffmpeg.py" in source, \
        "构建脚本要调用 fetch_ffmpeg.py 取内置 ffmpeg"
    # 「静默跳过」正是这个 bug 当初的形态:不允许
    assert "exit 1" in source, "取不到 ffmpeg 必须让构建失败"


def test_spec_requires_the_bundled_ffmpeg():
    """spec 必须在缺内置 ffmpeg 时构建失败,不能出一个「没有 ffmpeg 的包」。"""
    source = (BASE / "packaging" / "bilibili.spec").read_text(encoding="utf-8")
    assert "bundled_bin" in source
    assert "raise SystemExit" in source, \
        "缺内置 ffmpeg 时 spec 必须中止构建"
    # 第三方许可声明要进包(GPL 二进制随包分发的义务)
    assert "THIRD_PARTY_LICENSES.md" in source, \
        "第三方许可声明必须进包"


def test_third_party_license_file_records_the_source():
    """第三方许可声明要写明来源、许可与源码获取方式。"""
    text = (BASE / "packaging" / "THIRD_PARTY_LICENSES.md").read_text(
        encoding="utf-8")
    assert "imageio-ffmpeg" in text, "要写明来源渠道"
    assert "GPL" in text, "要写明许可"
    assert "ffmpeg.org" in text, "要写明对应源码的获取方式"
    assert "0.8.2" in text, "要写明版本"


def test_downloader_uses_a_stable_chinese_ffmpeg_message():
    """错误文案是模块级常量:两条失败路径给出的是同一条。"""
    assert downloader.FFMPEG_MISSING_MESSAGE
    assert "ffmpeg" in downloader.FFMPEG_MISSING_MESSAGE
    # 不含 yt-dlp 的英文原文
    assert "ffmpeg not found" not in downloader.FFMPEG_MISSING_MESSAGE
    assert "--ffmpeg-location" not in downloader.FFMPEG_MISSING_MESSAGE


def test_ffmpeg_detection_lives_in_the_desktop_shell_not_the_downloader():
    """ffmpeg 检测在桌面壳:下载模块不自己起子进程去测。

    桌面壳(``desktop.py``)已经管着 bundle 内置可执行目录,并提供
    ``detect_ffmpeg``;下载侧只借用它的结果。``downloader.py`` 里
    **确实**有 subprocess——那是「完成通知」的跨平台封装(与本包无关),
    所以不能断言整个模块没有 subprocess;要断言的是它没有自己
    ``ffmpeg -version``。
    """
    source = inspect.getsource(downloader)
    assert "ffmpeg -version" not in source, \
        "下载模块不该自己起子进程跑 ffmpeg(检测在 desktop.py)"
    # 下载模块**借用** desktop.detect_ffmpeg(getattr 查找),但不得
    # 自己**实现**一套检测:那会出现两套口径。
    assert "def detect_ffmpeg" not in source, \
        "下载模块不该自己实现检测(只借用 desktop.detect_ffmpeg)"
    assert source.count('getattr(desktop, "detect_ffmpeg"') == 1, \
        "只应从 desktop 借一次检测函数"
