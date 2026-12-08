---
doc: architecture/04-api
title: HTTP API 参考
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 增删路由、改请求/响应字段、改错误码、改 SSE 协议
---

# HTTP API 参考

> 路由实现见 `app.py`；本文件是**对外契约**。任何字段/错误码改动必须同时改这里、前端 `static/js/net.js` 与 `tests/test_app.py`。

## 1. 通用约定

### 1.1 传输

- 只监听 loopback（`127.0.0.1`）；`Host` 必须是 `localhost` / `127.0.0.1` / `[::1]`（可带端口）。
- 写接口默认吃 JSON object（`Content-Type: application/json`）；例外：`/api/login/cookie-txt` 收原始 Netscape Cookie 文本。
- 成功响应一律带 `{"ok": true, ...}`；`/api/*` 响应 `Cache-Control: no-store`。
- 视频流走 Range。`/online/stream` 不在 `/api/` 前缀下（避开统一 `no-store`），显式 `private, max-age=600`；`/api/stream` 在 `/api/` 下，统一 `no-store` 且显式 `Accept-Ranges: bytes`。

### 1.2 错误结构

```json
{"ok": false, "error": "面向用户的消息", "code": "stable_code", "field": "可选"}
```

容量错误附加 `capacity/limit/current/requested`；重复任务附加 `task_id`；限流附加 `Retry-After` 响应头。

### 1.3 错误码总表

| code | HTTP | 触发 |
|---|---:|---|
| `local_only` | 403 | Host 不是 loopback，也不在 `BD_TRUSTED_HOSTS` 白名单 |
| `cross_site_request` | 403 | `Sec-Fetch-Site` 不是 same-origin/none |
| `origin_mismatch` | 403 | Origin/Referer 与 Host 不同源 |
| `access_token_required` | 401 | 设置了 `BD_ACCESS_TOKEN` 而请求未持 `Authorization: Bearer` 头或 `bd_access` cookie（ADR-0014） |
| `bad_request` / `invalid_field` / `missing_field` | 400 | 参数缺失/类型/范围错误 |
| `too_many_items` | 400 | 批量/播放列表超过 100 |
| `invalid_state` | 400 | 当前任务状态不允许该操作 |
| `insufficient_disk` | 409 | 下载目录剩余空间不足（文案含需要约 X、剩余 Y） |
| `empty_collection` | 400 | 合集为空，拒绝建立基线 |
| `collection_too_large` | 400 | 合集条目超过 500 条去重上限（文案含条数/上限/下一步） |
| `collection_page_limit` | 400 | 合集/收藏夹翻页读不完，未建立订阅 |
| `page_limit_exceeded` | 400 | 合集/收藏列表分页超过读取预算，未返回不完整列表 |
| `invalid_config` | 400 | 配置值非法 |
| `not_packaged` | 400 | 源码形态调用退出接口 |
| `invalid_url` | 400 | 二维码 URL 不是 B 站 HTTPS 子域或过长 |
| `missing_cookie` | 400 | 导入内容里没有 SESSDATA |
| `auth_required` | 401 | 未登录/凭据缺失 |
| `not_found` / `media_not_found` / `not_downloaded` | 404 | 资源/文件/本地视频不存在 |
| `token_expired` | 404 | 在线播放 token 过期 |
| `video_unavailable` | 404 | 视频失效/地区限制 |
| `duplicate_task` | 409 | 同 URL + 档位 + 分P 的活跃任务已存在（带 task_id） |
| `task_capacity_exceeded` | 409 | 任务容量（500 pending / 10,000 total） |
| `up_list_capacity_exceeded` | 409 | UP 清单/续扫容量 |
| `auth_context_changed` | 409 | 请求期间认证上下文变化 |
| `upstream_rate_limited` | 429 | B 站 412/429 冷却中（带 Retry-After） |
| `internal_error` | 500 | 未知异常（不回显堆栈） |
| `config_persist_failed` | 500 | 配置写盘失败 |
| `credential_persist_failed` | 500 | 凭据写盘失败 |
| `auth_persist_failed` | 500 | 切换浏览器登录态失败 |
| `quit_failed` | 500 | 退出信号写入失败 |
| `baseline_failed` | 502 | 合集基线拉取失败 |
| `invalid_upstream_response` | 502 | 扫码成功但上游未返回登录凭据 |
| `no_stream` | 502 | 解析不到可播档位 |
| `stream_host_not_allowed` | 502 | 回源主机不在白名单 |
| `upstream_error` | 502 | 上游解析/接口失败（附截断到 300 字的上游原文；裸 `RuntimeError` 之外的未知异常仍回 500 `internal_error`） |
| `parse_failed` | 502 | 重新下载时重解析失败 |
| `relation_unavailable` | 502 | 关注状态暂时查不到 |
| `sse_capacity_exceeded` | 503 | SSE 16 槽已满 |
| `conflict_action_failed` | 400 | 改名冲突处理失败 |

