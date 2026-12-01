---
doc: architecture/10-upstream-calls
title: 上游调用清单
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 82f9333
update_when: 增删上游端点、改 governor 分类、改触发时机或频率量级、改新增调用前的算账清单
---

# 上游调用清单

> 结论先行：本项目一共 **29 个直连上游的调用点**（`bilibili_api.py` 22 个、`bilibili_auth.py` 3 个、`extras.py` 2 个、`online.py` 1 个、`update_check.py` 1 个），覆盖 **21 个上游端点**（17 个 B 站 API + 2 个 passport 端点 + 1 个 B 站 CDN 主机族 + 1 个 GitHub API）。
>
> 其中 27 个走 [governor](06-runtime-limits.md#5-限流与冷却)；2 个**不经 governor**：B 站 CDN 取流（`online._fetch_upstream`，拿的是上游下发的直链不是 API）与 GitHub 检查更新（`update_check._http_get`，非 B 站目标，刻意不共用账号级冷却——理由见 UC-29）。

本文是[工程规范](../standards/00-engineering.md) §1 总原则第 5 条「保守请求」的落地依据：**新增一个上游调用前，先到 §5 的清单里把账算清楚。**

## 1. 计数口径

「调用点」= 代码里**真正发出一次 HTTP 请求**的位置，不是函数个数、不是路由个数。

| 口径 | 规则 |
|---|---|
| 计入 | `bilibili_api.py` 里的 `_get(` 调用（不含 `def _get` 本身）与 `governor.call(` 调用 |
| 计入 | `bilibili_api.py` 里的 `_paged_get(` 调用（分页壳；每个壳对应一个具体端点） |
| 计入 | `bilibili_auth.py`、`extras.py` 里的 `governed_get(` 调用 |
| 计入 | `online.py` 里 `online._fetch_upstream` 的取流调用 |
| 计入 | `update_check.py` 里的 `requests.get(` 调用（唯一出网入口 `_http_get`） |
| 不计入 | `parsing.py` / `downloader.py` 里 yt-dlp **内部**的 HTTP（只有 `governor.wait("media")` 启动闸，见 §3） |
| 不计入 | 纯本地读取（浏览器凭据库、磁盘缓存、状态文件） |

按模块分：`bilibili_api.py` **22** 个（16 个 `_get` + 5 个 `_paged_get` + 1 个 `governor.call`）、`bilibili_auth.py` **3** 个、`extras.py` **2** 个、`online.py` **1** 个、`update_check.py` **1** 个，合计 **29** 个调用点。

计数口径由 `tests/test_upstream_calls.py` 用 AST 机械核对，代码里多一个或少一个调用点，测试即红。

## 2. 调用点清单

治理类别 = governor 的 `kind`；`default` 与 `auth` 都只占在途槽、不加接口间隔（间隔数字见 [运行时 §5.1](06-runtime-limits.md)）。

风控敏感度：**高** = 账号级接口 / 写操作 / 认证端点 / 上游计费与出口绑定的直链；**中** = 单视频或按量放大的读接口；**低** = 账号内只读列表。

| # | 端点 | 所在函数（文件） | 治理 | 触发时机 | 频率量级（计算依据） | 敏感度 | 备注 |
|---|---|---|---|---|---|---|---|
| UC-01 | `https://api.bilibili.com/x/web-interface/nav` | `bilibili_api._my_mid` | `default` | 需要账号 mid 的分页拉取前置：`/api/followings`、`/api/follow-updates`、`/api/fav-seasons`、`/api/fav-folders` | 每个这样的动作 1 次；一次「收藏夹页」= 1 次（UC-07 内部再 1 次） | 中 | 账号级接口；失败即整页失败 |
| UC-02 | （由调用方传入，见 UC-18…UC-22） | `bilibili_api._paged_get` | `default` | 收藏夹 / 合集 / 关注列表的分页拉取 | 每页 1 次请求，页间固定 0.3s 间隔；关注列表 0.2s | 随被调端点 | 统一分页壳；风控错误按端点原样上抛 |
| UC-03 | `https://api.bilibili.com/x/v2/history` | `bilibili_api.fetch_history` | `default` | 打开「观看历史」页 | 每页 1 次；网络异常重试最多 3 次（退避 1s/2s） | 低 | 无缓存 |
| UC-04 | `https://api.bilibili.com/x/v2/history/toview` | `bilibili_api.fetch_watchlater` | `default` | 打开「稍后再看」页 | 每页 1 次 | 低 | 响应落页面缓存 |
| UC-05 | `https://api.bilibili.com/x/web-interface/view` | `bilibili_api.fetch_video_view` | `default` | 在线播放直连快速路径第 1 步；批量解析的纯 BV 轻路径；自动追更分 P 抽查 | 每次解析 1 次；在线解析缓存 10 分钟内命中则 0 次；分 P 抽查每轮每 UP ≤1 次（LRU 轮转任务史里下过的稿件） | 中 | 失败返回 None，由调用方回落 yt-dlp；412/429 原样上抛（解析路由翻 429，在线播放回落 yt-dlp） |
| UC-06 | `https://api.bilibili.com/x/player/playurl` | `bilibili_api.fetch_playurl` | `default` | 在线播放直连快速路径第 2 步 | 同 UC-05：每次解析 1 次 | 中 | 未签名端点对登录态仍生效；取回 DASH 直链。响应里的 `last_play_time`（毫秒）/`last_play_cid` 被 PROD-05 用作账号播放进度，**不新增调用点**（见 §5.5） |
| UC-07 | `https://api.bilibili.com/x/v3/fav/folder/created/list-all` | `bilibili_api.fetch_fav_folders` | `default` | 打开「我的收藏」页；收藏夹封面拼图 | 每动作 1 次 + 前置 nav 1 次（UC-01） | 低 | 响应落页面缓存 |
| UC-08 | `https://api.bilibili.com/x/v3/fav/resource/list` | `bilibili_api.fetch_fav_folder_covers` | `default` | 收藏夹卡拼图封面兜底（列表接口 cover 常为空） | **每个收藏夹 1 次**，夹间 0.3s；夹数 N → N 次 | 中 | 进程内 10 分钟缓存；单夹失败不影响其他夹，但 412/429 上抛 |
| UC-09 | `https://api.bilibili.com/x/web-interface/nav` | `bilibili_api._WbiSigner._fetch_key` | `auth` | 首次 WBI 签名（关注动态 / 搜索 / 首页推荐 / UP 投稿）或 key 的 30 分钟 TTL 到期 | 每认证上下文 ≤1 次/30 分钟；上游报签名失配时强刷 1 次 | 中 | key 按认证上下文缓存 |
| UC-10 | `https://api.bilibili.com/x/relation/modify` | `bilibili_api.modify_relation` | `sensitive` | 用户点「关注 / 取关」 | 每次点击 1 次 POST | 高 | 写操作，带 CSRF；重复关注按成功处理；成功后作废关注列表缓存 |
| UC-11 | `https://api.bilibili.com/x/web-interface/wbi/search/type` | `bilibili_api._search_raw` | `sensitive` | 站内搜索提交 | 每次提交 1 次 | 高 | WBI 签名接口；同词同页 5 分钟内命中缓存则 0 次 |
| UC-12 | `https://api.bilibili.com/x/web-interface/wbi/search/type` | `bilibili_api._search_raw`（签名失配重试） | `sensitive` | 上游回 -403 / 「wbi 校验失败」 | 与 UC-11 同一次动作内最多再 1 次 | 高 | 强刷 key 重签，只重试一次；仍失败如实报错 |
| UC-13 | `https://api.bilibili.com/x/web-interface/card` | `bilibili_api.fetch_up_card` | `default` | 把 UP 加进自动下载清单（`/api/up-list/add`） | 每次添加 1 次 | 中 | 清单已有且游标齐全时整条跳过，不发请求 |
| UC-14 | `https://api.bilibili.com/x/space/wbi/arc/search` | `bilibili_api.fetch_up_videos` | `sensitive` | 关注动态页；每轮追更；添加 UP 到清单 | 关注动态页 = 每个关注 UP 1 次（UP 间 1.5s）；**每轮追更 = 每 UP ≤3 次**（`auto_refresh.MAX_PAGES` 预算）；加清单 1 次 | 高 | 12 天 3 次 412 的全部来源；带 `dm_img_*` 指纹与 buvid3 |
| UC-15 | `https://api.bilibili.com/x/space/wbi/arc/search` | `bilibili_api.fetch_up_videos`（签名失配重试） | `sensitive` | 同 UC-14，上游报签名失配 | 与 UC-14 同一次动作内最多再 1 次 | 高 | 强刷 key 重签，只重试一次 |
| UC-16 | `https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd` | `bilibili_api.fetch_home_feed` | `sensitive` | 打开首页推荐流 | 每次请求 1 次 | 高 | WBI 签名接口；第 1 页非空时另落一份页面缓存 |
| UC-17 | `https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd` | `bilibili_api.fetch_home_feed`（签名失配重试） | `sensitive` | 同 UC-16 | 同一次动作内最多再 1 次 | 高 | 强刷 key 重签，只重试一次 |
| UC-18 | `https://api.bilibili.com/x/v3/fav/folder/collected/list` | `bilibili_api.fetch_collected_seasons` | `default` | 打开「追更合集」页 | 最多 5 页 × ps=20（`max_pages=5`）；前置 nav 1 次（UC-01） | 低 | 响应落页面缓存；页数用尽仍有下一页 → 明确失败（不返回半截） |
| UC-19 | `https://api.bilibili.com/x/space/fav/season/list` | `bilibili_api.fetch_season_content` | `default` | 进入某个合集；每轮追更的合集订阅 | 最多 30 页 × ps=20（`max_pages=30`） | 中 | 每轮追更 = 合集数 × 实际页数；页数用尽仍有下一页 → 明确失败 |
| UC-20 | `https://api.bilibili.com/x/v3/fav/resource/list` | `bilibili_api.fetch_fav_content` | `default` | 进入某个收藏夹；每轮追更的收藏夹订阅 | 最多 26 页 × ps=20（`max_pages=26`；500 条上限 + 1 页余量） | 中 | 每轮追更 = 收藏夹订阅数 × 实际页数；页数用尽仍有下一页 → 明确失败 |
| UC-21 | `https://api.bilibili.com/x/relation/followings` | `bilibili_api.fetch_followings` | `default` | 关注动态页内部（`fetch_follow_updates`） | 每次 1 次（`max_pages=1`）；前置 nav 1 次（UC-01） | 中 | 关注动态页只取第 1 页的 UP（上限 30） |
| UC-22 | `https://api.bilibili.com/x/relation/followings` | `bilibili_api.fetch_followings_all` | `default` | 打开「关注 UP」页 | 缓存未命中时最多 10 页 × ps=50；前置 nav 1 次（UC-01） | 中 | 10 分钟内存缓存；页数预算耗尽仍有余量时显式带 `truncated`（唯一保留部分列表的调用方，不是静默截断） |
| UC-23 | `https://passport.bilibili.com/x/passport-login/web/qrcode/generate` | `bilibili_auth.qrcode_generate` | `auth` | 用户点「扫码登录」 | 每次扫码 1 次 | 高 | 认证端点；密钥不落访问日志 |
| UC-24 | `https://passport.bilibili.com/x/passport-login/web/qrcode/poll` | `bilibili_auth.qrcode_poll` | `auth` | 扫码登录轮询 | **每 2 秒 1 次**，直到用户确认或超时 | 高 | 认证端点；轮询密钥不落访问日志 |
| UC-25 | `https://api.bilibili.com/x/web-interface/nav` | `bilibili_auth.get_login_status` | `auth` | 前端刷新登录态（启动、账号代际变更后） | 每次刷新 1 次 | 中 | 账号身份判定源；返回只含非敏感元数据 |
| UC-26 | `https://api.bilibili.com/x/player/pagelist` | `extras._cid_for` | `default` | 下载任务收尾时抓弹幕 | 每个任务 1 次 | 低 | 同一响应里带分 P 时长与弹幕分段数 |
| UC-27 | `https://api.bilibili.com/x/v2/dm/web/seg.so` | `extras._fetch_segment` | `bulk` | 同上，按段抓弹幕 | **每任务 = ⌈时长/360s⌉ 次，上限 36 段**（段间 0.25s 间隔） | 中 | 分片是上游算得最狠的一类；全部尽力而为，失败不影响下载 |
| UC-28 | B 站 CDN 主机族（`bilivideo.com` / `bilivideo.cn` / `akamaized.net` / `szbdyd.com` / `mountaintoys.cn`） | `online._fetch_upstream` | **不经 governor** | 浏览器取流（`/online/stream/<token>`） | **每次 Range 请求 1 次**；拖进度条会成批产生 | 高 | 直链绑定网络出口，换出口即 403；403 自动重签一次（3 秒冷却内同视频只重签一次） |
| UC-29 | `https://api.github.com/repos/<owner>/<repo>/releases/latest` | `update_check._http_get` → `update_check._fetch_latest_release` | **不经 governor** | 用户点「检查更新」按钮 | 每次点击 1 次；成功结果缓存 1 小时、失败缓存 5 分钟 | 低 | 非 B 站出站目标，主机写死、不带凭据；**刻意不经 governor**——那个治理器的冷却是账号级且不区分目标主机，GitHub 的一次 429 会被当成「B 站限流」把整个应用拖进冷却 |

### 2.1 调用链上的放大关系

三处会把「一次用户动作」放大成多次上游请求：

| 放大点 | 放大倍数 | 事实源 |
|---|---|---|
| 静默预热 | 一页渲染 → 最多 6 次解析请求 → 最多 **12 次上游调用**（每次 = view + playurl） | `player.js` 的 `WARM_LIMIT`；UC-05 + UC-06 |
| 签名失配重试 | 该动作的上游调用数 ×2（上限） | UC-12 / UC-15 / UC-17 |
| 403 重签 | 该视频的取流数 ×2（上限），冷却窗口内只重签一次 | `online._reissue`；UC-28 |

反过来说，也有三处把调用数压下去：在线解析缓存（10 分钟）、搜索缓存（5 分钟）、关注列表缓存（10 分钟）。

## 3. 不计入调用点口径的间接上游链路

| 链路 | 所在函数（文件） | 治理方式 | 说明 |
|---|---|---|---|
| yt-dlp 完整提取（解析 / 下载） | `parsing._extract_info`（`parsing.py`）、`downloader._prepare_download_attempt`（`downloader.py`） | 只有 `governor.wait("media")` **启动闸**，不是逐请求治理 | yt-dlp 内部自己发多少 HTTP，项目数不了、也不保证被识别。**文档与 UI 不得声称「所有网络请求都受两槽限制」** |
| 浏览器凭据读取 | `browser_cookies.extract_cookies`（`browser_cookies.py`） | 无 | 读本机浏览器凭据库，不发网络请求 |
| 本机回环探测 | `desktop.py` | 无 | 只打本机 127.0.0.1 的就绪探针 |

## 4. 调用量基线（实测）

基线取自本机 `data/app.log` 与轮转文件 `data/app.log.1` 的**聚合计数**（只统计条数，不含任何标题、ID、URL）：

| 指标 | 值 |
|---|---|
| `data/app.log` 覆盖区间 | 2026-11-17 ~ 2026-11-30（14 天） |
| `/api/online/qualities` 请求 | 2963 次，其中 2xx 2895 次 |
| 日均 `/api/online/qualities` | 约 212 次 |
| 含 `data/app.log.1` 后（2026-11-16 起 15 天） | 3677 次，其中 2xx 3572 次 |
| 对照：`/api/home-feed`（14 天） | 417 次 |
| 对照：`/api/follow-updates`（14 天） | 144 次 |
| 对照：`/api/search`（14 天） | 31 次 |
| 对照：`/api/login/status`（14 天） | 227 次 |
| 对照：`/api/relation/modify`（14 天） | 6 次 |

**读这张表要注意的口径**：访问日志条数 ≠ 上游请求数。在线解析有 10 分钟解析缓存、前端有 20 分钟预热去重，同一视频的重复请求不会各打一次上游。所以上表是**上界**，用来做量级对照，不是精确的上游计数。

**这张基线回答不了的问题**：静默预热、悬停、点击、断流恢复现在共用同一个路由，访问日志分不出来。`/api/online/qualities` 的 2963 次里有多少是「用户根本没打算看的」——这就是 `reason` 打点要解决的问题（见 §5.4）。

## 5. 新增调用前的算账清单

**规则**：新增任何一个发往上游的调用之前，下面 7 条必须全部有答案。答不上来的条目不许合入。

### 5.1 七问

| # | 问题 | 合格答案的样子 | 不合格的样子 |
|---|---|---|---|
| 1 | **这次调用打哪个端点？** | 写出完整路径，并确认它在上游文档里的归属 | 「调个接口试试」 |
| 2 | **一次用户动作会打几次？** | 给出可复算的式子：`每轮追更 = UP 数 × ≤3 次 arc/search + 合集数 × 页数` | 「偶尔一次」 |
| 3 | **归到哪个 governor 分类？** | `sensitive` / `bulk` / `media` / `auth` / `default`，并说明为什么不是更严的那一档 | 「沿用旁边的写法」 |
| 4 | **能不能缓存？缓存多久、键是什么？** | 写清 TTL 与键（含认证上下文隔离）；缓存键必须按 `fingerprint/incarnation/generation` 隔离 | 「先不缓存，以后再说」 |
| 5 | **失败时用户看到什么？** | 具体文案 + 稳定错误码；风控要回 429 并带 `Retry-After`，不能退化成 500 | 「弹个错误就行」 |
| 6 | **失败能不能降级？降级路径会不会再打一次上游？** | 写明回落路径与它的额外请求数（例如直连快速路径回落 yt-dlp = 再来一次秒级提取） | 「失败就重试」 |
| 7 | **它会不会放大已有调用？** | 与静默预热、签名重试、403 重签、分页叠加后的倍数算出来 | 「就多一个请求而已」 |

### 5.2 附加检查

- [ ] 新的 URL 参数里**没有**凭据、账号指纹、UP 标识或任何能反推身份的串。
- [ ] 新请求**经 governor**（直接 `requests` 调用必须走 `governed_get` / `governor.call`）。确有理由不走的（如 UC-29 那个非 B 站目标），必须在 §2 表里显式写「不经 governor」并写清理由——不能默认省略。
- [ ] 网络请求**带 timeout**。
- [ ] 响应里的风控码（-412 / -429）会被 `governor.note_api_code` 上报，而不是被吞掉。
- [ ] 新增的打点参数只含固定词表（见 §5.4），并且会被访问日志脱敏过滤器放过——打点本身不能成为注入面。
- [ ] 新调用点已登记进 §2 表格，计数口径（§1）同步更新。

### 5.3 保守请求的三条底线

1. **能不发就不发**：先问「这一次请求能不能被已有缓存、已有响应、已有字段满足」。
2. **能不发就不多发**：重试、翻页、放大路径都要算进倍数，不许「顺手再试一次」。
3. **发了要看得见**：调了哪个端点、因为什么动作、风控敏感度多高，都要在 §2 表里有登记。

### 5.4 打点参数的约定

服务日志要能回答「这次请求是为什么发起的」，就得给请求加一个**原因标记**。

- 取值来自**固定词表**，白名单之外的词一律不发（防止调用方把任意字符串塞进查询串——那既是日志注入面，也是无意义的上游请求）。
- 取值**不含**任何凭据、标题、ID、URL；它会原样出现在访问日志里。
- 词表必须与前端实现同源：`player.js` 的 `PARSE_REASONS` = `hover`（鼠标悬停播放键）/ `warm`（渲染后静默预热）/ `play`（用户点播放）/ `recover`（断流自动恢复）。

当前状态：前端已带 `reason`（`static/js/player.js` 的 `parseUrl`）；服务端路由 `/api/online/qualities` 尚未读取该参数——参数已经在访问日志里，聚合 `?reason=` 即可统计，但**后端把它落进结构化日志属于另一处改动**，见 §6。

### 5.5 已登记用例：在线播放续播复用 UC-06 的响应字段（PROD-05，2026-12-01）

**结论：不新增调用点，上游调用总数仍是 29。** 2026-12-01 探针实测（两次脚本，合计 6 次上游调用）确认：`/x/player/playurl` 的 `data` 里本来就带 `last_play_time` 与 `last_play_cid`；同名字段在 `/x/player/wbi/v2` 里实测为 `last_play_time=18000`，与 `/x/v2/history` 里同一条视频的 `progress=18`（秒）一致，即**毫秒**口径。探针试过的 `/x/v2/history/cursor` 返回不可用（空响应），`/x/player/wbi/v2` 虽然也带该字段、但需要 WBI 签名，**没有采用**——现有 playurl 已经满足，不再多打一个请求。

按 §5.1 七问：

| # | 问题 | 答案 |
|---|---|---|
| 1 | 打哪个端点 | 无新增；复用 UC-06 `https://api.bilibili.com/x/player/playurl`（`bilibili_api.fetch_playurl`） |
| 2 | 一次用户动作打几次 | **0 次额外**。解析次数不变：每次解析 1 次 playurl（缓存 10 分钟内命中则 0）；悬停/静默预热/点击/断流恢复共同的口径不变 |
| 3 | governor 分类 | 沿用 UC-06 的 `default`（单视频账号内只读，与 view/playurl 同级，不是 `sensitive`） |
| 4 | 缓存 | 不新增缓存。派生进度随解析缓存走（键 = 认证上下文 + URL，TTL 10 分钟），并带 `fetched_at`；超过 10 分钟的进度视为过期，`online._payload_watch` 不采信 |
| 5 | 失败时用户看到什么 | 什么都不看到：静默降级到本机记录或从头。`/api/online/qualities` 仍 200，`resume.position=0` |
| 6 | 失败能否降级、降级是否再打上游 | 能；降级到 `data/play-progress.json` 的本机记录（按账号安全键分桶）或从头，**0 额外上游请求** |
| 7 | 会不会放大已有调用 | 不会。没有新请求，不进入签名重试、403 重签、分页链路；静默预热的 6 次解析上界不变 |

附加检查：没有新的 URL 参数（凭据/账号指纹不进上游）；没有新请求所以不涉及 governor 与 timeout；风控码仍由 `_safe_json` 里的 `governor.note_api_code` 上报；没有新增打点参数；调用点清单无需新增 UC 行，仅在 UC-06 备注登记字段用途。

上游的 `last_play_time` **只有位置、没有时间戳**。续播的「较新者」比较因此按值去重：同一位置值首次被观测到的时刻就是它的 `updated_at`，值不变不刷新，值变了才当成「上游刚更新」。否则每次重新解析都会把几分钟前的网页进度刷成「刚刚」，反过来压过应用内刚看到的位置（应用不回写 B 站，服务端位置一直不变）。这条观测记录与播放进度一起落在 `data/play-progress.json`，仍然是 0 上游请求。

新增的**本机**读写只有一处：`POST /api/online/progress` 把播放位置写进 `data/play-progress.json`（每个账号 300 条 LRU）。它不访问 B 站，不计数；不向 B 站回写进度、不发心跳。

## 6. 后续（不在本包内）

- 两周后按 `reason` 的分布决定是否收紧静默预热上限（`WARM_LIMIT`）；判断依据写在 BACKLOG，不在本文改参数。
- 本文的调用点计数由 `tests/test_upstream_calls.py` 锁死；新增调用点时，**先改代码再改本文**，测试会告诉你差几个。

### 6.1 服务端待补的改动（`app.py`，不归本包）

前端已经把 `reason` 发出去了，访问日志里能看到 `?reason=warm`。服务端要做的是**把它变成一个可聚合的日志字段**，并明确它**不参与任何业务判断**（解析结果与 `reason` 无关）。

现状：`app.online_qualities` 只读 `url` 一个查询参数，`reason` 未被读取、未被校验、也未进任何结构化日志。访问日志里它只是一段文本（werkzeug 的 request line），聚合时要 `grep reason=` 而不是按字段查。

建议改动（精确到代码）：

1. **取值与白名单**。在 `online_qualities` 里读 `request.args.get("reason")`，用 `_string(..., max_length=16)` 取值；**白名单外的值归一化成空串而不是报错**——打点参数不该让正常播放失败（前端已保证只发白名单值，后端这一层是防外部构造）。
2. **默认值**。缺省（老前端、书签、手工 curl）按空串处理，语义等同「未标注」，**不要**默认成 `play`——那会把没打点的请求算进用户的点击量里，污染统计。
3. **落到结构化日志**。在路由里 `log.info("在线解析 reason=%s", reason)` 一行即可；`bd.app` logger 已经写在 `app.log`。若要按字段聚合，建议固定格式（如 `reason=warm`）以便 grep/awk。
4. **不要回显进响应体**。`reason` 不需要出现在返回 JSON 里——前端不需要它，出现在响应里只会多一份可被日志/缓存记录的数据。
5. **不要落进上游请求**。`reason` 只用于本机日志，**绝不能**拼进 `bilibili_api` 的 `params`——那等于把本地打点变成发给 B 站的额外参数。
6. **脱敏不需要动**。`reason` 取值是固定词表（`hover`/`warm`/`play`/`recover`），不含凭据、标题、ID；现有的 `app._LOG_SECRET_QUERY` 过滤器只匹配凭据类查询参数（清单在 `app.py` 里，不在本文件展开），`reason` 不在其中，也**不应该**被加进去——加了会把正常的打点也一起抹掉。
