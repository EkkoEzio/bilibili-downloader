---
doc: architecture/03-data-and-state
title: 数据与状态模型
status: current
applies_to: 2.14.0
verified: 2026-12-01 @ 2f1aa85
update_when: 改 tasks.json/up_list.json 字段、改状态机、改 manifest 结构、加持久化文件
---

# 数据与状态模型

> 本文件是**持久化事实源的唯一说明**。改字段、加状态、加文件，先改这里，再改代码与测试。

## 1. 文件总览

| 文件 | 内容 | 写入方 | 读取方 | 容量/上限 | 损坏策略 |
|---|---|---|---|---|---|
| `data/tasks.json` | 任务史（**顶层是数组**） | `taskstore`（整表快照） | `taskstore._load_persisted` | 10,000 条 / 64 MiB | 语法损坏备份 `.corrupt-*`；语义损坏（非列表/非对象/空或重复 ID）同样备份；超容量启动失败、原文件保留；落盘先 fsync 再原子替换（见 INV-STORAGE-04）；损坏/超限/迁移三类事件进 `/api/health` |
| `data/up_list.json` | UP 清单 + 游标 + 合集订阅 + 分 P 抽查 | `up_list` | `up_list` / `auto_refresh` | 100 UP / 500 续扫项 / 100 合集 / 500 已见 / 每 UP 100 抽查 | 同 `storage` |
| `data/play-progress.json` | 在线播放进度（本机记录 + 服务端观测） | `online` | 同左 | 每账号 300 条（LRU） | 派生数据：损坏/超限按空处理、不 fsync、不影响播放 |
| `data/config.json` | 用户设置 | `config.set_config` | `config._read` | 10 个字段 | 非法值回默认 |
| `data/auth-context.json` | 认证上下文 v2 | `bilibili_auth` | 同左 | 单对象 | 无效即开新生命期 |
| `data/sess.json` | 会话凭据（SESSDATA 等） | `bilibili_auth.save_session` | 同左 | 单对象，权限收紧（POSIX） | 无效即视为未登录 |
| `data/cookies.txt` | 用户导入的 Netscape Cookie（cookie_file 来源） | `bilibili_auth` | 同左 | ≤1 MiB 导入 | 解析失败不覆盖 |
| `data/qr-cookies*.txt` | 扫码导出给 yt-dlp 的临时 Cookie（按上下文命名） | `bilibili_auth` | yt-dlp | 单账号单文件 | 登录/退出/换代清理 |
| `data/app.log(.1..3)` | 运行日志 | logging | 人 | 5 MiB × 4 | 轮转 |
| `data/cache/accounts/...` | 页面缓存 | `pagecache` | 同左 | 30 天清理 | 单文件损坏即 miss |
| `data/app.lock` | 单实例锁 | `instance_lock` | 同左 | 0 字节 | 进程退出自动释放 |
| `data/quit.request` | 桌面版退出信号 | `/api/app/quit` | `desktop.watch_quit_request` | 单行 PID | 启动时清理陈旧文件 |

源码态路径 = 仓库 `data/`；打包态 = 用户数据目录（见 [系统全景](00-overview.md) §7）。

## 2. tasks.json

### 2.1 顶层结构

```json
[
  { "task_id": "…", "schema_version": 2, "status": "done", "...": "…" }
]
```

### 2.2 任务字段