## 错误码补遗（2026-11-30 TECH-06）

| code | HTTP | 含义 |
|---|---|---|
| `parse_busy` | 429 | 解析并发闸排队超时（30 秒）。带 `Retry-After: 5`。解析是进程级 CPU 大户，这个错误是**有意的背压**，不是故障 |
| `too_many_items` | 400 | 批量输入超过 100 项。**在解析之前**就拒，不再是「解析完才发现超了」 |


## 2. 登录与账号

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/login/status` | — | `{logged_in, uname?, face?, vip?, vip_type?, auth_source, account_fingerprint, auth_incarnation, auth_generation, authenticated, error?}` |
| GET | `/api/login/qrcode` | — | `{ok, url, qrcode_key}`（B 站生成） |
| GET | `/api/login/qrcode-image?url=` | `url` 必须是 B 站 HTTPS 域名 | PNG 图片；非白名单 400 |
| GET | `/api/login/qrcode/poll?key=` | `key` | `{status, message}`（无 `ok`）；成功即保存凭据并推进上下文 |
| POST | `/api/login/use-browser` | — | `{ok, mode}`；只切换来源为 browser，profile 提取在后续请求的 `get_cookiejar` 里现读（见 [流程](05-flows.md) §10.2） |
| POST | `/api/login/cookie-txt` | 文本/Cookie 内容（≤1 MiB） | `{ok}`；必须含 SESSDATA |
| POST | `/api/login/logout` | — | `{ok}`；清凭据、推进 generation（同一 incarnation）、清内存缓存；不清风控冷却 |

**约束**

- 登录状态只暴露非敏感元数据；绝不返回 SESSDATA / bili_jct / Cookie。
- 扫码只有在后端轮询到成功并保存凭据后才可关闭页面。
- 来源切换/退出是串行化的 mutation；迟到的旧响应不得覆盖新 UI。

## 3. 解析与下载

| 方法 | 路径 | 请求 | 响应 / 说明 |
|---|---|---|---|
| POST | `/api/parse` | `{url}` | `{ok, info, logged_in}`；`info` 含 title/thumbnail/uploader/duration/formats |
| POST | `/api/parse-part` | `{url, page}` | `{ok, info}`；多 P 选具体 P 后取格式 |
| POST | `/api/download` | `{url, label?, page?, uploader_mid?, estimated_mb?}` | `{ok, task_id, disk_warning?}`；重复 409 `duplicate_task`；缓存估算超剩余空间 409 `insufficient_disk`（`needed_mb`/`free_mb`，不建任务） |
| GET | `/api/disk-space` | — | `{ok, available, free_bytes?, total_bytes?}`；无路径；200 + `available:false` 表示探测失败（前端静默隐藏） |
| GET | `/api/cleanup/scan` | — | `{ok, files:[{relpath, name, size_bytes}], count, total_bytes, truncated}`；**只含相对路径**（家目录名属身份信息） |
| POST | `/api/cleanup/apply` | `{names:[relpath]}` | `{ok, deleted, skipped, failed, freed_bytes}`；逐个重新校验（在下载根内 / 仍是残留 / 不属于活跃任务），不满足计 skipped；一次最多 500 个 |
| POST | `/api/batch/parse` | `{url}` 或 `{urls:[]}` | 单 URL：`{items, title}`；多 URL：`{items}`；单项解析失败以 `{title:"(解析失败…)", url, error}` 占位，不中断整批；累计 >100 → 400 |
| POST | `/api/batch/download` | `{items:[{url,title?,page?,thumbnail?,uploader?,uploader_mid?,duration?,bvid?,source?,auto_attempt?}], label?}` | `{ok, task_ids, count}`；items 1–100 |
| POST | `/api/cancel/<task_id>` | — | `{ok}`；持久化取消意图成功才发布 |
| POST | `/api/task/delete` | `{ids:[], delete_file?:bool}` | `{ok, count, requested_count, retained_count, file_deleted_count, file_skipped_count, file_failed_count, partial}` |
| POST | `/api/tasks/clear` | `{delete_file?:bool}` | `{ok, count}`；只清终态 |
| POST | `/api/tasks/clean-invalid` | — | `{ok, ...}`；清失败 + done 但文件不存在 |
| POST | `/api/task/<task_id>/redownload` | — | `{ok, task_id, previous_task_id}`；仅 failed/interrupted/cancelled |
| POST | `/api/task/<task_id>/resolve-conflict` | `{action: rename_with_index\|cancel\|open_existing}` | `{ok, ...}` |
| POST | `/api/task/<task_id>/reveal` | — | `{ok, found}`；找不到则打开下载目录 |

**语义**

- `label` 是档位标签（如 `1080P` / `音频`），与 `url`、`page` 一起构成活跃去重键。
- `estimated_mb` 是前端提示性估算：仅在服务端解析缓存未命中时用于成功响应的 `disk_warning`，**不参与拒绝**；服务端预检只读 TECH-06 缓存，未命中一律跳过。批量预检只在**全部**条目都有缓存估算时生效。
- `/api/download` 先做快速预查，最终正确性由 `create_tasks_if_absent` 在持久化锁内原子去重保证。
- 批量中单项失败不应让整批 500；但「本路由自己的校验错误」必须原样抛出（不能被宽 except 吞掉）。

## 4. 任务与实时事件

| 方法 | 路径 | 响应 |
|---|---|---|
| GET | `/api/tasks` | `{ok, tasks:[task...]}`（深拷贝，含 manifest） |
| GET | `/api/tasks/events` | `text/event-stream`，见 §4.1 |
| GET | `/api/stats` | `{ok, total_count, total_bytes, month_count, day_count, disk_bytes}` |
| GET | `/api/governor/status` | `{ok, cooldown_until, cooldown_seconds, in_flight, total_requests, rate_limit_events, last_status}` |
| GET | `/api/auto-refresh/status` | `{ok, ...}` 生命周期快照，不触发上游请求 |
| POST | `/api/client-log` | `{events:[≤8]}`，每条 `{kind, mode?, track?, t?, ahead?, drift?, quality?, stallMs?}`；落 `bd.client` logger |

### 4.1 SSE 协议

```
event: snapshot
data: {"revision":1,"tasks":[ ... ]}

