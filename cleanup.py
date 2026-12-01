"""残留文件扫描与清理(PROD-13)。

三类产品文件会永久残留:

1. ``<stem>.part`` / ``<stem>.part-Frag<N>`` —— yt-dlp 分块下载的中间态,
   下载被取消/断网/断电后留下;
2. ``<stem>.ytdl`` —— yt-dlp 的通用中间态;
3. ``<stem>.temp.<ext>`` —— 合并过程被打断留下的临时文件(TECH-09 已让它
   能被 ``_is_partial_temp_name`` 识别)。

它们不进 manifest、不被任何任务清单追踪,因此「删除记录 + 文件」那条路径
也清不掉它们。��功能只做两件事:**扫出未被任何任务引用的残留**,以及
**在用户确认后永久删除**。

设计上的三条硬约束:

- **绝不误删正片**:只有文件名命中残留规则、且不被任何任务的 manifest
  引用、且不属于任何**活跃**任务的期望 stem,才算残留。终态任务留下的
  ``.part`` 恰恰是要清理的对象(那正是「删记录不删文件」的残留)。
- **路径安全**:扫描与删除都限定在下载根内;相对路径以 ``relpath`` 形式
  在 API 上往返,服务端**不接收绝对路径**,解析后再校验是否越界。
- **不跟随符号链接**:``Path.is_dir()`` 对符号链接返回 True,直接递归会
  走出下载根;这里一律先 ``resolve()`` 再判断。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterable, Optional

from taskstore import (
    ACTIVE,
    MEDIA_EXTS,
    UnsafeDownloadPathError,
    _canonical_root,
    _download_root,
    _expected_task_stem,
    _resolve_under_root,
)

log = logging.getLogger("bd.cleanup")

# 单次扫描的候选上限。超限不是「静默截断」:扫描阶段就明确告诉用户
# 「太多残留,先处理一部分」,避免用户以为已经全清干净。
MAX_CLEANUP_FILES = 2000

# 残留文件的扩展名白名单:``.part`` 与 ``.ytdl`` 是 yt-dlp 的中间态,
# ``.temp.<ext>`` 里的 <ext> 必须是媒体容器(与 _is_partial_temp_name 同口径)。
_PART_SUFFIXES = (".part", ".ytdl")
_MERGE_TEMP_MARK = ".temp."


def _is_residual_name(name: str) -> bool:
    """文件名是否命中「残留」规则。

    只看名字,不看归属——归属由调用方用任务表判定。

    - ``foo.mp4.part`` / ``foo.mp4.part-Frag3`` → 命中
    - ``foo.ytdl`` → 命中
    - ``foo.temp.mp4`` → 命中(``.temp.`` 后必须是媒体容器扩展名)
    - ``foo.mp4`` / ``foo.temp.txt`` / ``foo.part.mp4`` → 不命中
    """
    if not name:
        return False
    lowered = name.lower()
    if lowered.endswith(_PART_SUFFIXES):
        return True
    # yt-dlp 分块下载: foo.mp4.part-Frag3
    if ".part-" in lowered:
        return True
    marker = lowered.rfind(_MERGE_TEMP_MARK)
    if marker < 0:
        return False
    ext = lowered[marker + len(_MERGE_TEMP_MARK):]
    if not ext or "." in ext:
        return False
    return f".{ext}" in MEDIA_EXTS


def _referenced_relpaths(tasks: Iterable[dict]) -> set[str]:
    """所有任务 manifest 里引用过的相对路径集合。

    终态任务也算:它们的 manifest 里的正片绝不能被当残留清掉。
    """
    referenced: set[str] = set()
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        manifest = task.get("manifest")
        if not isinstance(manifest, dict):
            continue
        for item in manifest.get("artifacts") or []:
            if not isinstance(item, dict):
                continue
            relpath = str(item.get("relpath") or "").strip()
            if relpath:
                referenced.add(relpath.replace(os.sep, "/"))
    return referenced


def _active_stems(tasks: Iterable[dict]) -> set[str]:
    """活跃任务的期望落盘 stem 集合。

    活跃任务正在写 ``<stem>.part``,那个文件**不是**残留,不能删。
    """
    stems: set[str] = set()
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        if task.get("status") not in ACTIVE:
            continue
        stem = _expected_task_stem(task)
        if stem:
            stems.add(stem)
    return stems


def _scan_root(root: Path, tasks: list[dict]) -> tuple[list[dict], bool]:
    """扫描下载根,返回 (残留列表, 是否触顶)。

    列表项是 ``{"relpath", "name", "size_bytes"}``;**不含绝对路径**——
    家目录名属于身份信息,API 上只给相对路径。
    """
    referenced = _referenced_relpaths(tasks)
    stems = _active_stems(tasks)
    found: list[dict] = []
    truncated = False
    try:
        walker = os.walk(root, followlinks=False)
        for dirpath, dirnames, filenames in walker:
            # 不跟随符号链接:把符号链接目录从遍历列表里剔掉,
            # 否则 os.walk(followlinks=False) 仍会进入它(只影响 dirnames 的读)。
            dirnames[:] = [d for d in dirnames
                           if not os.path.islink(os.path.join(dirpath, d))]
            for filename in filenames:
                if not _is_residual_name(filename):
                    continue
                full = Path(dirpath) / filename
                if full.is_symlink():
                    continue
                try:
                    resolved = full.resolve(strict=False)
                    relative = resolved.relative_to(root)
                except (OSError, RuntimeError, ValueError):
                    continue
                relpath = relative.as_posix()
                if relpath in referenced:
                    continue
                # 活跃任务正在写的中间态:不是残留。
                # 期望 stem 形如「标题 p2」;残留文件名以它开头。
                if any(filename.startswith(active) for active in stems):
                    continue
                try:
                    size = int(full.stat().st_size)
                except OSError:
                    size = 0
                if len(found) >= MAX_CLEANUP_FILES:
                    truncated = True
                    return found, truncated
                found.append({"relpath": relpath, "name": filename,
                              "size_bytes": max(0, size)})
    except OSError as exc:
        log.warning("扫描残留文件失败: %s", exc)
        return found, truncated
    found.sort(key=lambda item: item["relpath"])
    return found, truncated


def scan_residual_files(tasks: Optional[list[dict]] = None) -> dict:
    """扫描下载目录里的残留文件(只读,不删任何东西)。

    返回 ``{"files": [...], "count": n, "total_bytes": n, "truncated": bool}``。
    下载根拿不到时返回空列表而不是报错——清理是附加能力,不该带崩页面。
    """
    try:
        root = _canonical_root(_download_root())
    except (UnsafeDownloadPathError, OSError, RuntimeError, ValueError) as exc:
        log.warning("清理扫描跳过:下载根无效: %s", exc)
        return {"files": [], "count": 0, "total_bytes": 0, "truncated": False}
    snapshot = list(tasks) if tasks is not None else _task_snapshot()
    files, truncated = _scan_root(root, snapshot)
    total = sum(int(item.get("size_bytes") or 0) for item in files)
    return {"files": files, "count": len(files), "total_bytes": total,
            "truncated": truncated}


def _task_snapshot() -> list[dict]:
    """任务表快照。放在 taskstore 里避免与内部锁耦合。"""
    try:
        import taskstore

        return taskstore.list_tasks()
    except Exception as exc:  # noqa: BLE001 - 快照失败按空表处理
        log.warning("取任务快照失败: %s", exc)
        return []


def delete_residual_files(relpaths: Iterable[str],
                          tasks: Optional[list[dict]] = None) -> dict:
    """永久删除指定的残留文件(用户已确认)。

    每个名字都**重新校验**:必须在下载根内、是普通文件、仍命中残留规则、
    仍不被活跃任务占用。任何一项不满足就计入 skipped,不算失败。

    返回 ``{"deleted", "skipped", "failed", "freed_bytes"}``。
    """
    try:
        root = _canonical_root(_download_root())
    except (UnsafeDownloadPathError, OSError, RuntimeError, ValueError) as exc:
        log.warning("清理删除跳过:下载根无效: %s", exc)
        return {"deleted": 0, "skipped": 0, "failed": 0, "freed_bytes": 0}
    snapshot = list(tasks) if tasks is not None else _task_snapshot()
    referenced = _referenced_relpaths(snapshot)
    stems = _active_stems(snapshot)

    deleted = 0
    skipped = 0
    failed = 0
    freed = 0
    for raw in relpaths or []:
        name = str(raw or "").strip()
        if not name:
            skipped += 1
            continue
        try:
            target = _resolve_under_root(name, root)
        except (UnsafeDownloadPathError, OSError, RuntimeError, ValueError):
            skipped += 1
            continue
        try:
            if target.is_symlink() or not target.is_file():
                skipped += 1
                continue
            relative = target.relative_to(root).as_posix()
        except (OSError, RuntimeError, ValueError):
            skipped += 1
            continue
        if relative in referenced:
            skipped += 1
            continue
        if not _is_residual_name(target.name):
            skipped += 1
            continue
        if any(target.name.startswith(active) for active in stems):
            skipped += 1
            continue
        try:
            size = int(target.stat().st_size)
            target.unlink()
        except OSError as exc:
            log.warning("删除残留文件失败 %s: %s", relative, exc)
            failed += 1
            continue
        deleted += 1
        freed += max(0, size)
    return {"deleted": deleted, "skipped": skipped, "failed": failed,
            "freed_bytes": freed}
