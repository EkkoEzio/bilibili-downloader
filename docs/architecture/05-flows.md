---
doc: architecture/05-flows
title: 关键链路
status: current
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 改下载/播放/追更/登录主流程、加分支或失败路径
---

# 关键链路

> 每条链路都按「触发 → 编排 → 落盘/返回 → 失败分支」写。括号内是事实源文件；
> 改动前先确认自己动的是哪一步，以及那一步的不变量（见 [模块手册](01-backend-modules.md)）。

## 1. 单视频下载

```
前端「新建下载」粘贴 URL
  → POST /api/parse {url}
      parsing.parse_video → 标题/封面/UP/时长/formats
  → 用户选档位 → POST /api/download {url,label,page,uploader_mid}
      app: find_active_by_url 快速预查（同 URL+label+page 的活跃任务 → 409）
      downloader.start_download
          → parse_part / parse_video（补 formats）
          → _new_task：uuid4 task_id + artifact_set_id + artifact_root + 空 manifest
          → create_tasks_if_absent（持久化锁内：容量检查 + 活跃去重 + 整表原子写）
          → 入内存 + 注册 runtime + queue.put
      → {ok, task_id}
  → 前端跳下载记录页；SSE 开始推送
```

**worker 执行**（`downloader._run_download`）：

1. 队列中等待时可能已取消/删除 → 先检查，终态直接返回。
2. `formats` 为空则自行解析；标题只在缺失/占位时补（**绝不二次覆盖**，避免「页面 A、磁盘 B」）。
3. `best_video_audio_choice` + `resolve_quality_label` 把档位解析成实际 format 串。
4. 最多 3 次尝试：每次新建 `YoutubeDL`、重置 progress hook、等 `governor.wait("media")`、等完再查取消。
5. 成功后：
   - `files.align_task_file` 对齐文件名并刷新 manifest；
   - 可选保存弹幕（新增 sidecar，再刷一次 manifest）；
   - 统计文件族字节数；
   - 确认 manifest 里有且只有一条 media（否则 `failed`「下载命令成功，但无法确认安全落盘媒体」）；
   - 写 `done` + `downloaded_bytes` + `finished_at` + `progress=100` + manifest；
   - 落盘成功后发完成通知（通知失败不影响任务状态）：macOS 走 terminal-notifier（点击 Finder 显示），其余平台走 `desktop.notify` → 常驻托盘（Windows 为 Shell_NotifyIcon）。

**解析结果复用（2026-11-30 TECH-06）**：`/api/parse` 与 `/api/download` 按「认证上下文 + 种类 + URL」共用一份 10 分钟缓存，下载前不再重复提取；多 P 时也不额外逐 P 提取。

**批量轻路径**：多链接批量解析时，纯 BV 视频链接走 `view` 接口（受 governor 治理，实测 0.43 秒/个，对照 yt-dlp 完整提取约 2.5 秒/个——快 5.8 倍）；多 P 由 `view.pages` 展开，不逐 P 提取。轻路径失败（番剧、非 BV 链接、上游异常）回落 yt-dlp；`UpstreamRateLimitError` 直接上抛不回落（回落只会再撞一次风控并白烧一次提取）。输入超过 100 项在**解析之前**就拒绝。

**失败分支**

| 分支 | 结果 |
|---|---|
| 创建时解析失败 | 不创建任务；路由返回错误（多为 500 `internal_error`） |
| 入队后补解析失败 | 任务 `failed` + 错误原因 |
| 用户取消 | `cancelled`，不重试 |
| 上游 412/429 | 立即 `failed`（账号冷却期不继续制造请求） |
| 普通异常 | 重试 2 次（退避 4s/6s），耗尽 `failed` |
| 落盘成功但媒体无法确认 | `failed`，保留文件与记录，交给用户处理 |
| 服务重启 | 活跃态 → `interrupted`，不自动续传 |

**相关不变量**：INV-TASK-02（durable-first）、INV-TASK-04（manifest 事实源）、INV-DL-02（终态一并提交）、INV-DATA-05（进度单调）。

## 2. 批量下载

```
POST /api/batch/parse {url|urls}
  → resolve_playlist 展开；累计 >100 → 400 too_many_items
  → 单项失败以占位项返回（不中断整批）

POST /api/batch/download {items[1..100], label}
  → 逐项校验 url/title/page/thumbnail/uploader/uploader_mid/duration/bvid/source/auto_attempt
  → downloader.start_batch
      → 为每项构造 _new_task
      → create_tasks_if_absent(全部候选)：
          容量/去重在同一临界区；任一越界整批拒绝
      → 原子写成功 → 全部入内存 → 逐条入队
  → {task_ids, count}
```