| 字段 | 类型 | 何时存在 | 含义 / 约束 |
|---|---|---|---|
| `task_id` | str | 始终 | uuid4 hex；**任务身份**，永不复用 |
| `schema_version` | int | 始终 | 当前 2；`ensure_task_identity` 会补齐 |
| `artifact_set_id` | str | 始终 | 产物集合身份；由 task_id 经 uuid5 派生，**不是**任务身份 |
| `artifact_root` | str(abs path) | 新任务 | 创建时钉死的下载根；切换下载目录不重绑 |
| `manifest` | object | 新任务 | 产物清单，见 §2.3 |
| `durable` | bool | 始终 | 当前内存态是否已确认落盘；`_snapshot` 写盘时置 true |
| `persistence_pending` / `persistence_error` | bool/str | 仅内存 | 落盘健康；**不写入** tasks.json |
| `status` | str | 始终 | 见 §2.4 |
| `progress` | float | 始终 | 0–100，**只增不减**，全部流完成前封顶 99 |
| `speed` | float | 始终 | KB/s；非有限数一律归 0 |
| `eta` | int | 始终 | 秒；yt-dlp 给不出则 0 |
| `downloaded_bytes` | int | 下载后 | 完成时写入，参与统计 |
| `title` / `url` / `label` | str | 始终 | 标题、原始 URL、档位标签；`(url,label,page)` 是活跃去重键 |
| `page` | int | 始终 | 分 P，从 1 开始 |
| `thumbnail` / `uploader` / `uploader_mid` / `duration` / `bvid` | 混合 | 多数 | 展示与「已下载」判定 |
| `created_at` / `finished_at` | int | 始终 / 终态 | Unix 秒 |
| `error` | str | 失败/中断 | 面向用户的失败原因 |
| `cancel` | bool | 仅内存 | 取消标志；`_snapshot` 不落盘 |
| `actual_filename` | str(abs path) | 完成后 | **仅展示与旧数据兼容**；文件事实源是 manifest |
| `manifest_unbound` | bool | 异常 | 无法证明原下载根；禁止文件操作 |
| `path_error` | str | 异常 | 路径越界/清单不匹配的说明 |
| `rename_error` / `rename_skipped` / `rename_conflict` | str/dict | 冲突时 | 改名失败 / 重复跳过 / 三选一冲突（source/expected/existing） |
| `source` | str | 追更 | `auto_refresh` 标记自动任务 |
| `auto_attempt` | int | 追更 | 自动重试次数，用于指数退避（上限 8） |

### 2.3 manifest

```json
{
  "version": 1,
  "artifacts": [
    { "artifact_id": "…", "role": "media",   "relpath": "UP/标题.mp4", "size": 123456 },
    { "artifact_id": "…", "role": "sidecar", "relpath": "UP/标题.jpg", "size": 4567 }
  ]
}
```

- `relpath` 必须是**下载根内的相对路径**；`artifact_id` 由 `artifact_set_id + role + relpath` 派生，不信任客户端。
- 排序：media 在前，其余按 relpath。
- 语义：manifest 中 `media` 条目**恰好一条**才算可安全操作；多条或根不一致 → 拒绝破坏性删除。

### 2.4 状态机

| 状态 | 含义 | 谁写入 | 可转移 |
|---|---|---|---|
| `queued` | 已持久化、等待 worker | 创建 | → downloading / cancelled / failed / interrupted |
| `downloading` | yt-dlp 正在下载 | progress hook | → merging / retrying / cancelling / failed / interrupted |
| `retrying` | 失败后等待退避重试 | `_run_download` | → downloading / failed / cancelled |
| `merging` | 全部流完成，ffmpeg 合并 | progress hook | → done / failed / cancelled |
| `cancelling` | 取消意图已落盘，等待 worker 退出 | 取消路径 | → cancelled |
| `done` | 完成，manifest 与文件已确认 | `_run_download` | 终态 |
| `failed` | 重试耗尽 / 不可恢复 | 执行路径 | 终态（可「重新下载」） |
| `cancelled` | 用户取消 | 取消收尾 | 终态（可「重新下载」） |
| `interrupted` | 服务重启时仍是活跃态 | 启动加载 | 终态（可「重新下载」） |

`ACTIVE = (queued, downloading, merging, cancelling, retrying)`；`TERMINAL = (done, failed, cancelled, interrupted)`。

### 2.5 不变量

