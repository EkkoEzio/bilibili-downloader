---
doc: architecture/09-optimization-plan
title: 技术优化方案（2026-11）
status: deprecated
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 工作包状态变化、基线重测、条目增删
---

# 技术优化方案

> **本文已完结降级（2026-12-07）**：17 个工作包全部完成（§8 状态表）；「明确不做」与触发条件已迁回 [BACKLOG](../BACKLOG.md)。以下内容保留为 2026-11 的历史方案，执行口径以 [Agent 作业手册](../AGENT-PLAYBOOK.md) 为准；文中数字是当时基线，不再更新。

> **结论**：代码底子是健康的——471 个函数中位数 11 行、530 个测试 19 秒全绿、锁序与持久化协议没有反向路径。
> 真正的缺口集中在三类：**已发布形态的功能缺陷**（安装包不带 ffmpeg 且不检测）、**缺少自动化护栏**
> （CI 不跑测试、无静态检查、隐私扫描对自家代码失明）、**主力使用路径上的静默失败**
> （追更被风控时刷屏 ERROR、下载失败零日志、播放器音轨断流不恢复）。
> 共 17 个工作包（P0×1、P1×12、P2×4），每个包可独立领走、独立提交、独立回滚。6 个技术拍板点已于 2026-11-30 定案（§7）。

## 0. 怎么用这份方案（给执行 agent）

| 规则 | 说明 |
|---|---|
| 开工前 | 先读仓库根 `AGENTS.md` 与 [Agent 作业手册](../AGENT-PLAYBOOK.md)；改哪块，读哪块的不变量 |
| 工作包 ID | `TECH-01`…`TECH-16`，只在本文内有效；交付汇报、提交信息里带上 ID |
| 完成定义 | 代码 + 测试 + 文档三处同步；**落盘后的最终状态**全量 pytest 绿；本文 §7 状态表更新 |
| 提交粒度 | 一个包一个中文 conventional commit（可拆多个小提交）；纯重构与功能改动分开提交 |
| 范围纪律 | 不在本文的工作包不做；§6「明确不做」里的事尤其不做，触发条件未达就是不做 |
| 并行纪律 | 见 §5 文件冲突矩阵；`tests/test_app.py` 同一时刻最多两个包在改 |
| 拿不准 | 保留/降级呈现，在交付说明里点出，把取舍交给维护者；不要静默选一个 |

**证据口径**：本文数字均为 2026-11-29 在 `794d197` 上的实测，标注了事实源。代码引用用「文件 + 函数」。

## 1. 基线

| 维度 | 数值 | 事实源 |
|---|---|---|
| 后端 | 20 个模块 10,465 行；471 个函数；中位 11 行、P90 40 行；≥100 行的 6 个 | AST 统计 |
| 前端 | 23 个 ES 模块 6,329 行；`main.css` 861 行；`index.html` 468 行 | `wc -l` |
| 接口层 | `app.py` 58 条路由（GET 30 / POST 28），最长路由函数 52 行 | AST 统计 |
| 测试 | 530 passed / 19.34s；`test_app.py` 5,670 行、226 个用例；约一半是前端字符串契约 | `.venv/bin/python -m pytest tests/ -q` |
| CI | 只有 `release.yml`（tag 触发），构建前**不跑测试**，无 push/PR 日常 CI | `.github/workflows/release.yml` |
| 版本口径 | 文档与启动器称 Python 3.10+；CI 构建 3.13；开发机 3.14；yt-dlp 实际要求 ≥3.11 | `README.md`、`release.yml`、yt-dlp 包元数据 |
| 依赖 | yt-dlp 2026.10.26（PyPI 最新 2026.11.23）；无 Dependabot/Renovate | `requirements.txt`、`pip index versions` |
| 静态检查 | 无任何 lint/类型检查配置 | 仓库文件清单 |
| 运行日志 | 11-17 至 11-29（12 天）：5xx 共 91 次——24 次 500 全部是已修复的代码缺陷，61 次 502 是在线播放上游 403 与白名单问题（11-28 之后归零），6 次 503 是 SSE 槽满（只在 11-17）；412 风控 3 次，全部来自 `x/space/wbi/arc/search`；追更 ERROR 20 次，其中 14 次是预期内的风控冷却异常 | `data/app.log`（只取聚合计数） |
| 使用画像 | 在线解析成功约 2,860 次；下载任务 16 条（13 条来自自动追更）；订阅 UP 3 个、合集 2 个 | 同上、`data/tasks.json` 聚合计数 |
| 对外 | 仓库 4 星、0 issue；安装包累计下载 36 次（基本自测）；打包版在本机启动并登录过，但从未下载过任何任务。**产品目标是对外发布给所有用户**（维护者 2026-11-30 确认） | `gh api`、`gh release view`、打包态数据目录的文件清单 |

**读数方式**：当前只有维护者一个人在用（在线播放为主、自动追更为辅），但产品目标是对外发布。所以权重是三块：主力路径的可靠性、「让 agent 改不坏」的护栏、以及「陌生人第一次装上就会撞到」的问题（打包形态、跨平台、诊断与更新）；为大规模数据做的预热不做。

## 2. 诊断（按根因归类）

| 根因 | 表现 | 对应工作包 |
|---|---|---|
| 发布形态没有闭环验证 | 安装包不含 ffmpeg，GUI 进程 PATH 不含 Homebrew，需合并的下载会失败且无检测；文档声称「内置 ffmpeg」 | TECH-01 |
| 质量靠人工把关 | 发版链路无测试；无静态检查（线上出过 `NameError: folder` 造成 8 次 500）；隐私扫描对自家代码不可见 | TECH-02、03、04 |
| 可预期的状态被当成异常 | 追更撞风控时逐 UP 打 ERROR + 堆栈；冷却期内继续逐个等待；调度睡眠不可中断 | TECH-05 |
| 重路径没有轻路径 | 批量解析逐 URL 跑完整 yt-dlp 提取（100 个链接约 4–5 分钟占住请求线程）；解析无并发闸；同一次下载重复提取 | TECH-06 |
| 把可变文件交给外部库 | 用户导入的 `cookies.txt` 原文件被 yt-dlp 当作 `cookiefile`，退出时非原子回写 | TECH-07 |
| 失败不可见 | 下载失败零日志；任务史损坏后静默清空；桌面壳 14 处静默吞错 | TECH-08、09、12 |
| 文档规则与代码偏离 | 删除路径在 `_tasks_lock` 内做文件系统 IO；`follow.flush` 注释声称的账号守卫不存在 | TECH-09、15 |
| 主力路径上的小缺口 | 音轨无 error 处理、关闭不释放、恢复额度可循环、进度条拖动被回写 | TECH-10 |
| 无障碍停在「做了大半」 | 关闭态抽屉仍可 Tab 进入；`hidden` 被 `display:flex` 盖掉；焦点环被清 | TECH-11 |

