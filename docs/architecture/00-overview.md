---
doc: architecture/00-overview
title: 系统全景
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 增删顶层模块、改变进程/线程模型、改变启动顺序、引入新外部依赖
---

# 系统全景

## 1. 它是什么

一个**单机、单用户、单进程**的 B 站视频本地保存工具。三种运行形态共用同一套代码：

| 形态 | 入口 | 数据目录 | 适用 |
|---|---|---|---|
| 源码网页版 | `启动.command` → Flask | 仓库内 `data/` | 开发、日常使用 |
| 桌面版 | `desktop.py`（pywebview 壳 + 内嵌 Flask） | 用户目录（打包态外置） | 双击即用、托盘常驻 |
| 安装包 | PyInstaller 产物（dmg / pkg / exe） | 用户目录 | 分发给非开发者 |

无论哪种形态，**后端进程是唯一执行者**：下载、追更、播放转发都在后端；浏览器只是观察与控制界面，关掉页面不影响任务。

### 不做什么

- 不做账号体系、不做云端同步、不做遥测。
- 不做账号密码 / 滑块自动化、不绕过 DRM、付费墙或平台权限。
- 不提供上传、转码、二次分发入口。
- 不做多用户并发：同一工作区靠 OS 文件锁保证单实例（复制仓库会形成另一个锁域）。

完整边界见 [产品边界](../product/03-boundaries.md) 与 `docs/COMPLIANCE.md`。

## 2. 技术栈

| 层 | 选型 | 约束 |
|---|---|---|
| HTTP | Flask（`threaded=True`，`debug=False`，`use_reloader=False`） | 生产模式缓存 Jinja 模板，改 `templates/` 必须重启 |
| 前端 | 原生 ES modules + 单页多区块，无构建步骤 | import 路径**永不带 `?v=`**（见 ADR-0009） |
| 样式 | 单文件 `static/css/main.css`，CSS 变量令牌 | `--card-min` / `--card-gap` 是 JS 首屏条数的事实源 |
| 下载 | yt-dlp + ffmpeg | 解析是 CPU 大户，后台预热必须限并发 |
| 桌面壳 | pywebview + 托盘线程 | 关窗口 = 隐藏，不等于退出 |
| 打包 | PyInstaller（`.spec`）+ Inno Setup + pkg 脚本 | 白名单 + 暂存编译 + 产物扫描 |
| 凭据 | 二维码 / Edge Cookie / cookies.txt | 三种来源统一进认证上下文 |

运行依赖见 `requirements.txt`（Flask、yt-dlp、requests、qrcode、pywebview 等）与 `requirements-build.txt`（PyInstaller 等）。

## 3. 进程与线程模型

单进程内多线程，没有独立 worker 进程、没有消息队列、没有数据库。

```
┌─────────────────────────────── Flask 进程（唯一） ───────────────────────────────┐
│                                                                                  │
│  HTTP 请求线程（Werkzeug threaded，按需创建）                                     │
│    ├── before_request：本机同源守卫                                               │
│    ├── 路由 → 业务模块（bilibili_api / downloader / taskstore / auto_refresh）      │
│    └── after_request：/api/* 加 no-store                                          │
│                                                                                  │
│  下载 worker 池：固定 4 条 daemon 线程（bd-download-1..4）                          │
│    └── 每条取队列任务后先过 gate（config.MAX_CONCURRENT，1–4，默认 2）             │
│                                                                                  │
│  自动追更守护线程：bd-auto-refresh（间隔 config.AUTO_REFRESH_MINUTES，≥10 分钟）    │
│  手动检查线程：bd-manual-check（按需创建，与守护线程共享原子预约）                   │
│                                                                                  │
│  SSE 生成器：每条 /api/tasks/events 连接一个生成器（单进程上限 16）                 │
│                                                                                  │
│  桌面形态额外：pywebview GUI 线程 + 托盘线程 + quit.request 守护线程                │
└──────────────────────────────────────────────────────────────────────────────────┘
```

关键含义：

