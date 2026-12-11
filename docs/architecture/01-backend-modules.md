---
doc: architecture/01-backend-modules
title: 后端模块手册
status: current
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 增删模块、改公开函数签名、改模块不变量、改锁纪律
---

# 后端模块手册

> 每个模块按同一模板：**职责 → 关键接口 → 不变量 → 失败姿态 → 改动影响面**。
> 找不到某个行为时，先看模块 docstring；本项目大量「为什么」写在代码注释里，改之前必读。

## 0. 模块一览

| 模块 | 一句话 | 层 |
|---|---|---|
| `app.py` | Flask 路由、同源守卫、统一错误、SSE、日志 | 接口层 |
| `config.py` | 运行时配置（表驱动校验/持久化）与端口 | 基础 |
| `runtime_paths.py` | 数据目录/锁路径的唯一来源（零依赖） | 基础 |
| `storage.py` | JSON 原子替换、受限读取、损坏备份 | 基础 |
| `instance_lock.py` | 工作区单实例 OS 文件锁 | 基础 |
| `bilibili_auth.py` | 凭据来源、认证上下文、CAS、Cookie 导出 | 领域 |
| `browser_cookies.py` | Edge 多 profile Cookie 提取 | 领域 |
| `bilibili_api.py` | B 站读接口 + 关注/搜索缓存 + 写操作 | 领域 |
| `online.py` | 在线播放直链解析 + token 化转发 | 领域 |
| `parsing.py` | yt-dlp 解析与播放列表边界 | 领域 |
| `quality.py` | 清晰度归一与档位解析 | 纯函数 |
| `extras.py` | 文件名、BV/分P、弹幕工具 | 工具 |
| `up_list.py` | UP 清单、复合游标、合集订阅 | 状态 |
| `pagecache.py` | 认证命名空间页面缓存 | 状态 |
| `taskstore.py` | 任务表、persist、manifest、安全删除、统计 | 状态（核心） |
| `files.py` | 落盘对齐、改名冲突、文件管理器唤起 | 执行 |
| `downloader.py` | worker/gate、yt-dlp 执行、重试、取消、删除编排 | 执行（核心） |
| `auto_refresh.py` | 原子预约、追更扫描、游标、退避 | 调度 |
| `request_governor.py` | 直接 HTTP 调用的并发/间隔/冷却 | 基础设施 |
| `cleanup.py` | 残留文件扫描与清理（PROD-13） | `cleanup` |
| `desktop.py` | pywebview 壳、托盘、退出编排 | 入口 |
| `update_check.py` | 检查更新：查 GitHub Releases 最新 tag 并与本地版本比较 | 领域 |

---

## 1. app.py — 接口层

**职责**：把 HTTP 请求翻译成业务调用，把异常翻译成稳定错误码。除路由外只有守卫、参数校验、SSE 生成器、日志配置。

**关键接口**

| 名称 | 作用 |
|---|---|
| `local_request_guard`（before_request） | Host 必须 loopback；`Sec-Fetch-Site` 只能是 `same-origin`/`none`；`Origin`/`Referer` 必须同源；三者皆缺放行（curl / test_client） |
| `api_errors` | 把 `ApiError`/`TaskCapacityError`/`UpListCapacityError`/`AuthContextChangedError`/`NotLoggedInError`/`UpstreamRateLimitError`/`VideoUnavailableError` 映射为稳定结构 |
| `_json_object` / `_string` / `_integer` / `_number` / `_boolean` / `_string_list` | 统一类型、长度、范围校验；错误带 `field` |
| `_request_auth_context` | 取当前认证快照的 context，传给业务函数 |
| `task_events` | 唯一聚合 SSE：snapshot → patch(1s 轮询 diff) → heartbeat(15s) |
| `_reserve_sse_slot` | 16 槽信号量；满则 503 `sse_capacity_exceeded` |
| `disable_api_caching` | `/api/*` 一律 `no-store` |

**不变量**

- **INV-API-01**：所有 `/api/*` 错误都是 `{ok:false,error,code}`，未知异常固定 `internal_error`，不回显堆栈/上游 URL/凭据。
- **INV-API-02**：路由不直接改 `taskstore._tasks`，不直接 `unlink` 文件，不直接 `requests.get` 打 B 站。
- **INV-API-03**：`/online/stream/<token>` 故意不在 `/api/` 前缀下——它需要浏览器缓存片段；搬进 `/api/` 会让每次拖动重新拉流。
- **INV-API-04**：SSE 只有一条聚合流；不得为单任务新增长连接。

**失败姿态**：输入错误 400（`field` 指明字段）；未登录 401 `auth_required`；认证竞态 409 `auth_context_changed`；重复任务 409 `duplicate_task`（带现有 `task_id`）；容量 409（带 `capacity/limit/current/requested`）；风控 429 + `Retry-After`；视频不可播 404 `video_unavailable`；流白名单 502 `stream_host_not_allowed`。

**改动影响面**：改路由签名要同步 `static/js/**` 调用点与 `tests/test_app.py`（它用整包前端拼接串做子串断言）；改错误码要同步前端 `net.js` 的分支与文档 [API 参考](04-api.md)。

---

## 2. config.py — 运行时配置