**注意**：批量不保证「全部成功」；已存在的活跃任务会被去重跳过，返回值只含**本次真正创建**的 task_id；调用方按提交数与 `count` 之差判断被去重跳过。

## 3. 取消

```
POST /api/cancel/<task_id>
  → taskstore.request_task_cancellation
      在 _persist_lock → _tasks_lock 锁序下生成候选快照（status=cancelling, cancel=true）
      原子写 tasks.json
      写成功 → 才在原任务字典上发布 status/cancel
      写期间任务已终结/被替换 → 以当前任务表校正磁盘，返回未取消
  → worker 下一帧（progress hook 或 attempt 循环）看到 cancel：
      progress hook 抛 DownloadCancelled 立即中止
      _finalize_cancelled：非终态 → cancelled
```

**失败姿态**：取消写盘失败 → 明确错误，worker 看不到取消标志；不得返回虚假成功。

## 4. 删除（含文件）

```
POST /api/task/delete {ids, delete_file}
  → downloader.delete_tasks_detailed
      1. 活动任务：持久化取消意图
      2. 不持任务表锁，等待对应 runtime 静默（10s 超时）
         超时/无 runtime 证明/仍活动 → 保留记录与文件
      3. 在 artifact_lifecycle 锁内读最新任务与 manifest
      4. 先持久化「移除这些记录后的完整表」
      5. 移除内存记录
      6. 按 manifest 白名单删文件（每次 unlink 前复验下载根边界）
  → {count, requested_count, retained_count, file_deleted_count, file_skipped_count, file_failed_count, partial}
```

**绝不删除**：下载根本身、根外路径、根内 symlink 指向根外、manifest 未列出的文件、legacy 任务主媒体候选不唯一时的任何文件。

## 5. 重新下载

```
POST /api/task/<id>/redownload
  → 校验状态 ∈ {failed, interrupted, cancelled}，否则 400 invalid_state
  → 取原 url / label / page / uploader_mid
  → start_download(...) 建一条新任务（新 task_id、新 artifact_set_id）
  → 旧记录保留，不覆盖旧产物
```

失败：同档活跃任务 → 409 `duplicate_task`；重解析失败 → 502 `parse_failed` + 原因。

**设计理由**：自动重试只有 2 次；耗尽后用户必须还有「再来一次」的出路。这是任务模型层面的缺口，不是 UI 装饰。

## 6. 自动追更（UP）

```
start_loop 启动即跑首轮（跑→睡），之后每 config.AUTO_REFRESH_MINUTES 一轮（≥10 分钟）
  → try_reserve_refresh()：非阻塞原子预约；失败直接跳过（不排队）
  → refresh_once()
      对每个 UP（串行，间隔 ≥5s）：
          fetch_new(mid, last_seen)
              ps = 刚拉过(24h) ? 5 : 15
              按 pubdate 倒序翻页（最多 3 页）
              合并去重；跨过旧游标即停
              ┌ 首页锚点变了 → 冻结 head_repair_until_pn，从第 2 页连续修复
              └ 未跨过旧游标 → 保存 scan 续扫点，不推进 committed 游标
          新条目 → 过滤已下载 → start_batch(source=auto_refresh)
          分 P 抽查（游标提交之后）：候选 = 该 UP 任务史里的 bvid，LRU 选 1 个
              → fetch_video_view(1 次/UP/轮) → 首次只记 pages；pages 变大才入队新增分 P
      每个 UP 处理完即提交其游标；全部完成后写本轮状态
  → 释放预约（终态状态写完才释放）
```

**失败与恢复**

| 情况 | 行为 |
|---|---|
| 上游限流返回空 | 不动 `last_seen`（不丢数据），本轮记错误 |
| 撞上 412/429 冷却 | 本轮立即短路剩余 UP 与合集，只打一条 WARNING；状态记 `last_rate_limited` / `cooldown_until`，游标不动（INV-AR-06） |
| 网络异常（连接失败/超时，非限流） | 单轮只记 WARNING、本轮继续；连续 2 轮网络异常才短路本轮剩余订阅（防抖动断更，也防空转） |
| 单 UP 扫描超过 500 项 | 明确失败，不裁旧项、不推进游标 |
| 新投稿已有手动任务在跑 | 本轮不推进游标，留待下一轮（避免该稿永久漏） |
| 任务失败/中断 | 从持久任务史按指数退避重试（10min → 24h，最多 8 次），不靠高频重扫 |
| 手动触发撞上进行中 | `started:false`，不排队、不改写上一轮状态 |

