---
doc: decisions/ADR-0004-manifest-artifacts
title: manifest 作为产物事实源 + 安全删除
status: accepted
date: 2026-11
deciders: 技术
---

# ADR-0004：manifest 作为产物事实源

## 背景

一条下载任务会产生主媒体 + 副件（封面、字幕、弹幕），文件名还会被「落盘对齐」改写。早期只记一个 `actual_filename`，导致：

- 删除时不知道哪些文件属于这条任务，可能误删同名外来文件；
- 改名后旧路径失效；
- 多候选文件时无法判断哪个是主媒体；
- 切换下载目录后，旧任务被重绑到新目录同名文件。

## 决策

引入两层身份：

- `artifact_set_id`：一条任务的产物集合身份（由 task_id 派生，稳定）。
- `artifact_id`：单个产物身份（由 set + role + relpath 派生）。

`manifest` 记录：

```json
{"version":1,"artifacts":[{"artifact_id","role":"media|sidecar","relpath","size"}]}
```

规则：

1. 新任务创建即带 `artifact_root`（钉死）与空 manifest。
2. 完成/改名/加副件后，在 `artifact_lifecycle(task_id)` 锁内刷新 manifest。
3. 删除/定位/统计以 manifest 为准；`actual_filename` 只用于展示与旧数据兼容。
4. 删除前：manifest 的 media 必须**恰好一条**；relpath 必须在根内；每次 unlink 前复验边界。
5. legacy（无 manifest）任务保守处理：主媒体候选不唯一 → 拒绝删文件。
6. `artifact_root` 不随下载目录切换而改变。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 只存 actual_filename | 简单 | 无法处理副件/改名/多候选 | 已出过误删与失效 |
| 扫描目录按标题匹配 | 无需清单 | 同名/相似名误判 | 不安全 |
| 内容 hash 清单 | 可验证内容 | 大文件 hash 成本高、改名后要重算 | 当前只记路径/角色/大小 |
| 数据库记录 | 查询强 | 迁移/打包/并发成本 | JSON 足够 |

## 后果

**正面**

- 删除范围可证明，误删风险大幅下降。
- 改名后仍能定位整族文件。
- 旧任务有明确兼容路径。

**负面/代价**

- manifest 只记路径/大小，不记内容 hash；不防「校验后被替换」。
- 切换下载目录后旧任务不会自动迁移（这是有意的）。
- manifest 损坏/丢失时任务退化为不可安全操作（`manifest_unbound`）。

**不变量**：INV-TASK-03/04/05/07、INV-FILE-01/02、INV-SEC-11/12。

## 证据

- `taskstore.ensure_task_identity`、`build_manifest`、`refresh_task_manifest`、`delete_tasks_detailed`。
- `files.align_task_file`、`resolve_rename_conflict`。
- 测试：`tests/test_filename_alignment.py`、`tests/test_downloader.py`。
- 文档：[数据模型](../architecture/03-data-and-state.md) §2.3。