## 3. 工作包

规模：S ≤ 半天，M 1–2 天，L 3 天以上（单人 agent 口径）。

### TECH-01 安装包的 ffmpeg 依赖：检测、提示、内置（P0 · M）

- **问题**：打包形态下，凡是需要合并音视频的下载（几乎所有视频档位）在没装 ffmpeg 的机器上会失败；用户看到的是 yt-dlp 的英文原文（`ffmpeg not found… --ffmpeg-location`）。
- **证据**：
  - `packaging/bilibili.spec` 只在 `packaging/bin/` 存在且非空时才把它收进包；该目录不入库、本机不存在；`scripts/build_local.sh` 只在存在时复制；`release.yml` 没有任何获取 ffmpeg 的步骤。本机 `dist/` 产物内无 ffmpeg。
  - `desktop.prepare_environment` 的 docstring 自述：打包后 `.app` 的 PATH 不含 `/opt/homebrew/bin`，yt-dlp 找不到 ffmpeg → 合并失败；它的补救是把 `bundle_root()/bin` 加进 PATH，而该目录并不存在。
  - 应用侧无检测：`ffmpeg_location` 全仓 0 命中，`shutil.which("ffmpeg")` 0 命中。
  - 打包形态在本机启动并登录过，但它的数据目录里没有配置、没有任务记录——**从未在打包版里完成过一次下载**，所以这个缺口一直没暴露。
  - `README.md` 与 [实现约束](../REQUIREMENTS.md) R26 都写着「内置 ffmpeg 进包」，与事实不符。
- **改动**：
  1. **检测与可见失败**（先做，源码形态不受影响）：打包态启动时在 PATH 增强后检测 ffmpeg；结果进 `/api/app/info`（见 TECH-12）；缺失时下载页页头给一条可关闭的常驻提示（文案三段：发生了什么 / 影响 / 怎么办）；`downloader._run_download` 在首次尝试前检查，缺失则直接 `failed` 并给中文稳定错误，**不进 3 次重试**；把 yt-dlp 的 `ffmpeg not found` 映射成同一文案。
  2. **内置**：构建前把 ffmpeg 放入 `packaging/bin/`（不入库）——用 pip 从 `imageio-ffmpeg` 的 wheel 里取**目标平台**的二进制，版本与 wheel 哈希锁定；CI 与本机构建同一套逻辑；产物内 `_internal/bin/ffmpeg` 的存在性纳入 `--selftest`。
  3. **文档对齐**：README、R26、[打包与发版](08-packaging-release.md) 写清「内置 / 未内置」的真实状态与来源。
- **约束**：`bilibili.spec` 与 `desktop.py` 被 `tests/test_app.py` 子串锁死（见 Playbook §2.3 与 `test_app.py` 中 `test_packaging_*`、`test_desktop_*`），改前先 grep。
- **来源与许可（2026-11-30 核实）**：现成可下载的构建**没有 LGPL 的**。
  - yt-dlp 官方维护的 FFmpeg-Builds：只有 GPL，只有 Linux 与 Windows，没有 macOS；win64 压缩包 196 MB。
  - pip 渠道 `imageio-ffmpeg` 的 wheel：捆绑的是 GPL 静态构建（已核实编译配置含 `--enable-gpl`、libx264、libx265，无 `--enable-nonfree`），覆盖 macOS 两种架构与 Windows，单包 19–37 MB，可用 pip 哈希锁定；不含 ffprobe（yt-dlp 合并不需要）。
  - 要 LGPL 只能在 CI 里为三个平台自行编译。
  - **已决定（2026-11-30，D1）**：检测与提示、内置都做；内置走 pip 渠道的 GPL 构建。随包分发 GPL 二进制要附许可文本与对应源码的获取方式：仓库加一份第三方许可声明，安装包内带 ffmpeg 的许可文本，Release 说明写出来源；应用以独立进程调用它。这是工程口径，不构成法律意见。
- **验证**：产物内 `ls` 到 ffmpeg；**在打包形态下真实下载一条需要合并的视频并成功**；移走 ffmpeg 后提示出现、任务失败文案为中文且只尝试 1 次；全量 pytest 绿。
- **回滚**：revert 对应提交；内置部分单独提交，可只回滚内置保留检测。

### TECH-02 CI 质量闸与版本口径（P1 · M–L）

- **证据**：`release.yml` 的步骤是「版本对账 → 装依赖 → 构建 → 自检 → 上传 → 发布」，没有测试；测试从未在 3.13、Windows、Intel Mac 上跑过；2026-11-22 一次发版前连续 5 次运行失败或被取消，第 6 次才通过（`gh run list`）。
- **改动**：
  1. 新增 `.github/workflows/ci.yml`：push 到 `main` 与 PR 触发；矩阵 `ubuntu-latest × 3.11`、`ubuntu-latest × 3.13`、`macos-15 × 3.13`、`windows-latest × 3.13`；步骤为 ruff（TECH-03）与 `python -m pytest tests/ -q`；`concurrency` 取消同分支旧运行。
  2. `release.yml` 的 build job 在打包前增加「跑全量 pytest」步骤（三平台各约 20 秒）。保留被测试锁定的字符串。
  3. 打包演练：当 `packaging/**`、`scripts/build_local.sh`、`requirements*.txt`、`*.spec`、`desktop.py`、`runtime_paths.py` 变更时，在 `ci.yml` 里跑单平台（mac-arm64）构建 + 自检 + 扫描，不上传不发布。
  4. 版本口径：README、`启动.command` 提示、[需求全集](../product/01-requirements.md) NFR-08 统一为 Python 3.11+（yt-dlp 的 `Requires-Python`）。
  5. 修复 `workflow_dispatch` 不带 `version` 时 `tag_name` 得到 `v` 的边界。
