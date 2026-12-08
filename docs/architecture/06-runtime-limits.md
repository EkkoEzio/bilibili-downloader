---
doc: architecture/06-runtime-limits
title: 运行时、并发与容量
status: current
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 改线程模型、锁、容量上限、冷却参数、超时
---

# 运行时、并发与容量

> 数字的唯一权威是代码常量；本文件解释**为什么是这些数字**以及**改它们会破坏什么**。
> 修改任一上限必须同步：代码常量 → 本文 → [需求文档](../product/01-requirements.md) → 测试。

## 1. 并发全景

| 资源 | 数量 | 事实源 | 说明 |
|---|---:|---|---|
| Flask 请求线程 | 按需 | `app.run` / `make_server`（均 threaded） | 每个请求一条；慢请求会占线程，但 governor 冷却不会让它睡满 |
| 下载 worker | 固定 4 | `downloader._ensure_workers` | `bd-download-1..4`；线程数 = `MAX_CONCURRENT_LIMIT` |
| 下载并发 gate | 1–4（默认 2） | `config.MAX_CONCURRENT` | 运行时可变，每 0.5s 重读；改配置无需重启 |
| 自动追更轮次 | 1 | `auto_refresh.try_reserve_refresh` | 原子预约；手动与定时共享 |
| UP 间请求间隔 | ≥5s | `auto_refresh.UP_INTERVAL` | 串行，防风控 |
| 直接 HTTP 在途 | 2 | `RequestGovernor(max_in_flight=2)` | 只约束项目自己的 `requests` |
| SSE 连接 | 16 | `app._MAX_SSE_CONNECTIONS` | 单进程额度；满则 503 |
| 任务队列 | 500 pending | `taskstore.MAX_PENDING_TASKS` | 队列本身无界，靠创建时容量检查 |
| 任务历史 | 10,000 | `taskstore.MAX_TOTAL_TASKS` | 创建与启动加载都检查 |

## 2. 下载调度

```
start_download/start_batch
  → create_tasks_if_absent（容量 + 去重 + 原子写）
  → _enqueue_downloads：注册 _RuntimeJob → queue.put
worker（4 条）
  → queue.get
  → _acquire_download_slot()：活跃数 < MAX_CONCURRENT 才进入，否则每 0.5s 重试
  → _run_download(...)
  → finally：释放 slot、quiesced.set()、移除 registry、task_done()
```

**设计取舍**：固定 4 线程 + 运行时 gate，而不是「按 max_concurrent 动态建线程」。这样并发调高调低都不需要重建线程池，也不会出现不同批次各自放大并发。

**排队语义**：队列是 FIFO；单任务与批量、追更共享同一队列。批量创建时若容量不足，**整批拒绝**，不做部分接收。

## 3. 锁纪律

### 3.1 锁清单

| 锁 | 保护 | 允许在锁内做 IO？ |
|---|---|---|
| `taskstore._tasks_lock` | 内存任务表 | **禁止**慢 IO |
| `taskstore._persist_lock` | tasks.json 快照提交 | 允许（它就是写盘锁） |
| `taskstore._final_paths_lock` | yt-dlp 后处理器交接路径 | 极短 |
| `taskstore.artifact_lifecycle(task_id)` | 同一任务的改名/清单/删除 | 允许文件操作 |
| `downloader._runtime_jobs_lock` | runtime registry 生命周期 | 极短 |
| `downloader._scheduler_condition` | gate 计数 | 无 IO |
| `up_list._lock` | up_list.json 读写 | 允许（表小） |
| `pagecache._lock` | 缓存目录发布 | 允许 |
| `config._config_lock` | 配置读写 | 允许 |
| `bilibili_auth._switch_lock` | 凭据切换串行化 | 允许（凭据文件小） |
| `bilibili_auth._session_lock` | 上下文快照/CAS 与 cookiejar 缓存 | 极短 |

### 3.2 锁序

**允许的嵌套顺序（按模块）**：

```
bilibili_auth:   _switch_lock → _session_lock
任务创建/取消:   _runtime_jobs_lock → _persist_lock → _tasks_lock
删除/改名/清单:  artifact_lifecycle(task_id) → _persist_lock → _tasks_lock
                (删除路径的文件发现在 artifact 锁内、_persist_lock/_tasks_lock 之外)
后处理路径交接:  artifact_lifecycle(task_id) → _final_paths_lock
```

