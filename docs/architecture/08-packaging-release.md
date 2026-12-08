---
doc: architecture/08-packaging-release
title: 打包与发版
status: current
applies_to: 2.16.0
verified: 2026-12-08 @ f811696
update_when: 改构建脚本、CI 矩阵、产物命名、发版流程
---

# 打包与发版

> 目标：把源码变成「双击即用」的安装包，同时保证**产物不含开发者个人信息**。
> 隐私红线是构建的硬失败条件，不是建议。

## 1. 产物矩阵

| 文件 | 架构 | 在哪构建 | 说明 |
|---|---|---|---|
| `BiliDownloader-<ver>-arm64.dmg` | Apple Silicon | 本机 / CI `macos-15` | 拖入 Applications |
| `BiliDownloader-<ver>-arm64.pkg` | Apple Silicon | 同上 | 安装向导 |
| `BiliDownloader-<ver>-x86_64.dmg` | Intel Mac | CI `macos-15-intel` | 本机通常不打 |
| `BiliDownloader-<ver>-x86_64.pkg` | Intel Mac | 同上 | 安装向导 |
| `BiliDownloader-Setup-<ver>-x64.exe` | Windows 10/11 x64 | CI `windows-latest` | Inno Setup |

- 所有文件名为 ASCII（bash 3.2 处理中文绝对路径会失败）；Finder/资源管理器里的显示名仍是中文。
- 均**未签名、未公证**：mac 首次右键→打开；Windows 首次「更多信息→仍要运行」。

## 2. 版本号

**唯一来源**：仓库根 `VERSION`（`x.y.z`）。

派生位置（全部由脚本同步，不要手写）：

- `CHANGELOG.md` 顶部「## [未发布]」→「## [vX.Y.Z] - 日期」；
- `CHANGELOG.md` 底部链接引用；
- `README.md` 顶部 `**vX.Y.Z**` 横幅（只同步号，描述文案人工写）；
- `packaging/bilibili.iss` 的 `AppVersion`；
- PyInstaller spec 读 `VERSION` 写进 .app 元数据。

**不变量**

- **INV-REL-01**：不得在 spec、iss、README、代码里再写第二个版本号。
- **INV-REL-02**：`CHANGELOG` 的已发布版本必须唯一、从新到旧、每个都有底部链接（`tests/test_docs.py` 强制）。
- **INV-REL-03**：README 横幅必须等于最新已发布版本（同上测试）。

## 3. 本机构建

```bash
ARCH=arm64  scripts/build_local.sh     # mac Apple Silicon
ARCH=x86_64 scripts/build_local.sh     # mac Intel
ARCH=x64    scripts/build_local.sh     # Windows（Git Bash）
```

步骤：

0. **取内置 ffmpeg**：`scripts/fetch_ffmpeg.py` 按目标平台与 Python 版本选 `imageio-ffmpeg` 的 wheel，校验 sha256 后取出二进制落到 `packaging/bin/`。**拿不到就中止构建**（明确失败，不静默跳过——静默跳过正是「装上了但下不了任务」的成因）。单平台约 +20–40 MB。
1. **暂存**：只复制运行时文件 + `templates/` + `static/` + `packaging/` 到 `/tmp/bili-build-*`；`data/`、`docs/`、`tests/`、`scripts/` 连「被打包的机会」都没有。
2. **暂存源码树扫描**：对「会进包的那部分」跑文本层扫描（编译**之前**）。PyInstaller 会匿名化 `co_filename` 再压缩，产物里的自家源码字符串完全不可见——不单独扫这一层，源码里硬编码的家目录路径会随包发布而无人察觉。
3. **canary 自检**：临时生成一个含家目录样式路径的文件，断言扫描器非零退出。证明扫描器真的会失败，不是空转。canary 用完即删，不进仓库与产物。
4. **独立构建 venv**：`$STAGE/.venv-build`，不碰项目运行时 venv（往运行时 venv 装包会打断正在跑的服务）。
5. **PyInstaller**：`packaging/bilibili.spec`（onedir / app bundle）。
6. **隐私扫描**：`packaging/scan_artifact.py`，失败即构建失败。
7. **收集**：复制到 `dist/`。
8. **平台安装包**：mac 出 dmg（含 Applications 软链）+ pkg（`pkgbuild` + `productbuild`）；Windows 出 Inno Setup exe（未装 `iscc` 则跳过，直接分发目录）。