- **INV-DATA-01**：`task_id`、`artifact_set_id`、`artifact_id` 三者不同层级，不得互相替代。
- **INV-DATA-02**：`tasks.json` 只以**整表快照**写入（`_persist` 或创建路径的 `storage.write_json`）；没有「局部更新某条记录」的路径。
- **INV-DATA-03**：落盘快照不含 `cancel` / `persistence_*`，且 `durable=true`。
- **INV-DATA-04**：状态字符串只从 `taskstore.ACTIVE/TERMINAL` 取；禁止在别处硬编码状态副本。
- **INV-DATA-05**：进度单调；重试开始时显式清零，避免历史 100 压住真实进度。
- **INV-DATA-06**：启动加载把活跃态改标 `interrupted` 并写 `error="服务重启,任务中断"`；不会恢复下载。

## 3. up_list.json

```json
{
  "ups": [
    { "mid": 123, "uname": "UP名", "face": "https://…", "added_at": 1700000000, "quality": "1080" }
  ],
  "last_seen": {
    "123": {
      "bvid": "BV…", "ts": 1700000000, "title": "…", "fetched_at": 1700000000,
      "same_ts_bvids": ["BV…"],
      "scan": {
        "ps": 15, "next_pn": 2, "deep_next_pn": 3,
        "head_next_pn": 2, "head_repair_until_pn": 4,
        "terminal_pn": null, "head_bvid": "BV…", "head_ts": 1700000000,
        "items": []
      },
      "part_probe": {"BV…": {"pages": 3, "title": "…", "checked_at": 1700000000}}
    }
  },
  "collections": [
    { "kind": "season", "id": 123, "title": "…", "cover": "…", "quality": "1080",
      "seen_bvids": ["BV…"], "added_at": 1700000000 }
  ]
}
```

- `quality` 取值 `"" | "2160P" | "2K" | "1080" | "音频"`；旧值（720/1080P60 等）读写时归一。
- `kind` ∈ `season | fav`。
- `seen_bvids` 最多 500：**首次建立基线**超过 500 拒绝订阅（`collection_too_large`）；**任意轮当前条目**超过 500 时该合集本轮失败（其余订阅继续）；**存储提交**按滚动窗口截断、保留最新（被挤出且仍在合集的旧条目会重新入队）。API 只下发 `seen_count`，不下发全集。
- **翻页预算**：收藏夹内容 26 页 × 20 = 520 条、合集 30 页 × 20 = 600 条；页数用尽仍有下一页时明确失败（订阅侧 `collection_page_limit`、浏览侧 `page_limit_exceeded`），不截断后当全集（`PagedFetchTruncatedError`）。
- 游标语义：`(ts, same_ts_bvids)` 表示「该时刻及之前已完整覆盖」；`scan` 是达到 3 页预算后的续扫点。
- `part_probe` 是多 P 新分 P 抽查状态，与 committed 游标完全独立；每 UP ≤100 条、30 天未检查丢弃；首次检查只建基线，不因此下载用户没要的旧分 P。

**不变量**

- **INV-DATA-07**：扫描容量（UP 清单/续扫项/合集数）达到上限必须抛错，不得裁剪旧项后推进游标；合集已见集合按 500 滚动截断是唯一例外。
- **INV-DATA-08**：`fetched_at` 只在完整拉取成功后更新（自适应页大小用）。
- **INV-DATA-09**：合集订阅必须带非空基线；空基线拒绝建立。

## 4. config.json

```json
{
  "download_dir": "/Users/me/Downloads/bilibili",
  "max_concurrent": 2,
  "ratelimit_mbps": 0,
  "theme": "auto",
  "save_danmaku": false,
  "save_subtitle": false,
  "save_cover": false,
  "sort_by_up": false,
  "notify": true,
  "auto_refresh_minutes": 30
}
```

- 写入：先校验全部字段 → 合并 → 原子写 → 成功后才改全局运行时值。
- 启动：非法/缺失静默回默认（记录 warning），不阻塞启动。
- `download_dir` 为空串会拒绝（`Path("")` 会落到当前目录，等于把视频下进源码树）。

## 5. auth-context.json