**职责**：表驱动地声明所有用户可配项；启动宽松兜底、写入严格校验；原子落盘成功后才切换运行时值。

**关键接口**

| 名称 | 说明 |
|---|---|
| `get_config()` | 返回全部可配项（序列化后） |
| `set_config(patch)` | 部分更新；未知键**忽略**；任一字段非法则整体不写；写盘失败返回 `persist_error` |
| `get_ratelimit_bytes()` | `ratelimit_mbps × 1024 × 1024`，0 → `None` |
| `PORT` | `BD_PORT` 解析，非法/越界回退 5050 并 warning |
| `BIND_HOST` / `TRUSTED_HOSTS` / `ACCESS_TOKEN` | `BD_HOST` / `BD_TRUSTED_HOSTS` / `BD_ACCESS_TOKEN` 解析（ADR-0014）；非法项丢弃并 warning |
| `validate_server_mode()` | `BD_HOST` 非回环时强制校验口令 + 白名单，缺一 SystemExit 拒绝启动（app.py `__main__` 调用） |

**字段表**（`_FIELDS`）：`download_dir`（目录，自动创建）、`max_concurrent`（1–4，默认 2）、`ratelimit_mbps`（0–1e9）、`theme`（light/dark/auto）、`save_danmaku`、`save_subtitle`、`save_cover`、`sort_by_up`、`notify`、`auto_refresh_minutes`（10–360，默认 30）。

**不变量**

- **INV-CFG-01**：`DOWNLOAD_DIR` / `MAX_CONCURRENT` / `RATELIMIT_MBPS` 是运行时可变的，必须 `import config` 后访问 `config.XXX`；`from config import XXX` 会拿到启动快照。
- **INV-CFG-02**：配置先写盘、后改运行时值；写失败不得声称成功。
- **INV-CFG-03**：加字段只改 `_FIELDS` 一行 + 默认值常量，不要散落校验。

**失败姿态**：启动时非法值静默回默认（并 warning）；运行时非法值 400 `invalid_config`；磁盘失败 500 `config_persist_failed`。

---

## 3. runtime_paths.py — 路径唯一来源

**职责**：零依赖地决定「源码态用项目 data/，打包态用系统用户数据目录」。`instance_lock` 与 `config` 都从这里取，禁止第二份路径逻辑。

**关键接口**：`is_frozen()`、`bundle_root()`、`base_dir()`、`data_dir()`、`ensure_data_dir()`、`bundled_bin_dir()`。

**不变量**

- **INV-PATH-01**：源码态 `data/` 在仓库内；打包态 macOS `~/Library/Application Support/BiliDownloader`，Windows `%APPDATA%\BiliDownloader`；`BD_DATA_DIR` 可覆盖。
- **INV-PATH-02**：不得在别的模块再写一份数据目录推断（历史上 `instance_lock` 自写 `data/app.lock`，打包后与 config 分叉）。

**为什么**：`.app` 与 Program Files 只读，写入会破坏签名；onefile 的 `__file__` 在临时目录，退出即销毁，登录态每次归零；同机多用户共用数据目录会互相暴露 SESSDATA。

---

## 4. storage.py — JSON 持久化原语

**职责**：所有 JSON 文件的原子写、受限读、语法损坏备份。

**关键接口**：`write_json(path, data, indent=None, mode=None, fsync=None) -> bool`；`read_json(path, default=None, max_bytes=None)`；异常 `JsonReadLimitError`；启动自检 `record_startup_notice(kind, detail, **extra)` / `get_startup_notices()` / `clear_startup_notices()`；常量 `STARTUP_DATA_ERROR_MARKER`。

**不变量**

- **INV-STORAGE-01**：写 = 同目录 `.tmp` + `os.replace`；`allow_nan=False`（NaN 会让浏览器 `JSON.parse` 永久失败）；失败清理临时文件并返回 False，不抛。
- **INV-STORAGE-02**：读超 `max_bytes` 抛 `JsonReadLimitError`，**不改名、不截断**；只有解析/编码损坏才改名 `.corrupt-<ts>`。
- **INV-STORAGE-03**：`OSError`（权限/IO 故障）必须上抛，绝不能当成损坏备份后按空数据覆盖真实状态。
- **INV-STORAGE-04**：敏感文件（`tasks.json` / `up_list.json` / `config.json` / `sess.json` / `auth-context.json`，按**文件名**匹配，源码态与打包态同一套规则）落盘时先 fsync 文件内容再 `os.replace`，替换后再 fsync 父目录；macOS 走 `F_FULLFSYNC`，不支持时降级为普通 fsync。**fsync 失败不得把已成功的写入报成失败**（内容已落盘，只是失去断电保护）——记 error 日志与一条启动自检即可。派生数据（页面缓存）不 fsync。
- **INV-STORAGE-05**：启动自检条目（损坏备份 / 容量超限 / schema 迁移 / fsync 失败）只进内存不落盘，由 `GET /api/health` 暴露；状态文件超出安全上限时 `app.py` 与 `desktop.py` 抛带 `STARTUP_DATA_ERROR_MARKER` 的 `SystemExit`，桌面壳据此弹系统提示而非当成「已有实例」开客户端窗口。