**为什么必须暂存编译**：`.pyc` 的 `co_filename` 记录编译时源码路径。直接在家目录打包，产物里就有 `/Users/<name>/...`。扫描器会命中，构建失败——这是故意的。

## 4. 隐私扫描

`packaging/scan_artifact.py` 分两个入口：

- `--source-tree`：扫暂存源码树（**编译前**）+ 容器资源（pkg 的安装向导资源等，它们不在 `.app` 里，产物扫描看不见）。
- 默认：扫产物目录。

两个入口共用的三层：

1. **禁止路径清单**：产物里出现 `data/`、`tests/`、`docs/`、`artifacts/` 等 → 失败。禁入分两层：本项目私有名**任意层级**匹配；上游合法通用名（`README.md` / `build` / `dist`）只限产物根。
2. **文本关键词**：家目录名、真实账号指纹、真实 UP UID、Cookie 片段等。关键词**从构建机环境动态推导**（读 `data/` 与 `$HOME`），不写死在仓库。
3. **二进制字符串**：扫描 `.pyc` 与可执行文件里的路径/关键词。

可用参数：`--data-dir` 指定数据目录用于推导关键词；`--keyword` / `--keywords-file` / `SCAN_EXTRA_KEYWORDS` 追加。

**不变量**

- **INV-PKG-01**：白名单进包；不得为「方便」把 `docs/` 或 `tests/` 打进去。
- **INV-PKG-02**：扫描关键词不得硬编码真实账号信息（那本身就是泄露）。
- **INV-PKG-03**：扫描失败不得用 `--skip` 之类的开关绕过；修源码或暂存目录。

## 5. 打包态运行数据

