---
doc: architecture/02-frontend
title: 前端架构
status: current
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 增删前端模块、改页控制器契约、改状态模型、改样式体系
---

# 前端架构

> 无构建步骤：`templates/index.html` 里一个 `<script type="module" src="/static/js/app.js?v=...">`，
> 其余全部是浏览器原生 ES modules。改 `static/js` / `static/css` **不需要重启、不需要 bump 版本号**
> （响应头 no-cache + ETag）；改 `templates/*.html` **必须重启**（Jinja 编译缓存）。

## 1. 模块地图

```
static/js/
├── app.js          入口：装配模块、建 window 桥、启动初始化、快捷键
├── lib.js          列表页公共框架：页控制器注册表、状态、渲染、无限滚、勾选、缓存优先加载
├── net.js          HTTP 封装：getJSON/postJSON/postText/postEmpty、HttpError
├── util.js         纯工具：时间/字节/转义/URL/业务 ID 片段
├── icons.js        SVG 图标表
├── quality.js      档位定义：订阅分段与后端 up_list.QUALITY_CHOICES 绑定；手动精确标签 QUALITY_OPTIONS 独立
├── theme.js        明暗主题（light / dark / auto；auto 通过 matchMedia 的 change 跟随系统）
├── drawer.js       侧边抽屉
├── settings.js     配置读写、退出应用、诊断（版本行 / 复制 / 导出）与检查更新
├── login.js        登录（扫码/Edge/Cookie）、账号代际守卫
├── confirm.js      原生 <dialog> 确认、忙碌态、aria-live 播报
├── follow.js       关注状态批量查询与就地更新
├── search.js       顶栏搜索：全站搜索或本地过滤
├── player.js       本地/在线播放器（双轨同步、断流恢复、诊断埋点）
├── newdl.js        新建下载（单链接/批量/播放列表）
└── pages/          8 个页面控制器：home / feed / subs / seasons / fav / later / history / downloads
```

**依赖规则**

- 模块之间一律 `import`；`window` 桥**只**给内联 `onclick` 兼容，新代码不得再往 `window` 挂东西。
- `lib.js` 不 import 任何 `pages/*`；页面模块 import `lib` 并调用 `registerPage`。
- `player.js`、`follow.js`、`search.js` 主要靠**副作用**加载（自己挂事件），不导出页面控制器。

## 2. 启动顺序

```
index.html 加载 app.js
  → import 基础模块（lib/net/theme/settings/drawer/login）
  → import 8 个页面模块（各自 registerPage）
  → import newdl / player / follow / search（副作用）
  → theme.primeTheme()        ← 模块顶层同步应用 localStorage 的 bd_theme（默认 auto），首帧不等网络
  → Object.assign(window, {...})  ← 内联事件桥
  → 绑定 Cmd/Ctrl+R：拦截并 refreshCurrentPage()（Shift 不拦，保留硬刷新）
  → init():
      cfg = await getJSON('/api/config')      ← 启动期唯一一次（下载目录 + 主题共用）
      settings.setDlDir(cfg.download_dir)     ← 原 settings.loadConfig() 的职责
      settings.refreshAppExitRow()（仅打包版显示「退出应用」）
      theme.applyTheme(localStorage.bd_theme || cfg.theme || 'auto')  ← 配置回来校正
      lib.updateLibViewBtn()
      await login.refreshLogin()
      lib.goPage('home')
      downloads.startTaskUpdates()  ← 全应用唯一 SSE
      绑定 resize（重算每页条数）与 .content 滚动（回顶 + 无限流）
```

## 3. 页控制器契约

页面模块调用 `registerPage(name, ctrl)` 注册。`ctrl` 字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `load()` | 必需 | 进入/刷新时的数据加载入口 |
| `render(d)` | 可选 | 自定义渲染；缺省 `renderDefaultList` |
| `reset()` | 可选 | `goPage` 进入该页时复位（清详情态、搜索态等） |
| `deactivate()` | 可选 | 离开该页时清理（中止在途请求） |
| `chunk()` | 可选 | 无限滚每页条数 |
| `infinite` | `'items'\|'own'\|'none'` | 无限滚模式 |
| `advanceChunk()` | 可选 | 推进一块；返回 false 表示本地没有更多 |
| `actionBar` | `'download'\|'delete'` | 批量操作条类型 |
| `actionBarVisible()` | 可选 | 操作条是否适用当前视图 |
| `emptyHint(q)` | 可选 | 空态文案 |
| `retry()` | 可选 | 空态/错误态重新加载 |
| `showCount` | 可选 | 是否显示总数 |
| `metaText(q, pairs)` | 可选 | 统计行文案（缺省「共 N 条」） |
| `onViewToggle()` | 可选 | 列表/网格切换时的额外复位 |
| `refresh()` | 可选 | 刷新入口的页面语义（当前入口是 Cmd/Ctrl+R；优先于 `load`） |

