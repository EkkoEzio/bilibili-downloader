"""yt-dlp 下载执行:线程编排、进度/取消钩子、重试、批量并发。

任务状态与持久化在 taskstore.py,解析在 parsing.py,文件名对齐在 files.py;
本模块只保留「跑下载」的逻辑,并再导出下游(app.py/auto_refresh/测试)惯用的
名字——测试在 downloader 命名空间对 _ydl_opts/_persist 等打补丁,依赖这里的
模块级绑定。"""
import importlib.metadata
import logging
import math
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import yt_dlp

import extras
import config
import bilibili_auth
from quality import best_video_audio_choice, resolve_quality_label
from request_governor import UpstreamRateLimitError, governor

from taskstore import (_tasks, _tasks_lock, _persist, _final_paths,
                       _final_paths_lock,
                       # _load_persisted 是测试契约:test_storage.py 用
                       # getattr(downloader, "_load_persisted") 检查其源码。
                       _load_persisted,  # noqa: F401 test_storage.py 源码检查挂载点
                       _task_files,
                       _task_files_state,
                       ACTIVE, TERMINAL, TaskStoreWriteError,
                       get_task, list_tasks, find_active_by_url,
                       # 以下 2 个是测试 monkeypatch 挂载点(字符串路径
                       # setattr / 属性访问都落在 downloader 命名空间):
                       is_downloaded,  # noqa: F401 tests/test_auto_refresh.py 打桩点
                       find_task_files,  # noqa: F401 tests/test_app.py reveal 路由挂桩
                       delete_tasks as _store_delete_tasks,
                       delete_tasks_detailed as _store_delete_tasks_detailed,
                       delete_invalid_tasks as _store_delete_invalid_tasks,
                       create_tasks_if_absent, request_task_cancellation,
                       resolve_download_path, UnsafeDownloadPathError,
                       task_download_root,
                       artifact_lifecycle, refresh_task_manifest,
                       manifest_media_path, mark_persistence_pending,
                       mark_persistence_success, mark_persistence_failure,
                       new_artifact_set_id, MEDIA_EXTS,
                       TASK_SCHEMA_VERSION, MANIFEST_VERSION)
from parsing import cache_get, parse_video, parse_part, _ydl_opts
from parsing import resolve_playlist  # noqa: F401 tests/test_app.py:1778 批量下载挂桩
from files import (build_filename, tmpl_literal,
                   align_task_file as _align_task_file,
                   # resolve_rename_conflict 是 app.py 经 downloader 命名空间
                   # 调用的再导出(app.py「删除/改名冲突处理」路由),删导入会
                   # 静默 AttributeError:
                   resolve_rename_conflict,  # noqa: F401 app.py:1597 经此调用
                   reveal_path,  # noqa: F401 tests/test_app.py:486、test_filename_alignment.py:480 挂桩
                   open_dir)  # noqa: F401 tests/test_app.py:499 挂桩

log = logging.getLogger("bd.downloader")

# 已下载判定复用的 bvid 提取(extras 也用它定位弹幕)
bvid_from_url = extras.bvid_from_url


class DuplicateActiveTask(RuntimeError):
    """原子创建阶段发现同 URL/清晰度/分 P 的活跃任务。"""

    def __init__(self, task_id: str) -> None:
        super().__init__("该视频相同清晰度正在下载中")
        self.task_id = task_id


# ---------- 磁盘空间保护(PROD-12) ----------
#
# 阈值刻意很低:创建任务前的预检负责把「明显装不下」挡在开始之前;中途
# 检查只是最后一道保险——该失败的是「盘真的写满了」,不是保守阈值误伤
# 正常下载。200 MB 足够让 yt-dlp 收尾写出已下好的分片,不再继续吃盘。
DISK_MIN_FREE_BYTES = 200 * 1024 * 1024
# 进度回调是高频的(每块一次);磁盘探测按 10 秒节流,避免每块一次 statvfs。
DISK_CHECK_INTERVAL_SECONDS = 10.0


class DiskSpaceAborted(yt_dlp.utils.DownloadCancelled):
    """下载中途磁盘空间低于安全阈值:中止本条下载。

    继承 ``DownloadCancelled`` 是为了复用 yt-dlp 既有的「进度回调抛异常
    →立即中止本次下载」通道(它在最外层捕获该类并原样重抛);``_run_download``
    用具体类型把它与用户取消区分开:**不重试**,落 failed 而不是 cancelled。
    """

    def __init__(self, free_bytes: int) -> None:
        self.free_bytes = int(free_bytes)
        self.message = disk_space_failure_message(self.free_bytes)
        super().__init__(self.message)