```json
{
  "version": 2,
  "source": "qr",
  "fingerprint": "<64 hex sha256>",
  "incarnation": "<32 hex>",
  "generation": 3,
  "authenticated": true
}
```

- `source` ∈ `qr | cookie_file | browser | none`。
- v1 迁移：保留 source/fingerprint/generation/authenticated，**分配新 incarnation** 并立即写回 v2，因此不认领旧缓存。
- 缺失/损坏/凭据不可恢复：新 incarnation，generation 从新生命期重新开始。
- 对外只暴露非敏感字段（见 [后端模块手册](01-backend-modules.md) §6）。

## 6. 页面缓存

```
data/cache/accounts/<fingerprint>/i-<incarnation>/g-<generation>/<key>.json
```

`key` ∈ `follow_updates / followings / fav_folders / fav_seasons / watchlater / home_feed`。
文件内容 `{saved_at, data, auth_context?}`；读取只接受 exact 三元组；30 天未更新清理。

**不变量**

- **INV-DATA-10**：`context=None` 只用于旧调用/测试；生产路由必须显式传 context。
- **INV-DATA-11**：写候选 + CAS 发布；认证变化时删候选并抛 `AuthContextChangedError`。
- **INV-DATA-12**：磁盘缓存不得跨账号、跨生命期、跨代际回退。

## 7. 统计口径

`taskstore.compute_stats()`：

| 字段 | 口径 |
|---|---|
| `total_count` | 所有 `status == "done"` 的任务数 |
| `total_bytes` | 所有 done 的 `downloaded_bytes` 之和；若为 0 则回落到磁盘用量 |
| `month_count` / `day_count` | 按 `finished_at` 落在自然月 / 自然日 |
| `disk_bytes` | 下载根磁盘用量（缓存 2 秒） |

页面上「已下载 N 条」与统计面板可能不同：页面口径是当前列表的 done 数，统计面板是历史全量。不要试图让两者强行相等。

## 8. 数据生命周期

```
创建：解析成功 → _new_task（内存候选，含空 manifest）
      → create_tasks_if_absent（容量 + 活跃去重 + 原子写）→ 入内存 → 入队
运行：progress hook 每 5% 桶落一次盘（节流）
完成：ffmpeg 合并 → files.align_task_file（改名 + 刷新 manifest）
      → 写 done + downloaded_bytes + finished_at + manifest
失败：重试 2 次 → failed + error；或在重启时被改标 interrupted
删除：cancel 意图落盘 → 等 runtime 静默 → 新表落盘 → 删内存 → 按 manifest 删文件
      → 返回 count/retained_count/file_*/partial 明细
```

## 9. 迁移与兼容

- `schema_version` 目前只有 2；新任务写入 2，旧记录由 `ensure_task_identity` 补齐字段。
- 无 manifest 的历史任务走**保守兼容**：路径必须在下载根内；主媒体候选不唯一时拒绝破坏性删除。
- `actual_filename` 在加载时会校验是否在下载根内；越界则丢弃并写 `path_error`。
- `manifest_unbound` 的任务不参与任何文件删除/定位。

## 10. 加字段 / 加状态的检查清单

新增任务字段：

1. `downloader._new_task` 写入初始值（或 `taskstore.ensure_task_identity` 补齐）。
2. `taskstore._normalise_loaded_task` 处理旧数据缺省与越界。
3. `_snapshot` 判断是否落盘（运行时字段不放）。
4. `tests/test_downloader.py` / `test_filename_alignment.py` 补断言。
5. 本文 §2.2 加一行；若影响 API，更新 [API 参考](04-api.md) 与前端类型处理。

新增状态：

1. `taskstore.ACTIVE/TERMINAL`。
2. `downloader` 的转移路径与终态收尾。
3. 前端 `downloads.js` 的状态映射（进行中 / 失败 / 已完成）。
4. SSE 增量与统计口径。
5. 本文 §2.4 与 [需求文档](../product/01-requirements.md) 的 FR-TASK 条目。