event: patch
data: {"revision":2,"upserts":[ ... ],"removed":["task_id"]}

event: heartbeat
data: {"revision":2}

event: stream-error
data: {"code":"task_stream_failed","message":"任务事件流中断"}
```

- 服务端每 1 秒 diff 一次任务表；有变化才发 patch，否则每 15 秒发心跳。
- `revision` 单调递增；客户端发现断层（收到 5 而本地是 3）必须重建快照。
- 连接数上限 16；满则 503 `sse_capacity_exceeded`。断开后前端按退避重连，可降级轮询。
- **不得**为每个任务单开一条 SSE。

## 5. 内容浏览

| 方法 | 路径 | 参数 | 响应 |
|---|---|---|---|
| GET | `/api/cache/<key>` | `key` ∈ pagecache.KEYS | 命中 `{ok:true, saved_at, data}`；miss `{ok:false}`（仍 200） |
| GET | `/api/history` | `page≥1, size 1–100` | `{ok, items}`；服务端分页，不落缓存 |
| GET | `/api/follow-updates` | `force?` | `{ok, items}`；落缓存 |
| GET | `/api/home-feed` | `fresh_idx≥1, ps 1–30` | `{ok, items}`；首屏非空时落缓存 |
| GET | `/api/fav-folders` | — | `{ok, folders}` |
| GET | `/api/fav-seasons` | — | `{ok, seasons}` |
| GET | `/api/season-content` | `season_id` | `{ok, items}` |
| GET | `/api/fav-content` | `media_id`（兼容 `fid`） | `{ok, items}` |
| GET | `/api/fav-folder-covers` | — | `{ok, covers}`；内存缓存 10 分钟 |
| GET | `/api/followings` | `force?` | `{ok, items, total, local_ups, truncated}` |
| GET | `/api/watchlater` | — | `{ok, items}` |
| GET | `/api/search` | `type=video\|user, q≤100, page≤50` | `{ok, type, q, items}` |
| GET | `/api/relation/status` | `mids=1,2,3`（≤200，≤4608 字符） | `{ok, logged_in, source?, statuses:{mid:bool}}` |
| POST | `/api/relation/modify` | `{mid, action: follow\|unfollow}` | `{ok, mid, action}` |

**约束**

- 关注状态批量查询**不复用** `/x/relation/relations`（实测反复 412，会触发全局冷却），而是用 10 分钟关注列表缓存做本地匹配。
- 未登录时 `relation/status` 返回 `{ok:true, logged_in:false, statuses:{}}`，不打断整页渲染。
- 外部 URL 只接受 HTTP(S)，前端渲染前必须转义。

## 6. 订阅（UP / 合集）

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/up-list` | — | `{ok, ups:[{mid,uname,face,quality,added_at?,fetched_at}], collections:[{..., seen_count}]}` |
| POST | `/api/up-list/add` | `{input: 主页URL\|mid}` | `{ok, up}`；已存在且游标齐全时直接返回（不打上游） |
| POST | `/api/up-list/remove` | `{mid}` | `{ok}` |
| POST | `/api/up-list/set-quality` | `{mid, quality}` | `{ok}`；空串=最高 |
| POST | `/api/up-list/reset-seen` | `{mid}` | `{ok}`；清游标，下轮以当前最新为基线 |
| POST | `/api/up-list/check` | — | `{ok, started, message}`；忙时 `started:false`，不排队 |
| POST | `/api/collection/add` | `{kind: season\|fav, id, title?, cover?, quality?}` | `{ok, collection, baseline_count, already?}` |
| POST | `/api/collection/remove` | `{kind, id}` | `{ok}` |
| POST | `/api/collection/set-quality` | `{kind, id, quality}` | `{ok}` |
| POST | `/api/collection/reset-seen` | `{kind, id}` | `{ok}`；下轮以当前全部条目重建基线 |

