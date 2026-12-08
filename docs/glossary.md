---
doc: glossary
title: 术语表
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 出现新领域词、上下游接口改名、档位/状态命名变化
---

# 术语表

> 本表是**命名口径的唯一事实源**。文档、代码注释、提交信息、UI 文案使用同一套词；
> 同义词只在「别名」列出现，正文不再混用。

## 1. 平台与媒体（B 站域）

| 术语 | 含义 | 别名 / 备注 |
|---|---|---|
| **BV 号** | B 站视频的唯一 ID，形如 `BV1xx411c7mD`，11 位（`BV` + 9 位） | bvid；正则见 `extras._BV_RE` |
| **AV 号** | 旧版数字视频 ID | 代码只读不写 |
| **cid** | 单个分 P 的媒体内容 ID；DASH 播放与弹幕都按 cid 取 | 多 P 视频每个 P 一个 cid |
| **分 P / page** | 多 P 视频的集数，从 1 开始；本项目以 `(BV, page)` 作为视频粒度 | 代码字段 `page` |
| **合集 / season** | UP 主自建的系列合集，有 `season_id` | 页面「追更合集」 |
| **收藏夹 / fav** | 账号收藏夹，有 `media_id`（旧字段 `fid`） | 页面「我的收藏」 |
| **稍后再看 / watchlater** | 账号的待看列表 | 页面「稍后再看」 |
| **关注动态** | 已关注 UP 的近期投稿流 | 与「关注 UP 管理页」区分 |
| **DASH** | B 站的分片流协议，音轨与视频轨分离，需前端双轨同步或 ffmpeg 合并 | 在线播放与下载都走它 |
| **PCDN** | B 站使用的 P2P/CDN 混合节点，主机名常形如 `xy<ip>xy.edge.<域>` | 域族会随供应商变化 |
| **风控** | B 站对异常频率的拦截，典型状态 412（拒绝）/ 429（限流） | 触发全局冷却，见 §4 |
| **SESSDATA** | B 站登录 Cookie 的核心凭据 | 绝不写日志、不进 API 响应 |
| **bili_jct** | B 站写操作（关注等）所需的 CSRF token | 与 SESSDATA 同属敏感凭据 |
| **DedeUserID** | 登录账号的数字 ID | 用于派生账号指纹 |
| **WBI** | B 站搜索等接口的签名机制（`w_rid` + `wts`） | 见 `bilibili_api._get_wbi_ie` |
| **nav 接口** | `/x/web-interface/nav`，返回登录态与用户资料 | 登录状态的判定源 |

## 2. 产品与交互

| 术语 | 含义 | 别名 / 备注 |
|---|---|---|
| **档位 / quality** | 下载清晰度的枚举：`""`(最高) / `2160P` / `2K` / `1080` / `音频` | 订阅档位；手动下载另有 `QUALITY_OPTIONS` 旧标签 |
| **沙发 / 分段选择器** | 一排胶囊、点哪个切哪个的平铺控件（**不是开关**） | CSS `.uc-auto-row` / `.pl-segs` |
| **列表 / 网格视图** | 用户显式选择的呈现形态，保存在 `localStorage.bd_lib_view` | 响应式只调密度，不改形态 |
| **聚合任务流** | 全应用唯一一条 `/api/tasks/events` SSE，首包 snapshot + 增量 patch | 不为每个任务开一条 SSE |
| **在线播放** | 用应用登录态解析 DASH 直链、由后端 token 转发、前端双轨播放 | 与「本地播放」共用一个播放器弹层 |
| **本地播放** | 播放已下载文件，走 `/api/stream/<task_id>`，支持 Range | |
| **重新下载** | 对 failed / interrupted / cancelled 任务，用原 URL、原档位、原分 P 另建一条新任务 | 旧记录保留 |
| **冲突处理** | 目标文件名已存在时的三选一：加序号 / 取消 / 打开已有文件 | `rename_conflict` |

## 3. 后端与运行时