- 删除会按 task_id 排序一次性获取多个 artifact 锁，然后才进入 `_persist_lock → _tasks_lock`；不得在持有任务表锁时再获取 artifact 锁。
- 取消路径在 `_persist_lock → _tasks_lock` 下生成快照；**不得**反向获取。
- `_tasks_lock` 内不得调用会再次获取它的函数（`_persist`、`get_task`、`_finalize_cancelled`）。
- 慢 IO（`storage.write_json`、`path.stat`、`unlink`）必须在 `_tasks_lock` 外。
- 删除等待 runtime 静默时**不持任务表锁**；否则 worker 的 `quiesced.set()` 会被卡住，形成死锁。

### 3.3 不变量

- **INV-RUN-01**：任何时刻同一 task_id 只有一个 runtime job；重复注册抛错。
- **INV-RUN-02**：worker 退出/异常也必须 `quiesced.set()` 并释放 slot，否则删除会等到 10s 超时。
- **INV-RUN-03**：不得在持 `_tasks_lock` 时调用 `_persist`（会先拿 `_persist_lock`，与取消路径反向）。
- **INV-RUN-04**：新增锁必须写进本节表格与锁序；没有文档的锁视为违规。

## 4. 容量边界

| 资源 | 上限 | 超限行为 | 事实源 |
|---|---:|---|---|
| 单次批量输入 / 播放列表展开 | 100 | 整批 400 `too_many_items`，要求分批 | `parsing.MAX_PLAYLIST_ITEMS` |
| 批量下载 items | 100 | 400 | `app._MAX_BATCH_ITEMS` |
| 自动下载 UP 清单 | 100 | 明确失败，不截断 | `up_list.MAX_UPS` |
| 单 UP 续扫累计项 | 500 | 明确失败，不裁旧项、不推进游标 | `up_list.MAX_SCAN_ITEMS` |
| 合集订阅 | 100 | 明确失败 | `up_list.MAX_COLLECTIONS` |
| 分 P 抽查记录 | 每 UP 100 个稿件 / 30 天 | 超出候选集或 30 天未检查即清理；不静默截断 | `up_list.PART_PROBE_MAX` / `PART_PROBE_TTL` |
| 合集已见集合 | 500 | 首次基线超限拒绝；任意轮当前条目超限该合集本轮失败；存储按 500 滚动截断 | `up_list.COLLECTION_SEEN_MAX` |
| 收藏夹内容分页 | 26 页 × 20 = 520 | 页数用尽仍有下一页 → 400 `collection_page_limit`（订阅）/ `page_limit_exceeded`（浏览），不返回不完整列表 | `bilibili_api.fetch_fav_content` |
| 合集内容分页 | 30 页 × 20 = 600 | 同上 | `bilibili_api.fetch_season_content` |
| 残留扫描候选 | 2000 个 | 触顶时 `truncated:true` 并提示「先手动清理一部分」，不静默截断 | `cleanup.MAX_CLEANUP_FILES` |
| 清理删除单次上限 | 500 个 | 400 `invalid_field` | `app` 路由参数校验 |
| 磁盘空间展示缓存 | 8 秒 | 探测失败 `available:false` 静默隐藏；响应不含路径 | `app._DISK_SPACE_CACHE_SECONDS` |
| 下载中途磁盘下限 | 200 MB（10 秒节流） | 任务 failed「磁盘空间不足」，不重试；探测异常跳过 | `downloader.DISK_MIN_FREE_BYTES` / `DISK_CHECK_INTERVAL_SECONDS` |
| 等待队列 `queued` | 500 | 整批 409 `task_capacity_exceeded` | `taskstore.MAX_PENDING_TASKS` |
| 任务历史 | 10,000 | 整批拒绝；启动超限保留原文件并退出 | `taskstore.MAX_TOTAL_TASKS` |
| `tasks.json` 启动读取 | 64 MiB | 保留原文件并明确退出 | `taskstore.MAX_TASKS_FILE_BYTES` |
| SSE 连接 | 16 | 503 `sse_capacity_exceeded` | `app._MAX_SSE_CONNECTIONS` |
| 单 URL 长度 | 8192 | 400 | `app._MAX_URL_LENGTH` |
| 单文本字段 | 256 | 400 | `app._MAX_TEXT_LENGTH` |
| `mids` 查询串 | 4608 字符 / 200 个 | 400 | `app._MAX_MIDS_TEXT` |
| Cookie 导入 | 1 MiB | 400 | `app._MAX_COOKIE_BYTES` |
| 二维码图片 URL 白名单 | `bilibili.com` 子域 | 400 | `app.login_qrcode_image` |