**改动影响面**：任何「读回来是 None 就重建」的调用方，都要确认自己没有把 IO 故障当空状态。

---

## 5. instance_lock.py — 单实例

**职责**：工作区级 OS 文件锁，锁文件 `<data>/app.lock`；进程退出由内核释放。

**关键接口**：`acquire_instance_lock()`（失败抛 `AlreadyRunningError`，含占用者描述）、`release_instance_lock()`、`_owner_description()`。

**不变量**

- **INV-LOCK-01**：必须在读取/迁移任何运行态数据之前获取（`app.py` 顶部第一件事；`taskstore` 导入时再获取一次，同进程幂等）。
- **INV-LOCK-02**：锁是工作区边界，不是用户级边界；复制仓库即形成另一个锁域。
- **INV-LOCK-03**：不要用 pidfile 替代；pidfile 无法覆盖异常退出与 PID 复用。

---

## 6. bilibili_auth.py — 认证上下文

**职责**：三种凭据来源（qr / browser / cookie_file）统一成**认证上下文**，并提供快照、CAS 提交、Cookie 导出、登录状态查询。

**关键接口**

| 名称 | 说明 |
|---|---|
| `qrcode_generate()` / `qrcode_poll(key)` | 生成/轮询二维码；`qrcode_poll` 只返回状态与内部凭据，**保存由路由在成功后调 `save_session` 完成** |
| `select_browser()` | 选择 `browser` 来源；真正的多 profile 提取在 `get_cookiejar` 请求时发生 |
| `import_cookies_txt(text)` | 解析 Netscape 文本，必须含 SESSDATA |
| `logout()` | 清凭据 + 推进 generation（同一 incarnation）+ 清内存缓存；**不清** B 站风控冷却 |
| `get_auth_context()` / `get_auth_snapshot()` | 返回 context；后者同时返回 cookiejar（绑定同一快照） |
| `is_auth_context_current(ctx)` / `commit_if_current(ctx, fn)` | CAS：提交前后校验上下文未变，变了抛 `AuthContextChangedError` |
| `get_ytdlp_cookie_arg(ctx)` | 给 yt-dlp 的参数：qr 与 cookie_file 都返回**一次性 0600 临时副本**（`ytdlp-cookie-<uuid>.tmp-<pid>`），绝不把 QR 导出文件或用户导入的 cookies.txt 原件交给 yt-dlp（其 close() 会非原子回写 cookiefile）；browser 走 `cookiesfrombrowser`。副本登记在模块级 `_cookie_copies`，三个时机回收：save_session/logout/clear_session 全清（含前缀 glob 兜底扫残留）、每次调用顺带回收超龄（6 小时）、启动清理上次进程残留 |
| `get_login_status()` | 调 nav，只返回非敏感字段 |

**上下文结构**：`{source, fingerprint, incarnation, generation, authenticated}`。`fingerprint` = SHA-256(`bilibili-account:<mid>`) 或来源级 SHA-256；`incarnation` = 32 hex；`generation` 单调递增。

**不变量**

- **INV-AUTH-01**：凭据文件、认证上下文、内存缓存三者必须**一起**提交或一起不提交；失败不得宣称成功。
- **INV-AUTH-02**：任何慢请求返回时必须校验 `is_auth_context_current`，变了返回 409，不把旧账号结果交给新账号。
- **INV-AUTH-03**：来源/账号变化沿用当前 incarnation、推进 generation；状态缺失/损坏/不可恢复才换新 incarnation。
- **INV-AUTH-04**：对外只暴露 `auth_source / account_fingerprint / auth_incarnation / auth_generation / authenticated`；绝不返回 SESSDATA / bili_jct / Cookie 内容。
- **INV-AUTH-05**：切来源或退出可以清请求间隔，但不能清账号级风控冷却。
- **INV-AUTH-06**：任何交给 yt-dlp 的 cookiefile 必须是一次性 0600 副本；QR 导出文件与用户导入的 cookies.txt 原件只读（yt-dlp 的 close() 会非原子回写 cookiefile）。副本创建失败 → 匿名降级（返回 `{}`）；副本 unlink 失败 → 静默留到下次回收。
- **INV-AUTH-07**：下载任务必须绑定**创建时的账号绑定键**（`source|fingerprint|incarnation`，**不含代际**）。执行时比对当前上下文，不一致 → 任务 `failed`（文案「登录状态已变化，请重新下载」）。**代际不能进这个键**：generation 在同账号重新登录、指纹升级时也会推进，用它绑定会让用户重新扫一次码就导致排队任务集体失败，而账号根本没变。**旧任务（无该字段）继续可下载**——「上下文未知」不等于「上下文已变」。
- 三种键的口径别混：**缓存命名空间**（`bilibili_api._context_key`，只认已确认身份，认不出就拒绝缓存）、**身份标记键**（`context_identity_key`，含代际，任何上下文都要有，匿名态也要能区分不同代）、**账号绑定键**（`context_account_key`，不含代际，用于任务归属）。

**失败姿态**：扫码过期 → 前端提示重生成；凭据落盘失败 → 500 `credential_persist_failed`；上下文竞态 → 409；副本创建失败 → 匿名降级（与 stale 上下文同一语义）。

---

## 7. browser_cookies.py — Edge 多 profile