**约束**

- `metaText` 是统计行文案的**唯一来源**；不要在别处旁路直写 `meta-` 元素（历史上两条路径互相覆盖，文案来回跳）。
- `goPage` 会调用旧页 `deactivate`、`exitSearch`、`cancelCachedLoads`、清空 `items/checked`、收起操作条。
- 新增页面必须在 `index.html` 加 `data-page` 区块与导航项，并在 `app.js` 顶部 import。

## 4. 状态模型

`lib.state`：

| 字段 | 含义 |
|---|---|
| `mode` | 当前页名 |
| `view` | `grid` / `list`，来自 `localStorage.bd_lib_view`，**用户选择，响应式不得改** |
| `items` | 当前展示顺序的条目数组 |
| `itemById` | 稳定业务 ID → 条目 |
| `shown` | 已展示数量（无限滚） |
| `checked` | `Set<businessId>`，**永不存数组下标** |

### 4.1 业务 ID

`itemBusinessId(item)` 的优先级：

1. `task_id` → `task:<id>`
2. `bvid`（或从 url 提取）→ `video:<bvid>#p<page>`
3. `mid` → `up:<mid>`
4. `kind=folder/season` + `id` → `folder:<id>` / `season:<id>`
5. 显式 `id` → `item:<id>`
6. 兜底：url+title+uploader+duration 的稳定哈希

**为什么**：过滤、排序、虚拟窗口、异步响应都不能把选择/删除转移到别的条目。用下标做身份，一换列表就错位。

### 4.2 替换与追加

`replaceItems` 是所有列表写入的统一入口：重建 Map、去重（保留第一次位置、用最后一次数据）、让 `checked` 与新快照求交（只丢已不存在的）。`appendItems` = 追加后替换。

## 5. 缓存优先 → 后台拉新

`lib.cachedLoad({page, api, cacheKey, extract, apply, stillValid, showLoading, showError})`：

1. 同 `cacheKey` 的旧请求 `abort`，generation +1。
2. 读 `/api/cache/<key>`：
   - 命中且 `ok` → `apply`；
   - miss 不是错误。
3. 无缓存可显 → 铺骨架占位（或页面自己的 loading）。
4. 拉 `api`：
   - 失败：只有「从未显示过内容」时才报错；
   - 成功：与缓存 `sig` 比较；不同则 `apply` 新数据（静默替换，不清仍在列表里的勾选）。
5. 每个 stage 前都校验 `current()`：generation 未变、未 abort、`stillValid()` 为真。旧 response/catch/finally 无权提交 UI。

**不变量**

- **INV-FE-01**：所有列表加载必须走 `cachedLoad` 或等价的 generation + AbortController 守卫。
- **INV-FE-02**：`apply` 只接受当前 generation 的数据。
- **INV-FE-03**：缓存 miss 是 2xx，必须用 `ok` 判断。

## 6. 渲染与无限滚

- `renderPage()`：按 `view` 与当前 `items` 重渲染；`renderLibList(pairs, container, options)` 统一列表/网格。
- 每页条数：`computePageSize(rowH)` 从 CSS 变量 `--card-min` / `--card-gap` 实时读取列数，再按视口高度算行数。**不要在 JS 里抄一份像素值**。
- 无限滚：`maybeLoadMore()` 在接近底部时调用控制器 `advanceChunk()`；本地没有更多则拉下一页（页面自己实现）。
- 视图切换：`toggleLibView()` 只改密度/列数，不改变形态。

**布局铁律**

- 视图形态（列表/网格）是用户选择；媒体查询只调密度，**不得按宽度改形态**。
- 网格共用 `minmax(下限, 1fr)`；下限禁用百分比（会退回 min-content 数列）。
- 卡片底部覆盖件并进同一条 flex 底部条；覆盖件用实底暗底胶囊（`--overlay-bg`）。

## 7. 下载页与 SSE

`pages/downloads.js` 是全应用唯一任务流消费者：