**为什么「整批拒绝」**：部分接收会让用户误以为没被接收的项还在队列里；静默裁历史会让用户以为旧记录还在。宁可失败得明显。

## 5. 限流与冷却

### 5.1 governor 分类

| kind | 间隔 | 抖动 | 用途 |
|---|---:|---:|---|
| `sensitive` | 1.5s | 0–0.35s | arc/search 等账号级敏感接口 |
| `bulk` | 0.25s | 0–0.08s | 弹幕分片 |
| `media` | 0.5s | 0–0.15s | 每次 yt-dlp attempt 前 |
| `auth` / `default` | 0 | 0 | 只占在途槽 |

### 5.2 冷却

| 上游状态 | 默认冷却 | 说明 |
|---|---:|---|
| 412 | 10 分钟 | 明确拒绝；冷却期内直接 HTTP 调用快速 429 |
| 429 | 2 分钟 | 有合法 `Retry-After` 时优先 |
| 其它 | 2 分钟 | 兜底 |

重复事件只延长、不缩短。冷却状态是进程内的，重启即清；**登录切换不清冷却**。

### 5.3 边界声明

- governor 只管**项目直接 `requests` 调用**；yt-dlp 内部 HTTP 不占两个槽，也不保证逐请求被识别。
- 因此文档/UI 不得声称「所有网络请求都受两槽限制」。
- 下载并发由独立的 worker gate 控制，不要把它和 governor 混为一谈。

## 6. 超时

| 位置 | 值 | 说明 |
|---|---:|---|
| B 站 API 连接/读取 | `(10, 60)` 秒 | `online._UPSTREAM_TIMEOUT`；其它 requests 调用各自传 timeout |
| 删除等待 runtime 静默 | 10s | `downloader.DELETE_QUIESCE_TIMEOUT` |
| 退出 drain | 8s | `SHUTDOWN_DRAIN_TIMEOUT` |
| SSE diff 周期 | 1s | `task_events` |
| SSE 心跳 | 15s | 无变化时 |
| 在线 token TTL | 30 分钟（滑动） | 绝对上限 105 分钟 |
| 在线解析缓存 | 10 分钟 | 只缓存成功 |
| 403 重签冷却 | 3s | 同视频只重签一次 |
| 追更重试退避 | 10 分钟 → 24 小时 | 最多 8 次 |
| 桌面 ready 探测 | 60s | 单调时钟 deadline |
| 桌面找空闲端口 | 20 次尝试 | 从首选端口向后 |

## 7. 性能特征

| 操作 | 典型耗时 | 备注 |
|---|---|---|
| 直连解析（view + playurl） | 0.5–0.8s | 在线播放默认路径 |
| yt-dlp 完整提取 | 2.4–2.6s | CPU 大户；只作回落 |
| 搜索首查 | 0.5–1s | 受上游限制 |
| 搜索同词（缓存） | ~0ms | 5 分钟 TTL / 200 条 |
| 关注列表（缓存） | ~0ms | 10 分钟 TTL |
| 首页首屏 | 1 页请求 | 按视口算条数，避免多次往返 |

**后台预热的铁律**：限并发（单飞）+ 同 URL 去重 + 内存缓存。否则 yt-dlp 会拖住整个进程（实测其它接口被堵 23.5s）。

## 8. 可观测性

| 信号 | 位置 | 用途 |
|---|---|---|
| `/api/governor/status` | 路由 | 冷却剩余、在途数、累计请求、限流事件 |
| `/api/auto-refresh/status` | 路由 | 追更生命周期（不触发上游） |
| `/api/tasks/events` | SSE | 任务实时状态 |
| `app.log` | 文件 | 访问日志（脱敏）、任务终态、异常 |
| `bd.client` 日志 | `app.log` | 播放诊断 waiting/stalled/resume |
| 任务字段 | `tasks.json` | `durable/persistence_error`、`error`、`path_error` |

**脱敏**：访问日志过滤扫码轮询 `?key=` 与二维码图片 `?url=…qrcode_key=`，以及 `/online/stream/<token>` 的 token。

## 9. 改并发/容量时的检查清单

1. 常量改一处（唯一来源），不要在调用点再写死。
2. 容量错误必须仍然带 `capacity/limit/current/requested`。
3. 超限行为保持「整批拒绝」或「明确失败」，不得改成静默裁剪；唯一例外是合集已见集合的滚动窗口（500，保留最新）。
4. 更新本文 §4、`docs/REQUIREMENTS.md` 的容量表、以及对应测试。
5. 若动锁序，先画持有链，确认没有反向获取，再补一条并发回归测试。
