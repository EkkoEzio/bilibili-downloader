---
doc: architecture/07-security-privacy
title: 安全与隐私
status: current
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 改同源策略、白名单、凭据存储、日志脱敏、打包隐私规则
---

# 安全与隐私

> 本项目是**本机单用户工具**，不是多租户服务。安全目标不是「防住本机用户」，
> 而是：**防住浏览器里的第三方页面、防住上游输入的越界、防住产物泄露个人信息**。

## 1. 信任边界

| 主体 | 信任级别 | 说明 |
|---|---|---|
| 本机用户 | 完全信任 | 能读 `data/`、能改代码；不在防护范围 |
| 本机其它进程 | 不信任但不可防 | 同用户进程可读文件；不承诺防恶意本地进程 |
| 浏览器里的第三方页面 | **不可信** | 可能尝试跨站调用本机 API、DNS rebinding |
| 用户粘贴的 URL / Cookie 文本 | **不可信输入** | 必须白名单、限长、转义 |
| B 站上游响应 | 半可信 | 字段可能缺失/类型漂移；主机可能被换 |
| GitHub 上游响应 | 半可信 | 仅用于「检查更新」；`html_url` 等字段按半可信处理（主机不符就丢弃） |
| 打包产物接收者 | — | 产物不得含开发者个人信息 |

**不在范围**：磁盘加密、防内存抓取、防同机同用户恶意进程、供应链攻击（依赖本身被投毒）。这些需要操作系统/组织级措施，本项目不宣称覆盖。

## 第三方组件分发（2026-11-30 TECH-01）

安装包随包分发第三方二进制，许可义务随包履行：

| 组件 | 来源 | 许可 | 声明位置 |
|---|---|---|---|
| ffmpeg（内置于 `bin/`） | PyPI `imageio-ffmpeg` 0.8.2 捆绑的静态构建 | **GPL**（二进制本身；编译配置含 `--enable-gpl`、libx264、libx265，无 `--enable-nonfree`） | 安装包内 `THIRD_PARTY_LICENSES.md` 与 `bin/FFMPEG-LICENSE.txt`（含 GPL-2.0 全文） |
| imageio-ffmpeg（Python 包装层） | 同上 | BSD-2-Clause | 同上 |
| terminal-notifier（mac 通知） | PyPI `pync` 2.0.3 捆绑 | MIT | 同上 |

原则：**随包分发就要随包附许可与源码获取方式**。构建取不到组件时**中止构建**（明确失败），不产出「装上了但用不了」的包。

## 第二个出站目标：GitHub（2026-12-01 TECH-17）

「检查更新」是应用第一个非 B 站的出站目标。

| 项 | 约定 |
|---|---|
| 目标 | `api.github.com`（**写死**），仓库坐标也是常量；模块不读任何用户输入 |
| 触发 | **仅用户主动点「检查更新」**；不挂在 `/api/app/info` 上（那会被每次打开都打一遍） |
| 携带 | 无 Cookie、无 Authorization、无账号标识、无任务信息、无本机路径、无本地版本号 |
| 重定向 | 跨主机一律拒绝；同主机最多 3 跳，且必须 https + `api.github.com` + 标准端口 |
| 超时 | 5 秒 |
| 缓存 | 成功 1 小时；失败 5 分钟（失败多半是网络问题、没消耗配额，短一点让用户修好网络能马上重试；5 分钟最多 12 次，离匿名 API 的 60 次/小时还远） |
| 失败呈现 | 路由回 **200** + `{ok:false, reason}`——点一下按钮不该看到「服务器处理失败」 |

**为什么不经 `request_governor`**：那个治理器的冷却是**账号级且不区分目标主机**——`call()` 对任何 412/429 都会 `trip()`，冷却期内任何请求都被拦。复用它的后果是双向污染：GitHub 一次 429 会让整个应用进入「B 站限流」冷却；反过来 B 站冷却期间这次检查也查不了。本模块自带超时与失败处理，不带任何共享冷却。测试用 AST 判「有没有 import / 有没有调用」来锁死这一点（不用源码文本搜索——模块 docstring 里写着「为什么不用 governor」，文本搜索会把说明当违规）。

## 2. 本机访问边界

Flask 默认只监听 `127.0.0.1`；`before_request` 的 `local_request_guard` 再做三件事：

1. **Host 必须是 loopback 或 `BD_TRUSTED_HOSTS` 白名单成员**：回环三名 `localhost` / `127.0.0.1` / `[::1]`（可带合法端口），白名单来自环境变量、解析期归一化、不支持通配符。桌面默认白名单为空，判定与纯回环一致。这挡 DNS rebinding——攻击者把域名解析到 127.0.0.1，但 Host 仍是攻击者域名。
2. **`Sec-Fetch-Site` 只能是 `same-origin` 或 `none`**；`cross-site` 一律 403。
3. **`Origin` / `Referer` 必须与 Host 同源**（Referer 允许带路径）。