- **并发是进程内的**：gate 与 governor 都只约束本进程；SSE 16 也是单进程额度。
- **没有跨进程共享**：不要设想多开进程分摊任务；第二个实例会被工作区锁挡住。
- **线程安全靠锁纪律**，不是靠 GIL：见 [运行时与容量](06-runtime-limits.md) §4。

## 4. 组件依赖

```
                        ┌────────────┐
                        │   app.py   │  Flask 路由 / 同源守卫 / 错误封装 / SSE
                        └─────┬──────┘
      ┌───────────┬───────────┼────────────┬──────────────┬─────────────┐
      ▼           ▼           ▼            ▼              ▼             ▼
 bilibili_auth  bilibili_api  pagecache   online      auto_refresh   downloader
      │              │            │          │              │             │
      ▼              ▼            ▼          ▼              ▼             ▼
browser_cookies  request_governor storage  parsing        up_list      taskstore
      │              │                       │                            │
      └──────────────┴───────────────────────┴──────────────┬─────────────┘
                                                             ▼
                                                    storage / config / extras
                                                             │
                                                             ▼
                                                     runtime_paths / instance_lock
```

依赖规则（评审时按此判定违规）：

1. **单向**：下层不得 import 上层。`taskstore` 不认识 Flask、不认识 yt-dlp；`quality` 不 import 任何项目模块。
2. **app.py 只做编排**：参数校验、异常→稳定错误码、调用业务函数；不直接操作任务表、不直接发 B 站请求。
3. **任务持久化的唯一入口是 `taskstore`**：`downloader` / `files` 可以在 `_tasks_lock` 内更新运行态字段（status/progress/manifest 等），但落盘一律经 `taskstore` 的 persist 函数，不得自行写 `tasks.json`。
4. **文件删除的唯一入口是 `taskstore.delete_tasks_detailed`**（含边界复验）；不要在路由或 UI 层拼 `unlink`。
5. **路径的唯一来源是 `runtime_paths`**；`config` 只做派生（`DATA_DIR` 下的文件名）。
6. **请求治理的唯一入口是 `request_governor.governed_get`**；直接 `requests.get` 会绕过在途槽与冷却。

> 历史例外：`bilibili_api` 为了 `register_up` 会 import `up_list`；这属于「读上游后写入本地清单」的编排，注意不要扩展成双向依赖。

## 5. 启动顺序（顺序本身是约束）

```
启动.command
  └─ 解析 BD_PORT → 探测/接管同项目旧实例 → exec .venv/bin/python app.py
        │
app.py 顶部（早于任何读取/迁移 data 的模块）
  1. acquire_instance_lock()          # 工作区锁；失败立即 SystemExit
  2. import config → runtime_paths.ensure_data_dir()
  3. 配置日志（app.log 轮转 + 控制台）
  4. import 业务模块（taskstore 导入期会再次 acquire，幂等）
  5. 源码态 __main__：pagecache.purge_stale() → auto_refresh.start_loop() → Flask.run
     桌面态：同一套 purge/start_loop 放在 bd-server 线程里，用 werkzeug make_server（便于优雅 shutdown）
```

为什么锁必须在最前：第二实例即使最终因端口冲突退出，也可能已经把第一实例的活跃任务改写为 `interrupted`（`taskstore._load_persisted` 的正常语义）。锁必须早于任何运行态数据读取。

桌面形态额外的启动编排（`desktop.py`）：

1. 若已有实例在跑 → 直接打开客户端窗口连过去，不再起服务。
2. 否则选端口（首选 `BD_PORT`，被占则向后找空闲端口）→ 起 Flask 线程 → `wait_ready`（60 秒墙钟 deadline）→ 开 pywebview 窗口。
3. 托盘线程与 `quit.request` 守护线程常驻；退出走文件信号，让任务记录有时间落盘。

## 6. 一次请求的生命周期

以「点开某卡片播放」为例：

