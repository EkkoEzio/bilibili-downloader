---
doc: decisions/ADR-0008-single-queue-gate
title: 单队列 + 固定 worker + 运行时 gate
status: accepted
date: 2026-08
deciders: 技术
---

# ADR-0008：单队列 + 固定 worker + 运行时 gate

## 背景

下载入口很多：单视频、批量、追更、重新下载。早期按批次创建线程/线程池，导致：

- 不同批次各自放大并发，总并发不可控；
- 改「同时下载数」要重建线程池或重启；
- 批量任务与单任务争抢资源，没有统一排队；
- 取消/删除时找不到「这条任务到底在哪个线程」。

## 决策

全应用**一个** `queue.Queue` + **固定 4 条** worker 线程 + **运行时 gate**：

```
queue.Queue（所有来源）
  → 4 条 bd-download-N 线程
  → 取到任务后 _acquire_download_slot()
       活跃数 < config.MAX_CONCURRENT（1–4）才进入
       否则每 0.5s 重读配置并等待
  → _run_download
  → finally 释放 slot / quiesced / 移除 registry
```

- 线程数固定为 `MAX_CONCURRENT_LIMIT`（4），不随配置增减。
- `max_concurrent` 只控制 gate，改配置即时生效、无需重启。
- 每个任务有 `_RuntimeJob`（started/quiesced 事件），删除时据此等待静默。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 每批一个线程池 | 隔离 | 总并发失控、资源争抢 | 已出问题 |
| 按 max_concurrent 动态建线程 | 精确 | 改配置要重建；线程生命周期复杂 | 不必要 |
| 多进程 worker | 真并行、隔离 | 任务表/锁/取消跨进程，复杂度暴涨 | 单用户不需要 |
| 协程/异步 IO | 轻量 | yt-dlp 是同步阻塞库 | 不适合 |

## 后果

**正面**

- 所有来源共享同一并发上限，行为可预测。
- 改并发不用重启。
- 删除/取消能精确定位 runtime。

**负面/代价**

- 4 条线程是硬上限；即使 `max_concurrent` 调到 4，也不能再高。
- 队列本身无界，靠创建时的 pending 容量（500）兜底。
- 一个 worker 卡在慢 IO 会占用一条线程；4 条都卡时新任务排队。

**不变量**：INV-DL-01/03/05、INV-RUN-01…04、INV-TASK-01。

## 证据

- `downloader.py`：`_download_jobs`、`_ensure_workers`、`_acquire_download_slot`、`_RuntimeJob`。
- 配置：`config.MAX_CONCURRENT` / `MAX_CONCURRENT_LIMIT`。
- 测试：`tests/test_downloader.py` 的并发/取消/删除用例。
- 文档：[运行时](../architecture/06-runtime-limits.md) §2。
