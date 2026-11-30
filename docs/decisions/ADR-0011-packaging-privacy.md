---
doc: decisions/ADR-0011-packaging-privacy
title: 打包白名单 + 暂存编译 + 源码扫描 + 产物扫描
status: accepted
date: 2026-11
deciders: 技术
---

# ADR-0011：打包隐私四道闸

## 背景

安装包要发给别人。开发目录里有：

- `data/`：登录态、任务史、UP 清单、页面缓存、日志、真实账号指纹；
- `docs/`、`tests/`、`artifacts/`：截图里可能有账号昵称；
- `.pyc` 的 `co_filename`：编译时源码路径（家目录）。

一次性「记得排除」不可靠；必须让泄露**构建失败**。

## 决策

四道闸，缺一不可：

1. **白名单进包**：只复制运行时代码 + `templates/` + `static/` + `packaging/bin`（ffmpeg，2026-11-30 起**必带**，缺则中止构建）+ `THIRD_PARTY_LICENSES.md`（第三方许可与源码获取方式）。`data/`、`docs/`、`tests/`、`scripts/`、`dist/`、`artifacts/` 连被打包的机会都没有。**这是主闸**——其余三道是兜底。
2. **暂存编译**：源码先复制到 `/tmp/bili-build-*`（不含个人信息）再 PyInstaller，避免 `co_filename` 烧进家目录。
3. **暂存源码树扫描**（2026-11-30 TECH-04 新增，编译**之前**）：对暂存源码树里的「会进包的那部分」（根 `*.py` + `templates/` + `static/`）跑文本层扫描。**为什么必须单独一层**：PyInstaller 对 PYZ 条目先匿名化 `co_filename` 再逐条 zlib 压缩，产物里的自家源码字符串**完全不可见**（实测产物主程序里自家字符串 0 命中）——源码里硬编码的家目录路径会随包发布，而产物扫描看不见它。
4. **产物扫描**：`packaging/scan_artifact.py`——禁止路径（任意层级 / 仅产物根两层）、文本关键词、二进制字符串；关键词从构建机 `$HOME` 与 `data/` 动态推导（不写死仓库）。

**豁免只认上游特征**：第三方二进制（CPython 运行时、OpenSSL、pyobjc、内置 ffmpeg、WebView2 载荷）按精确后缀与上游路径/文件名识别后豁免，不再笼统跳过所有 `.dll` / `.bin`。禁入清单分两层：本项目私有名（`data` / `docs` / `tests` / `.DS_Store` 等）任意层级匹配；上游合法通用名（`README.md` / `build` / `dist`）只限产物根。

**canary 自检**：构建时临时生成一个含家目录样式路径的文件，断言扫描器非零退出——证明扫描器真的会失败而不是空转。canary 临时生成、用完即删，不进仓库与产物。

**容器本身从未被扫**：dmg / pkg / exe 在扫描之后才生成。但 mac 的 `.pkg` 额外带 `distribution.xml` / `welcome.html` / `conclusion.html` / `icon.icns`，它们不在 `.app` 里、产物扫描看不见——这一批由源码树扫描单独覆盖。

另外：

- 元数据不写个人名；bundle 目录名 ASCII。
- 打包态数据外置到用户目录（只读 bundle/Program Files 不能写）。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 黑名单排除 | 简单 | 漏一个目录就泄露 | 不可靠 |
| 构建后人工检查 | 零开发 | 人一定会漏 | 不可靠 |
| 在开发目录直接打包 | 快 | 家目录进 .pyc | 事故已证明 |
| Docker 构建 | 干净 | mac 签名/打包工具链复杂 | 过度 |

## 后果

**正面**

- 泄露是构建失败，不是发布后才发现。
- 扫描关键词不落在仓库里，仓库本身不成为泄露源。
- 白名单让「什么进包」可审计。

**负面/代价**

- 新增运行时文件必须记得加白名单，否则打包后缺文件。
- 扫描可能误报（如上游 CPython 构建者路径），需要精确豁免规则。
- 暂存编译多一步磁盘复制。
- 源码树扫描让构建多两个步骤（源码扫描 + canary），各约 1 秒。
- `--project-dir` 必须显式传：打包时 cwd 是随机名暂存目录，从 cwd 推导项目名会拿到错的值，拦不住「仓库名硬编码在源码里」这类泄露。

**不变量**：INV-SEC-13/14/15、INV-PKG-01/02/03。

## 证据

- `scripts/build_local.sh`（暂存 + 白名单 + 源码扫描 + canary）。
- `packaging/bilibili.spec`（datas 白名单）。
- `packaging/scan_artifact.py`（源码树扫描 + 产物扫描 + 容器资源扫描）。
- `tests/test_scan_artifact.py`（27 条行为级断言）。
- 事故/豁免记录：`docs/agent-notes.md`、CHANGELOG v2.11.0（上游路径误判）。