**职责**：枚举 Edge 全部 profile，逐个用 yt-dlp 的 `cookiesfrombrowser=(edge, profile)` 提取，取第一个真正带 SESSDATA 的。

**关键接口**：`list_profiles()`、`has_bilibili_session(jar)`、`extract_cookies()`、`resolved_profile()`、`cached_profile()`。

**不变量**

- **INV-BROWSER-01**：不得依赖「最近写入的 Cookie 库」选 profile（yt-dlp 默认行为）；同一台 Edge 上登录态通常只在某一个 profile。
- **INV-BROWSER-02**：解析与下载必须用同一个 profile，否则「界面已登录、下载却匿名」。
- **INV-BROWSER-03**：不要自己实现 Chromium Cookie 解密；交给 yt-dlp（钥匙串、v10/v20 处理最完整）。
- **INV-BROWSER-04**：Windows Edge 127+ 的 App-Bound 加密多数解不开；失败时引导扫码/导入，不要假装可用。

---

## 8. bilibili_api.py — 账号 API

**职责**：封装 B 站读接口，统一注入认证 Cookie、走 governor、按认证上下文做内存缓存；写操作只有关注/取关。

**关键接口**（全部接受 `context=None`）

| 分组 | 函数 |
|---|---|
| 历史/待看 | `fetch_history`、`fetch_watchlater` |
| 收藏/合集 | `fetch_fav_folders`、`fetch_collected_seasons`、`fetch_season_content`、`fetch_fav_content`、`fetch_fav_folder_covers` |
| 关注 | `fetch_followings`、`fetch_followings_all(force)`、`modify_relation(mid, action)`、`fetch_follow_updates` |
| 首页/搜索 | `fetch_home_feed(fresh_idx, ps)`、`search_videos`、`search_users` |
| 播放解析 | `fetch_video_view(bvid)`、`fetch_playurl(bvid, cid)` |
| UP | `fetch_up_card`、`fetch_up_videos`、`register_up` |

**缓存**：关注列表 10 分钟（按 context key，写操作后主动作废）；搜索 5 分钟 / 最多 200 条；WBI 票据按 context 缓存（签名器 key 30 分钟，见 INV-BAPI-05）；`buvid3` 按 context 只驻内存。其余列表不在此层缓存，由路由层 `pagecache` 负责。

**不变量**

- **INV-BAPI-01**：所有直接 HTTP 必须走 `governed_get`；`kind="sensitive"` 用于 arc/search 等账号级接口。
- **INV-BAPI-02**：内存缓存键必须包含完整认证上下文；旧代响应不得覆盖当前缓存（`_commit_data_cache` CAS）。
- **INV-BAPI-03**：未登录抛 `NotLoggedInError`（路由转 401），不要返回空列表冒充成功。
- **INV-BAPI-04**：`modify_relation` 把 22013/22014（已关注/重复关注）按幂等成功处理。
- **INV-BAPI-05**：WBI 签名由 `_WbiSigner` 自实现（不再构造 yt-dlp 私有 `BiliBiliIE`）。取 key 的 nav 调用必须走 `governed_get`，key 按认证上下文缓存 30 分钟；上游报 key 失配（code -403 且 message 含 wbi/校验/verify，或 message 为空）时强刷一次重签，只重试一次。算法与 yt-dlp `_sign_wbi` 逐字节一致（`test_app.py` 有对拍）；`arc/search` 等空间接口带 `dm_img_*` 与按上下文缓存的 `buvid3`（只驻内存，`reset_data_caches` 清空）。
- **INV-BAPI-06**：`_paged_get` 在页数预算用尽而上游仍声明 `has_more` 时抛 `PagedFetchTruncatedError`，**不得返回已取部分**；唯一例外 `fetch_followings_all`（取回 `items` 并显式 `truncated:true`，前端有对应文案）。

---

## 9. online.py — 在线播放

**职责**：用应用登录态解析 DASH 直链，注册内存 token，按 Range 转发；不向页面暴露 CDN URL。

**关键接口**

| 名称 | 说明 |
|---|---|
| `input_url_allowed(url)` | 输入闸门：只接受 `bilibili.com` 视频页 |
| `stream_url_allowed(url)` | 回源闸门：只接受 B 站 CDN 主机族（含 PCDN） |
| `resolve(url)` | 解析并返回 `{ok, title, duration, qualities:[{label,height,token}], audio}`；缓存键为认证上下文 + URL，10 分钟，只缓存成功 |
| `lookup(token)` | 取 token 映射，**滑动续期**（30 分钟，绝对上限 105 分钟） |
| `open_upstream(token, range)` | 转发一跳；主直链节点级失败按序回落备用直链并粘住新节点；403 时冷却 3 秒内重签一次 |

**不变量**

- **INV-PLAY-01**：两道白名单必须分开。共用一份会让「补一个 CDN 域」=「对用户多开放一个可被 generic 提取器解析的站点」。
- **INV-PLAY-02**：单条轨被拒只跳过该轨并记录主机名；全部视频轨被拒抛 `StreamHostNotAllowedError`。`resolve` 会再试一次 yt-dlp（两条路径可能落到不同 CDN 族），仍被拒才由路由回 502。
- **INV-PLAY-03**：token 只存在于本进程内存；前端拿不到也构造不出 CDN 地址。
- **INV-PLAY-04**：TTL 必须滑动续期（取用即续），否则表现为「播一半自动暂停」。
- **INV-PLAY-05**：解析缓存按「认证上下文 + URL」隔离，A 账号的档位/token 不得给 B；直连与 yt-dlp 共享同一道回源白名单。