三者都缺失时放行，以兼容 `curl`、Flask `test_client`、本机脚本。这意味着**本机任意进程都能调用 API**——这是「本机单用户」模型的自觉取舍，不是漏洞。

设置 `BD_ACCESS_TOKEN` 后，守卫在上述检查之后再执行口令门：所有请求须持 `Authorization: Bearer` 头或 `bd_access` cookie（HttpOnly、SameSite=Lax）；`GET /` 可用 `?token=` 一次性换取 cookie，其余路径不收查询串口令。口令门不豁免同源检查——它是身份层，跨站防线不变。

**服务器模式（Docker/NAS）**：`BD_HOST` 非回环时为远程访问形态，启动校验强制要求同时设置 `BD_ACCESS_TOKEN` 与 `BD_TRUSTED_HOSTS`，缺一拒绝启动；口令仅允许可打印 ASCII。反向代理信任是显式开关：`BD_TRUST_PROXY=1` 才启用 ProxyFix，且只可与非回环监听同时出现，只信任 `X-Forwarded-Proto`/`-Host`、显式 `x_for=0`（不信任转发链伪造的来源 IP）；经 HTTPS 代理换取的口令 cookie 带 `Secure`。Docker 镜像白名单 COPY + 入口脚本首启权限（root 只 chown 挂载根后 setpriv 降权 uid 1000）。详见 [ADR-0014](../decisions/ADR-0014-server-mode.md)。

**不变量**

- **INV-SEC-01**：桌面默认监听 `127.0.0.1` 不得改动；远程访问只走 ADR-0014 服务器模式（显式环境变量 + 启动硬校验），不得提供其他远程访问开关。
- **INV-SEC-05**：`BD_HOST` 非回环时，`BD_ACCESS_TOKEN` 与 `BD_TRUSTED_HOSTS` 缺一即拒绝启动；白名单只收显式主机名/IP，不得支持通配符。
- **INV-SEC-02**：任何新路由都继承 `before_request`；不得用 `@app.route` 之外的机制绕过守卫。
- **INV-SEC-03**：`/api/*` 必须 `no-store`；错误不得回显堆栈、上游 URL、凭据。

## 3. SSRF 与两道白名单

### 3.1 输入闸门（用户能喂进来的）

`online.input_url_allowed(url)`：hostname 必须是 `bilibili.com` 或子域，scheme 必须 http/https。

- 用 `urlparse().hostname` 精确/子域匹配，**不用子串**（`https://evil.com/?x=bilibili.com` 会骗过子串检查）。
- 只用于 `/api/online/qualities` 的入口。

### 3.2 回源闸门（上游能下发的）

`online.stream_url_allowed(url)`：hostname 必须属于 B 站 CDN 主机族：

```
bilibili.com, bilivideo.com, bilivideo.cn, akamaized.net, szbdyd.com, mountaintoys.cn
```

- 这是**允许清单**：B 站换 CDN 供应商时可能新增域族（`mountaintoys.cn` 就是 2026-11-28 补的）。
- 用在每条轨注册 token 前。

### 3.3 为什么必须分开

历史事故：两份清单共用一份。回源清单随 CDN 增补，于是「每补一个 CDN 域」= 「对用户多开放一个可被 yt-dlp generic 提取器解析的站点」，SSRF 面随可用性一起变大。

分开后：

- 补 CDN 只扩大**上游能下发**的范围，不扩大**用户能输入**的范围。
- 单轨被拒只跳过该轨，并记录主机名；全部视频轨被拒先抛 `StreamHostNotAllowedError`，`resolve` 再试一次 yt-dlp，仍被拒才回 502 `stream_host_not_allowed`。

**不变量**

- **INV-SEC-04**：两套后缀清单不得合并；新增 CDN 域只加 `_STREAM_HOST_SUFFIXES`。
- **INV-SEC-05**：白名单命中要全、落空要软、失效要可见（被拒主机名进日志）。
- **INV-SEC-06**：token 化转发必须固定补 B 站 Referer/UA，且只允许已注册 token；不得接受任意 URL 参数。

### 3.4 二维码图片

`/api/login/qrcode-image` **不在服务端抓取 URL**，而是用 `qrcode` 库把 URL 画成本地图片。白名单（https + `bilibili.com` 子域 + 无 userinfo + 端口 443）是为了防止把钓鱼地址渲染成「看起来像官方登录」的二维码。不要改成「服务端下载图片」。

## 4. 凭据

| 凭据 | 存储 | 保护 |
|---|---|---|
| SESSDATA / bili_jct / DedeUserID | `data/sess.json`、`data/cookies.txt`、`data/qr-cookies*.txt` | 原子写 + POSIX `0o600`；不写日志、不进 API |
| 认证上下文 | `data/auth-context.json` | 只含指纹/生命期/代际，不含凭据 |
| Edge Cookie | 由 yt-dlp 按 profile 读取（browser 来源），或按需导出临时 cookiefile | 用完即删；不复制进仓库 |
| 二维码 key | 前端内存 | 日志脱敏 |

**不变量**