```
startTaskUpdates()
  → ensureTaskStream()：new EventSource('/api/tasks/events')
  → snapshot：整体替换 _taskById，revision 记账
  → patch：upserts 合并、removed 删除；revision 必须连续
      断层 → 关闭流、退避重连（重连后首包是 snapshot），同时降级轮询
  → heartbeat：刷新健康时间
  → stream-error / onerror：退避重连；长时间不健康则降级轮询
```

- 任务卡是同一套组件按状态渲染：进行中显示进度/速度/ETA 与「取消」，已完成显示媒体信息与播放入口，共用「UP 主 · 时间」身份行。
- 失败/中断/已取消的卡片带「重新下载」；进行中只给「取消」。
- 删除/清空走 `confirmAction` 原生 dialog；返回明细（`count/retained_count/file_*/partial`）要如实展示。

**不变量**

- **INV-FE-04**：只能有一条聚合 SSE；`subscribeProgress(taskId)` 是兼容入口：只确保聚合流存在，不新建每任务流。
- **INV-FE-05**：revision 断层必须重建，不能把 patch 直接叠加。

**7.1 批量提交的自动分批（lib.js）**：`BATCH_CHUNK_SIZE=100` 镜像 `parsing.MAX_PLAYLIST_ITEMS`；`TASK_QUEUE_LIMIT` / `TASK_HISTORY_LIMIT` 镜像 `taskstore.MAX_PENDING_TASKS` / `MAX_TOTAL_TASKS`（后端没有接口暴露这两个上限，`tests/test_batch_chunking.py` 锁两侧相等；服务端 409 带回的真实 limit 会覆盖镜像）。`submitBatched` 负责顺序提交、每批 `requestWithParseBusyRetry`、可选 `splitOnOverflow`，失败即停并返回汇总；`batchPreflight` 只读本地 `/api/tasks`。两个入口只提供 `submit` / `onBatch` 差异：`newdl.batchParse`（`splitOnOverflow:true`）、`newdl.batchDownload`、`pages/downloads.libDownload`。已入队的批次不回滚。

**7.3 磁盘空间（PROD-12）**：`pages/downloads.js` 导出 `formatDiskSpace` / `formatDiskSpaceMb` / `loadDiskSpaceNotice`，`settings.js` 复用同一套格式化；模板 id `dl-disk-line`（页头统计行）、`config-disk-row` / `config-disk-space`（设置）。`newdl.js` 在单条提交时带提示性 `estimated_mb`，并渲染 409 `insufficient_disk` 与 `disk_warning` 两段式文案。

**7.4 页级额外过滤（PROD-11）**：页控制器可注册 `itemFilter(it) => boolean`，与文本过滤**叠加**（AND）。放在 `lib.js` 而不是各页自己写一遍，是为了把「过滤」与「排序」彻底分开：`visiblePairs` 只决定**留哪些**，顺序恒取 `state.items`——切筛选不会把已完成列表按时间重排，列表不跳动。窗口语义：有过滤时命中即全展示（否则落在原窗口外的失败记录会被算成「没有记录」）；无过滤时按 `index < state.shown` 截断，「全部」段不会一次渲染全部历史。有过滤时无限滚不推进。`itemFilter` 未注册的页面行为一字不变。

**7.2 批量重新下载（PROD-10）**：`pages/downloads.js` 的 `runRedownloadBatch(eligible, skipped, {submit,onProgress})` 顺序逐条 `POST /api/task/<id>/redownload`（既有路由，无批量接口）；`REDOWNLOADABLE_STATUS` / `canRedownload` 只认 failed / interrupted / cancelled，与删除选择（全量勾选）分离；`redownloadErrorText` 翻译 not_found / invalid_state / duplicate_task / parse_busy / upstream_rate_limited / auth_* / task_capacity_exceeded（用 payload 的 limit/current），parse_failed 保留后端原文；`redownloadSummaryText` 产出「成功 N / 跳过 M（原因 条数）」。按钮启用态经控制器 `actionBarSync()` 钩子同步，`lib.js` 的 `updateActionBar` 负责换页显式收起；结果条复用 `.page-warn`，与 `dl-batch-notice` 各用各的 id。无定时器、无启动自动重排。

## 8. 播放器

`player.js` 同时服务本地与在线：