def disk_space_failure_message(free_bytes: int) -> str:
    """中途磁盘不足的用户可见文案(MB 取整,不带内部路径)。"""
    free_mb = max(0, int(free_bytes) // (1024 * 1024))
    return f"磁盘空间不足（剩余 {free_mb} MB），已停止下载"


def _free_disk_bytes(path) -> int | None:
    """探测 ``path`` 所在磁盘的剩余字节;任何异常都返回 None(跳过检查)。

    PROD-12 的硬约束:磁盘探测只能让「检查」失效,不能让正常下载失败。
    """
    try:
        return int(shutil.disk_usage(path).free)
    except Exception as exc:  # noqa: BLE001 - 探测失败一律跳过,见上
        log.debug("磁盘空间探测失败 path=%s: %s", path, exc)
        return None


def _abort_when_disk_low(task_id: str) -> None:
    """进度回调里的磁盘下限检查:低于阈值抛 DiskSpaceAborted 立即中止。

    只影响当前这条任务的 yt-dlp 实例,不影响其它 worker。
    """
    task = get_task(task_id)
    if not task:
        return
    # 量的是「文件实际写到哪」:任务创建时锚定的 artifact_root 可能已与当前
    # 配置不同(用户中途换了下载目录),这里只做 statvfs,不碰文件,所以直接
    # 用锚定根而不走 task_download_root 的「必须等于当前配置」校验。
    try:
        raw_root = str(task.get("artifact_root") or "")
        root = Path(raw_root).expanduser() if raw_root else task_download_root(task)
    except Exception as exc:  # noqa: BLE001 - 路径解析失败不该中止下载
        log.debug("磁盘检查跳过:无法解析任务产物目录 task_id=%s: %s",
                  task_id, exc)
        return
    free = _free_disk_bytes(root)
    if free is None:
        return
    if free < DISK_MIN_FREE_BYTES:
        log.error("磁盘空间不足,中止下载 task_id=%s 剩余=%d 字节", task_id, free)
        raise DiskSpaceAborted(free)


def _find_disk_abort(exc: BaseException) -> DiskSpaceAborted | None:
    """沿异常链找 DiskSpaceAborted。

    当前 yt-dlp 会把进度回调抛出的 DownloadCancelled 原样重抛;这里沿
    ``__cause__``/``__context__`` 再找一层,防止未来版本把回调异常包成
    DownloadError 后,磁盘不足被当成可重试的普通失败。
    """
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, DiskSpaceAborted):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _positive_float(value) -> float | None:
    """把解析结果里的 size_mb 转成正有限数;0/None/脏数据一律 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def estimate_download_size_mb(formats: list[dict], label: str = "") -> float | None:
    """按清晰度档位估算一次下载需要的磁盘 MB(视频流 + 独立音轨)。

    数据源是 ``parsing._summarize`` 写进每个 option 的 ``size_mb``
    (filesize / filesize_approx / tbr×duration 折算)。任何被选中的流
    没有大小就返回 None —— 「不知道」必须让调用方跳过预检,不能当 0 MB
    放行或当无穷大误拒。
    """
    options = [o for o in (formats or []) if isinstance(o, dict)]
    if not options:
        return None
    fmt_str = best_video_audio_choice(
        options, resolve_quality_label(options, label or ""))
    # "best" 是没法估算的兜底格式(还可能被 yt-dlp 解析成组合轨)。
    if not fmt_str or fmt_str == "best":
        return None
    by_id = {str(o.get("format_id")): o for o in options
             if o.get("format_id") is not None}
    total = 0.0
    for format_id in str(fmt_str).split("+"):
        option = by_id.get(format_id.strip())
        if option is None:
            return None
        size = _positive_float(option.get("size_mb"))
        if size is None:
            return None
        total += size
    return round(total, 1)


def cached_estimated_size_mb(url: str, label: str = "", page: int = 1,
                             context=None) -> float | None:
    """只读 TECH-06 解析缓存估算大小;**绝不为预检再发一次上游解析**。

    缓存未命中返回 None(调用方跳过预检)。先看「整条视频」缓存(单 P 的
    formats 在这里),再看「第 N 分 P」缓存——多 P 视频的整条解析不返回
    formats,前端是走 /api/parse-part 拿到的,那份结果单独一个键。
    """
    summary = cache_get(url, context, kind="video")
    estimate = estimate_download_size_mb((summary or {}).get("formats"), label)
    if estimate is not None:
        return estimate
    try:
        page_number = int(page)
    except (TypeError, ValueError):
        return None
    part_url = f"{str(url).split('?')[0]}?p={page_number}"
    summary = cache_get(part_url, context, kind="part")
    return estimate_download_size_mb((summary or {}).get("formats"), label)


def cached_batch_estimated_size_mb(items: list[dict], label: str = "",
                                   context=None) -> float | None:
    """批量预检的「统一估算」:每一项都能从缓存拿到大小时才返回总和。

    批量条目(收藏夹/合集)本身不带 size,逐条解析会烧掉 N 次 yt-dlp,
    绝不能做。任何一项拿不到就返回 None —— 用残缺总和去拒绝正常提交
    是错的,缺预检数据时必须放行。
    """
    total = 0.0
    for item in items or []:
        url = str(item.get("url") or "")
        if not url:
            return None
        estimate = cached_estimated_size_mb(
            url, label, item.get("page") or 1, context=context)
        if estimate is None:
            return None
        total += estimate
    return round(total, 1) if total > 0 else None


def _persist_task_state(task_ids, context: str, *, raise_on_failure: bool = False) -> bool:
    """持久化任务状态并把写盘健康暴露到任务本身。

    兼容旧测试桩：只有显式 ``False`` 表示失败，返回 ``None`` 的 monkeypatch
    仍按既有成功语义处理。同步取消会要求 ``raise_on_failure``。
    """
    ids = [str(task_id) for task_id in task_ids]
    token = mark_persistence_pending(ids)
    result = _persist()
    if result is not False:
        mark_persistence_success(token)
        return True
    message = f"{context}未能写入 tasks.json"
    mark_persistence_failure(token, message)
    log.error("%s task_ids=%s", message, ids)
    if raise_on_failure:
        raise TaskStoreWriteError(message)
    return False


class _RuntimeJob:
    """队列任务的运行时句柄；不进入 tasks.json。"""

    def __init__(self, args: tuple) -> None:
        self.args = args
        self.task_id = str(args[0])
        self.quiesced = threading.Event()
        # worker 真正开始执行 _run_download 前置位。区分「还在队列里排队」与
        # 「已进入执行」:前者从未碰过文件,删除记录无需等待 worker 静默。
        self.started = threading.Event()


# 单一全局队列 + 固定 worker 数。运行时并发值由 config.MAX_CONCURRENT 控制，
# 因此单下载、任意批次和自动追更共享同一个上限，不再创建等待线程。
_download_jobs: queue.Queue[_RuntimeJob] = queue.Queue()
_scheduler_condition = threading.Condition()
_scheduler_active = 0
_workers_lock = threading.Lock()
_workers: list[threading.Thread] = []
_runtime_jobs_lock = threading.RLock()  # 兼作任务发布/registry 生命周期门
_runtime_jobs: dict[str, _RuntimeJob] = {}
DELETE_QUIESCE_TIMEOUT = 10.0
# 退出 drain 的默认预算(2026-11-23 审查,遗留项 17):比交互式删除略短——
# 给优雅收尾一次机会,但退出路径绝不能久等。
SHUTDOWN_DRAIN_TIMEOUT = 8.0


def _acquire_download_slot() -> None:
    global _scheduler_active
    with _scheduler_condition:
        while True:
            limit = max(1, min(config.MAX_CONCURRENT_LIMIT,
                               int(config.MAX_CONCURRENT)))
            if _scheduler_active < limit:
                _scheduler_active += 1
                return
            # 定时重读运行时配置；调高并发无需重启应用。
            _scheduler_condition.wait(timeout=0.5)


def _release_download_slot() -> None:
    global _scheduler_active
    with _scheduler_condition:
        _scheduler_active = max(0, _scheduler_active - 1)
        _scheduler_condition.notify_all()


def _mark_tasks_failed(task_ids, error: str) -> None:
    """把调度器边界异常落为 failed；写盘失败会留在任务健康字段中。

    已带取消标志的任务不在此落终态:交给 finally 里的取消收尾落 cancelled,
    否则异常竞态会把「用户已取消」定格成失败(2026-11-22 体检)。"""
    changed: list[str] = []
    cancelled_hit: list[str] = []
    with _tasks_lock:
        for task_id in task_ids:
            task = _tasks.get(task_id)
            if not task or task.get("status") in TERMINAL:
                continue
            if task.get("cancel"):
                cancelled_hit.append(str(task_id))
                continue
            task["status"] = "failed"
            task["error"] = error
            task["finished_at"] = int(time.time())
            changed.append(str(task_id))
    if changed:
        _persist_task_state(changed, "调度异常终态")
    for task_id in cancelled_hit:
        _finalize_cancelled(task_id)


def _download_worker() -> None:
    while True:
        runtime = _download_jobs.get()
        acquired = False
        try:
            _acquire_download_slot()
            acquired = True
            runtime.started.set()
            # 运行时解析模块绑定，保留测试/调用方 monkeypatch _run_download 的能力。
            _run_download(*runtime.args)
        except Exception as exc:
            log.exception("下载 worker 未捕获异常 task_id=%s", runtime.task_id)
            _mark_tasks_failed([runtime.task_id], f"下载执行异常: {exc}")
        finally:
            try:
                # monkeypatch 的 _run_download 也可能没有收尾；在 quiesced 前确保
                # 已接受的取消至少落到 cancelled。该调用不持 registry/store 锁。
                with _tasks_lock:
                    task = _tasks.get(runtime.task_id)
                    needs_cancel_finalize = bool(
                        task and task.get("cancel") and task.get("status") in ACTIVE)
                if needs_cancel_finalize:
                    _finalize_cancelled(runtime.task_id)
            finally:
                if acquired:
                    _release_download_slot()
                runtime.quiesced.set()
                with _runtime_jobs_lock:
                    if _runtime_jobs.get(runtime.task_id) is runtime:
                        _runtime_jobs.pop(runtime.task_id, None)
                _download_jobs.task_done()


def _ensure_workers() -> None:
    """回收已退出的 worker，并补足固定池；线程名在存活池内保持唯一。"""
    with _workers_lock:
        _workers[:] = [worker for worker in _workers if worker.is_alive()]
        used_names = {worker.name for worker in _workers}
        for index in range(1, config.MAX_CONCURRENT_LIMIT + 1):
            if len(_workers) >= config.MAX_CONCURRENT_LIMIT:
                break
            name = f"bd-download-{index}"
            if name in used_names:
                continue
            th = threading.Thread(target=_download_worker, daemon=True, name=name)
            th.start()
            _workers.append(th)
            used_names.add(name)


def _enqueue_downloads(jobs: list[tuple]) -> None:
    if not jobs:
        return
    _ensure_workers()
    for args in jobs:
        runtime = _RuntimeJob(args)
        with _runtime_jobs_lock:
            previous = _runtime_jobs.get(runtime.task_id)
            if previous and not previous.quiesced.is_set():
                raise RuntimeError(f"任务已有运行时作业:{runtime.task_id}")
            _runtime_jobs[runtime.task_id] = runtime
        try:
            _download_jobs.put(runtime)
        except Exception:
            with _runtime_jobs_lock:
                if _runtime_jobs.get(runtime.task_id) is runtime:
                    _runtime_jobs.pop(runtime.task_id, None)
            runtime.quiesced.set()
            raise


def _to_mid(v) -> int:
    """宽松转 mid(yt-dlp 给的是字符串,批量项可能给 int,脏数据给 0)。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _base_opts(fmt_str: str, page: int, task_id: str) -> dict:
    """构造下载基础 opts:format、输出模板(可选按 UP 归档)、附件开关、进度钩子。

    落盘命名权在 Python 侧(设计 A.2):outtmpl 用任务权威 title 组装好的
    字面文件名 + `.%(ext)s`,不再让 yt-dlp 按字节截断 %(title).200B——
    CJK 下字节/字符截断边界错位是「记录与文件对不上」的根因之一。
    任务无权威 title 时(仅防御,正常流程到不了)退回旧模板。

    仅音频/单体格式不设 merge_output_format;组合轨(DASH 视频+音频)或
    best 需要合并时才要求输出 mp4。
    """
    with _tasks_lock:
        t = dict(_tasks.get(task_id) or {})
    download_root = task_download_root(t)
    title = (t.get("title") or "").strip()
    uploader = (t.get("uploader") or "").strip()
    # UP 子目录名只能是我们拼进去的「字面量」:yt-dlp 模板里的 %(uploader)s
    # 是上游字符串,而 yt-dlp 的 sanitize_filename 不处理 ".."——UP 名恰为
    # ".." 且开了按 UP 归档时,文件会落到下载根的父目录(2026-11-22 审查)。
    # 我们的 sanitize_filename 会把 ".." 清成 "video",所以字面量这条路安全。
    # 名字未知时不建 UP 子目录:平铺落在下载根里,不让上游字符串进路径分量。
    up_dir = ""
    if config.SORT_BY_UP and uploader:
        up_dir = f"{tmpl_literal(extras.sanitize_filename(uploader))}/"
    if title and title != "(解析中)":
        stem = tmpl_literal(build_filename(title, page))
        name_tmpl = f"{stem}.%(ext)s"
        sub = up_dir
    else:
        name_tmpl = ("%(title).150B - P%(playlist_index)s.%(ext)s" if page > 1
                     else "%(title).200B.%(ext)s")
        sub = up_dir
    # 流数决定进度聚合的分母与「全部完成」判据。组合轨 a+b → 2 流;
    # "best" 必须按 2 流计:它可能被 yt-dlp 解析成 bestvideo+bestaudio(下面
    # merge_output_format 正是为此而设),只数 "+" 会把它当单流——第一条流
    # finished 就置 merging/100%,第二条流一开始状态又退回 downloading,
    # 进度卡在 100% 直到音轨下完,正是本次聚合要消灭的回跳/闪烁。
    stream_count = 2 if fmt_str == "best" else fmt_str.count("+") + 1
    opts = {
        "format": fmt_str,
        "outtmpl": str(download_root / (sub + name_tmpl)),
        # DASH 组合轨会按流依次触发进度回调,聚合进度需要知道流数。
        "progress_hooks": [_progress_hook(task_id, stream_count,
                                          disk_guard=True)],
        "postprocessor_hooks": [_pp_hook(task_id)],
    }
    if "+" in fmt_str or fmt_str == "best":
        opts["merge_output_format"] = "mp4"
    # 打包形态显式告诉 yt-dlp 内置 ffmpeg 在哪(源码形态不传:没有该目录,
    # 传一个不存在的路径会让 yt-dlp 直接放弃在 PATH 上找 ffmpeg)。
    location = ffmpeg_location()
    if location:
        opts["ffmpeg_location"] = location
    if config.SAVE_COVER:
        opts["writethumbnail"] = True
    if config.SAVE_SUBTITLE:
        opts["writesubtitles"] = True
        opts["subtitleslangs"] = ["zh-Hans", "zh-CN"]
        opts["subtitlesformat"] = "srt/best"
    return opts