- **目标：三个平台全绿**（2026-11-30 决定 D3）。首轮 Windows / Intel 上可能有平台差异导致的失败（文件权限、symlink、路径分隔符、`osascript` 桩、子进程编码）。逐条修到绿；修的过程中发现的如果是产品在 Windows 上的真实缺陷（例如路径处理），按 bug 修。只有「该平台不存在这个能力」的用例（如 POSIX 权限位）才允许 `skipif`，并逐条写明原因。**不允许为了变绿而放宽断言**。工作量不可预估，按 L 计；首轮结果如实写进交付说明。
- **验证**：故意推一个红分支确认 CI 拦截；绿后合入；首次全矩阵结果写进交付说明。
- **回滚**：删除 `ci.yml`、还原 `release.yml` 的步骤。

### TECH-03 静态检查基线（ruff 最小规则集）（P1 · S）

- **证据**：无 lint 配置。2026-11-17 线上 `NameError: name 'folder' is not defined` 造成 8 次 `/api/fav-seasons` 500，正是静态检查能拦的 F821。用 `uvx ruff check --isolated`（ruff 0.17.6）实测：

  | 规则 | 数量 | 说明 |
  |---|---:|---|
  | F821 未定义名字 | 2 | `config.py` 用 `globals()` 动态注入配置项，静态工具看不见——**假阳性，但暴露了一个对 IDE / 类型检查 / lint 都隐形的接口** |
  | F401 未用导入 | 19 | 其中 7 处在产品模块，是给测试 `monkeypatch.setattr("app.downloader.xxx")` 挂桩用的——**隐性契约，机械删除会打红测试** |
  | B904 异常链断裂 | 6 | 全在 `app.py`，违反工程规范 §2.2「改变异常类型要保留原因」 |
  | S110 `except: pass` | 14 | 全在 `desktop.py` |
  | F841 / B023 / F402 | 3 / 2 / 1 | 死变量、循环变量被闭包捕获、循环变量遮蔽模块导入 |

- **改动**：
  1. 配置 `pyproject.toml` 的 `[tool.ruff.lint]`，**只开** `E9,F63,F7,F82,F401,F841,E711,E712,E722,B006,B011,B017,B023,B904`。不要用 ruff 默认集（0.17 的默认集在本仓库报 288 条，多数是风格类噪音）。
  2. 依赖声明放 `requirements-dev.txt`（`ruff==<当前版本>`），文档写明也可用 `uvx ruff` 不装进 `.venv`。
  3. 基线清零（逐项、零行为变化）：挂载点导入加 `# noqa: F401` 与注释「测试 monkeypatch 挂载点」，并在 [Agent 笔记](../agent-notes.md) S4 登记这条契约；`config.py` 用显式类型注解声明动态全局，或让 `get_ratelimit_bytes` 改读配置表（配置表仍是单一事实源）；`app.py` 6 处 `raise … from exc` / `from None`；`client_log` 里的 `_num` 闭包改为传参；`online._match_track` 的循环变量改名；删除 `tests/test_app.py` 里恒为真的 `assert … or True`；清理测试里的未用导入。
  4. CI 中执行（TECH-02）。
- **不做**：格式化器（会与契约测试的子串断言大面积冲突）、mypy / pyright 全面接入。
- **验证**：最小规则集下 0 条；全量 pytest 仍为 530。
- **顺序**：**本包必须最先单独落地**——它轻触大量 `.py`，后做会给并行包制造 rebase。

### TECH-04 隐私扫描补盲与自检（P1 · M）

- **证据**：
  - 实测本机产物主程序里 0 命中自家源码必有字符串（`BD_DATA_DIR`、`自动下载`、`already_running`）：PyInstaller 对 PYZ 条目先匿名化 `co_filename` 再逐条 zlib 压缩，**扫描器对自家代码完全不可见**。源码里硬编码的家目录路径会随包发布而不被拦截。
  - `scan_artifact.scan_paths` 的禁入目录只比对第一级路径名，`_internal/tests`、`Contents/Resources/docs` 不会被报。
  - 二进制层对 `.dll` / `.bin` 从不读内容；`.so` / `.dylib` / `.pyd` 先被豁免。
  - CI 上 `--data-dir "$ROOT/data"` 不存在（`data/` 不入库），动态关键词为空。
  - dmg / pkg / exe 在扫描（构建脚本第 4 步）之后才生成（第 6 步），容器本身从未被扫过；其内容与被扫的目录相同，风险低，记录在此。
  - 当前**未发现实际泄露**：暂存白名单把 `data/`、`docs/`、`tests/` 挡在暂存目录之外，这是真正起作用的那一闸。
- **改动**：
  1. 暂存目录编译**之前**，对暂存源码树（`*.py`、`templates/`、`static/`）跑同一套关键词的文本层扫描——自家代码由此纳入覆盖。
  2. 禁入目录改为任一层级匹配。
  3. CI 没有 `data/` 时，用一个固定的 canary 证明扫描器会失败：在临时目录里放一个含「家目录样式路径」的文件，断言 `scan_artifact.py` 非零退出。
  4. 文档更正扫描器的真实覆盖范围（[打包与发版](08-packaging-release.md)、[ADR-0011](../decisions/ADR-0011-packaging-privacy.md)），写明「暂存白名单是主闸，扫描器是兜底」。「暂存目录编译」保留。
- **约束**：`scan_artifact.py` 与 `bilibili.spec` 被 `tests/test_app.py` 子串锁死（必须含 `"data"`、`"docs"`、`"tests"`、`HOME_PATH_PATTERNS`、`data_dir`，不得含开发者用户名；spec 里不得出现带引号的 `"data"` / `"docs"` / `"tests"` / `".git"`，注释里也不行）。
- **验证**：canary 用例红、绿各跑一次；本机构建通过；全量 pytest 绿。

### TECH-05 追更链路：抗风控、日志分级、可中断调度、WBI 自实现（P1 · M）

