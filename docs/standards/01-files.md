---
doc: standards/01-files
title: 文件与目录规范
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 增删目录、改打包白名单、改命名约定、改清理口径
---

# 文件与目录规范

> 回答两个问题：**新文件放哪、叫什么**；**哪些文件能入库/能进包/该删**。
> 本文件是「文件规范」的唯一事实源；打包白名单以 `scripts/build_local.sh` 与 `packaging/bilibili.spec` 为准，二者必须一致。

## 1. 仓库结构

```
b站视频下载/
├── AGENTS.md               Agent 入口（硬规则 + 文档地图）
├── README.md               面向用户的功能/安装/发版说明
├── CHANGELOG.md            版本流水（Keep a Changelog）
├── VERSION                 版本号唯一来源
├── LICENSE
├── 启动.command             源码态启动器（遵循 BD_PORT，单实例）
│
├── app.py                  Flask 路由层
├── <domain>.py             其余后端模块（扁平，见 §2.1）
├── requirements.txt        运行时依赖（精确版本）
├── requirements-build.txt  构建依赖
│
├── templates/              Jinja 模板（只有一个 index.html）
├── static/
│   ├── css/main.css        唯一样式文件
│   ├── js/                 原生 ES modules（入口 app.js）
│   │   └── pages/          8 个页面控制器
│   └── icons/              界面图标（app-icon*.png）
│
├── tests/                  pytest + js_runner
├── docs/                   文档（本规范 §5）
├── scripts/                构建/发版/图标/冒烟脚本
├── packaging/              PyInstaller spec、Inno、pkg、图标源、扫描器
│   ├── bin/                可选内置 ffmpeg（不入库）
│   └── pkg/                mac 安装向导资源
├── .github/workflows/      CI
│
├── data/                   运行数据（不入库、不进包）
├── dist/                   本机构建产物（不入库、不进包）
├── artifacts/              过程产物：截图/设计稿（不入库、不进包）
├── build/                  PyInstaller 中间产物（不入库）
└── .venv/                  运行时虚拟环境（不入库）
```

## 2. 新增文件：放哪

### 2.1 后端 Python

- **扁平放根目录**，一个领域一个模块；不要新建 `src/`、`backend/`、`services/` 等分层目录（项目规模不需要）。
- 模块名 = 领域名，`snake_case`：`taskstore.py`、`auto_refresh.py`、`request_governor.py`。
- 纯工具函数若只服务一个模块，放该模块内部；被多处使用才抽新模块。
- 新模块必须：模块 docstring 说明职责/为什么、确定层与依赖方向、确定锁与失败姿态，并更新 [模块手册](../architecture/01-backend-modules.md)。

### 2.2 前端

| 内容 | 位置 |
|---|---|
| 页面控制器 | `static/js/pages/<page>.js`，调用 `registerPage('<page>', ...)` |
| 跨页公共能力 | `static/js/<name>.js`（如 `lib.js` / `player.js`） |
| 纯工具 | `static/js/util.js`（放不下再拆） |
| 图标 | `static/js/icons.js` 的 `ICONS` 表（SVG 字符串） |
| 样式 | 只改 `static/css/main.css`；不要新建 CSS 文件 |
| 位图资源 | `static/icons/`，ASCII 文件名，提供 1×/2× 或单张 512 内 |

**不要**引入构建工具、框架、npm 依赖。前端就是「浏览器直接跑」。

### 2.3 测试

- `tests/test_<domain>.py`；域名与后端模块一致。
- 新增测试文件前先看能不能放进现有文件（按域聚合，不按函数拆）。
- Node 桩测试放 `tests/js_runner/<topic>_test.mjs`，由 pytest 子进程驱动。
- 测试资源放 `tests/fixtures/`（如确有需要），ASCII 命名，小体积。

### 2.4 脚本

- `scripts/` 只放**开发/构建/发版**脚本；运行时逻辑不得放这里（打包不进）。
- 命名：`build_*.sh`、`release.sh`、`*_icon.sh`、`*_smoke.py`。
- 脚本必须可在 macOS 默认 bash 3.2 运行；不要用 bash 4+ 特性。

### 2.5 打包资源

- `packaging/`：spec、iss、pkg 资源、图标源、扫描器。
- `packaging/bin/` 放内置 ffmpeg/ffprobe，**不入库**（体积 + 许可）。
- 图标源是 `packaging/icon.png`（吉祥物位图主图，1024×1024 RGBA，圆角方块外透明）；`.icns`/`.ico` 由 `scripts/build_icon.sh`（Pillow 缩放）生成后入库，iconutil 仅 macOS 可用，Windows CI 不现生成。

## 3. 命名规范

| 类型 | 规则 | 例 |
|---|---|---|
| Python 模块 | `snake_case.py` | `request_governor.py` |
| Python 测试 | `test_<domain>.py` | `test_filename_alignment.py` |
| JS 模块 | `camelCase.js` 或短横线 | `newdl.js` / `lib.js` |
| JS 函数 | `camelCase` | `loadDownloads` |
| CSS 类 | kebab-case + 既有前缀 | `.vi-meta` / `.uc-auto-pill` |
| 文档 | `NN-topic.md`（同域内两位序号） | `01-backend-modules.md` |
| 产物 | **ASCII**，含版本与架构 | `BiliDownloader-2.13.0-arm64.dmg` |
| 图标 | ASCII，语义名 | `app-icon.png` |

**禁止**：中文产物名（bash 3.2 路径解析会失败）；空格文件名；大小写混用导致跨平台问题。