NOTIFICATION_TITLE = "bilibili download"


def _safe_notification_title(title: str) -> str:
    """通知里显示的标题:压平空白、限长,避免撑爆系统通知。

    标题来自上游(bilibili_api / yt-dlp),可能带换行或超长文本;系统通知
    展示的是单行纯文本,这里统一成与 macOS 分支一致的口径。
    """
    return " ".join((title or "视频").split())[:80]


def _terminal_notifier_path() -> str | None:
    """返回支持点击动作的 terminal-notifier；优先使用用户安装的新版本。

    pync 2.0.3 的 Python 包装层会导入一个未声明的 dateutil 依赖，因此不导入
    它，只把该固定版本当作 terminal-notifier.app 的发行载体。定位发行文件走
    importlib.metadata，不依赖虚拟环境目录名或 Python 小版本。
    """
    installed = shutil.which("terminal-notifier")
    if installed:
        return installed
    try:
        dist = importlib.metadata.distribution("pync")
        vendor = Path(dist.locate_file("pync/vendor"))
        candidates = sorted(vendor.glob(
            "terminal-notifier-*/terminal-notifier.app/Contents/MacOS/terminal-notifier"
        ), reverse=True)
        if candidates and candidates[0].is_file():
            return str(candidates[0])
    except (importlib.metadata.PackageNotFoundError, OSError):
        pass
    return None


def _notification_media_path(actual_filename: str, files: list[Path],
                             task: dict | None = None) -> str | None:
    """选出通知应定位的唯一安全主媒体，绝不误选副文件。"""
    try:
        root = task_download_root(task or {})
    except UnsafeDownloadPathError:
        return None
    candidates: list[Path] = []
    if actual_filename:
        candidates.append(Path(actual_filename))
    candidates.extend(Path(path) for path in files)

    media: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            path = resolve_download_path(candidate, root=root)
        except UnsafeDownloadPathError:
            continue
        if (path not in seen and path.is_file()
                and path.suffix.lower() in MEDIA_EXTS):
            seen.add(path)
            media.append(path)
    return str(media[0]) if len(media) == 1 else None


def _finder_click_action(file_path: str | None) -> str:
    """构造通知点击命令：Finder 选中文件，文件失效时打开可靠的父目录。"""
    try:
        download_dir = Path(config.DOWNLOAD_DIR).expanduser().resolve(strict=False)
    except OSError:
        download_dir = Path(config.DOWNLOAD_DIR).expanduser().absolute()

    target = None
    if file_path:
        try:
            target = resolve_download_path(file_path)
        except UnsafeDownloadPathError:
            log.warning("通知文件路径越出下载目录，降级为打开下载目录: %s", file_path)
    fallback = target.parent if target and target.parent.is_dir() else download_dir
    quoted_fallback = shlex.quote(str(fallback))
    if target is None:
        return f"/usr/bin/open {quoted_fallback}"

    # terminal-notifier 的 -execute 明确定义为 shell command；每个来自标题/配置的
    # 路径都必须逐项 quote，不能把原始文件名拼进命令。点击可能晚于文件移动，
    # 所以在执行时重新判断，并在 open -R 失败时再次降级到目录。
    quoted_target = shlex.quote(str(target))
    return (
        f"if [ -f {quoted_target} ]; then "
        f"/usr/bin/open -R {quoted_target} || /usr/bin/open {quoted_fallback}; "
        f"else /usr/bin/open {quoted_fallback}; fi"
    )


def _desktop_notifier():
    """平台无关的桌面通知入口(desktop.notify);找不到返回 None。

    打包态的入口脚本是 desktop.py,它以 ``__main__`` 身份执行;此时再
    ``import desktop`` 会得到另一份模块,里面没有 main() 登记过的托盘
    图标。因此与 ``_ffmpeg_detector`` 一样先看 ``__main__``,源码/测试态
    再走 ``import desktop``。
    """
    candidate = getattr(sys.modules.get("__main__"), "notify", None)
    if callable(candidate):
        return candidate
    try:
        import desktop

        candidate = getattr(desktop, "notify", None)
    except Exception as exc:  # noqa: BLE001 - 通知能力缺失不该让下载崩掉
        log.debug("拿不到桌面通知入口:%s", exc)
        return None
    return candidate if callable(candidate) else None


def _notify_done(task_id: str, title: str, file_path: str | None) -> None:
    """发送下载完成通知;任何失败都不得影响下载状态。

    macOS 走 terminal-notifier(pync 发行包,支持点击在 Finder 中显示);
    其余平台复用桌面壳的常驻托盘(Windows 上 pystray 的 notify 映射到
    Shell_NotifyIcon 的气泡/通知)。没有可用通道时安静跳过——通知是下载
    完成后的附加能力,绝不能影响任务终态或 worker 线程。
    """
    if not config.NOTIFY:
        return
    if sys.platform == "darwin":
        _notify_done_macos(task_id, title, file_path)
        return
    _notify_done_desktop(task_id, title)