- **证据**：
  - 12 天内 3 次 HTTP 412，全部来自 `bilibili_api.fetch_up_videos` 调的 `x/space/wbi/arc/search`；每次代价是 10 分钟全局冷却。另有 2 次 `-352 风控校验失败`。
  - `auto_refresh.refresh_once` 把预期内的 `UpstreamRateLimitError` 按 ERROR + 完整堆栈逐 UP 打印（当前日志里这类 ERROR 共 20 条，14 条是风控冷却异常；上一份轮转日志里同类 ERROR 有 117 条），违反工程规范 §5「风控属于 warning」；冷却期内仍逐 UP 等 5 秒再去撞本地的快速失败。
  - `auto_refresh.start_loop` 用 `time.sleep(interval)`，改了检查间隔最长要等 6 小时才生效。
  - `bilibili_api._get_wbi_ie` 依赖 yt-dlp 私有方法 `BiliBiliIE._sign_wbi`，签名器的 key 每 30 秒过期后由 yt-dlp 内部发一次**不经 governor 的 nav**。
  - `fetch_up_videos` 只带 `mid/ps/pn/order`；而依赖内的 yt-dlp 自己对同类空间接口会带 `dm_img_list` / `dm_img_str` / `dm_img_inter`，并在缺 `buvid3` 时补一个。
- **改动**：
  1. `fetch_up_videos` 对齐 yt-dlp 的做法：补 `dm_img_*` 四个参数（取与 yt-dlp 相同的值），缺 `buvid3` 时生成并随请求带上（只驻内存、按认证上下文缓存）。**效果需要至少两周的日志观测**（基线：12 天 3 次），交付说明里写明「已落地、待观测」。
  2. 轮次级风控处理：`refresh_once` 捕获 `UpstreamRateLimitError` 后只打**一条** WARNING（含冷却剩余秒数），本轮状态记 `rate_limited` 与 `cooldown_until`，并短路剩余 UP 与合集；其它未预期异常仍 `log.exception`。`auto_refresh.get_status` 暴露这两个字段（供产品方案 PROD-01 使用）。
  3. 调度改 `threading.Event.wait(interval)`；`config.set_config` 修改 `auto_refresh_minutes` 时唤醒，新间隔立即生效。
  4. WBI 签名自实现（nav 取 key → mixin key → md5），nav 调用走 `governed_get`，key 缓存 30 分钟并在上游报 key 失配时刷新一次；对拍测试：固定 key 与 `wts` 时输出与 yt-dlp 的 `_sign_wbi` 一致。去掉对私有 API 的依赖。
  5. 可选：合集刷新的「更新时间未变则跳过内容翻页」短路。探针与风险见产品方案 PROD-03。
- **不变量**：INV-AR-01…05、INV-GOV-01…03、INV-BAPI-01；风控参数（UP 间 ≥5 秒、轮询 ≥10 分钟）不动。
- **验证**：`test_auto_refresh`、`test_up_list` 全绿；新增「冷却只打一条 WARNING 且短路」「调度被唤醒」「WBI 对拍」；真网跑一轮追更，日志无 ERROR。
- **回滚**：revert；第 1 项与第 2 项分开提交，前者无效可单独撤。

### TECH-06 解析链路：批量轻路径、并发闸、结果复用（P1 · M）

- **证据**：
  - `app.batch_parse` 对每个 URL 调 `parsing.resolve_playlist` → 完整 yt-dlp 提取（约 2.5 秒 / 个，进程级 CPU 大户）；100 个链接约 4–5 分钟占住一个请求线程并拖慢同进程其它接口（2026-11-17 实测过并发提取把搜索堵到 23 秒）。超限检查在全部解析完之后才做。
  - `parsing._extract_info` 没有进程级并发上限，`governor.wait("media")` 只拉开启动间隔；悬停、预热、批量、下载前解析各自独立。
  - `downloader.start_download` 在 `/api/parse` 之后再次完整提取，多 P 再加一次；前端 abort 不会取消服务端已启动的提取。
- **改动**：
  1. 批量轻路径：能从 URL 解析出 BV 号的纯视频链接，走已有的 `bilibili_api.fetch_video_view`（受治理、约 0.3 秒）取标题 / 封面 / UP / 时长 / 分 P 列表；多 P 直接由 `pages` 展开而不逐 P 提取；失败再回落 yt-dlp。`len(urls)` 超上限在解析**之前**就 400。
  2. 进程级解析并发闸：`parsing` 内 `BoundedSemaphore(2)` 包住 yt-dlp 提取，所有入口共用；等待超过阈值返回明确的 429 而不是无限排队。
  3. 解析结果短期复用：以「认证上下文 + URL」为键的 10 分钟内存缓存，`/api/download` 与 redownload 复用 `/api/parse` 的结果，未命中才提取。
- **不做**：yt-dlp 子进程隔离（见 §6）。
- **验证**：新增「100 个纯视频链接的批量解析不触发 yt-dlp 提取（桩计数为 0）」「并发闸上限」「缓存命中」；全量绿；手工粘贴 20 个链接，解析在 10 秒内返回。
- **不变量**：INV-PARSE-01…03 不变；第 101 项仍不得提交。

### TECH-07 凭据文件只读化（P1 · S）

- **证据**：`bilibili_auth.get_ytdlp_cookie_arg` 把 QR 导出文件、或**用户导入的 `cookies.txt` 原文件**，作为 `cookiefile` 交给 yt-dlp。yt-dlp 的 `YoutubeDL.close()` → `save_cookies()` → `cookiejar.save()` 会在每次退出时非原子地写回该文件。后果：并发实例可能读到半截文件而静默变匿名；退出登录后在途实例退出时会把旧 SESSDATA 写回磁盘。
- **影响面**：使用扫码或 cookies.txt 的用户；浏览器来源不受影响。
- **改动**：每个 `YoutubeDL` 实例使用独立的 0600 临时副本（放数据目录，随机后缀），`with` 退出即删；原始 `cookies.txt` 只读；QR 导出文件改为「保存会话时写一次」而不是每次取用都重写。
- **不变量**：INV-AUTH-01…05；凭据 0600；`save_session` / `logout` / `clear_session` 的清理语义不变。
- **验证**：新增「实例 A 退出不影响实例 B 读到的内容」「登出后数据目录无残留凭据」；`test_auth` 全绿。

### TECH-08 任务史防丢：fsync 与启动告警（P1 · M）