**手动入口** `POST /api/up-list/check`：必须先成功预约业务锁，再登记线程并返回 `started=true`；线程启动失败释放预约。

## 7. 合集 / 收藏夹订阅

```
POST /api/collection/add {kind, id, title, cover, quality}
  → 已订阅 → 直接返回 already:true（不拉上游）
  → 拉全集条目建立基线（拉不到 → 502 baseline_failed；翻页上限用尽 → 400 collection_page_limit，不建订阅）
  → 基线为空 → 400 empty_collection（否则之后新增会被当基线吞掉）
  → add_collection(kind, id, seen_bvids=baseline)
  → {baseline_count}
```

之后每轮追更：拉当前条目 → **当前条目 >500 时该合集本轮失败**（其余订阅继续；不截断后假装完成）→ 与 `seen_bvids` 求差 → 新条目入队 → 提交新基线（存储按 500 滚动截断、保留最新；被挤出且仍在合集的旧条目会重新入队，这是滚动窗口的已知代价）。首次基线超过 500 会拒绝订阅（`collection_too_large`）；收藏夹 26 页 / 合集 30 页读不完时明确失败，不把已读部分当全集。`reset-seen` 清空基线，下一轮以当前全部条目重建（不会立刻重下历史）。

## 8. 在线播放

```
点击封面播放键
  → GET /api/online/qualities?url=...
      input_url_allowed(url)  ← 输入闸门
      online.resolve(url)
          ├ 解析缓存命中（键 = 认证上下文 + URL；10 分钟，只缓存成功）
          ├ 直连：fetch_video_view + fetch_playurl（约 0.5s）
          │    → 逐轨 stream_url_allowed(直链)  ← 回源闸门
          │    → 每轨 _register_track(token)：headers + 认证上下文
          │    → 单轨被拒：跳过该轨并记录主机名
          │    → 全部视频轨被拒：抛 StreamHostNotAllowedError
          │         → resolve 仍试一次 yt-dlp（两条路径可能落到不同 CDN 族）
          │         → yt-dlp 也被拒才抛给路由 → 502
          └ 直连其他失败（番剧/结构变化/风控）→ yt-dlp 回落
      → {ok, title, duration, qualities:[{label, height, token}], audio, resume}
  → <video src="/online/stream/<token>">
    <audio src="/online/stream/<audio>">
      lookup(token)：滑动续期（30 分钟；绝对上限 105 分钟）
      补 Referer/UA → 转发 CDN（Range 透传）
      主直链节点级失败 → 备用直链逐条回落，粘住新节点
      403 → 3 秒冷却内重签一次 → 仍失败 502
  → 前端按同一时间轴同步音画：
      偏差 <0.25s 不动；0.25–0.6s 用 1±0.15 倍速微调；>0.6s 硬 seek
      画面因缓冲停住（播放中途的 waiting）→ 音轨跟着暂停
      画面恢复（playing 且可播）→ 音轨对齐画面位置后续播
```

**画面停顿联动（2026-12-08）**：只操作音轨，从不调用画面的 play()/pause()。起播 / 跳转后的等待不联动（两条轨都在起跑，由浏览器让它们一起等）。停顿期间用户按播放键 = 暂停，两条轨都明确停住。曾加过「音轨停住就暂停画面」的反向联动，真实浏览器回归实测它会和起播逻辑形成死循环（22 秒约 4.6 万次播放/暂停），已删除。

**缓冲连击自动降档（2026-12-08）**：播放中途画面缓冲余量 ≤1.5 秒的停顿记一次；45 秒内 ≥2 次就自动降一档并提示，每次播放最多降 2 档，最低档不再降；跳转进度条后 3 秒内的等待不计；用户在本次播放里亲手选过清晰度则不再自动降。

**断流自恢复**：`<video>/<audio>` 报错 → 重新请求 qualities → 保留当前时间续播（额度 2 次，`onplay` 回满）。取流侧主直链失败自动按序回落 playurl 携带的备用直链并粘住新节点（403 仍走重签、不走回落）。