| 关注点 | 实现 |
|---|---|
| 双轨同步 | `<video>` 画面 + `<audio>` 声音；`syncAudioToVideo` 按偏差分档：<0.25s 不动、0.25–0.6s 用 1±0.15 倍速微调、>0.6s 硬 seek；停顿联动期间（`trackHold`）不做纠偏 |
| 画面停顿联动 | `holdForVideoStall()`：播放中途画面 `waiting` 且不可播、音轨可播 → 音轨暂停；`resumeAfterVideoStall()`：画面 `playing` 且可播 → `alignAudioToVideo()` 后直接 `play()`（不等音轨 readyState——刚被暂停的 `<audio>` 不再发 canplay）。**只操作音轨，从不调用画面的 play()/pause()**；起播 / 跳转后的等待不联动（`isMidPlaybackVideoStall()`）。停顿期间播放键 = 暂停两条轨 |
| 自动降档 | `noteVideoStall()`：`STALL_LOW_AHEAD_SECONDS=1.5` 以下的停顿记时刻，`STALL_WINDOW_MS=45s` 内 ≥2 次降一档，`STALL_STEPS_PER_SESSION=2`，`SEEK_GRACE_MS=3s`；用户亲手选档（`autoStepDisabled`）后本次播放不再自动降；降档复用 `playOnlineAt`，音轨 token 不变时不重设 `<audio>` 的 src |
| 在线档位 | `fillQualities(payload)` 生成清晰度沙发；切档保留时间 |
| 断流恢复 | `recoverOnlineStream()`：重新解析 → 续播；连续断流额度 `RECOVER_BUDGET=2`（`onplay` 回满），**冷却窗口** `RECOVER_WINDOW_MS=60s` 内最多 `RECOVER_MAX_IN_WINDOW=3` 次（独立于额度，回满绕不过）；超限提示「播放反复中断，请重新打开这个视频」 |
| 轨道错误 | `handleStreamError(el, track)` 统一处理 video 与 audio；在线 → `recoverOnlineStream()`，本地 → 人话提示。`isManagedStream()` 过滤换源/关闭时的空 src error（否则换一次档白耗一次额度） |
| 进度条拖动 | `scrubbing` 守卫：拖动中 `syncSeekBar` 跳过、只更新 `--played` 底色；`pointerup`/`change` 或空闲兜底（`SCRUB_IDLE_MS=1500ms` / `SCRUB_STUCK_MS=8000ms`）后同步一次 |
| 预热 | `prefetched` 条目带时间戳，`PREFETCH_TTL_MS=20min` 过期即重新预热；切页清空预热队列（`cancelWarmQueue()` + MutationObserver 监听 `.page` 的 class 变化） |
| 记忆 | 倍速 `bd_play_speed`、音量 `bd_play_volume`、本地位置按 task_id |
| 续播 | `qualities` 响应里的 `resume`（playurl 的 `last_play_time` 与本机记录取较新者）在 metadata 后经 `seekTo` 跳一次；`onlineUserSeeked` 置位后不再抢。播放中 5 秒节流、暂停与关闭（keepalive）保存到 `POST /api/online/progress`；关闭/换台时丢弃该 URL 的预热条目 |
| 诊断 | `waiting/stalled/resume` 节流 POST `/api/client-log` |
| 画中画 | 动态创建（模板里没有，能力不支持则不存在），复用 `.pl-ic` 圆形图标键、插在全屏键左侧。**能力判定双通道**：标准 `document.pictureInPictureEnabled` + `requestPictureInPicture`；WebKit 回退 `webkitSupportsPresentationMode('picture-in-picture')` + `webkitSetPresentationMode`。不能只认标准开关——macOS WKWebView 实测 `pictureInPictureEnabled` 为 true 但 `webkitSupportsPresentationMode` 为 false，只认前者会得到「点了没反应」的假按钮；WebKit 判定推迟到 `loadedmetadata` 之后（媒体未就绪时它一律答 false）。状态只认实际事件，不做乐观猜测；`NotSupportedError` 时收起按钮。关闭 / 换台 / 连播 / 进全屏前先 `exitPip()` | `v.onended` + `bd_play_autonext`（默认关）。打开时 `capturePlayQueue()` 把点击卡所在列表容器里的 `.video-item` 按 DOM 顺序快照（连同各自 `data-play-*`），`playQueueIndex` 记录位置；下一张复用 `openLocalPlayer` / `openOnlinePlayer`（`options.queueMode='keep'`），不重抓列表、不关闭播放器（全屏容器不变）；走完提示「已是最后一个」，打开失败清空快照并停手；跨片/跨模式先摘上一片挂起的 `loadedmetadata` 与本地 error 监听 |
| 快捷键 | 单一 `document` keydown（渲染函数里不重复挂）。守卫顺序：`isComposing` → 说明弹窗开着 → 输入框/`dialog[open]` 内 → `!isOpen()` → Cmd/Ctrl/Alt → 键位分支。`seekTo` 是唯一绝对跳转入口，`scrubbing` 时先 `finishScrub()` 再跳；逐帧固定 `1001/30000`（≈33.37ms，`requestVideoFrameCallback` 不能反向 seek 且桌面壳不支持）；`?` 弹窗按需创建、复用 `.confirm-dialog` |
| 关闭 | Esc / 点空白 / 关闭按钮；关闭时 abort 在途请求、摘监听、video 与 audio 都 `load()` 释放连接、本地 error 监听成对摘除 |
| 无障碍 | 焦点圈定（`trapPlayerFocus`）、按钮 aria-label、播放状态图标 |