- **证据**：
  - `storage.write_json` 做了原子替换但没有 fsync；[实现约束](../REQUIREMENTS.md) R11 已声明「不表示断电级保证」。崩溃后 `tasks.json` 可能变空或截断。
  - `taskstore._load_persisted` 遇到语义损坏会把整表备份为 `.corrupt-*` 然后**以空表启动，没有任何界面提示**——用户的下载历史看起来凭空消失。
  - 超过容量上限时抛 `TaskStoreLoadError`，但 `app.py` 与 `desktop.py` 都不捕获，打包版会直接崩在启动且无提示。
- **改动**：
  1. `storage.write_json` 增加 `fsync` 选项：文件 flush 后，macOS 用 `F_FULLFSYNC`、其它 POSIX 用 `fsync`，再对目录 fsync（Windows 跳过目录 fsync）。对 `tasks.json`、`up_list.json`、`sess.json`、`auth-context.json` 启用。
  2. 启动自检结果写入内存 `startup_notices`（损坏备份路径、超限、迁移条数），由新路由 `/api/health` 暴露；前端在下载页页头显示一条可关闭的警示条（文案三段：发生了什么 / 备份文件在哪 / 下一步）。
  3. `TaskStoreLoadError` 在 `app.py` 的 `__main__` 与 `desktop.main` 捕获：`log.critical` + 桌面态弹系统提示。
- **不变量**：INV-STORAGE-01…03、INV-TASK-01；损坏仍备份不删。
- **验证**：新增「损坏文件启动后 `startup_notices` 含备份路径」「fsync 被调用」；实测全量写 + fsync 的耗时写进交付说明（预期个位数毫秒）；全量绿。
- **文档**：R11 与 [数据模型](03-data-and-state.md) 把「不保证」改为「fsync 级保证，非 RAID / 云盘一致性保证」。

### TECH-09 删除路径锁纪律与下载失败可观测（P1 · M）

- **证据**：
  - `taskstore.delete_tasks_detailed` 在 `_tasks_lock` 内执行 `resolve / glob / iterdir / is_file`（`task_download_root` 与 `_files_for_destructive_delete`），违反 [运行时](06-runtime-limits.md) §3.2。下载目录在网络盘或已断开的外置盘上时，整张任务表会被冻结（SSE、进度钩子、`/api/tasks` 全部阻塞）。
  - `downloader._run_download` 的重试循环把所有异常只存为 `last_err`，重试与最终失败**全程不写日志**，错误只落在 `tasks.json`。
  - 同一个 `try` 把成功后的收尾（对齐文件名、刷新清单、落盘）也包了进去：收尾异常被当成可重试的下载错误，多跑两轮、错误文案也是内部异常原文。
  - `taskstore._is_partial_temp_name` 只认 `.part` / `.ytdl`，合并被打断留下的 `<stem>.temp.mp4` 永远不会被清。
- **改动**：
  1. 删除：`_tasks_lock` 内只做快照；文件发现移到锁外，但仍在全部 `artifact_lifecycle` 与 `_persist_lock` 之内，保持 INV-TASK-06 的顺序（先落盘移除记录后的表 → 再删内存 → 最后删文件）。
  2. 下载：每次失败尝试 `log.warning`（尝试序号、异常类型、脱敏原因），耗尽 `log.error`；把 `try` 收窄到 yt-dlp 调用，收尾异常 `log.exception` 并直接失败不重试。
  3. `.temp.mp4` 纳入残留临时文件的清理白名单。
- **不变量**：INV-TASK-06…08、INV-RUN-03；锁序表不变。
- **验证**：`test_downloader`、`test_filename_alignment` 全绿；新增「文件系统调用不发生在 `_tasks_lock` 内」（用可观测的假对象断言）「失败日志存在」；全量绿。
- **注意**：这是 `downloader._run_download`（227 行、圈复杂度 84）上的改动，按 §4 的约定，先提一个纯重构提交再改功能。

### TECH-10 播放器健壮性（P1 · M）

在线播放是主使用路径（12 天约 2,860 次成功解析），本包是产品方案里播放器增强（PROD-04…08）的前置。

- **证据**（均在 `static/js/player.js`）：
  - `wireVideoEvents` 只给 `<video>` 挂了 `onerror`；`<audio>` 只有诊断用的 `waiting`。音轨断流或 token 过期时画面继续、声音没了，不恢复不提示（INV-FE-08 只覆盖了 video）。
  - `closeLocalPlayer` 对 video 做了 `pause + removeAttribute('src') + load()`，对 audio 少了 `load()`——连接与缓冲不释放。
  - `recoverOnlineStream` 的恢复额度没有冷却，且 `onplay` 每次都回满：流反复「起播即断」时可以无限循环。
  - `openLocalPlayer` 挂的本地 `error` 监听是 `{ once: true }`，正常播完不摘；之后在线播放出错时会把提示覆盖成 mkv 文案。
  - `syncSeekBar` 在每次 `timeupdate`（约 4Hz）无条件回写滑块，拖动进度条时与用户抢。
  - `prefetched` 只增不删：长会话里点到 30 分钟前预热过的卡，会先撞 token 过期再自愈，白耗一次恢复额度。
  - `warmVisibleCovers` 的预热队列切页不取消，会继续为上一页的封面发解析。
- **改动**：
  1. 音轨 `error` 接入同一个恢复入口；恢复预算加冷却（例如 60 秒内最多 3 次，超出提示手动重开）。
  2. 关闭时音轨补 `load()`；本地监听改为打开时挂、关闭时摘。
  3. 拖动守卫：`pointerdown` / `input` 期间置标志，`syncSeekBar` 跳过。
  4. `prefetched` 条目带时间戳，20 分钟过期；`goPage` 时清空预热队列。
  5. 诊断埋点补音轨的 `error` / `stalled`。
- **验证**：`tests/js_runner` 新增「音轨 error 触发恢复」「预算冷却」「过期条目重新预热」；浏览器实测：关闭播放器后 DevTools Network 里 `/online/stream` 连接数归零、拖动进度条不回跳。
- **注意**：本文件改动**不需要重启、不需要 bump 版本号**；先 grep `tests/test_app.py` 里对 `player.js` 的断言。

### TECH-11 键盘可达性修复（P1 · S）