| 术语 | 含义 | 事实源 |
|---|---|---|
| **任务 / task** | 一条下载记录，身份是 `task_id`（uuid4 hex） | `taskstore` |
| **产物集合 / artifact_set** | 一条任务的媒体 + 副件的稳定身份，`artifact_set_id` 由 task_id 派生（uuid5） | `taskstore.ensure_task_identity` |
| **产物 / artifact** | 单个文件条目：`role`(media/sidecar) + `relpath` + `size` + `artifact_id` | manifest |
| **manifest** | 任务产物清单，是文件事实源；`actual_filename` 只用于展示与旧数据兼容 | `taskstore.build_manifest` |
| **artifact_root** | 任务创建时钉死的下载根；切换下载目录不会把旧任务重绑到新目录 | `task_download_root` |
| **durable-first** | 先原子写 `tasks.json` 成功，任务才在内存可见、才入队 | `create_tasks_if_absent` |
| **落盘对齐 / align** | 下载完成后把 yt-dlp 产出的文件名对齐到应用规范名，并处理副件改名 | `files.align_task_file` |
| **认证上下文 / auth context** | `{source, fingerprint, incarnation, generation, authenticated}` 五元组 | `bilibili_auth` |
| **指纹 / fingerprint** | 账号（或来源）的 SHA-256，非敏感，可落盘 | `_account_fingerprint` |
| **生命期 / incarnation** | 一次凭据生命期的随机 32 位 hex；状态缺失/损坏/不可恢复时换新 | 换新即不认领旧缓存 |
| **代际 / generation** | 同一生命期内，来源或账号每变化一次 +1 | 与 incarnation 组合成缓存版本 |
| **页面缓存 / pagecache** | 按 `fingerprint/incarnation/generation` 隔离的磁盘缓存 | 30 天未更新即清 |
| **governor** | 项目**直接 requests 调用**的并发/间隔/冷却闸门，单进程 2 槽 | `request_governor` |
| **下载 gate** | 下载并发闸门，上限 `config.MAX_CONCURRENT`（1–4） | `downloader._acquire_download_slot` |
| **worker 池** | 固定 4 条后台下载线程，取任务后受 gate 限流 | `_ensure_workers` |
| **预约 / reservation** | 自动追更的非阻塞原子锁；预约不到即跳过，不排队 | `auto_refresh.try_reserve_refresh` |
| **游标 / last_seen** | UP 维度的「已覆盖到」位置：`ts + same_ts_bvids` | `up_list` |
| **续扫 / continuation** | 单轮 3 页预算用尽后的续扫点（scan 结构） | 不允许裁旧项推进游标 |
| **接缝修复 / head repair** | 首页漂移后，用 `head_repair_until_pn` 连续闭合低页接缝，防止跨轮漏稿 | `auto_refresh` |
| **同源守卫** | Host 必须 loopback（服务器模式例外：ADR-0014 三条件 + 口令门）；有 Origin/Referer/Sec-Fetch-Site 时必须同源 | `app.local_request_guard` |
| **服务器模式** | `BD_HOST` + `BD_ACCESS_TOKEN` + `BD_TRUSTED_HOSTS` 显式开启的远程访问形态（Docker/NAS）；缺一拒绝启动 | `config.validate_server_mode` |
| **输入闸门 / 回源闸门** | 两套独立主机白名单：前者限制用户能提交的 URL，后者限制上游能下发的直链 | `online.input_url_allowed` / `stream_url_allowed` |

## 4. 可观测与运维

| 术语 | 含义 |
|---|---|
| **app.log** | `data/app.log`，约 5 MiB 轮转、保留 3 份，同时输出终端 |
| **播放诊断** | 前端把 `waiting/stalled/resume` 事件 POST 到 `/api/client-log`，落 `bd.client` logger |
| **冷却 / cooldown** | 412 默认 10 分钟、429 默认 2 分钟；冷却期内直接 HTTP 调用快速返回 429 |
| **SSE 槽** | 单进程 16 条 `/api/tasks/events` 连接额度，满则 503 |
| **打包态 / frozen** | PyInstaller 产物运行形态；数据目录外置到用户目录 |
| **源码态** | 通过 `启动.command` 或 `.venv/bin/python app.py` 运行；数据在项目 `data/` |

## 5. 文档与流程

| 术语 | 含义 |
|---|---|
| **FR** | 功能需求（Functional Requirement），编号 `FR-<域>-<序号>` |
| **NFR** | 非功能需求（性能、安全、兼容、可维护性），编号 `NFR-<序号>` |
| **INV** | 不变量（Invariant），必须始终为真的约束，编号 `INV-<模块>-<序号>` |
| **ADR** | 架构决策记录（Architecture Decision Record），编号 `ADR-0001` |
| **SoT** | Single Source of Truth，单一事实源；同一事实只允许一处权威定义 |
| **验收标准** | 可机械判定或可复现验证的完成条件，写在需求条目内 |

## 6. 禁止混用的近义词

- 「任务」不等于「视频」：一条视频可以有多条任务（不同档位 / 重新下载）。
- 「档位」不是「清晰度标签」：档位是产品枚举，标签是上游返回的展示名。
- 「缓存」需带限定词：页面缓存（磁盘，按认证上下文隔离）、解析缓存（内存 10 分钟）、搜索缓存（内存 5 分钟）、封面缓存（内存 10 分钟）。
- 「限流」指上游 429；「限速」指用户配置的单任务下载速率（MB/s）。
- 「中断」是 `interrupted`（服务重启导致），不是 `cancelled`（用户取消）或 `failed`（重试耗尽）。