## 4. 文件生命周期

| 类别 | 入库 | 进安装包 | 说明 |
|---|---|---|---|
| 运行时代码（根 `*.py`） | ✅ | ✅ | 白名单逐个复制 |
| `templates/` `static/` | ✅ | ✅ | 静态资源 |
| `packaging/`（spec/iss/pkg/icon） | ✅ | 仅构建用，不进运行时包 | |
| `docs/` | ✅ | ❌ | 文档 |
| `tests/` | ✅ | ❌ | 测试 |
| `scripts/` | ✅ | ❌ | 开发脚本 |
| `data/` | ❌ | ❌ | 登录态/任务史/缓存/日志——个人信息 |
| `dist/` `build/` `artifacts/` | ❌ | ❌ | 构建产物/过程产物 |
| `.venv/` `__pycache__/` `.pytest_cache/` | ❌ | ❌ | 环境/缓存 |
| `packaging/bin/` | ❌ | ✅（若存在） | 内置 ffmpeg |
| `交接提示词.md` | ❌ | ❌ | 本地交接文档 |

### 4.1 清理口径

- **过程性产物**（UI 选型原型、GUI 测试截图、缓存、`.DS_Store`）→ 直接删。
- **构建产物**（`dist/` 安装包与中间产物）→ 保留。
- **已轮转旧日志**（`app.log.1` 等）→ 保留。
- 不确定的文件：先保留，在交付说明里点出，交给用户定。

### 4.2 删除规范

- 仓库文件删除用 `git rm`（可追溯）。
- 本机文件删除用系统废纸篓或可恢复删除工具（Finder / trash），不用 `rm -rf`。
- 删除前确认没有代码/测试/文档引用（`grep` 全仓）。

## 5. 文档目录规范

```
docs/
├── README.md               文档总入口（地图 + 阅读路径 + 维护规则）
├── AGENT-PLAYBOOK.md       Agent 作业手册（任务路由 + 验证矩阵）
├── glossary.md             术语表
├── architecture/           架构域（00–08）
├── product/                产品域（00–04）
├── standards/              规范域（00–02）
├── decisions/              ADR（README + ADR-xxxx）
│
├── REQUIREMENTS.md         [存量] 实现约束 R1–R26
├── BACKLOG.md              [存量] 产品待办与历史批次
├── COMPLIANCE.md           [存量] 合规说明
└── agent-notes.md          [存量] 踩坑知识库（改动前必读）
```

**存量文件为什么不搬**：`README.md`、`AGENTS.md`、代码注释、测试注释都引用它们的路径；搬动会制造断链。新文档一律进子目录，存量文件保持原位并在这里登记角色。

**新增文档**：

1. 选域（architecture / product / standards / decisions）。
2. 用 `NN-topic.md` 命名，序号在域内递增。
3. 加 front matter（见 [文档规范](02-docs.md)）。
4. 在 `docs/README.md` 的地图里加一行。
5. 若影响既有结论，同步更新被替代的段落并加「见 XXX」链接，不要留两份真相。

## 6. 数据文件规范

- 所有运行数据在 `data/`（打包态在用户目录）；代码不得在仓库根写运行文件。
- 新持久化文件必须：确定写入方/读取方、容量上限、损坏策略、是否需要按认证上下文隔离；并更新 [数据模型](../architecture/03-data-and-state.md)。
- 凭据类文件权限 `0o600`；**新建**数据目录 `0o700`（已有目录不追溯改权限）。
- 临时文件用同目录 `.tmp` + 原子替换；不要用 `/tmp` 做持久化。

## 7. 图片与图标

| 资源 | 规格 |
|---|---|
| `packaging/icon.png` | 位图主图，AI 生成原创吉祥物（粉发蓝眼少女），1024 透明底 |
| `packaging/icon.icns` | mac，按 Apple 规范留边 |
| `packaging/icon.ico` | Windows，6 档 |
| `static/icons/app-icon.png` | 界面/账号占位，512 内 |
| `static/icons/app-icon-32.png` | favicon/小尺寸 |

生成：`scripts/build_icon.sh`（需 rsvg-convert / iconutil）。改图标后同步顶栏 SVG 字形，并检查契约测试里的图标断言。

## 8. 新增/删除文件的检查清单

新增：

- [ ] 放对目录（§2），命名符合 §3。
- [ ] 是否运行时代码？→ 加进 `build_local.sh` 的复制白名单 + spec 的 hiddenimports/datas。
- [ ] 是否会被打包？→ 确认不含个人信息，扫描能过。
- [ ] 是否持久化？→ 更新数据模型与容量/损坏策略。
- [ ] 是否新领域？→ 更新模块手册与文档地图。
- [ ] 是否有测试？→ 至少一条。

删除：

- [ ] 全仓 `grep` 引用（代码/测试/文档/脚本）。
- [ ] 不是打包白名单里的运行时文件。
- [ ] 不是用户数据（`data/` 里的东西删前必须确认）。
- [ ] 文档里的链接已改。

## 9. 禁止事项

1. 在根目录堆临时脚本/调试文件。
2. 新建 `src/`、`utils/`、`common/` 这类无领域含义的目录。
3. 把 `data/`、`tests/`、`docs/` 加进打包白名单。
4. 用中文/空格做产物文件名。
5. 在 `static/` 下放未压缩的大图/视频。
6. 提交 `.venv`、`dist/`、`build/`、`__pycache__`、`.DS_Store`。
7. 把真实账号指纹/UP UID 写进仓库（扫描关键词必须动态推导）。