**语义**

- 「加入清单」= 自动下载该 UP 的新投稿；添加时以当前最新投稿为基线，不补历史。
- 首次订阅合集/收藏夹会拉全集建立基线；拉不到就**明确失败**（否则会把整个合集一次性下完）。
- 空合集拒绝订阅（空基线会让之后新增被当基线吞掉，追更静默失效）。

## 7. 在线播放与本地播放

| 方法 | 路径 | 参数 | 响应 |
|---|---|---|---|
| GET | `/api/online/qualities?url=` | B 站视频页 URL | `{ok, title, duration, qualities:[{label, height, token}], audio, resume:{position, duration, updated_at, source}}`；`token`/`audio` 是内存 token，不是 CDN 地址；`resume` 恒存在，`position=0` 表示从头 |
| POST | `/api/online/progress` | `{url, position, duration}` | `{ok:true, saved:true}`；保存失败回 200 + `{ok:true, saved:false, reason}`；参数非法 400。只写本机、不回写 B 站、不发心跳 |
| GET | `/online/stream/<token>` | `Range` 可选 | 媒体字节流；透传 Content-Type/Length/Range/Accept-Ranges/ETag/Last-Modified |
| GET | `/api/play/resolve?url=` | 视频 URL | `{ok, stream:"/api/stream/<id>", task_id, ...}`；未下载 404 `not_downloaded` |
| GET | `/api/stream/<task_id>` | `Range` 可选 | 本地文件流（werkzeug conditional） |