以下结论是按 CSS 级联规则与源码推断的，**先在浏览器里用 Tab 键实测一遍再动手**，结果写进交付说明。

- **证据**：
  - 关闭态抽屉只靠 `transform: translateX(100%)` 移出屏幕并置 `aria-hidden="true"`，没有 `visibility: hidden` 也没有 `inert`（`drawer.closeDrawer`）；其当前面板约 20 个控件仍在 Tab 序列里，且可聚焦元素位于 `aria-hidden` 容器内是 ARIA 违规。
  - `.action-bar` 与 `.back-top` 靠 `opacity: 0` 隐藏，内部按钮仍可 Tab 到。
  - `.app-exit-row { display: flex }` 盖掉了 `hidden` 属性，源码形态下账号抽屉里「退出应用」行照常可见（点击会得到 `not_packaged`）。
  - `.search-input, select { outline: none }` 清掉了 `:focus-visible` 的焦点环。
  - 列表视图任务卡的 `.dp-meta` 带 `aria-live="polite"`，每秒更新速度与 ETA，读屏会持续播报；网格视图又没有。
- **改动**：抽屉关闭时设 `inert`、打开时移除（与背景 inert 对称）；`.action-bar:not(.show)` 与 `.back-top:not(.show)` 加 `visibility: hidden`；补 `.app-exit-row[hidden] { display: none }`；搜索框 / `select` / `textarea` 用 `:focus-visible` 恢复焦点环；速度与 ETA 移出 `aria-live`。
- **约束**：`main.css` 被契约测试锁定（`.uc-auto-pill.on` 的前缀、对比度正则等），改前先 grep。
- **验证**：Tab 序列实测（抽屉关闭时 Tab 不会进入抽屉；操作条隐藏时不可达）；源码形态账号抽屉无「退出应用」行；契约断言同步；全量绿。

### TECH-12 桌面壳：可观测、自检、通知（P1 · M）

- **证据**：
  - `desktop.py` 是唯一没有任何测试引用的后端模块；14 处 `try/except/pass`（ruff S110）、5 处 `print`（GUI 形态没有终端）；没有全局异常钩子，GUI 层失败表现为静默退出。
  - `desktop.selftest` 只探测 `/api/config`，而 `release.yml` 的注释声称验证「模板找得到、静态资源出得来、数据目录被外置」。
  - `/api/app/info` 只返回 `packaged`；`VERSION` 不在 spec 的 `datas` 里，运行时拿不到应用版本。
  - 打包版 mac 的「下载完成通知」不会触发：`downloader._terminal_notifier_path` 依赖 pync 随包的 `terminal-notifier.app`，而该目录没被收进产物（本机产物里只有 `pync-*.dist-info`）。该设置默认开启。
- **改动**：
  1. `print` 改 `bd.desktop` logger；吞错处至少 `log.debug` 或 `log.warning`；加 `sys.excepthook` 与 `threading.excepthook` 兜底写日志并提示。
  2. `selftest` 扩展为：`/`（模板渲染）+ 一个静态资源 + `/api/app/info`（含 ffmpeg 检测结果，TECH-01）。
  3. `VERSION` 进 `datas`；`/api/app/info` 返回 `app_version`、`yt_dlp_version`、`ffmpeg {ok, version}`、`python`、`packaged`；账号抽屉设置区展示（供产品方案 PROD-14 使用）。
  4. 通知：spec 里 `collect_data_files("pync")`，把 `terminal-notifier.app` 收进包。`downloader._notify_done` 用它的 `-execute` 实现「点击通知在 Finder 中显示」，`osascript` 的 `display notification` 做不到点击动作，不要改成 osascript。扫描器对该上游二进制的豁免要精确到路径。
  5. 把纯逻辑（端口选择 `start_server_on_free_port`、`instance.json` 读写、`wait_ready` 的截止时间计算）抽成可测函数，新增 `tests/test_desktop.py`。
- **约束**：`desktop.py` 与 `release.yml` 被 `tests/test_app.py` 子串锁死（必须含 `run_detached()`，不得含 `tray.run(` 等）。
- **验证**：`tests/test_desktop.py`；CI 产物上 `--selftest` 通过；打包版触发一次完成通知。

### TECH-13 发版脚本收尾（P2 · S）

- **证据**：`scripts/release.sh` 不跑测试；要求 `CHANGELOG.md` 存在 `## [未发布]` 段但切版本后不重建（当前就没有，下一次发版会在这里退出）；先推 `main` 再推 tag，两步不原子；`bilibili.iss` 的版本同步是静默正则，匹配不到不报错；Release 正文靠人工补，v2.12.0 的标题与正文就是默认值。
- **改动**：bump 前跑全量 pytest；切完版本在顶部重建一个空的 `## [未发布]`；`git push --atomic origin main "v$VERSION"`；iss 同步匹配不到即失败；`release.yml` 的发布步骤从 `CHANGELOG.md` 对应版本段取正文，标题取该段第一个加粗短语拼成「vX.Y.Z · …」，不再依赖人工补；想要更好的标题仍可事后 `gh release edit`。
- **约束**：脚本必须兼容 bash 3.2；`tests/test_docs.py` 的四条不变量不能破。
- **验证**：在临时分支演练一次 `release.sh --dry-run`（若脚本尚无该参数则加上）。

### TECH-14 上游调用清单与预解析打点（P2 · S）

- **证据**：文档里没有一份「每个 B 站接口 × 治理类别 × 触发时机 × 频率」的清单，而工程规范 §1.5 要求新增上游调用先算账。`warmVisibleCovers` 每次页面渲染静默预热最多 6 张卡（每张 2 次上游调用），但日志无法区分预热、悬停、点击；该函数上方的注释仍写「每次解析是一次完整 yt-dlp 提取」，自直连快速路径上线后已过期。
- **改动**：新增 `docs/architecture/10-upstream-calls.md`（上游调用清单）；前端预热请求带 `reason=hover|warm|play|recover`，访问日志即可聚合；修正过期注释。
- **后续**：两周后按 `reason` 的分布决定是否收紧静默预热上限（写入 BACKLOG，不在本包内调参）。

### TECH-15 认证上下文一致性（P2 · S）