**失败姿态**：未登录/无档位 → 502 `no_stream`；地区限制/已删除 → 404 `video_unavailable`；token 过期 → 404 `token_expired`；上游 403 → 502；白名单 → 502 `stream_host_not_allowed`。

---

## 10. parsing.py — yt-dlp 解析

**职责**：把 URL 解析成 `{title, formats, ...}`；播放列表展开与容量边界。

**关键接口**：`parse_video_with_info`、`parse_video`、`parse_part(url, page)`、`resolve_playlist(url)`、`_ydl_opts`。

**不变量**

- **INV-PARSE-01**：`MAX_PLAYLIST_ITEMS = 100`；可以多取 1 项用于判断「实际超过」，但第 101 项不得提交给用户或任务队列。
- **INV-PARSE-02**：每次解析/下载 attempt 前等待 governor 的 `media` 间隔与冷却；但 yt-dlp 内部 HTTP 不逐请求经过 governor。
- **INV-PARSE-03**：解析是进程级 CPU 大户；后台预热必须单飞 + 同 URL 去重 + 缓存。
- **INV-PARSE-04**：yt-dlp 提取有**进程级并发上限**（`PARSE_CONCURRENCY=2`），所有入口共用；等待超过 `PARSE_QUEUE_TIMEOUT=30s` 抛 `ParseBusyError`（路由翻成 429 `parse_busy` + `Retry-After`），**不无限排队**。顺序是**先 governor 冷却、后抢闸门**——反过来会让冷却期内的请求空占闸门。
- **INV-PARSE-05**：解析结果按「认证上下文 + 种类（video/part）+ URL」缓存 10 分钟，**只存成功结果**；`/api/parse` 与 `/api/download` 命中同一份，下载前不再重复提取。种类必须参与键，否则多 P 摘要与单 P 清晰度互相覆盖。
- **INV-PARSE-06**：批量解析的**轻路径**（纯 BV 链接走 `view` 接口）产出的条目形状与 yt-dlp 回落路径**完全相同**，含**同样的分 P 标题口径**（「视频标题 pNN 分P名」）——口径漂移会让同一视频在两条路径下的列表标题跳变。

---

## 11. quality.py — 清晰度归一

**职责**：把上游 `formats` 归类成可展示档位；按用户档位选出「不超过目标的最高可用档」。

**关键接口**：`classify_formats`、`best_video_audio_choice`、`resolve_quality_label`、`height_to_label`、`QUALITY_TIERS`。

**不变量**

- **INV-QUAL-01**：`QUALITY_TIERS = {2160P:2160, 2K:1440, 1080:1080}`；720 档已退役，最低 1080。
- **INV-QUAL-02**：同分辨率默认最高帧率；缺档自动降到目标以下最高可用档。
- **INV-QUAL-03**：档位是产品枚举，标签是上游展示名；不要拿标签当身份。

---

## 12. extras.py — 工具

**职责**：文件名清洗与生成、BV/分P 解析、下载键、弹幕拉取与 protobuf→XML。

**关键接口**：`sanitize_filename`、`build_filename`、`bvid_from_url`、`page_from_url`、`dl_key`、`parse_danmaku_proto`、`fetch_danmaku`、`save_danmaku_for`。

**不变量**

- **INV-EXTRA-01**：文件名必须过滤 Windows 保留名（CON/PRN/AUX/NUL…）与非法字符；长度按字节/字符双重约束。
- **INV-EXTRA-02**：`dl_key(bvid, page)` 是「已下载」判定的键；`DL_KEY_SEP = "#p"`，前后端必须一致。

---

## 13. up_list.py — 订阅清单与游标

**职责**：持久化 UP 清单、每 UP 档位、复合游标、续扫状态、合集订阅基线。

**数据形状**（`data/up_list.json`）：`{ups:[{mid,uname,face,added_at,quality}], last_seen:{"<mid>":{bvid,ts,title,fetched_at,same_ts_bvids,scan:{...}}}, collections:[{kind,id,title,cover,quality,seen_bvids,...}]}`。

**关键接口**：`list_ups/add_up/remove_up/set_quality/mark_seen/save_scan_state/reset_seen/get_last_seen_all`；合集侧 `list_collections/add_collection/remove_collection/set_collection_quality/commit_collection_seen/reset_collection_seen`。

**不变量**

- **INV-UP-01**：`MAX_UPS=100`、`MAX_SCAN_ITEMS=500`、`MAX_COLLECTIONS=100` 达到上限**明确失败**；`COLLECTION_SEEN_MAX=500`：首次基线与任意轮当前条目超限都失败，存储提交按滚动窗口截断保留最新。
- **INV-UP-02**：游标 = `ts + same_ts_bvids`（覆盖同秒多投稿），不是单个 bvid。
- **INV-UP-03**：续扫项目不得被裁剪后继续推进 committed 游标，否则永久漏稿。
- **INV-UP-04**：空基线合集不得建立订阅（否则之后新增会被当基线吞掉）。
- **INV-UP-05**：读写都持模块锁；写失败要抛，不得先改内存再宣称成功。