**约束**

- `/api/online/qualities` 只接受 B 站视频页（输入闸门）；返回的 token 只能在本进程兑换。
- `resume.source` 取 `local` / `server`；`server` 的 `updated_at` 是「首次观测到这个位置值」的时刻（上游只给位置、没有时间戳）。
- `/api/online/progress` 只落 `data/play-progress.json`，按账号安全键分桶；进度是旁路，**写不进去也不让播放报错**。
- `/online/stream` 固定补 Referer/UA；403 时 3 秒冷却内重签一次；token 过期 404。
- 本地流只服务 `playable_media`（mp4/m4v/webm）；mkv 等提示用系统播放器。

## 8. 配置与桌面

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/config` | — | `{ok, download_dir, max_concurrent, ratelimit_mbps, theme, save_danmaku, save_subtitle, save_cover, sort_by_up, notify, auto_refresh_minutes}` |
| POST | `/api/config` | 任意子集 | `{ok, ...全量配置}`；非法 400 `invalid_config`；写盘失败 500 |
| GET | `/api/app/update-check` | — | `{ok, update_available, current_version, latest_version, latest_is_prerelease, release_url, reason, message, checked_at, from_cache}`。**仅在用户主动触发时出网**；失败也回 200 + `{ok:false, reason}`（`timeout` / `network_error` / `rate_limited` / `redirect_blocked` / `invalid_version` / `unavailable` …）。不经 B 站的请求 governor |
| GET | `/api/app/info` | — | `{ok, app_version, yt_dlp_version, ffmpeg {ok, version}, python_version, packaged}`；ffmpeg 检测由桌面壳提供（路由层不起子进程），结果不含可执行文件路径 |
| POST | `/api/app/quit` | — | `{ok}`；仅打包版；写 `quit.request` |
| GET | `/api/health` | — | `{ok, version, packaged, notices[], notice_count, ffmpeg}`；启动自检（损坏备份 / 语义损坏备份 / 容量超限 / schema 迁移 / fsync 失败 / 下载目录不可用回退）只进内存、不落盘，由本接口暴露 |
| GET | `/api/diagnostics` | — | 诊断快照（纯聚合层）：应用/yt-dlp/ffmpeg/Python 版本、启动告警、认证来源与是否登录（**不含 fingerprint/incarnation/generation**）、governor 冷却与计数、追更最近一轮、任务统计、下载目录可写性与剩余空间、最近若干条**脱敏**错误。**零上游请求、零出站**；家目录折叠为 `~`；凭据参数、16 位以上 hex、9 位以上数字在错误文本里一律替换 |

**配置写语义**：未知键忽略；任一字段非法则整体不写；写盘成功后才切换运行时值。

## 9. 前端调用约定

- 统一走 `static/js/net.js` 的 `getJSON/postJSON/postText/postEmpty`；错误抛 `HttpError`（带 `status`、`code`、`retryAfter`）。
- 所有列表页加载用 `AbortController` + sequence 守卫；旧响应不得落地。
- 认证变化（`auth:changed`）时清空账号绑定视图与选择集。
- `/api/cache/<key>` 的 miss 是 2xx，调用方必须用 `ok` 判断，不能只看 HTTP 状态。

## 10. 兼容与演进

- 加字段：向后兼容，前端忽略未知字段；不改既有字段语义。
- 改字段语义/删除字段：属于破坏性变更，必须同时改前端、测试、本文，并在 CHANGELOG 写明。
- 新错误码：必须在前端有明确文案分支；未知 code 回落到 `error` 文案。
- 路由路径含 `<task_id>` 的一律只接受字符串，长度 ≤256。