- **证据**：
  - `follow.flush` 的注释写着「账号已切换时请求是旧账号发的，结果也绝不入缓存」，但代码里没有任何账号代际判断；`clearAuthBoundCache` 清完缓存后，在途响应返回仍会把旧账号的关注态写回。
  - 下载任务不绑定创建时的认证上下文，排队后切换账号会用新账号的凭据执行旧任务（偏离 INV-AUTH-02）。
  - `online.resolve` 把 `AuthContextChangedError` 吞成匿名键并缓存。
- **影响面**：单账号用户当前不会触发；修的是既定不变量。
- **改动**：请求前记录认证版本，响应后不一致则丢弃；任务记录创建时的认证上下文键，执行时不一致则 `failed` 并提示「登录状态已变化，请重新下载」；`resolve` 不再吞掉该异常。
- **验证**：`test_auth` 全绿；新增「切账号后在途关注响应不落地」「排队任务跨账号失败」。

### TECH-16 测试与死代码卫生（P2 · M，按需）

- **可做项**（各自独立）：
  1. 最慢的 4 个用例合计 10.5 秒（占全量 19 秒的一半以上），疑似 governor 间距等真实等待（`test_modify_relation_*`、`test_delete_running_task_still_waits_for_quiesce` 等，执行时逐个确认）；用 monkeypatch 缩短这些等待，全量预计可降到约 9 秒。
  2. `test_app.py` 拆分：前端契约测试迁到 `tests/test_frontend.py`，10 个共享 helper 进 `tests/_frontend_helpers.py`。**只在多 agent 并行执行本方案之前做**——13 个文档共 23 处把 `tests/test_app.py` 写成「改前端前先 grep」的目标，需要同步。
  3. 死代码：`app.js` 桥里 5 个无内联引用的条目、`window.closeLocalPlayer`、只读的 `localStorage` 键 `bd_list_size`、约 16 条无引用的 CSS 规则（其中 `.vi-play{}` 被 `test_title_link_hit_area_regression` 锁定，先改断言）。
- **不做**：视觉快照测试、DOM 桩扩成通用渲染测试框架。

### TECH-17 出站的第二类目标：GitHub（P1 · S）

产品要对外发布，产品方案 PROD-16「检查更新」需要访问 GitHub Releases。这是应用第一个非 B 站的出站目标。

- **证据**：`request_governor` 的冷却不区分目标主机——`call()` 对任何 412 / 429 响应都会 `trip()`，冷却期内任何请求都会被拦。直接复用它的后果：GitHub 的一次 429 会让整个应用进入「B 站限流」冷却；反过来 B 站冷却期间也查不了更新。
- **改动**：
  1. 新路由 `GET /api/app/update-check`（继承同源守卫）：请求 GitHub Releases 的最新 tag，超时 5 秒，不跟随跨主机重定向；与 `VERSION` 比较；结果缓存 1 小时。
  2. **不经 B 站的 governor**：独立发起，带自己的超时与失败处理，不加共享冷却。在 [安全与隐私](07-security-privacy.md) 的信任边界里登记这个例外与理由。
  3. 目标主机写死；请求不带 Cookie、账号、任务、本机路径；日志不记响应体。
  4. 文档：README「数据、网络与隐私」、安全文档、`docs/COMPLIANCE.md` 同步新增的出站目标。
- **验证**：桩测试覆盖离线、超时、429、有新版、已是最新；断言 B 站的冷却状态不被它改变、也不影响它；请求的 URL 与请求头不含本机信息。
- **决策记录**：新增出站目标属于边界变化，落地时补 ADR。

## 4. 随功能处理的项（不单独立项）

| 对象 | 现状 | 约定 |
|---|---|---|
| `downloader._run_download` | 227 行，圈复杂度 84 | 任何功能改动（TECH-01、06、09）前，先提一个**纯重构提交**（无行为变化、测试数不变），再做功能提交 |
| `auto_refresh.fetch_new` / `refresh_once` | 224 行 / 151 行，圈复杂度 78 / 55 | 同上，TECH-05 与产品方案 PROD-02 触达时处理 |
| `online._resolve_via_api_with_context` | 91 行，圈复杂度 52 | 下次改在线解析时处理 |
| `app.py` | 58 条路由、最长 52 行，结构扁平 | 不拆蓝图（见 §6） |
| 20 处吞错不记日志（后端审计逐条列出） | 多数是「失败即回落」的设计 | 不批量改；改到哪个函数时顺手加一行 `log.debug`，不单独开包 |

## 5. 执行波次与文件冲突矩阵

| 波次 | 包 | 说明 |
|---|---|---|
| 0（串行，最先） | TECH-03 | 轻触大量 `.py`，先落地避免 rebase |
| 1（可并行） | TECH-05 · TECH-07 · TECH-08 · TECH-01（检测与提示部分） · TECH-10 · TECH-11 | 文件两两不相交 |
| 2（打包链路，同一 agent 顺序做） | TECH-02 → TECH-04 → TECH-01（内置部分）→ TECH-12 → TECH-13 | 都改 `release.yml` / `bilibili.spec` / `build_local.sh` |
| 3（有先后） | TECH-09 → TECH-06 → TECH-15 · TECH-14 · TECH-16 · TECH-17 | TECH-07、09、06 依次改 `downloader.py` 的不同函数 |
| 之后 | [产品优化方案](../product/05-optimization-plan.md) | 依赖 TECH-05、10、12 的接口 |

**热点文件**（提交频次最高，最易冲突）：`templates/index.html`、`app.py`、`tests/test_app.py`、`static/js/lib.js`、`static/css/main.css`、`static/js/app.js`、`downloader.py`。

| 包 | 触及热点文件 |
|---|---|
| TECH-01 | `downloader.py`、`app.py`、`index.html`、`tests/test_app.py` |
| TECH-08 | `app.py`、`pages/downloads.js`、`tests/test_app.py` |
| TECH-10 | `player.js`、`tests/test_app.py`、`tests/js_runner/*` |
| TECH-11 | `main.css`、`drawer.js`、`pages/downloads.js`、`tests/test_app.py` |
| TECH-06 / 09 | `app.py`、`downloader.py`、`taskstore.py`、`tests/test_app.py` |

TECH-08 与 TECH-11 都改 `pages/downloads.js`，TECH-01 与 TECH-08 都改 `app.py`：排在后面的包开工前先 rebase。