def _notify_done_macos(task_id: str, title: str, file_path: str | None) -> None:
    """发送可点击的 macOS 完成通知；任何失败都不得影响下载状态。"""
    try:
        notifier = _terminal_notifier_path()
        if not notifier:
            log.warning(
                "未找到 terminal-notifier，跳过下载完成通知；请重新运行启动脚本安装依赖"
            )
            return

        safe_title = _safe_notification_title(title)
        argv = [
            notifier,
            "-title", NOTIFICATION_TITLE,
            "-subtitle", "点击在 Finder 中显示",
            "-message", f"《{safe_title}》下载完成",
            "-group", f"bilibili-download-{task_id}",
            "-execute", _finder_click_action(file_path),
        ]
        result = subprocess.run(
            argv,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            detail = (result.stderr or "").strip()
            log.warning(
                "发送下载完成通知失败 task_id=%s returncode=%s%s",
                task_id,
                result.returncode,
                f": {detail}" if detail else "",
            )
    except Exception as exc:
        # 通知是下载完成后的附加能力；二进制发现、命令构造或执行失败时只记日志。
        log.warning("发送下载完成通知失败 task_id=%s: %s", task_id, exc)


def _notify_done_desktop(task_id: str, title: str) -> None:
    """非 macOS:用桌面壳的托盘图标发系统通知(Windows 气泡/通知)。"""
    try:
        notifier = _desktop_notifier()
        if notifier is None:
            log.debug("当前平台没有可用的桌面通知入口 task_id=%s", task_id)
            return
        message = f"《{_safe_notification_title(title)}》下载完成"
        delivered = notifier(NOTIFICATION_TITLE, message)
        if delivered is False:
            # 没有托盘 / 后端不支持(如 Linux xorg):这是能力缺失,不是错误。
            log.debug("桌面通知未送达(托盘不可用或不支持) task_id=%s", task_id)
    except Exception as exc:  # noqa: BLE001 - 通知失败只记日志
        log.warning("发送下载完成通知失败 task_id=%s: %s", task_id, exc)


def _pp_hook(task_id: str):
    def hook(d):
        if d.get("status") != "finished":
            return
        fp = (d.get("info_dict") or {}).get("filepath") or ""
        try:
            task = get_task(task_id) or {}
            root = task_download_root(task)
            safe = resolve_download_path(fp, root=root)
        except UnsafeDownloadPathError:
            if fp:
                log.error("拒绝越界 postprocessor 路径 task_id=%s path=%s", task_id, fp)
            return
        if safe.suffix.lower() in MEDIA_EXTS:
            with _final_paths_lock:
                _final_paths[task_id] = str(safe)
    return hook


def _progress_hook(task_id: str, expected_streams: int = 1, *,
                   disk_guard: bool = False):
    """聚合多流进度:任务进度 = 各流已下载字节总和 / 各流总字节总和。

    DASH 组合轨(如 1080P = 纯视频流 + 独立音轨)按流依次下载。旧实现直接
    取「最近一次回调」的流内百分比:视频流下完 100% 后音轨从 0% 重新爬,
    页面进度条 100%→0%→100% 回跳,状态还闪一次「合并中」再回「下载中」。
    这里按 format_id 分别记账,完成的流按满额计入,进度全程单调。

    ``expected_streams`` 是 format 串里的流数(``a+b`` → 2);全部流 finished
    才进入 merging。回调缺 format_id 时退化为单桶记账(等价旧行为)。

    两条硬约束(否则「单调」只是名义上的):
    1. 全部流完成前进度封顶 99%。第一条流下完时它独自占满分母会先到
       100%,第二条流一出现分母变大就掉回 80% 之类的值;
    2. 进度取历史最大值。回调乱序、分母变化都不得让已显示的进度回退。

    ``disk_guard``(PROD-12):为真时在下载态按 ``DISK_CHECK_INTERVAL_SECONDS``
    节流探测剩余空间,低于 ``DISK_MIN_FREE_BYTES`` 抛 ``DiskSpaceAborted``
    立即中止本条下载。只有真实下载(``_base_opts``)开启;直接构造 hook 的
    单元测试默认关闭,避免把磁盘状态带进进度断言。
    """
    state = {"bucket": None, "streams": {}, "finished": 0, "last_disk_check": 0.0}

    def reset():
        """丢弃上一次尝试的记账。

        ``_base_opts`` 在重试循环之外构建,同一个 hook 闭包会跨 attempt 复用。
        不重置的话,上一次尝试残留的 ``finished`` 计数会让重试的第一个 finished
        回调立刻满足「全部流完成」——进度跳到 100%、状态误报 merging,而音轨
        其实还没下;残留的流字节也会让重试首帧算出接近 100% 的进度。

        任务上的 progress 一并清零:进度取历史最大值(只增不减),留着上一次
        的 100 会把重试期间的任何真实进度都压成 99。
        """
        state["bucket"] = None
        state["streams"].clear()
        state["finished"] = 0
        state["last_disk_check"] = 0.0
        with _tasks_lock:
            task = _tasks.get(task_id)
            if task is not None:
                task["progress"] = 0

    def _stream_key(d: dict) -> str:
        return str((d.get("info_dict") or {}).get("format_id") or "?")

    def hook(d):
        persist = False
        check_disk = False
        with _tasks_lock:
            t = _tasks.get(task_id)
            # 取消或任务记录已删:抛异常让 yt-dlp 立即中止,
            # 否则下载会完整跑完才被标记(浪费带宽/磁盘)。
            if not t or t.get("cancel"):
                raise yt_dlp.utils.DownloadCancelled("任务已取消")
            status = d.get("status")
            if status == "downloading":
                # 进入下载态(yt-dlp hook 第一次回调就把 queued→downloading)
                t["status"] = "downloading"
                # yt-dlp 这些字段可能为 None,统一兜底为 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                streams = dict(state["streams"])
                streams[_stream_key(d)] = (int(downloaded), int(total))
                state["streams"] = streams
                total_sum = sum(size for _dl, size in streams.values())
                downloaded_sum = sum(dl for dl, _size in streams.values())
                pct = (downloaded_sum / total_sum * 100) if total_sum else 0.0
                expected = max(1, int(expected_streams or 1))
                if state["finished"] < expected:
                    # 还有流没完成:不许显示 100%,否则进度条会先满格再掉回
                    pct = min(pct, 99.0)
                pct = max(float(t.get("progress") or 0), pct)  # 只增不减
                # downloading 是高频更新,节流:每进入一个新的 5% 桶才落一次盘
                t["progress"] = round(pct, 1)
                speed = d.get("speed") or 0
                # yt-dlp 偶发 NaN speed(上游除零):NaN or 0 仍为 NaN,会经
                # write_json(allow_nan=False) 让每次落盘失败,且 /api/tasks
                # 响应体含非法 JSON 挂掉前端——这里显式拦掉非有限数。
                t["speed"] = round(speed / 1024, 1) if math.isfinite(speed) else 0.0  # KB/s
                t["eta"] = d.get("eta") or 0
                bucket = int(t["progress"]) // 5
                if bucket != state["bucket"]:
                    state["bucket"] = bucket
                    persist = True
                if disk_guard:
                    # 只置标志、不在锁内探测:statvfs 慢 IO 不能拖住任务表。
                    now = time.monotonic()
                    if (now - state["last_disk_check"]
                            >= DISK_CHECK_INTERVAL_SECONDS):
                        state["last_disk_check"] = now
                        check_disk = True
            elif status == "finished":
                state["finished"] += 1
                # 该流完成:按当前已知量满额计入聚合,其余流继续推进。
                key = _stream_key(d)
                last = state["streams"].get(key)
                if last is not None:
                    state["streams"][key] = (last[1] or last[0],) * 2
                if state["finished"] >= max(1, int(expected_streams or 1)):
                    t["progress"] = 100
                    t["status"] = "merging"  # yt-dlp 合并阶段
                    # 权威 title 缺失(批量未透传且预解析没拿到)时,
                    # 用 yt-dlp 最终解析结果兜底一次(A.1 例外分支)
                    if not t.get("title") or t["title"] == "(解析中)":
                        ft = ((d.get("info_dict") or {}).get("title") or "").strip()
                        if ft:
                            t["title"] = ft
                    persist = True
                # 单条流完成不落 merging/100%:聚合进度仍由剩余流推进。
            elif status == "error":
                # 不在这里落终态 failed:这条只是 yt-dlp 单次回调层面的报错,
                # 重试循环下一轮会改回 retrying;提前写终态会把「之后用户点取消」
                # 挡在门外(_finalize_cancelled 只改非终态)。错误细节留给
                # _run_download 的重试耗尽/取消收尾路径统一提交。
                t["error"] = "下载出错"
                persist = True
        if persist:
            # 高频进度失败只标记健康，不把异常抛回 yt-dlp 下载线程。
            _persist_task_state([task_id], "下载进度")
        if check_disk:
            # 慢 IO 放在锁外;低于阈值抛 DiskSpaceAborted,由 _run_download
            # 落 failed 且不重试(重试只会再撞同一块盘)。
            _abort_when_disk_low(task_id)
    hook.reset = reset
    return hook


def _finalize_cancelled(task_id: str) -> None:
    """把未终结任务落为 cancelled；持久化失败会显式标记健康状态。"""
    changed = False
    with _tasks_lock:
        task = _tasks.get(task_id)
        if task and task["status"] not in TERMINAL:
            task["status"] = "cancelled"
            changed = True
    if changed:
        _persist_task_state([task_id], "取消终态")


# ---------- 下载失败的可观测性(TECH-09) ----------

# 失败原因里可能混着带签名的直链、CDN 参数、账号 cookie。日志只留短原因:
# 直链整段替换,签名参数值截断,其余长文本按长度截断。
_MAX_LOGGED_REASON = 160
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
# 常见的凭据/签名参数名。匹配要求左侧是词边界,避免 "design=" 这类普通词
# 被误判成 "sign="。
_SECRET_PARAM_RE = re.compile(
    r"(?i)(?<![\w.-])("
    r"sign|signature|token|access_key|accesskey|auth|authorization|cookie|"
    r"session|sessdata|csrf|bili_jct|key|policy|wssig|wstime|wssecret"
    r")\s*[=:]\s*(\S+)")


def _redact_reason(text: str) -> str:
    """把失败原因压成一条短且脱敏的日志片段。

    直链整体替换为 ``<url>``——B 站的播放地址带签名参数,写进日志等于泄露
    可直接下载的地址;凭据/签名参数的值截断成前 8 位 + 省略号;其余长文本
    按长度截断。
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    raw = _URL_RE.sub("<url>", raw)
    raw = _SECRET_PARAM_RE.sub(
        lambda m: f"{m.group(1)}={m.group(2)[:8]}…", raw)
    if len(raw) > _MAX_LOGGED_REASON:
        raw = raw[:_MAX_LOGGED_REASON] + "…"
    return raw


# ---------- ffmpeg 依赖:检测与可见失败(TECH-01) ----------

# 缺 ffmpeg 时用户看到的是 yt-dlp 的英文原文
# ("ffmpeg not found. Please install or provide the path using
# --ffmpeg-location")——而 --ffmpeg-location 是 GUI 用户用不了的参数。
# 这里给一条稳定的中文文案,三段式:发生了什么 / 影响 / 怎么办。
FFMPEG_MISSING_MESSAGE = (
    "系统缺少 ffmpeg,无法合并音视频。"
    "需要合并的清晰度档位(绝大多数视频档位)会下载失败,"
    "已经下载好的单文件不受影响。"
    "请安装 ffmpeg 并确认它能在 PATH 里被找到"
    "(macOS 用 brew install ffmpeg,Windows 用 winget install ffmpeg),"
    "或改用不需要合并的档位(纯音频)。"
)

# yt-dlp 缺 ffmpeg 时抛的异常原文。用于把英文原文映射成上面那条中文。
_FFMPEG_NOT_FOUND_MARKERS = (
    "ffmpeg not found",
    "ffprobe and ffmpeg not found",
)


def _needs_ffmpeg(fmt_str: str) -> bool:
    """这个格式选择串要不要用 ffmpeg 合并。

    yt-dlp 的 format 串里,``+`` 表示「把多个流合并成一个文件」,那是
    DASH 音视频分离的 B 站视频的标准形态——几乎所有视频档位都要合并。
    ``best`` 也可能解析成 bestvideo+bestaudio,同样要合并。

    纯单体格式(纯音频、单文件视频)不需要 ffmpeg:yt-dlp 只是把流存成
    一个文件,不做任何后处理。这种情况下缺 ffmpeg 不该把任务判死。
    """
    if not fmt_str:
        return False
    if "+" in fmt_str:
        return True
    return fmt_str == "best"


def _is_ffmpeg_missing_error(exc: BaseException) -> bool:
    """这个异常是不是「缺 ffmpeg」导致的。

    yt-dlp 有两处会这么说:后处理器找不到 ffmpeg,以及找不到 ffprobe 且
    ffmpeg。按消息匹配而不是按异常类型——两个异常类型都是通用的
    PostProcessingError,类型上区分不出来。
    """
    message = str(exc or "").lower()
    return any(marker in message for marker in _FFMPEG_NOT_FOUND_MARKERS)


def ffmpeg_location() -> str | None:
    """打包形态下内置 ffmpeg 所在目录;源码形态返回 None。

    打包态的 ffmpeg 落在 ``bundle_root()/bin``(desktop.prepare_environment
    会把该目录补进 PATH)。显式把它交给 yt-dlp 的 ``ffmpeg_location`` 更
    稳:yt-dlp 自己也接受 PATH 上的 ffmpeg,但那个目录不一定在 PATH 里
    (GUI 启动的 .app 拿不到用户 shell 的 PATH)。

    源码形态没有该目录,返回 None——**不要**传一个不存在的路径:yt-dlp 见到
    不存在的 ffmpeg_location 会直接放弃找 ffmpeg,反而把「PATH 上有
    ffmpeg」的源码形态也弄坏。
    """
    try:
        import runtime_paths

        bundled = runtime_paths.bundled_bin_dir()
    except Exception as exc:  # noqa: BLE001 - 推不出目录就当作没有内置
        log.debug("推算内置 ffmpeg 目录失败:%s", exc)
        return None
    if not bundled:
        return None
    return str(bundled)


def ffmpeg_status(refresh: bool = False) -> dict:
    """ffmpeg 的可用性与版本:``{ok, version}``。

    **这是全仓唯一的判定口径**:``/api/app/info`` 与 ``/api/health`` 返回的
    ``ffmpeg`` 字段、以及下载前置检查,都走这一个函数——否则会出现
    「界面说有 ffmpeg、下载却失败」或反过来的裂缝。

    结果里**不含可执行文件路径**:那是本机信息,不该从接口出去。
    检测逻辑本身在 desktop.py(那里管着 bundle 内置可执行目录),
    本模块只借用它。
    """
    detector = _ffmpeg_detector()
    if detector is None:
        # 拿不到检测能力时不能假设「有」——宁可让合并失败得早,
        # 也不让用户跑完整个下载才发现合并不了。
        return {"ok": False, "version": ""}
    try:
        result = detector(refresh=refresh)
    except Exception as exc:  # noqa: BLE001 - 检测失败不该让下载崩掉
        log.warning("检测 ffmpeg 失败:%s", exc)
        return {"ok": False, "version": ""}
    if not isinstance(result, dict):
        return {"ok": False, "version": ""}
    return {"ok": bool(result.get("ok")),
            "version": str(result.get("version") or "")}


def ffmpeg_available() -> bool:
    """当前环境能不能用 ffmpeg(口径同 ``ffmpeg_status``)。"""
    return bool(ffmpeg_status().get("ok"))


def _ffmpeg_detector():
    """找到 ffmpeg 检测函数(桌面壳提供),找不到返回 None。

    与 app.py 的 ``_ffmpeg_detector`` 同一套查找顺序:
      - ``__main__``:打包形态下入口脚本以 ``__main__`` 的身份执行,
        ``desktop`` 不会注册进 sys.modules,只能从这儿取;
      - ``import desktop``:源码形态(以及测试)走这条。
    """
    detector = getattr(sys.modules.get("__main__"), "detect_ffmpeg", None)
    if detector is not None:
        return detector
    try:
        import desktop

        return getattr(desktop, "detect_ffmpeg", None)
    except Exception as exc:  # noqa: BLE001 - 探测能力缺失不该让下载崩掉
        log.debug("拿不到 ffmpeg 检测函数:%s", exc)
        return None


# 网络类失败的重试退避(秒)。yt-dlp 把 DNS 解析失败、连接/读超时、SSL EOF
# 等网络错误统一包在 DownloadError 里,只靠异常类型分不出来,只能按原文判定。
# 2026-12-10 事故:CDN 读超时后 4 秒、6 秒内连着重试,恰好撞上 DNS 解析失败
# 窗口,10 秒内 3 连败判死;十几秒后网络恢复,只能等下一轮追更才重新入队。
NETWORK_RETRY_DELAYS = (30, 60)


def _is_network_error(exc: BaseException) -> bool:
    """下载失败是否属于网络层瞬时故障(DNS/超时/断连/SSL 握手中断)。

    yt-dlp 把这些错误包成 DownloadError,异常类型上分不出来,按原文关键词
    判定。命中则走 NETWORK_RETRY_DELAYS 的长退避,否则保持普通退避。
    """
    text = str(exc)
    return any(mark in text for mark in (
        "Failed to resolve", "nodename nor servname",
        "Temporary failure in name resolution",
        "Read timed out", "Connect timed out", "Connection refused",
        "Connection reset", "Connection aborted",
        "UNEXPECTED_EOF_WHILE_READING",
        "Network is unreachable", "No route to host",
        "10060", "10054",
    ))


def _log_attempt_failure(task_id: str, attempt: int, exc: BaseException) -> None:
    """每次失败尝试写一条 WARNING(第几次、异常类型、脱敏短原因)。"""
    log.warning("下载失败(第 %d 次尝试) task_id=%s 错误类型=%s 原因=%s",
                attempt, task_id, type(exc).__name__, _redact_reason(str(exc)))


def _log_attempts_exhausted(task_id: str, attempts: int,
                            exc: BaseException | None) -> None:
    """重试耗尽写一条 ERROR,并把最终原因落到任务上。"""
    reason = _redact_reason(str(exc)) if exc is not None else "未知错误"
    log.error("下载重试耗尽 task_id=%s 共尝试 %d 次 错误类型=%s 原因=%s",
              task_id, attempts,
              type(exc).__name__ if exc is not None else "None", reason)


def _mark_download_failed(task_id: str, error: str) -> None:
    """把任务落为 failed(不覆盖已取消的任务)并持久化终态。"""
    changed = False
    with _tasks_lock:
        t = _tasks.get(task_id)
        if t and not t.get("cancel"):
            t["status"] = "failed"
            t["error"] = error
            t["finished_at"] = int(time.time())
            changed = True
    if changed:
        _persist_task_state([task_id], "下载失败终态")


def _prepare_download_attempt(task_id: str, url: str,
                              base_opts: dict) -> tuple[str, dict | None]:
    """跑一次 yt-dlp 之前的准备与闸门。

    返回 ``(状态, opts)``，状态是：

    - ``"go"``：可以发起本次下载，``opts`` 是本次要用的参数；
    - ``"cancelled"``：任务已被用户取消，调用方应落 cancelled 终态并返回；
    - ``"gone"``：任务记录已被删除，调用方直接返回；
    - ``"auth_changed"``：认证上下文已变，调用方应落 failed 终态并返回。

    本函数只做「发起下载之前」的事：清掉上一次尝试捕获的路径、重置进度
    记账、经过媒体启动闸门、复查取消标志。yt-dlp 执行本身在调用方。
    """
    # 每次重试都重建 YoutubeDL 实例(避免内部状态污染)，并统一经过媒体启动闸门。
    with _final_paths_lock:
        _final_paths.pop(task_id, None)  # 上一次尝试捕获的路径作废
    # base_opts 在循环外构建,hook 闭包跨 attempt 复用:不清掉上一次尝试的
    # 流字节与 finished 计数,重试会误判「全部流已完成」而直接报 100%。
    for hook in base_opts.get("progress_hooks") or ():
        reset_hook = getattr(hook, "reset", None)
        if callable(reset_hook):
            reset_hook()
    with _tasks_lock:
        bound_task = dict(_tasks.get(task_id) or {})
    # 认证上下文在「排队 + 闸门等待」期间可能又变了:重试循环里的每一次
    # 尝试都要重新核对,否则第一轮用过时凭据、后面几轮用新凭据。
    if not _auth_context_still_valid(bound_task):
        return "auth_changed", None
    opts = _ydl_opts(base_opts)
    governor.wait("media", endpoint=url)
    # governor 等待可能很久(媒体间隔/冷却);期间用户可能已取消。
    # 不复查就继续创建 YoutubeDL 并发起请求,取消后仍有网络与落盘
    # 副作用,还要等 yt-dlp 抛 DownloadCancelled 才停(2026-11-23 审查)。
    with _tasks_lock:
        t = _tasks.get(task_id)
        cancelled = bool(t and t.get("cancel"))
    if not t:
        return "gone", None
    if cancelled:
        return "cancelled", None
    return "go", opts


def _collect_download_artifacts(task_id: str, url: str, page: int,
                                aligned_media) -> tuple[list[Path], bool, bool]:
    """下载成功后的产物收集:保存弹幕、刷新 manifest。

    返回 ``(文件列表, 产物是否可确认, 是否中止)``。产物不可确认时任务落
    failed(「下载命令成功，但无法确认安全落盘媒体」),而不是谎报 done。
    「中止」表示任务已被删除或已是 failed 终态——调用方直接返回,不再提交。
    """
    files: list[Path] = []
    # 弹幕会新增 sidecar；在同一任务产物锁内保存并再次刷新 manifest，
    # 终态提交因此包含最终文件集和最终 downloaded_bytes。
    with artifact_lifecycle(task_id):
        snapshot = get_task(task_id)
        if not snapshot or snapshot.get("status") == "failed":
            return files, False, True
        try:
            root = task_download_root(snapshot)
        except UnsafeDownloadPathError:
            root = None
        media = None
        if aligned_media and root is not None:
            try:
                media = resolve_download_path(
                    aligned_media, must_exist=True, root=root)
            except (UnsafeDownloadPathError, FileNotFoundError):
                media = None
        if media is None:
            media = manifest_media_path(snapshot)
        cancelled_before_sidecar = bool(snapshot.get("cancel"))
        if (not cancelled_before_sidecar and config.SAVE_DANMAKU
                and media is not None):
            try:
                extras.save_danmaku_for(url, media, page)
            except Exception:
                log.exception("弹幕保存失败 %s", url)
        if media is not None:
            files = refresh_task_manifest(task_id, media)
        else:
            latest = get_task(task_id)
            files = _task_files(latest) if latest else []

    latest_artifacts = get_task(task_id)
    manifest_required = bool(latest_artifacts and "manifest" in latest_artifacts)
    authoritative_media = (manifest_media_path(latest_artifacts)
                           if manifest_required else None)
    manifest_ok = not manifest_required or authoritative_media is not None
    return files, manifest_ok, False


def _commit_download_terminal(task_id: str, files: list[Path],
                              manifest_ok: bool) -> tuple[bool, str, str, dict | None]:
    """提交下载终态。返回 ``(是否 done, 标题, 实际文件名, 终态快照)``。"""
    downloaded_bytes = 0
    for path in files:
        try:
            downloaded_bytes += path.stat().st_size
        except OSError:
            continue

    done_ok = False
    done_title = ""
    actual_filename = ""
    terminal_snapshot = None
    with _tasks_lock:
        t = _tasks.get(task_id)
        if t and t["status"] != "failed":
            if t.get("cancel"):
                t["status"] = "cancelled"
                t["error"] = ""
            elif not manifest_ok:
                t["status"] = "failed"
                t["error"] = "下载命令成功，但无法确认安全落盘媒体"
            else:
                t["status"] = "done"
                t["error"] = ""
            t["finished_at"] = int(time.time())
            t["downloaded_bytes"] = downloaded_bytes
            # done 必然全部流已落盘:进度回写 100。此前 "best" 被 yt-dlp
            # 解析成单流时 finished(1) < expected(2),进度被聚合逻辑
            # 封顶 99 且终态不回写,done 卡永远停在 99.x%(2026-11-22 体检)。
            if t["status"] == "done":
                t["progress"] = 100
            done_ok = t["status"] == "done"
            done_title = str(t.get("title") or "视频")
            actual_filename = str(t.get("actual_filename") or "")
            terminal_snapshot = dict(t)
    if terminal_snapshot is not None:
        _persist_task_state([task_id], "下载终态与产物清单")
    return done_ok, done_title, actual_filename, terminal_snapshot


def _notify_download_done(task_id: str, done_title: str, actual_filename: str,
                           files: list[Path],
                           terminal_snapshot: dict | None) -> None:
    """下载完成通知。通知失败与任务状态隔离,只记日志。"""
    media_path = None
    try:
        media_path = _notification_media_path(
            actual_filename, files, terminal_snapshot)
    except Exception:
        log.exception("通知媒体路径解析失败 task_id=%s", task_id)
    if config.NOTIFY:
        try:
            _notify_done(task_id, done_title, media_path)
        except Exception:
            log.exception("下载完成通知失败 task_id=%s", task_id)
    log.info("任务完成 %s 《%s》", task_id, done_title)


AUTH_CONTEXT_CHANGED_MESSAGE = "登录状态已变化，请重新下载"


def _auth_context_still_valid(task: dict) -> bool:
    """任务绑定的认证上下文是否仍然有效。

    任务记录里存的是**创建时**的身份标记键（只存键，不存凭据）。执行时
    比对当前上下文：

    - 任务**没有**这个字段（旧任务 / 手工构造的任务）→ 视为有效。
      「上下文未知」不能当成「上下文已变」：那会让所有历史任务在下一次
      升级后集体失败（旧任务必须继续能下载）。
    - 任务有键但当前上下文取不到 → 视为有效（读状态失败不等于账号变了；
      宁可放行也不要因为一次状态读取抖动就判死）。
    - 两边都有键且不一致 → 账号已切换，任务失效。
    """
    bound = str((task or {}).get("auth_context_key") or "")
    if not bound:
        return True
    current = _current_auth_context_key()
    if not current:
        return True
    return bound == current


def _run_download(task_id: str, url: str, label: str, formats: list[dict], page: int) -> None:
    # 队列中等待时任务可能已被取消或删除；先检查，避免仍发解析请求。
    with _tasks_lock:
        initial = _tasks.get(task_id)
        cancelled = bool(initial and initial.get("cancel"))
        already_terminal = bool(initial and initial.get("status") in TERMINAL)
    if not initial or already_terminal:
        return
    if cancelled:
        _finalize_cancelled(task_id)
        return

    # 认证上下文校验(INV-AUTH-02):排队期间切了账号就不能再拿新账号的
    # 凭据去跑这条旧任务。校验放在解析之前——解析本身就要用凭据发请求。
    with _tasks_lock:
        bound_task = dict(_tasks.get(task_id) or initial)
    if not _auth_context_still_valid(bound_task):
        log.error("认证上下文已变化,任务终止 task_id=%s", task_id)
        _mark_download_failed(task_id, AUTH_CONTEXT_CHANGED_MESSAGE)
        return

    # formats 为空时(批量任务未预解析),自己解析补上
    if not formats:
        try:
            summary = parse_part(url, page) if page > 1 else parse_video(url)
            if not summary.get("formats"):
                summary = parse_part(url, 1)
            formats = summary["formats"]
            with _tasks_lock:
                t = _tasks.get(task_id)
                if t:
                    # 入队即锚定(A.1):title 只在缺失/占位时补,绝不二次覆盖,
                    # 否则 UP 改标题会造成「页面 A、磁盘 B」漂移
                    if not t.get("title") or t["title"] == "(解析中)":
                        t["title"] = summary["title"]
                    # 封面/UP/时长补进任务,供「下载记录」页像观看历史一样渲染卡片
                    if not t.get("thumbnail"):
                        t["thumbnail"] = summary.get("thumbnail", "")
                    if not t.get("uploader"):
                        t["uploader"] = summary.get("uploader", "")
                    if not t.get("uploader_mid"):
                        t["uploader_mid"] = _to_mid(summary.get("uploader_mid"))
                    if not t.get("duration"):
                        t["duration"] = summary.get("duration") or 0
        except Exception as e:
            # 解析期间用户点了取消:终态必须是 cancelled。直接写 failed 的话,
            # 自动来源的失败重试(auto_refresh._retry_items 只认 failed /
            # interrupted)会把用户取消过的任务重新入队(2026-12-07 审查)。
            with _tasks_lock:
                t = _tasks.get(task_id)
                cancelled_in_parse = bool(t and t.get("cancel"))
            if cancelled_in_parse:
                _finalize_cancelled(task_id)
                return
            with _tasks_lock:
                t = _tasks.get(task_id)
                if t:
                    t["status"] = "failed"
                    t["error"] = str(e)
                    t["finished_at"] = int(time.time())
            _persist_task_state([task_id], "解析失败终态")
            return

    # 订阅档位是纯分辨率(1080/720/2K/2160P),先解析成实际标签(同高度默认
    # 最高帧率;没有所选档自动降档到以下最高),旧精确标签原样透传
    fmt_str = best_video_audio_choice(formats, resolve_quality_label(formats, label))
    base_opts = _base_opts(fmt_str, page, task_id)

    # 首次尝试前的 ffmpeg 前置检查(TECH-01)。
    #
    # 只在「需要合并」时才检查:纯单体格式(音频)不需要 ffmpeg,缺了也照样
    # 能下完,不该因此把任务判死。
    #
    # 缺 ffmpeg 是**确定性失败**:重试 3 次的结果完全一样,只会让用户多等
    # 二十几秒还看到同一条英文原文。所以这里直接落 failed 且不进重试循环。
    if _needs_ffmpeg(fmt_str) and not ffmpeg_available():
        log.error("缺少 ffmpeg,任务直接失败(不重试) task_id=%s 格式=%s",
                  task_id, fmt_str)
        _mark_download_failed(task_id, FFMPEG_MISSING_MESSAGE)
        return

    max_retries = 2  # 失败后最多重试 2 次,共尝试 3 次
    last_err = None
    attempts = 0
    for attempt in range(max_retries + 1):
        # 用户主动取消 → 立刻退出,不算失败也不重试
        # (注意:_persist/_finalize_cancelled 会抢 _tasks_lock,不能在锁内调用)
        with _tasks_lock:
            t = _tasks.get(task_id)
            cancelled = bool(t and t.get("cancel"))
        if not t:
            return
        if cancelled:
            _finalize_cancelled(task_id)
            return
        # 第二次起把进度回退一点,便于 UI 显示「正在重试」
        if attempt > 0:
            # 普通失败保持 4 秒/6 秒递增退避;网络类失败走长退避(见 NETWORK_RETRY_DELAYS)。
            delay = 2 + attempt * 2
            if last_err is not None and _is_network_error(last_err):
                delay = NETWORK_RETRY_DELAYS[min(attempt - 1, len(NETWORK_RETRY_DELAYS) - 1)]
            with _tasks_lock:
                t = _tasks.get(task_id)
                if t:
                    t["status"] = "retrying"
                    t["error"] = f"第 {attempt} 次重试(等待 {delay} 秒)..."
                    t["progress"] = 0
            _persist_task_state([task_id], "重试状态")
            time.sleep(delay)  # 普通失败 4s/6s;网络类失败 30s/60s)
            # 退避后再次检查取消(用户在 sleep 期间点了取消)
            with _tasks_lock:
                t = _tasks.get(task_id)
                cancelled = bool(t and t.get("cancel"))
            if not t:
                return
            if cancelled:
                _finalize_cancelled(task_id)
                return

        attempts = attempt + 1
        # 准备段(清路径 / 重置进度 / 媒体闸门 / 复查取消)也在重试范围内:
        # 闸门抛出的风控异常同样是「这次尝试没成」。
        try:
            state, opts = _prepare_download_attempt(task_id, url, base_opts)
        except UpstreamRateLimitError as e:
            # 账号冷却期间快速失败，不能用重试循环继续制造请求。
            _log_attempt_failure(task_id, attempts, e)
            last_err = e
            break
        except Exception as e:
            _log_attempt_failure(task_id, attempts, e)
            last_err = e
            continue
        if state == "gone":
            return
        if state == "cancelled":
            _finalize_cancelled(task_id)
            return
        if state == "auth_changed":
            # 认证上下文变了:确定性失败,不重试(重试只会用新账号的凭据
            # 把旧任务重下一次,正是 INV-AUTH-02 要防的事)。
            log.error("认证上下文已变化,任务终止 task_id=%s", task_id)
            _mark_download_failed(task_id, AUTH_CONTEXT_CHANGED_MESSAGE)
            return

        # 只有 yt-dlp 执行段参与重试。成功后的收尾(改名对齐、弹幕、manifest
        # 刷新、终态提交)在重试 try 之外:收尾异常不是「下载失败」,重试只会
        # 把已经下好的文件重下一次,并把内部异常原文当错误文案(2026-11-30)。
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
        except DiskSpaceAborted as e:
            # 磁盘写满不是瞬时故障:重试只会再撞同一块盘。直接落 failed,
            # 文案是稳定的中文(MB 取整),不再进重试循环。
            log.error("磁盘空间不足,任务失败(不重试) task_id=%s 剩余=%d 字节",
                      task_id, e.free_bytes)
            _mark_download_failed(task_id, str(e))
            return
        except UpstreamRateLimitError as e:
            # 账号冷却期间快速失败，不能用重试循环继续制造请求。
            _log_attempt_failure(task_id, attempts, e)
            last_err = e
            break
        except Exception as e:
            _log_attempt_failure(task_id, attempts, e)
            wrapped_disk_abort = _find_disk_abort(e)
            if wrapped_disk_abort is not None:
                # 上游把磁盘不足包了一层:仍是确定性失败,不重试。
                log.error("磁盘空间不足,任务失败(不重试) task_id=%s 剩余=%d 字节",
                          task_id, wrapped_disk_abort.free_bytes)
                _mark_download_failed(task_id, str(wrapped_disk_abort))
                return
            # 缺 ffmpeg:确定性失败,不重试(重试的结果完全一样),并且把
            # yt-dlp 的英文原文换成稳定的中文文案(TECH-01)。
            if _is_ffmpeg_missing_error(e):
                log.error("yt-dlp 报告缺少 ffmpeg,任务直接失败(不重试) task_id=%s",
                          task_id)
                _mark_download_failed(task_id, FFMPEG_MISSING_MESSAGE)
                return
            last_err = e
            # 取消标志置位 → 不再重试(锁内只读标志,收尾放锁外,避免重入死锁)
            with _tasks_lock:
                t = _tasks.get(task_id)
                cancelled = bool(t and t.get("cancel"))
            if cancelled:
                _finalize_cancelled(task_id)
                return
            continue

        # ---- 下载成功:以下收尾不再重试 ----
        try:
            # 先对齐主媒体。align 会安全刷新一次 manifest。
            aligned_media = _align_task_file(task_id)
            files, manifest_ok, aborted = _collect_download_artifacts(
                task_id, url, page, aligned_media)
            if aborted:
                return
            (done_ok, done_title, actual_filename,
             terminal_snapshot) = _commit_download_terminal(
                task_id, files, manifest_ok)
        except Exception as e:
            # 收尾异常不重试:文件已经下好,重试只会把同一份内容再下一遍。
            # 任务错误用稳定中文文案(内部异常原文只进日志)——旧实现把收尾
            # 异常当下载错误重试,顺带把内部异常原文当成了用户可见的错误。
            log.exception("下载收尾失败 task_id=%s 错误类型=%s 原因=%s",
                          task_id, type(e).__name__, _redact_reason(str(e)))
            _mark_download_failed(task_id, "下载完成后的产物处理失败")
            return

        # 通知不再创建产物，放在终态提交之后；失败与任务状态隔离。
        if done_ok:
            _notify_download_done(task_id, done_title, actual_filename,
                                  files, terminal_snapshot)
        return

    # 全部尝试失败
    _log_attempts_exhausted(task_id, attempts, last_err)
    _mark_download_failed(task_id, str(last_err) if last_err is not None else "未知错误")


def _current_auth_context_key() -> str:
    """当前认证上下文的**账号绑定键**（不含凭据）。

    任务记录用它绑定「创建时的账号」。只存来源、账号指纹哈希与生命期，
    **不含代际**；绝不存 SESSDATA / bili_jct / Cookie 内容
    （INV-AUTH-04）；键可以安全落进 tasks.json。

    用「账号绑定键」而不是「含代际的身份键」：代际在**同一账号重新登录**
    时也会推进,拿它绑定任务会让排队中的任务因为「代际变了」集体失败——
    而账号根本没变。用 (source, fingerprint, incarnation) 才是「账号归属」
    的正确口径(见 bilibili_auth.context_account_key 的说明)。

    取不到上下文（读状态失败）时返回空串——空串表示「上下文未知」，
    执行时不据此判失败（见 _auth_context_still_valid）。
    """
    try:
        context = bilibili_auth.get_auth_context()
    except Exception:
        return ""
    return bilibili_auth.context_account_key(context)


def _new_task(url: str, label: str, page: int, *, title: str,
              thumbnail: str = "", uploader: str = "", uploader_mid=0,
              duration=0, bvid: str = "", source: str = "",
              auto_attempt=0, auth_context_key: str = "") -> dict:
    """构造尚未可见的 queued 任务；可见性由 create_tasks_if_absent 提交。"""
    task = {
        "task_id": uuid.uuid4().hex,
        "schema_version": TASK_SCHEMA_VERSION,
        "artifact_set_id": new_artifact_set_id(),
        "artifact_root": str(Path(config.DOWNLOAD_DIR).expanduser().resolve(strict=False)),
        "manifest": {"version": MANIFEST_VERSION, "artifacts": []},
        "durable": True,
        "status": "queued",
        "progress": 0, "speed": 0, "eta": 0,
        "title": title, "url": url, "label": label,
        "thumbnail": thumbnail,
        "uploader": uploader,
        "uploader_mid": _to_mid(uploader_mid),
        "duration": duration or 0,
        "created_at": int(time.time()),
        "page": page, "error": "", "cancel": False,
    }
    if bvid:
        task["bvid"] = str(bvid)
    if source:
        task["source"] = str(source)
        if source == "auto_refresh":
            task["auto_attempt"] = max(0, _to_mid(auto_attempt))
    # 绑定创建时的认证上下文(只存键,不存凭据):排队期间切了账号就不能
    # 再用新账号的凭据去执行这条旧任务(INV-AUTH-02)。
    if auth_context_key:
        task["auth_context_key"] = str(auth_context_key)
    return task


def start_download(url: str, label: str, page: int = 1, uploader_mid: int = 0) -> str:
    """解析并可靠入队单个下载，返回 task_id。

    快速预查避免已知重复任务仍发解析请求；最终正确性由
    create_tasks_if_absent 的持久化锁内原子去重保证。任务只有在完整候选快照
    成功写盘后才进入内存和全局下载队列，因此磁盘写失败不会产生幽灵下载。

    解析走 parsing 的短期缓存(TECH-06):前端「解析 → 选清晰度 → 点下载」
    这条路上,/api/parse 刚解析过一次,这里再解析一遍就是白烧一次
    2.5s 的进程级 CPU。缓存未命中才真的提取。
    """
    existing = find_active_by_url(url, label, page)
    if existing:
        raise DuplicateActiveTask(existing)

    if page > 1:
        summary = parse_part(url, page)
    else:
        summary = parse_video(url)
        # parse_video 对多 P 不返回 formats,这里兜底拉第一 P
        if not summary.get("formats"):
            summary = parse_part(url, 1)

    task = _new_task(
        url, label, page,
        title=summary["title"],
        thumbnail=summary.get("thumbnail", ""),
        uploader=summary.get("uploader", ""),
        uploader_mid=uploader_mid or summary.get("uploader_mid"),
        duration=summary.get("duration"),
        auth_context_key=_current_auth_context_key(),
    )
    with _runtime_jobs_lock:
        created, duplicates = create_tasks_if_absent([task])
        if not created:
            raise DuplicateActiveTask(duplicates[task["task_id"]])

        task_id = created[0]["task_id"]
        try:
            _enqueue_downloads([
                (task_id, url, label, summary.get("formats") or [], page),
            ])
        except Exception as e:
            _mark_tasks_failed([task_id], f"下载入队失败: {e}")
            raise
    return task_id


def start_batch(items: list[dict], label: str, max_concurrent: int = None) -> list[str]:
    """原子创建并入队批量下载，返回本次真正创建的 task_id 列表。

    ``max_concurrent`` 为兼容自动追更和旧调用保留；实际并发统一由运行时
    ``config.MAX_CONCURRENT`` 的全局 gate 控制，避免不同批次各自放大并发。
    """
    candidates: list[dict] = []
    # 整批绑定同一个创建时的认证上下文(只存键,不存凭据)。
    auth_key = _current_auth_context_key()
    for item in items:
        url = str(item.get("url") or "")
        if not url:
            continue
        try:
            page = int(item.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        candidates.append(_new_task(
            url, label, page,
            title=item.get("title", "") or "(解析中)",
            thumbnail=item.get("thumbnail", ""),
            uploader=item.get("uploader", ""),
            uploader_mid=item.get("uploader_mid"),
            duration=item.get("duration"),
            bvid=item.get("bvid", ""),
            source=item.get("source", ""),
            auto_attempt=item.get("auto_attempt", 0),
            auth_context_key=auth_key,
        ))

    with _runtime_jobs_lock:
        created, _duplicates = create_tasks_if_absent(candidates)
        jobs = [
            (task["task_id"], task["url"], task["label"], [], task["page"])
            for task in created
        ]
        task_ids = [task["task_id"] for task in created]
        try:
            _enqueue_downloads(jobs)
        except Exception as e:
            _mark_tasks_failed(task_ids, f"下载入队失败: {e}")
            raise
    return task_ids


def cancel_download(task_id: str) -> bool:
    """durable-before-publish 地取消；写失败时 worker 绝不会看到取消标志。"""
    return request_task_cancellation(task_id)


def _quiesce_task_ids(task_ids: list[str], *, cancel_active: bool,
                        timeout: float | None = None) -> list[str]:
    """取得可安全交给存储层删除的任务；等待期间绝不持 registry/store 锁。"""
    ready: list[str] = []
    waiting: list[tuple[str, _RuntimeJob]] = []

    for task_id in dict.fromkeys(str(value) for value in task_ids):
        # 发布任务与注册 runtime 由同一 RLock 包围；这里拿到的是一致观察点。
        with _runtime_jobs_lock:
            runtime = _runtime_jobs.get(task_id)
            snapshot = get_task(task_id)
        if not snapshot:
            continue

        active = snapshot.get("status") in ACTIVE
        # 「无句柄的活跃任务」必须先拒绝再取消:取消意图一旦落盘,任务定格在
        # cancelling 且无 worker 观察,又因 ∈ ACTIVE 被所有删除/清理路径排除,
        # 只能等重启才能清(2026-11-22 体检实锤)。先判定句柄,不可删除就不写
        # 取消意图,记录保持原状。
        if active and cancel_active and runtime is None:
            log.error("活动任务没有 runtime 句柄，拒绝删除(不写取消意图) task_id=%s",
                      task_id)
            continue
        if active and cancel_active:
            # 返回前已确持久化；worker 即使在此间终结，下面仍持有其句柄并等待。
            cancel_download(task_id)
        elif active:
            continue

        if runtime is not None:
            if runtime.started.is_set():
                waiting.append((task_id, runtime))
                continue
            # 从未开始执行的排队作业：取消意图已持久化，同步落为 cancelled
            # 终态后即可安全删除记录。worker 之后取到该作业时，_run_download
            # 顶部的「任务缺失/已取消/已终结」检查会让它空跑返回，不碰任何
            # 文件；不再为它等 10 秒 quiesce——worker 全忙时那是永远等不到的。
            latest = get_task(task_id)
            if latest and latest.get("status") in ACTIVE:
                if not cancel_active:
                    log.error("未启动任务无法安全取消，拒绝删除 task_id=%s",
                              task_id)
                    continue
                _finalize_cancelled(task_id)
            ready.append(task_id)
        else:
            ready.append(task_id)

    wait_budget = DELETE_QUIESCE_TIMEOUT if timeout is None else max(0.0, float(timeout))
    for task_id, runtime in waiting:
        # 每个任务独立预算。此前共用一个 deadline:前一个耗尽 10s 之后
        # remaining=0,后续任务直接判超时 → 批量删除时只有第一个能等到静默,
        # 其余全部「保留任务和文件」,用户看着像点了删除没反应(2026-11-22 审查)。
        # 各任务并发跑,实际总等待接近单个任务而非累加。
        if not runtime.quiesced.wait(wait_budget):
            log.warning("等待下载线程静默超时，保留任务和文件 task_id=%s", task_id)
            continue
        latest = get_task(task_id)
        if latest and latest.get("status") not in ACTIVE:
            ready.append(task_id)
        else:
            log.error("worker 已静默但任务仍是活动态，保留记录 task_id=%s", task_id)
    return list(dict.fromkeys(ready))


def delete_tasks(task_ids: list, delete_file: bool, *, timeout: float = None) -> int:
    """同步持久化取消，等待所有关联 runtime 静默，再删除最新记录/manifest。"""
    wanted = list(dict.fromkeys(str(task_id) for task_id in task_ids))
    ready = _quiesce_task_ids(wanted, cancel_active=True, timeout=timeout)
    return _store_delete_tasks(ready, delete_file)


def delete_tasks_detailed(task_ids: list, delete_file: bool,
                          *, timeout: float = None) -> dict:
    """兼容删除编排之上追加部分成功与文件处理明细。"""
    wanted = list(dict.fromkeys(str(task_id) for task_id in task_ids))
    ready = _quiesce_task_ids(wanted, cancel_active=True, timeout=timeout)
    result = _store_delete_tasks_detailed(ready, delete_file)
    result["requested_count"] = len(wanted)
    result["retained_count"] = max(0, len(wanted) - int(result.get("count", 0)))
    result["partial"] = bool(
        result["retained_count"] or result.get("file_failed_count", 0))
    return result


def clear_tasks(delete_file: bool) -> int:
    """清除终态记录；终态若仍有 worker，也必须先越过 quiescence 屏障。"""
    candidates = [task["task_id"] for task in list_tasks()
                  if task.get("status") not in ACTIVE]
    ready = _quiesce_task_ids(candidates, cancel_active=False)
    latest_ready = [task_id for task_id in ready
                    if (get_task(task_id) or {}).get("status") not in ACTIVE]
    return _store_delete_tasks(latest_ready, delete_file)


def drain_for_shutdown(timeout: float | None = None) -> None:
    """应用退出前对仍活跃的任务做一轮有界 drain(2026-11-23 审查,遗留项 17)。

    桌面 quit_app 原先 server.shutdown() 后直接销毁窗口:运行中/排队任务既
    不写取消意图也不等 worker 静默,退出瞬间可能把网络写入/文件重命名拦腰
    截断,「取消中」也没机会落终态。这里复用删除路径的静默屏障
    _quiesce_task_ids:durable 取消意图 → 排队作业同步落 cancelled →
    按任务独立预算等静默。超时未静默的记日志放行——worker 是 daemon 线程
    随进程退场,遗留活跃态由启动恢复改标 interrupted,退出路径绝不能被
    无界等待卡住。
    """
    wait_budget = (SHUTDOWN_DRAIN_TIMEOUT if timeout is None
                   else max(0.0, float(timeout)))
    try:
        ids = [task["task_id"] for task in list_tasks()
               if task.get("status") in ACTIVE]
    except Exception:
        log.exception("退出 drain 收集活跃任务失败,直接放行退出")
        return
    if not ids:
        return
    try:
        ready = _quiesce_task_ids(ids, cancel_active=True, timeout=wait_budget)
    except Exception:
        log.exception("退出 drain 等待静默失败,直接放行退出")
        return
    retained = len(ids) - len(ready)
    if retained:
        log.warning("退出 drain:%d 个任务未在 %.1fs 内静默,随进程退出",
                    retained, wait_budget)
    else:
        log.info("退出 drain:%d 个活跃任务已全部静默", len(ids))


def clean_invalid_records() -> dict:
    """仅把“可检查且确认缺失”的 done 视为失效，并在 artifact lock 内复核。"""
    candidates: list[str] = []
    for task in list_tasks():
        if task.get("status") == "failed":
            candidates.append(task["task_id"])
        elif task.get("status") == "done":
            inspectable, files = _task_files_state(task)
            if inspectable and not files:
                candidates.append(task["task_id"])
    ready = _quiesce_task_ids(candidates, cancel_active=False)
    return _store_delete_invalid_tasks(ready)