---

## 14. pagecache.py — 页面缓存

**职责**：按 `fingerprint / incarnation / generation` 隔离的磁盘页面缓存，供「缓存先显 + 后台拉新」。

**关键接口**：`save(key, payload, context)`、`load(key, context)`、`purge_stale()`、`KEYS`、`DISCARD_AFTER`。

**键**：`follow_updates / followings / fav_folders / fav_seasons / watchlater / home_feed`。

**不变量**

- **INV-CACHE-01**：生产路径 `data/cache/accounts/<fp>/i-<inc>/g-<gen>/<key>.json`；只接受 exact 三元组，不回退旧顶层/旧生命期/旧代。
- **INV-CACHE-02**：写候选 → 认证 CAS 临界区原子发布；认证变了删候选并抛冲突。
- **INV-CACHE-03**：超过 30 天未更新的文件在启动时清理。
- **INV-CACHE-04**：`context=None` 只给旧调用/测试；生产路由必须显式传 context。

---

## 15. taskstore.py — 任务事实源（核心）

**职责**：任务身份、容量、持久化、manifest、安全文件操作、统计。全应用共享的可变状态都在这里。

**锁纪律**

| 锁 | 保护 |
|---|---|
| `_tasks_lock` | 内存任务表；慢 IO 不在锁内（删除路径的文件发现已移出，见 INV-TASK-09） |
| `_persist_lock` | 串行化 `tasks.json` 快照提交 |
| `_final_paths_lock` | yt-dlp 后处理器交给文件层的运行时路径 |
| `artifact_lifecycle(task_id)` | 同一任务的改名 / 清单刷新 / 删除串行 |

**关键接口**

| 分组 | 函数 |
|---|---|
| 身份 | `ensure_task_identity`、`new_artifact_set_id`、`artifact_id_for`、`artifact_lifecycle` |
| 创建 | `create_tasks_if_absent(candidates) -> (created, duplicates)` |
| 读 | `get_task`、`list_tasks`、`find_active_by_url`、`is_downloaded`、`find_playable` |
| 持久化 | `_persist`、`mark_persistence_pending/success/failure` |
| manifest | `build_manifest`、`refresh_task_manifest`、`manifest_media_path`、`_manifest_files` |
| 删除 | `delete_tasks_detailed`、`delete_tasks`、`delete_invalid_tasks` |
| 统计 | `compute_stats` |

**状态机**

```
queued ──► downloading ──► merging ──► done
   │            │              │
   │            ├──► retrying ─┘ (最多重试 2 次)
   │            ├──► cancelling ──► cancelled
   │            └──► failed
   └──► cancelled / failed / interrupted（重启时活跃态改标）
```

**不变量**

- **INV-TASK-01**：容量 `MAX_PENDING_TASKS=500`、`MAX_TOTAL_TASKS=10_000`、`MAX_TASKS_FILE_BYTES=64 MiB`；超限整批拒绝，不裁历史。
- **INV-TASK-02**：durable-first：完整候选快照原子写成功 → 入内存 → 注册 runtime → 入队；任一步失败不得留下「有下载无记录」。
- **INV-TASK-03**：`task_id` 是任务身份，`artifact_set_id` 是产物集合身份，二者不得混用。
- **INV-TASK-04**：manifest 是文件事实源；`actual_filename` 只用于展示与旧数据兼容。
- **INV-TASK-05**：`artifact_root` 创建时钉死；切换下载目录不得把旧任务重绑到新目录同名文件。
- **INV-TASK-06**：删除必须先持久化「移除记录后的完整表」，再删内存，最后删文件；记录写盘失败不得 unlink。
- **INV-TASK-09**：删除路径的**文件发现**（`resolve` / `glob` / `iterdir` / `is_file`）必须在 `_persist_lock` / `_tasks_lock` **之外**做——下载根落在网络盘或已断开的外置盘上时，这些调用会把整张任务表冻住（SSE、进度钩子、`/api/tasks` 全部阻塞）。顺序固定：持全部 artifact 锁 → 短锁取快照 → 锁外发现文件 → 持锁生成移除快照并写盘 → 删内存 → 锁外删文件。发现与写盘之间被复活成活跃态的任务，其记录与文件都保留，不得扩大删除范围。
- **INV-TASK-07**：manifest 任务只删清单明确列出的安全路径；legacy 任务只有主媒体候选唯一才允许删文件；根外路径、根内 symlink 指向根外一律拒绝。
- **INV-TASK-08**：取消是 durable-before-publish：先写 `cancelling` 快照成功，才发布 `cancel=True` 与状态；期间任务已终结则按现表校正磁盘，不复活旧任务。

**失败姿态**：`TaskStoreWriteError` / `TaskStoreLoadError` / `TaskCapacityError` / `UnsafeDownloadPathError`；API 侧分别映射 500 / 启动失败 / 409 / 400。

---

## 16. files.py — 落盘对齐

**职责**：下载完成后把 yt-dlp 产出对齐到规范文件名，处理副件与冲突，唤起文件管理器。