- **INV-SEC-07**：任何 API 响应不得包含 SESSDATA、bili_jct、Cookie 内容、二维码 key。
- **INV-SEC-08**：日志不得记录完整敏感响应；访问日志必须过滤 `?key=` / `?url=…qrcode_key=` 与 `/online/stream/<token>`。
- **INV-SEC-09**：凭据文件写入失败必须回滚并明确报错，不得留下半写状态。
- **INV-SEC-10**：`data/` 永不入库（`.gitignore`）、永不进安装包。

## 5. 输入校验

所有写接口经 `_json_object` + 类型化字段函数：

- 字符串：限长（默认 256；URL 8192）、去控制字符（由调用方决定）。
- 整数/数值：范围、有限性（`NaN`/`Inf` 拒绝）。
- 布尔：严格转换。
- 列表：数量上限、元素类型。
- 未知字段忽略（配置）或拒绝（业务参数按需）。

**前端渲染**：动态文本必须 `escapeHtml`；外部 URL 只允许 HTTP(S)（`safeHttpUrl`）；数字用 `nonNegativeInt` / `safeDecimalId`。上游数据不可信。

## 6. 路径安全

所有文件操作必须证明「在下载根内」：

- `resolve_download_path`：解析后必须 `is_relative_to(root)`；`must_exist` 时还要求存在。
- 删除前再次复验：下载根本身、根外路径、根内 symlink 指向根外，一律拒绝。
- manifest 未列出的文件不删；legacy 任务主媒体候选不唯一时不删。
- 改名冲突时，外来副件不认领、不覆盖。

**不变量**

- **INV-SEC-11**：不得用字符串拼接路径；一律 `Path` + 解析 + 边界检查。
- **INV-SEC-12**：`artifact_root` 创建时钉死；切换下载目录不得让旧任务操作新目录。

## 7. 打包隐私红线

安装包不得含开发者个人信息。构建脚本强制执行，命中即失败：

1. **白名单进包**：只有运行时代码 + `templates/` + `static/` + 内置 ffmpeg。`data/`、`docs/`、`tests/`、`scripts/`、`dist/`、`artifacts/` 一律不进。
2. **暂存编译**：源码先复制到不含个人信息的临时目录再 PyInstaller。`.pyc` 的 `co_filename` 会留下编译时源码路径，直接在 `~/Desktop/b站视频下载` 打包会把家目录烧进产物。
3. **产物扫描**（`packaging/scan_artifact.py`）三层：
   - 禁止路径清单（`data/`、`tests/` 等）；
   - 文本关键词（含家目录名、`data/` 里的真实账号指纹与 UP UID——从构建机环境动态推导，不写死仓库）；
   - 二进制字符串扫描（`.pyc` / 可执行文件里的路径与关键词）。
4. **元数据留名**：Info.plist / Inno Setup 的开发者字段不写个人名；bundle 目录名 ASCII（`BiliDownloader.app`），界面显示名中文。

**不变量**

- **INV-SEC-13**：不得把 `data/`、`docs/`、`tests/` 加进暂存白名单。
- **INV-SEC-14**：不得为了「构建方便」在开发目录直接打包。
- **INV-SEC-15**：扫描关键词必须动态推导；把真实账号指纹/UP UID 写进仓库本身就是泄露。

## 8. 日志与可观测数据的边界

- `app.log` 记录：访问行（脱敏）、任务终态、异常堆栈（服务端）、播放诊断（无账号信息）。
- 不记录：Cookie、二维码 key、完整上游响应、用户下载内容的标题以外的隐私（标题本身会进日志，属于可接受范围）。
- `/api/client-log` 只收有界事件（≤8 条、字段限长）；越界 400。

## 9. 已知残余风险

| 风险 | 现状 | 建议 |
|---|---|---|
| 同机同用户进程可读 `data/` | 不防 | 需要时用磁盘加密 / 独立用户 |
| 浏览器扩展可读页面数据 | 不防 | 使用干净 profile |
| 上游响应字段漂移 | 半防 | 解析层容错 + 日志；不要假设字段永存 |
| 代理/VPN 导致 CDN 403 或地区限制 | 不防 | 诊断套路见 `docs/agent-notes.md` S1 |
| 文件系统竞态（校验后被替换） | 不做绝对保证 | manifest 无内容 hash；高安全场景需额外校验 |
| 未签名安装包 | 已知 | 首次打开需右键/更多信息；购买证书可消除 |

## 10. 改动安全相关代码的检查清单

1. 是否新增了网络入口？→ 必须过输入白名单 + 限长。
2. 是否新增了出站请求？→ 必须走 `governed_get`，并确认目标主机是否应进回源白名单。
3. 是否新增了文件删除/改名？→ 必须走 `taskstore` / `files` 的边界函数。
4. 是否新增了日志字段？→ 确认不含凭据/token/key。
5. 是否新增了打包文件？→ 确认在白名单内，且扫描能通过。
6. 是否新增了 API 字段？→ 确认不含敏感信息，且前端转义。