**为什么不用 iframe**：跨站 Cookie 被浏览器拦截，B 站只认匿名身份，档位被压到 360P/480P；且进度条、倍速都由对方控制。

## 9. 本地播放

```
点击已完成任务的播放键（或标题）
  → GET /api/play/resolve?url=   （卡片只有 URL 时）
      或已知 task_id 直接 /api/stream/<task_id>
  → taskstore.playable_file(task_id)：manifest/legacy 解析出可播媒体
  → send_file(conditional=True) → werkzeug 处理 Range/206
```

**边界**：只服务 `.mp4/.m4v/.webm`；mkv 等提示用系统播放器；文件不存在 404 `media_not_found`。进度/倍速/音量存 `localStorage`，本地视频从上次位置续播。

## 10. 登录

### 10.1 扫码

```
GET /api/login/qrcode → B 站 generate 返回 url + qrcode_key
GET /api/login/qrcode-image?url=... → 后端画码（只允许 B 站 HTTPS 域名）
GET /api/login/qrcode/poll?key=...（前端轮询）
  → 86101 未扫码 / 86090 已扫码待确认 / 86038 过期 / 0 成功
  → 成功：保存会话凭据 sess.json（yt-dlp 用按上下文导出的 qr-cookies*.txt）→ 推进 generation（同一 incarnation）→ 返回 ok
```

前端用独立 sequence + AbortController；退出/切来源/导入/可能保存会话的 poll 共享单调 mutation owner，迟到响应不得覆盖新 UI。

### 10.2 Edge

```
POST /api/login/use-browser
  → select_browser()：只提交 source=browser + 推进 generation（本请求不提取 Cookie）
  → 后续请求 get_cookiejar：
      browser_cookies.list_profiles()（Local State + 目录兜底）
      → 逐个 profile 用 yt-dlp 提取，取第一个带 SESSDATA 的（结果缓存 300s）
  → 失败：请求表现为未登录/明确提示（未在 Edge 登录 / 多 profile 均无 / Windows 加密解不开）
```

### 10.3 cookies.txt

```
POST /api/login/cookie-txt（≤1 MiB）
  → 解析 Netscape 格式，必须含 SESSDATA
  → 保存 → 推进上下文
```

**切换/退出**：串行化凭据文件 + 上下文 + 内存缓存提交；失败不得宣称成功；退出会推进 generation（同一 incarnation），但**不清** B 站风控冷却。

## 11. 启动、重启与中断

```
启动.command / desktop.main
  → 实例锁（失败：报告占用者并退出；桌面版改为连已有实例）
  → 配置/日志/页面缓存清理
  → auto_refresh.start_loop()
  → 源码态 Flask.run(threaded=True)；桌面态 werkzeug make_server(threaded=True)
```

**重启语义**：`_load_persisted` 把所有 `ACTIVE` 任务改标 `interrupted`（error=服务重启,任务中断），**不续传**。重启前应确认没有活跃任务；这是终态，用户可「重新下载」。

**桌面退出**：`POST /api/app/quit` → 写 `quit.request`（含 PID）→ 守护线程优雅停服 → 关窗 → 退出；不直接 `os._exit`，以免打断持久化。

## 12. 打包态运行

```
双击 .app / .exe
  → runtime_paths.is_frozen() == True
  → 数据目录 = 用户目录（不是 bundle 内）
  → 单实例：已有则打开客户端窗口；否则选端口起服务
  → 窗口关闭 = 隐藏；托盘可唤回；退出走抽屉或托盘
```

详见 [打包与发版](08-packaging-release.md)。

## 13. 链路与测试对照

| 链路 | 主要测试 |
|---|---|
| 单视频/批量下载、重试、取消、删除 | `tests/test_downloader.py`、`tests/test_filename_alignment.py` |
| 任务持久化、容量、manifest | `tests/test_downloader.py`、`tests/test_storage.py` |
| 追更、游标、续扫、退避 | `tests/test_auto_refresh.py`、`tests/test_up_list.py` |
| 登录/认证上下文/缓存隔离 | `tests/test_auth.py`、`tests/test_browser_cookies.py` |
| 路由契约、错误码、SSE、前端拼接 | `tests/test_app.py` |
| 清晰度归一 | `tests/test_quality.py` |
| 文件名/BV/弹幕 | `tests/test_extras.py` |