```
浏览器点击
  → GET /api/online/qualities?url=...
      before_request：Host 必须 loopback（服务器模式例外见 ADR-0014）；有 Origin/Referer/Sec-Fetch-Site 时必须同源
      路由：input_url_allowed(url)  ← 输入闸门（只接受 B 站视频页）
      online.resolve(url)
          → 解析缓存命中？返回
          → 直连 view + playurl（约 0.5s）
              → stream_url_allowed(直链) ← 回源闸门（B 站 CDN 主机族）
              → 每轨注册内存 token（TTL 30 分钟，滑动续期）
          → 失败回落 yt-dlp（番剧 / 结构变化 / 风控；回源白名单全拒时会再试一次）
      返回 {ok, title, duration, qualities:[{label, height, token}], audio}
  → 前端 <video> + <audio> 指向 /online/stream/<token>
      → lookup(token)（过期则 404 token_expired）
      → 补 Referer/UA → 转发 CDN（Range 透传）
      → 403 则 3 秒冷却内重签一次，仍失败如实 502
```

要点：浏览器**永远拿不到 CDN 直链**，只拿 token；转发时固定补 B 站要求的头，因此该接口不是通用代理。

## 7. 数据落盘地图

```
源码态： <repo>/data/
打包态： macOS  ~/Library/Application Support/BiliDownloader/
         Windows %APPDATA%\BiliDownloader\
         （BD_DATA_DIR 可覆盖）

data/
├── config.json          用户设置（下载目录、并发、限速、主题、副件、追更间隔）
├── tasks.json           任务史（唯一权威，schema v2；上限 10,000 条 / 64 MiB）
├── up_list.json         UP 清单 + 复合游标 + 续扫状态 + 合集订阅
├── auth-context.json    认证上下文（source/fingerprint/incarnation/generation）
├── sess.json            会话凭据（SESSDATA / bili_jct 等）
├── cookies.txt          用户导入的 Netscape Cookie（cookie_file 来源）
├── app.log(.1..3)       轮转日志
├── quit.request         桌面版退出信号（瞬时文件）
└── cache/accounts/<fingerprint>/i-<incarnation>/g-<generation>/<key>.json
```

外部产物：下载目录（默认 `~/Downloads/bilibili`，可配），每条任务的文件族由 manifest 描述。

## 8. 外部依赖与失败姿态

| 依赖 | 用途 | 不可用时的行为 |
|---|---|---|
| B 站 web/api | 登录、列表、解析、搜索 | 未登录 401、风控 429（带 Retry-After）；其余上游异常多为 500 `internal_error`（个别路由映射 502），前端按 code 提示 |
| B 站 CDN / PCDN | 媒体流 | 403 触发一次重签；仍失败 502；主机不在白名单 502 `stream_host_not_allowed` |
| yt-dlp | 解析回落、下载执行 | 解析失败按路由返回错误（`/api/parse` 多为 500；重新下载 502 `parse_failed`；在线播放无档位 502 `no_stream`）；下载失败进重试，耗尽后 `failed` 并给「重新下载」 |
| ffmpeg | DASH 合并、转码 | 合并失败 → 任务 `failed`，错误写进 `error` |
| Edge Cookie 库 | 免登录来源 | 找不到带 SESSDATA 的 profile → 明确提示改用扫码/导入 |
| 文件系统 | 一切持久化 | 写失败按 durable-first 语义回滚为可见错误，不产生幽灵任务 |

## 9. 代码阅读顺序（给新 agent）

1. 本文件 §4 依赖图 + `docs/AGENT-PLAYBOOK.md` 的任务路由表。
2. [数据与状态模型](03-data-and-state.md)：先认清 `task` 与 `manifest`，否则读 `downloader` 会迷路。
3. [后端模块手册](01-backend-modules.md)：按模块查职责与不变量。
4. [关键流程](05-flows.md)：跟着一条任务从创建到落盘走一遍。
5. [前端架构](02-frontend.md)：页面控制器契约与异步守卫。
6. 具体代码：`app.py`（路由）→ `downloader.py`（执行）→ `taskstore.py`（事实源）。