| 形态 | 数据目录 |
|---|---|
| 源码 | `<repo>/data/` |
| mac 安装包 | `~/Library/Application Support/BiliDownloader/` |
| Windows 安装包 | `%APPDATA%\BiliDownloader\` |
| 覆盖 | `BD_DATA_DIR` |

原因：bundle / Program Files 只读（写入破坏签名）；onefile 的临时目录退出即销毁（登录态每次归零）；同机多用户共用数据目录会互相暴露 SESSDATA。

## 6. 持续集成（2026-11-30 TECH-02 新增）

两条 workflow 分工：

| workflow | 触发 | 回答的问题 |
|---|---|---|
| `.github/workflows/ci.yml` | push 到 main、任意 PR、手动 | 「这份代码在支持范围内都还成立吗」——矩阵 3 平台 × Python 3.11/3.13，跑 ruff 与全量 pytest；打包/Docker 构建输入变动时加跑打包演练与 `docker-smoke`（见 §6.3、§10） |
| `.github/workflows/release.yml` | tag `v*`、手动 | 「即将发出去的这一版测试是绿的吗」——出包前再跑一次全量 pytest |

### 6.1 日常矩阵

| 条目 | runner | Python |
|---|---|---|
| ubuntu-3.11 | ubuntu-latest | 3.11（**最低支持版本**，yt-dlp 要求 ≥3.11） |
| ubuntu-3.13 | ubuntu-latest | 3.13（打包用的版本） |
| macos-3.13 | macos-15 | 3.13（`macos-15` 就是 arm64 runner，`macos-15-arm64` 是无效标签） |
| windows-3.13 | windows-latest | 3.13 |

`fail-fast: false`——首轮全矩阵的目的是**如实**看到每个平台的结果（跨平台缺陷就藏在这里），不是尽快变绿。`concurrency` 按 `github.ref` 分组取消旧运行（PR 的 ref 是 `refs/pull/N/merge`，天然按 PR 分组）。

### 6.2 Node 依赖

pytest 用 Node 驱动 `tests/js_runner/*.mjs`（零 npm 依赖，Node 18+ 原生 ESM）。runner 自带 Node 但版本随镜像漂移，CI 显式 `setup-node` 钉死 20。

**缺 node 时 CI 必须失败而不是跳过**：CI 上 node 是钉死的，缺它说明环境坏了，静默跳过等于把前端行为断言悄悄废掉。`tests/conftest.py` 的 `node_driver_factory` fixture 按 `CI_NODE_REQUIRED=1` 区分：本地开发没装 node 时 skip（那不是代码问题），CI 上抛错。CI 的测试步骤同时设 `PYTHONUTF8: 1`——Windows 默认 cp1252 解不了 node 驱动的中文失败输出。

### 6.3 打包演练

`packaging/**`、`scripts/build_local.sh`、`requirements*.txt`、`desktop.py`、`runtime_paths.py`，以及 Docker 构建输入（`Dockerfile`、`.dockerignore`、`docker-compose.yml`、`docker-entrypoint.sh`、`tests/test_docker_assets.py`）变动时，在 `ci.yml` 里跑**单平台（mac-arm64）**构建 + 三层隐私扫描 + `--selftest`（同一判定还触发 `docker-smoke`，见 §10），**不上传不发布**。

判定放在独立的 ubuntu job（`detect-package-changes`）：macOS runner 排队很久，不能每次 push 都占一个 mac 槽位；也不用 workflow 级 `paths:` 过滤——那会对整个 workflow 生效，会把测试矩阵一起挡掉。拿不到 base 提交时**跳过**演练（比跑一次可能失真的演练诚实）。

### 6.4 手动触发必须填 version

`workflow_dispatch` 不填 `version` 时**明确失败**，不从 `VERSION` 兜底：VERSION 是「仓库当前版本」，而手动触发往往是为了重打某个历史版本或试跑一条分支；静默兜底会让操作者以为发的是 2.12.0、实际出的是 2.13.0 的包并**直接发布到 Releases**——错版本发出去撤不回来。

发布 tag 从 `VERSION` 文件取（release job 的「计算发布 tag」步骤），不再从触发源拼，消除「对账用 A、发布用 B」的裂缝。

## 7. 发版流程

### 7.1 一键脚本

`scripts/release.sh` 的顺序（每一步都是闸门）：

1. **前置校验**：版本号格式、不等于当前版本、工作区干净、本地 tag 不存在。
2. **跑全量测试**（新增）：红则中止，且**不改任何文件**。解释器定位沿用仓库口径（`BD_PYTHON` → `.venv/bin/python` → PATH 上的 `python3`），没有 pytest 时明确报错而不是让命令炸在无关的 ModuleNotFoundError 上。**放在 bump 之前**：此时仓库还是上一版状态，红的用例说明改动本身有问题。
3. **切版本 + 重建未发布段**（合并成一个原子操作）：`## [未发布]` → `## [vX.Y.Z] - 日期`，并在顶部重建新的未发布段。不重建的话，下次发版会在「找不到未发布段」处退出——而那正是准备发版时。另有两道显式失败：未发布段不在顶部（会让版本段乱序，直接破 `test_docs.py`）、未发布段只有占位（等于没写）。
4. 写 `VERSION`、补 CHANGELOG 底部链接引用、同步 README 横幅。
5. **同步 iss，匹配不到即失败**（不再是静默正则）：多行匹配也报错——不知道该改哪行。
6. **切完复核 `tests/test_docs.py`**（新增）：针对「版本号落地造成的漂移」，与第 2 步分工不同。
7. commit → tag → **`git push --atomic origin main "vX.Y.Z"`**（替换原来的分两步推）。

**为什么要原子推送**：分两步推时，第二步失败意味着提交已在远端 main、tag 还在本地，重跑会被「版本号与当前版本相同」拦住，人只能自己去 remote 收拾残局。`--atomic` 让「要么都成要么都不成」。失败时脚本打印 4 条恢复步骤（服务端不支持 `--atomic` 时怎么分两步推、怎么重推、怎么彻底放弃、本地 VERSION 已变怎么复位）。

**演练参数**：`--dry-run`（只打印 diff，不写文件不跑测试不碰 git）、`--no-git`（改文件但不提交/打 tag/推送）、`--skip-tests`（只允许配 `--no-git`）。

**Release 物料自动生成**：`scripts/release_notes.py` 从 CHANGELOG 对应版本段取正文，标题取该段第一个加粗短语拼成「vX.Y.Z · 一句话」（无加粗短语时依次兜底到第一条列表项 → 固定文案，绝不返回空标题）。CI 的 release job 调用它并把结果传给 action；`generate_release_notes: true` 保留——action 会把 GitHub 自动 notes 拼在我们的 body 之后，最终正文是「人工可读的 CHANGELOG 段在前 + 机器生成的变更清单在后」。逻辑抽成纯函数模块，CI 与本地测试共用同一份，不在 workflow 里再抄一遍正则。


```bash
scripts/release.sh            # 次版本号 +1
scripts/release.sh 2.9.1      # 指定版本
```

### 7.2 CI

`.github/workflows/release.yml`，tag 触发：

- `macos-15`（arm64）→ dmg + pkg
- `macos-15-intel`（x86_64）→ dmg + pkg
- `windows-latest`（x64）→ exe
- `release` job 收集 artifacts，用 `softprops/action-gh-release` 建 Release。

### 7.3 Release 物料（自动）

Release 标题与正文由 CI 的 release job 调用 `scripts/release_notes.py` 从 CHANGELOG 对应版本段自动生成（人读的 CHANGELOG 段在前、GitHub 自动生成的变更清单在后），**没有「发版后人工补文案」这一步**；想换标题才手动：

```bash
gh release edit vX.Y.Z --title "vX.Y.Z · 新标题"
```

## 8. 发版检查清单

1. `CHANGELOG` 的「未发布」段已写清面向用户的改动（不是 commit 罗列）。
2. 全量 `pytest` 通过（至少 `tests/test_docs.py` 必绿）。
3. `VERSION` / `CHANGELOG` / `README` / `iss` 四处一致（脚本会做，但要复核 diff）。
4. 本机构建一次 `ARCH=arm64 scripts/build_local.sh`，确认扫描通过（可选，但推荐）。
5. Release 标题与正文由 CI 自动生成（无需人工补）；要换标题才 `gh release edit`。
6. 确认 Actions 三个 build job + release job 全绿、五个产物都在。

## 9. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| 构建报「产物隐私扫描失败」 | 暂存不干净 / 关键词命中 | 看扫描输出定位文件；不要绕过 |
| `dist/` 里中文名文件打不开 | bash 3.2 路径解析 | 产物名保持 ASCII |
| 服务在构建期间掉线 | 构建依赖装进了运行时 venv | 用独立 build venv（脚本已做） |
| 安装包版本比代码旧 | 改了代码没 bump `VERSION` | 走 `release.sh`，不要手改多处 |
| mac 首次打不开 | 未签名/未公证 | 右键→打开；或购买证书签名 |
| Windows 首次被拦 | SmartScreen | 更多信息→仍要运行 |
| Release 标题想换措辞 | CI 按 CHANGELOG 段自动生成标题 | `gh release edit vX.Y.Z --title ...` |

## 10. Docker 镜像（2026-12-07 新增）

Docker/NAS 形态与桌面安装包相互独立，产品决策见 [ADR-0014](../decisions/ADR-0014-server-mode.md)。

| 资产 | 职责 |
|---|---|
| `Dockerfile` | 白名单 COPY（`*.py`、`templates/`、`static/`、`VERSION`、`docker-entrypoint.sh`）；`data/`、`docs/`、`tests/` 不进镜像；`PYTHONDONTWRITEBYTECODE=1` |
| `docker-entrypoint.sh` | root 起动 → 只 chown 两个挂载根目录（不递归）→ `setpriv` 降权到 uid/gid 1000（`HOME=/home/bd`、裁尽继承能力）；非 root 环境直接 `exec` |
| `.dockerignore` | 构建上下文兜底（`data/`、`dist/`、`design-demos/`、`.idea/`、`.vscode/`、`.scan_keywords.local` 等） |
| `docker-compose.yml` | 示例编排：数据卷 /data、下载卷 /downloads、三个必填环境变量与 `BD_TRUST_PROXY` 透传 |

验证分两层，本机无 docker 也能日常完成第一层：

1. **仓库侧静态契约**：`pytest tests/test_docker_assets.py`——14 条：白名单 COPY、`.dockerignore` 兜底、入口脚本「root 起动 → 只改挂载根属主 → setpriv 降权」的行为序列与 `sh -n` 语法、compose 变量透传。
2. **CI `docker-smoke`**：真实构建镜像 → 核对 `/app` 只含白名单条目 → root 预建挂载目录起容器 → 断言未带口令 401、带口令 200、进程 uid 1000、挂载根属主 1000、下载目录以 uid 1000 可写。只在构建输入变动时触发（与打包演练共用同一个判定 job）。