**关键接口**：`build_filename`、`align_task_file(task_id)`、`resolve_rename_conflict(task_id, action)`、`reveal_path`、`open_dir`。

**对齐流程**：找实际文件 → 已是目标名则只刷新 manifest → 目标已存在则比对大小（相同视为重复，跳过；不同记 `rename_conflict`）→ 否则整族改名（主媒体 + 白名单副件）→ 刷新 manifest。

**不变量**

- **INV-FILE-01**：所有路径操作在 `artifact_lifecycle(task_id)` 内，且在下载根内；改名前后都要边界校验。
- **INV-FILE-02**：外来副件（不属于本任务的同名文件）不得认领、不得覆盖；整族保留原名并标记冲突。
- **INV-FILE-03**：`_final_paths` 是 yt-dlp 后处理器的临时交接，使用后必须清理。

---

## 17. downloader.py — 执行编排

**职责**：全局队列、固定 worker 池、下载 gate、yt-dlp 执行、进度/取消钩子、重试、终态、删除编排。

**关键接口**：`start_download`、`start_batch`、`cancel_download`、`delete_tasks_detailed`、`clear_tasks`、`clean_invalid_records`、`drain_for_shutdown`、`_run_download`。

**并发**：单个 `queue.Queue`；`_ensure_workers` 固定 4 条线程；每条取任务后 `_acquire_download_slot` 按 `config.MAX_CONCURRENT`（1–4）限流，每 0.5s 重读配置（改并发无需重启）。

**重试**：`max_retries = 2`（共 3 次）。普通失败第 2 次前等 4s、第 3 次前等 6s（公式 `2 + attempt*2`）；**网络类失败**（DNS 解析失败、连接/读超时、断连、SSL 握手中断，按 yt-dlp 错误原文判定，见 `_is_network_error`）等 30s / 60s（`NETWORK_RETRY_DELAYS`）——2026-12-10 事故：读超时后 4s/6s 内连着重试撞上 DNS 失败窗口，10 秒判死。取消或账号冷却不继续重试。

**不变量**

- **INV-DL-01**：所有单任务、批量、追更共享同一任务表、队列、worker 池、gate；不得按批次另起线程池。
- **INV-DL-02**：进度只在内存态更新并节流持久化；终态必须与 manifest、`downloaded_bytes`、`finished_at` 一并提交。
- **INV-DL-06**：只有 **yt-dlp 执行段**（及其之前的准备段）参与重试；改名对齐 / 弹幕 / manifest 刷新 / 终态提交属于**收尾段**，异常直接落 `failed`（错误文案「下载完成后的产物处理失败」）不重试。每次失败尝试写一条 WARNING、重试耗尽写一条 ERROR，原因经脱敏（直链整段替换、凭据参数值截断）。用户可见的 `task["error"]` 仍是原始原因，**脱敏只作用于日志**。
- **INV-DL-03**：删除活动任务：先持久化取消意图 → 不持任务表锁等 runtime 静默（10s 超时）→ 仍活动则保留记录与文件。
- **INV-DL-04**：`clear_tasks` 只清终态；`clean_invalid_records` 只清失败与「done 但文件不存在」。
- **INV-DL-05**：`drain_for_shutdown` 预算 8 秒；退出不得久等。

---

## 18. auto_refresh.py — 追更调度

**职责**：定时/手动扫描 UP 与合集订阅，把新投稿转成下载任务；维护游标、续扫、退避。

**关键接口**：`try_reserve_refresh`（非阻塞原子预约）、`run_refresh_with_status`、`refresh_once`、`get_status`、`notify_config_changed`、`is_running`、`start_loop`、`fetch_new`。

**参数**：`UP_INTERVAL=5s`；`FULL_PS=15 / RECENT_PS=5 / RECENT_WINDOW=24h / MAX_PAGES=3`；退避 `10min → 24h`，最多 8 次。

**不变量**

- **INV-AR-01**：手动与定时共享同一预约；预约失败直接回「本次未启动」，不排队、不改写上一轮状态。
- **INV-AR-02**：预约持续到本轮终态状态写完才释放。
- **INV-AR-03**：单轮每 UP 最多 3 页；未跨过旧游标时保存续扫，不得推进 committed 游标。
- **INV-AR-04**：首页漂移必须做接缝修复（`head_repair_until_pn`），deep 找到末页也要等 head 连续闭合才提交。
- **INV-AR-05**：只下载账号有权观看的免费内容；限流返回空不动 `last_seen`。
- **INV-AR-06**：撞上 `UpstreamRateLimitError`（412/429 冷却）时本轮立即短路剩余 UP 与合集，只打一条 WARNING（不按 ERROR 记堆栈）；状态记 `last_rate_limited` 与 `cooldown_until`（epoch 秒），冷却过期后 `get_status` 如实翻回 False/None。游标一概不动。
- **INV-AR-08**：多 P 分 P 抽查每轮每 UP 至多 1 次 `view`，候选只取该 UP 任务史里的 bvid（LRU 轮转、每 UP ≤100、30 天清理）；首次检查只记 `pages` 不入队，`pages` 变大才入队新增分 P；抽查不推进 / 不回退 committed 游标，失败只记日志（412/429 仍短路整轮）。
- **INV-AR-07**：调度间隔等待用 `threading.Event.wait`，`config.set_config` 改 `auto_refresh_minutes` 后调用 `auto_refresh.notify_config_changed()` 立即唤醒；不得退回不可中断的 `time.sleep`。