## 6. 明确不做（含沿用与新增的再评估触发条件）

前七项是 2026-11-14 与 11-22 两轮复核已判定为伪需求的条目，**触发条件未变就不做**；当前规模（任务 16 条、UP 3 个、合集 2 个）远未触及。

| 不做的事 | 触发再评估的条件 |
|---|---|
| SSE 快照按轮次共享 / 版本号替代轮询深拷贝 | 任务史 > 2000 且常态多开页签 |
| 进度推送改纯 patch、跳过整表重排 | 同上 |
| `tasks.json` 增量 / 异步持久化 | 任务史 > 2000 且下载期间出现可感知卡顿 |
| `is_downloaded` 建已下载索引 | UP 清单 > 30 且任务史 > 3000 |
| 关注动态分级轮询 | UP 清单 > 20，或用户再反馈「关注动态慢」 |
| `compute_stats` 计数增量维护 | 任务史 > 5000 或前端改为高频轮询 |
| 重试退避占并发槽 | 并发 4 以上**且**用户反馈「重试期间下载整体不动」（并发已是 4，后半句未发生） |
| `app.py` 拆蓝图 | 路由 > 80 条或文件 > 2500 行；或出现第二个维护者 |
| yt-dlp 子进程隔离 | 启用 TECH-06 的并发闸后，解析期间其它接口 P95 仍 > 2 秒 |
| 前端框架 / 构建步骤 / 全量 window 桥迁移 / 虚拟滚动 | ADR-0009 已定；内联处理器 75 处没有可利用注入，迁移的契约测试爆炸半径远大于收益 |
| CSS 全面令牌化（101 处硬编码颜色） | 改 UX 规范或换主题时顺手做；单独做只会撞契约测试 |
| 全量类型检查（mypy / pyright） | 新增模块时手动跑一次 pyright basic 看噪音，再决定 |
| yt-dlp 引擎热更新 | 自家的直连代码同样会随 B 站改版失效，热更新替代不了发版 |
| Windows 完成通知 | 不再适用：产品对外发布，已转为产品方案 PROD-17 |
| Pillow 裁剪、传递依赖锁定 | 安装包 28 MB 可接受；CI 加锁文件属可选 |

## 7. 拍板结果（2026-11-30 定案）

| # | 分叉点 | 结论 | 备注 |
|---|---|---|---|
| D1 | 安装包的 ffmpeg | 检测与提示 + 内置，内置走 pip 渠道的 GPL 构建 | 产品要对外发布，内置不再是有选项 |
| D2 | 引入 ruff 作为开发依赖 | `requirements-dev.txt`，版本固定 | CI 可直接用，避免规则随版本漂移 |
| D3 | 首轮全平台测试若有失败 | 全部修到绿 | 只有「该平台不存在这个能力」的用例可 `skipif`，逐条写明原因 |
| D4 | `test_app.py` 是否拆分 | 不拆 | 若改为两个以上 agent 并行改前端，先拆 |
| D5 | 打包版通知实现 | 收 pync vendor（已落 spec：`collect_data_files("pync")` + `copy_metadata("pync")`） | osascript 会丢掉「点击通知在 Finder 中显示」的动作 |
| D6 | 发版是否自动生成 Release 正文 | 自动 | 正文取 CHANGELOG 版本段，标题取第一个加粗短语 |

## 8. 状态表

| 包 | 优先级 | 规模 | 状态 | 依赖 |
|---|---|---|---|---|
| TECH-01 | P0 | M | 已完成（2026-12-01；Windows/mac-x86_64 的产物内 ffmpeg 实跑待 CI 确认） | TECH-12（已完成） |
| TECH-02 | P1 | M–L | 已完成（2026-11-30；首轮全矩阵结果待推送后回填） | TECH-03 |
| TECH-03 | P1 | S | 已完成（2026-11-30） | — |
| TECH-04 | P1 | M | 已完成（2026-11-30；Windows 上游豁免待 CI 首轮确认） | TECH-02 |
| TECH-05 | P1 | M | 已完成（2026-11-30；抗风控效果待两周日志观测） | — |
| TECH-06 | P1 | M | 已完成（2026-12-01；真网验证通过：36 分 P 展开、yt-dlp 提取 0 次、0.43s/个） | TECH-09 |
| TECH-07 | P1 | S | 已完成（2026-11-30） | — |
| TECH-08 | P1 | M | 已完成（2026-11-30） | — |
| TECH-09 | P1 | M | 已完成（2026-11-30） | TECH-07 |
| TECH-10 | P1 | M | 已完成（2026-11-30；浏览器实测待补） | — |
| TECH-11 | P1 | S | 已完成（2026-11-30；浏览器实测待补） | — |
| TECH-12 | P1 | M | 已完成（2026-11-30；Windows 分支未实测） | TECH-04 |
| TECH-13 | P2 | S | 已完成（2026-12-01；真发版流程未实跑，需维护者执行一次） | 无 |
| TECH-14 | P2 | S | 已完成（2026-12-01；清单 29 个调用点 / 21 个端点，双向漂移已验证） | — |
| TECH-15 | P2 | S | 已完成（2026-12-01；真实切账号流程未在浏览器端到端跑） | TECH-06 |
| TECH-16 | P2 | M | 已完成（2026-12-01：全量 41s → 6.7s，用例数不变；顺带修了测试读用户浏览器 Cookie / 改写用户认证状态） | — |
| TECH-17 | P1 | S | 已完成（2026-12-01；真网 GitHub 请求已验证通过） | TECH-12（已完成） |

状态取值：待开始 / 进行中 / 待验证 / 已完成 / 已挂起（写明触发条件）/ 已撤销（写明原因）。

## 9. 批准后的收尾

- 已完成（2026-11-30）：`status` 为 `current`，`docs/README.md` 的地图已登记。
- 涉及决策的包落地时补 ADR（至少：TECH-01 内置 ffmpeg、TECH-08 fsync、TECH-17 新增出站目标）。
- 已完成（2026-12-07）：本文降级为 `deprecated`，「明确不做」与触发条件已迁回 [BACKLOG](../BACKLOG.md)。「真发版流程未实跑」由维护者下次发版时验证。
