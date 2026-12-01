---
doc: decisions/ADR-0003-durable-first
title: 任务创建 durable-first（先写盘再可见）
status: accepted
date: 2026-08
deciders: 技术
---

# ADR-0003：任务创建 durable-first

## 背景

下载任务要在内存任务表、`tasks.json`、运行时队列三处出现。早期实现先入内存/队列，再异步写盘，结果是：

- 写盘失败但下载已经开始 → 磁盘上没有记录，用户看到「有下载无记录」的幽灵任务；
- 应用重启后任务丢失，文件却躺在下载目录；
- 去重与容量检查在锁外做，两个并发请求能同时通过检查。

## 决策

**创建顺序固定为：**

```
容量检查 + 活跃去重 + 整批候选快照
  → 原子写 tasks.json（同目录 .tmp + os.replace）
  → 成功后才加入内存任务表
  → 注册 runtime job
  → 入队
```

- 整个「检查 + 写盘」在持久化临界区内完成，保证去重/容量是原子的。
- 写盘失败：返回明确错误，不入队，内存不出现该任务。
- 入队失败：已持久化的任务转 `failed` 并保留可观察记录（不删除）。
- 运行期持久化失败通过 `durable/persistence_pending/persistence_error` 暴露。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 先内存后异步写 | 创建快 | 幽灵任务、丢记录 | 可靠性不可接受 |
| SQLite | 事务强 | 引入迁移/并发/打包复杂度 | 单用户、任务量小，JSON 够用 |
| 每条任务一个文件 | 局部写 | 目录膨胀、统计要遍历 | 全表快照更简单 |
| 写盘 + fsync | 掉电级保证 | 每次 fsync 慢、跨平台差异 | 只承诺应用层顺序 |

## 后果

**正面**

- 不再有「下载了但没记录」。
- 并发的重复创建被原子挡住。
- 重启后能如实恢复为 `interrupted`，而不是凭空消失。

**负面/代价**

- 创建任务多一次全表写盘；任务多时写放大。
- `tasks.json` 整表快照，10,000 条上限与 64 MiB 读取上限是必要约束。
- durable-first **不是**断电级保证（没有 fsync/目录 fsync）。

**不变量**：INV-TASK-02、INV-DL-01、INV-DATA-02/03。

## 证据

- `taskstore.create_tasks_if_absent`、`_persist`、`storage.write_json`。
- `downloader.start_download` / `start_batch`。
- 测试：`tests/test_downloader.py` 的容量/去重/写失败用例。
- 文档：[数据模型](../architecture/03-data-and-state.md) §2、§8。