---

## 19. request_governor.py — 请求闸门

**职责**：约束**项目直接 requests 调用**的在途数、分类间隔、412/429 冷却。

**参数**：`max_in_flight=2`；间隔 `sensitive 1.5s / bulk 0.25s / media 0.5s / auth·default 0`；抖动 `sensitive 0.35 / bulk 0.08 / media 0.15`；冷却 `412=10min / 429=2min`，`Retry-After` 优先，重复只延长。

**不变量**

- **INV-GOV-01**：冷却期内快速抛 `UpstreamRateLimitError`，不让 Flask 线程睡完冷却。
- **INV-GOV-02**：yt-dlp 内部 HTTP **不占**这两个槽，也不保证被治理；文档与 UI 不得声称「所有网络请求都受两槽限制」。
- **INV-GOV-03**：登录切换可清分类间隔，不可清账号冷却。

---

## 20. update_check.py — 检查更新

**职责**：查 GitHub Releases 的最新 tag，与本地 `VERSION` 比较，判断是否有新版。**第二个出站目标**（非 B 站）。

**关键接口**：`check_for_update(force=False)` → 结构化结果；`parse_version(text)` / `compare_versions(left, right)`（语义化版本逐段比数字，**不是字符串比大小**——字符串比较会把 `2.9.0` 判成比 `2.13.0` 新）。

**不变量**

- **INV-UPD-01**：目标主机 `api.github.com` 与仓库坐标都是**写死的常量**，模块不读任何用户输入；请求不带 Cookie / Authorization / 账号标识 / 任务信息 / 本机路径。
- **INV-UPD-02**：**不经 `request_governor`**——它的冷却是账号级且不区分目标主机，复用会造成双向污染（GitHub 的一次 429 让整个应用进入「B 站限流」冷却）。
- **INV-UPD-03**：跨主机重定向一律拒绝；同主机最多 3 跳且必须 https + 正确主机 + 标准端口。超时 5 秒。
- **INV-UPD-04**：所有失败返回 `{ok:false, reason}`，路由回 **200**；`reason` 是稳定机器可读码（`timeout` / `network_error` / `rate_limited` / `redirect_blocked` / `invalid_version` …）。
- **INV-UPD-05**：成功缓存 1 小时、失败缓存 5 分钟；同一时刻只有一个出站请求（连点不打两次）。**预发布版不提示升级**（对外发布的安装包没有配套的预发布产物），但版本号如实带回。

**失败姿态**：离线 / 超时 / 限流 / GitHub 改版 / 非法版本号，全部结构化返回，不抛异常、不 500。

## 21. desktop.py — 桌面壳

**职责**：pywebview 窗口、托盘、端口选择、ready 探测、退出信号。

**关键接口**：`main`、`start_server`、`start_server_on_free_port`、`wait_ready`、`write_instance_info` / `read_instance_port`、`make_closing_handler`、`watch_quit_request`、`notify`（完成通知，复用常驻托盘）、`register_tray` / `unregister_tray`。

**不变量**

- **INV-DESK-01**：关窗口 = 隐藏到 Dock，后台继续下载；退出走 `/api/app/quit` → `quit.request` → 守护线程优雅停服。
- **INV-DESK-02**：已有实例时打开客户端窗口连接，不另起服务。
- **INV-DESK-03**：端口被占自动向后找空闲端口；单实例锁仍是最终约束。
- **INV-DESK-04**：桌面壳一律用 `bd.desktop` logger，**禁止 `print`**（GUI 形态没有终端，print 的内容用户看不到）；所有 `except` 必须留痕——预期内的记 `debug`，不该发生的记 `warning`/`exception`。
- **INV-DESK-05**：`--selftest` 探测三项（模板 `/`、静态资源 `/static/css/main.css`、运行时信息 `/api/app/info`），**都不依赖登录态**（它跑在打包产物里）；退出码 `0` 通过 / `3` 服务没起来 / `4` 导入 app 失败 / `5` 服务起来了但探测项没过。
- **INV-DESK-06**：装 `sys.excepthook` 与 `threading.excepthook`（幂等，不吞掉原钩子，KeyboardInterrupt 不弹提示），主线程与后台线程的未捕获异常都要写日志并提示用户。
- **INV-DESK-07**：`app.py` **不得出现 `subprocess`**（路由层不碰系统命令，统一走 `files` 的跨平台封装——`tests/test_filename_alignment.py` 锁死这条）；ffmpeg 检测放在桌面壳，`app.py` 通过 `_ffmpeg_detector()` 取结果，结果**不含可执行文件路径**。
- **INV-DESK-08**：托盘创建后必须 `register_tray`，退出/停止托盘时 `unregister_tray`；`notify` 不可抛异常，也**不得阻塞调用方**（下载 worker）。打包态入口是 `desktop.py`（`__main__`），`downloader` 取通知入口必须先查 `__main__`，不能只 `import desktop`。