**不变量**

- **INV-FE-06**：旧会话的解析响应落地时若播放器已关闭，不得设置视频源。
- **INV-FE-07**：切清晰度必须保留当前播放位置（`keepTime`）。
- **INV-FE-08**：在线模式**两条轨**都必须有 error 处理（video 与 audio）；否则音轨 token 过期会让画面继续、声音消失，且不会恢复。
- **INV-FE-09**：拖动进度条期间不得由 `timeupdate` 回写滑块值（用户与程序抢滑块）；拖动结束或空闲兜底后同步一次。
- **INV-FE-10**：防死循环的额度必须再叠一层时间窗冷却；额度回满（如 `onplay`）**不得**清空冷却窗口计数。
- **INV-FE-11**：播放器按键只能有**一个** `document` keydown 监听；输入框/`dialog[open]`/修饰键必须**早退**；拖动中做 seek 必须先 `finishScrub()` 收尾，不能把用户的拖动冻住。
- **INV-FE-12**：在线续播只在本次会话首次 metadata 应用一次；用户拖动/按键定位（`onlineUserSeeked`）后不得再抢。进度保存是旁路，失败不得影响播放；前端复算 1%/95% 阈值，不信任缓存里 `resume` 的新鲜度。

## 9. 搜索与关注

- 站内搜索 0 结果：空态动作是「清空搜索」（`data-search-exit`：清空输入并 `exitSearch`，页面 exit 还原列表），不再给会重载推荐流的「重试」；非搜索空态仍是 `data-lib-retry` 的「重试」，`emptyRetry:false` 的页面无按钮。动作复用既有 `.ghost` 按钮，不新增样式。

- `search.js`：顶栏唯一搜索框。`home` / `subs` 回车走全站搜索（`/api/search`）；其余页是本地过滤。搜索响应带页面归属，切页后不得铺进目标页。
- **搜索结果翻页**：`SEARCH_PAGE_SIZE=20` 与后端 `page_size` 同源；满页才认为可能还有下一页。点「加载更多」请求 `page+1` 并走目标的 `append(items, q)`（home 用 `appendItems` 按业务 ID 去重，subs 按 mid 去重）；**页码只在成功后推进**，失败保留按钮重试同一页。目标没实现 `append` 就不显示按钮（避免「加载更多」把已有结果替换掉）。
- **UP 搜索关注态**：搜索接口本身不带关注关系（逐卡查 `/x/relation` 会撞风控）。`subscriptions.js` 在首屏与每次追加后用 `/api/relation/status?mids=` 批量回填（读关注列表 10 分钟缓存）；回填前记基线，**用户请求在途期间的点击不被慢响应撤销**。
- `follow.js`：批量查 `/api/relation/status?mids=...`；点击关注/取关调 `/api/relation/modify`，成功后就地同步所有同 mid 胶囊（`syncFollowState`）。卡片渲染完必须 `refreshFollowChips()`。

## 10. 登录与账号代际

`login.js` 有三套并发守卫：

1. **status sequence/controller**：刷新登录状态用独立 sequence，只有当前 owner 能写 `_loggedIn`、DOM、`auth:changed`。
2. **mutation owner**：退出、切来源、导入 Cookie、可能保存会话的扫码 poll 共享单调 owner；迟到流程静默退出。
3. **二维码 controller**：生成/轮询独立，关闭抽屉或重开时中止。

认证变化事件带 `auth_incarnation + auth_generation`；任一变化 → 清账号绑定视图与选择集 → 按新上下文重载。

**账号绑定视图的慢响应必须核对代际才落地**（关注态等）：请求发起时记下 `incarnation:generation`，响应回来时不一致就整批丢弃——不入缓存、不改 DOM。只清缓存不够：在途请求返回后仍会把旧账号的关注态写回去。`login.js` 的 `_authVersion` 是模块私有的，跨模块读不到；`auth:changed` 事件的 `detail` 已带这两个字段，各自订阅一份即可，不必新增全局可变状态。

## 11. 样式体系

`static/css/main.css` 单文件，视觉系统 v4「Vercel · Geist」：

| 令牌 | 用途 |
|---|---|
| `--bg / --card / --bg-soft / --line` | 表面阶梯 |
| `--text-main / --text-soft / --text-mute` | 文本层级 |
| `--accent / --accent-hover / --accent-bright` | B 站粉（品牌，不随主题换色相） |
| `--blue / --green / --red / --amber` | 语义色 |
| `--card-min / --card-gap` | 网格轨道 + JS 首屏条数的事实源 |
| `--ctl-h / --radius / --radius-ctl` | 控件高度与圆角 |
| `--overlay-rgb / --overlay-bg` | 封面覆盖件暗底（逗号分隔，勿改成空格） |

**不要**：在组件里硬编码新的暗底色/圆角/阴影；先找现有令牌。改名/删除令牌前 grep `tests/test_app.py`（有对比度正则与选择器断言）。

**可见性三件套**：要「移出视野且不可聚焦」时，`transform` 移出 + `opacity:0` 淡出 + `visibility:hidden` 退出可聚焦序列，三者齐备。

**`visibility` 是离散属性**：与 `transform` / `opacity` 一起写 ease 过渡会在 50% 处翻转（元素滑到一半凭空消失）。过渡必须拆成两份——隐藏方向 `visibility 0s linear <时长>`（延迟到动画结束），显示方向 `visibility 0s`（立即生效）；`transition` 写在目标状态上。

**`display:flex` 会盖掉 `hidden` 属性**：任何 `display:flex` 的行都要显式写 `[hidden]{display:none}`（已有三处先例：`.pl-*`、`.search-clear`、`.app-exit-row`）。

## 12. 测试与契约

- `tests/test_app.py` 把**整个前端拼接串**做子串断言：改 CSS/模板/JS 前先 grep 断言字符串，否则改对了也会红。
- 关键断言包括：`.uc-auto-pill.on` 的 `color:#fff` 前缀、`background:var(...)`、`.pl-seg.on`、`minmax` 轨道公式、顶栏顺序、搜索归属等。
- `tests/js_runner/pilot_session_test.mjs`：Node + 最小 DOM 桩，真实执行 `player.js/search.js`，验证「迟到响应不落地」。由 pytest 子进程驱动，不得依赖 npm 包。
- `tests/js_runner/player_robustness_test.mjs`（断流恢复/双轨单飞/切号清预热/本地文件缺失提示等 12 场景）与 `tests/js_runner/ui_hygiene_test.mjs`（角标显隐、解析按钮复位、live region 值变才写等 5 场景）：同款行为驱动，静态断言只锁接线、行为断言锁语义，二者配套。
- 新增带 `.vi-follow` 的卡片后，渲染器末尾必须 `refreshFollowChips()`。

## 13. 新增页面 / 卡片 / 控件的检查清单

新增页面：

1. `templates/index.html`：导航项 + `<div class="page" data-page="x">` + `list-x` / `meta-x`。
2. `static/js/pages/x.js`：`registerPage('x', {...})`。
3. `app.js`：import 页面模块；把内联函数挂桥。
4. `lib.js` 的 `PAGE_SEARCH_PLACEHOLDER` 加占位文案。
5. `test_app.py` 的页面顺序/切片断言同步。
6. `docs/product/02-ux-spec.md` 加页面规格。

新增卡片/覆盖件：

1. 先找同角色既有控件照搬（不要新造一套）。
2. 覆盖件并进底部 flex 条，用 `--overlay-bg`。
3. 状态标记只降视觉重量，不删。
4. 渲染器末尾 `refreshFollowChips()`（若带关注胶囊）。
5. 补契约测试（选择器 + 行为级解析断言）。
