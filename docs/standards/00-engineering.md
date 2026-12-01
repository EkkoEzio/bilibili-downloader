---
doc: standards/00-engineering
title: 工程规范
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 技术栈、测试策略、提交流程、依赖策略变化
---

# 工程规范

> 本文件是**评审依据**，不是风格建议。项目没有配置 linter/formatter，规范靠评审 + 契约测试执行。
> 与既有代码风格冲突时：**以本文件为准**；但不要为了风格大面积重排无关代码。

## 1. 总原则

1. **单一事实源**：一个事实只允许一处权威定义（版本号、容量、档位、状态、路径、设计令牌）。
2. **边界显式**：容量、并发、失败姿态写出来；不静默裁剪、不静默降级。
3. **失败可见**：错误要么抛、要么记录并返回稳定 code；禁止「吞掉 + 假装成功」。
4. **改一处、想三处**：代码、测试、文档。缺少任一项视为未完成。
5. **保守请求**：任何新增上游调用都要先算调用量与风控影响。

## 2. Python

### 2.1 风格

- 4 空格缩进；行宽以现有文件为准（多数 ≤100），不强制换行到 79。
- 模块顶部有 docstring，说明职责与「为什么」；公共函数有简短 docstring。
- 命名：`snake_case` 函数/变量、`PascalCase` 类、`UPPER_SNAKE` 常量。
- import 顺序：标准库 → 第三方 → 项目模块；项目模块用绝对导入。
- 类型标注：公共函数与边界函数标注参数/返回值；内部小函数可省略。
- 不用 `print` 做运行日志（`__main__` 的启动提示除外）；用 `logging.getLogger("bd.<module>")`。

### 2.2 错误处理

- 业务错误抛 `ApiError(status, code, message, field?)`；不要返回 `{"ok": false}` 冒充 2xx（缓存 miss 等协议内状态除外）。
- `except Exception` 只允许出现在：路由统一兜底、worker 边界、明确的「单条失败不拖垮整体」位置；且必须记录或转成稳定错误。
- **禁止裸 `except:`**；禁止 `except Exception: pass`。
- 捕获后要么处理、要么加语境重抛；不要改变异常类型却不保留原因。
- 写盘/删除失败必须让调用方知道（返回 False / 抛异常），不得静默。

### 2.3 资源与副作用

- 文件操作一律 `pathlib.Path`；不用字符串拼路径。
- 网络请求必须带 timeout；直接 `requests` 调用必须走 `governed_get`。
- 打开的文件/响应/生成器必须在 `finally` 或 context manager 中关闭。
- 模块导入阶段不做重活（除实例锁与路径解析）；不要把网络/大文件 IO 放 import 期。

### 2.4 并发

- 共享可变状态必须由锁保护，锁的职责写进模块 docstring。
- **禁止在 `_tasks_lock` 内做慢 IO**；锁序见 [运行时](../architecture/06-runtime-limits.md) §3。
- 新增锁必须写进锁清单与锁序；没有文档的锁视为违规。
- 线程只用于 IO/等待；CPU 大户（yt-dlp 解析）必须限并发 + 去重 + 缓存。

## 3. JavaScript / CSS

### 3.1 JavaScript

- 原生 ES modules；2 空格；单引号；语句带分号。
- **import 路径永不带 `?v=`**（两个 specifier = 两个模块实例 = 监听器注册两遍）。
- 模块之间 `import`；`window` 桥只给内联 `onclick` 兼容，新代码不得新增 `window.xxx`。
- DOM 文本一律 `textContent` 或 `escapeHtml`；拼接 HTML 时每个反引号段都要核对引号闭合。
- 用户/上游数据进 `innerHTML` 必须转义；URL 先 `safeHttpUrl`；数字先 `nonNegativeInt`。
- 异步加载必须有 `AbortController` + generation 守卫；旧响应不得落地。
- 事件监听在模块顶层只注册一次；不要在渲染函数里重复 `addEventListener`。

### 3.2 CSS

- 单文件 `main.css`；类名 kebab-case，沿用现有前缀（`.vi-` 视频卡、`.uc-` 订阅卡、`.fc-` 合集卡、`.pl-` 播放器）。
- 颜色/圆角/阴影/间距优先用令牌；新增硬编码值要在评审说明理由。
- 网格统一 `minmax(下限, 1fr)`；下限禁用百分比。
- 媒体查询只调密度，不改视图形态。
- 覆盖件用 `--overlay-bg`；不要半透明白。

### 3.3 前端改动铁律

1. 先 `grep tests/test_app.py` 相关断言字符串，再改。
2. 改模板拼接：逐段核对引号；跨段属性必须补「插值 + html.parser 解析」行为断言。
3. 改静态 JS/CSS：不重启、不 bump 版本号（no-cache + ETag）。
4. 改 `templates/*.html`：必须重启服务（Jinja 编译缓存）。
5. 新增带关注胶囊的卡片：渲染器末尾 `refreshFollowChips()`。

## 4. 模块边界

| 规则 | 说明 |
|---|---|
| app.py 只编排 | 参数校验、异常映射、调用业务；不碰任务表/不直接发请求 |
| 任务持久化唯一入口 | 只有 `taskstore` 写 `tasks.json` / 分配身份；`downloader`/`files` 可在 `_tasks_lock` 内更新运行态字段，落盘走 `taskstore` 的 persist 函数 |
| 删除唯一入口 | `taskstore.delete_tasks_detailed`（含边界复验） |
| 路径唯一来源 | `runtime_paths`；config 只派生文件名 |
| 请求治理唯一入口 | `request_governor.governed_get` |
| 下层不 import 上层 | `taskstore` 不认识 Flask/yt-dlp；`quality` 零项目依赖 |

新增模块前先问：能不能放进现有模块？不能的话，它的层、依赖方向、锁、失败姿态是什么？

## 5. 日志

- logger 名：`bd.<module>`（`bd.app` / `bd.taskstore` / `bd.downloader` / `bd.client`）。
- 级别：`info` 生命周期（任务完成、追更轮次）、`warning` 可恢复异常（风控、单条失败）、`exception` 未预期异常（带堆栈）。
- 不记录：Cookie、token、二维码 key、完整上游响应。
- 高频路径（进度）不逐条打日志；用任务状态 + 5% 桶持久化。
- 新增日志字段前确认不含个人信息。

## 6. 测试

### 6.1 结构

```
tests/
├── conftest.py                 全局隔离（沙盒锁/任务史/页面缓存）
├── test_app.py                 路由契约、错误码、SSE、前端拼接串
├── test_downloader.py          执行、重试、取消、删除、容量
├── test_filename_alignment.py  落盘对齐、冲突
├── test_auto_refresh.py        游标、续扫、退避、预约
├── test_auth.py                认证上下文、CAS、缓存隔离
├── test_up_list.py             清单/游标/合集
├── test_quality.py             档位归一
├── test_extras.py              文件名/BV/弹幕
├── test_storage.py             原子写/损坏/限额
├── test_config.py              字段校验
├── test_browser_cookies.py     profile 选择
├── test_docs.py                CHANGELOG/README 不变量
└── js_runner/pilot_session_test.mjs  Node 最小 DOM 桩
```

### 6.2 规则

- 测试**绝不碰真实 `data/`**；`conftest.py` 已把任务史/锁/缓存重定向到临时目录。
- **也绝不读用户浏览器的 Cookie 库**：浏览器来源的**解密那一步**（`browser_cookies._extract`）在测试里是桩，否则测试会真的解密本机 Edge 的 Cookies（读到用户真实登录态，且单次约 2 秒）。注意桩打在 `_extract` 而不是 `extract_cookies`——后者是**被测对象**（profile 选择逻辑），桩掉它等于把被测行为换成桩行为。
- **认证文件也要隔离**：`bilibili_auth` 的 `SESSION_COOKIE_FILE` / `COOKIE_FILE` 指向真实 `data/` 时，测试解析上下文会写 `data/auth-context.json`（实测把用户的 `generation` 推进了）。
- **真实等待在测试里要压掉**：governor 的接口间隔（sensitive 1.5s / media 0.5s）与浏览器 Cookie 解密曾把全量测试拖到 41 秒。压法是「把间隔设 0、把外部读取换桩」，**不删断言、不放宽阈值**——间隔是防风控的等待，不是被测行为；真正断言间隔数值的用例（`test_auto_refresh.py::test_serial_interval_between_ups`）走的是 auto_refresh 自己的 `UP_INTERVAL`，不受影响。
- Node 行为驱动的定时器**同比缩放**（驱动等待与产品定时器同比例缩短），先后顺序与比例不变；被测语义（等同一个事件到期）一条不少。
- 需要隔离全局状态的用例用 `monkeypatch`，不要改真实文件。
- 契约测试锁定的实现细节（选择器、类名、轨道公式）改动时必须同步改断言，不能删测试了事。
- 新增行为至少一条测试；修复 bug 先写复现测试。
- 全量跑：`.venv/bin/python -m pytest tests/ -q`。**交付前必须全量绿**，不接受「改动前是绿的」。
- 服务运行时不要 `import app`（会撞实例锁）；冒烟靠 pytest。

### 6.3 前端测试

- Node 脚本不得依赖 npm 包（项目无 `node_modules`）。
- 由 pytest 以子进程驱动；退出码 0 = 通过。
- 只测能稳定复现的会话归属/延迟响应行为，不做视觉快照。

## 7. 提交规范

格式（中文 conventional）：

```
<type>(<scope>): <一句话>

- 要点一：为什么/影响
- 要点二
```

- type：`feat` / `fix` / `docs` / `refactor` / `test` / `release` / `chore`。
- scope：模块或页面（`下载记录`、`播放`、`packaging`、`docs`）。
- 一次提交只做一件逻辑事；不要混格式化与功能。
- 发版提交固定 `release: vX.Y.Z`（由脚本生成）。
- 用户说「推」= 核对 `git status` → 中文提交 → push → 验证 ahead/behind 0/0。

## 8. 依赖

- 运行时依赖：`requirements.txt`，**精确版本**（`==`）；平台相关用环境标记（如 `pync; sys_platform == "darwin"`）。
- 构建依赖：`requirements-build.txt`，只进构建 venv。
- 开发依赖：`requirements-dev.txt`（静态检查等），只进开发环境，不进打包。
- 新增依赖前问：标准库/现有依赖能否解决？引入后打包体积、许可证、跨平台是否可接受？
- 升级依赖单独提交，并跑全量测试 + 一次本机构建。

### 8.1 静态检查（ruff）

配置在 `pyproject.toml`（只有 `[tool.ruff.lint]` 一节），版本固定在 `requirements-dev.txt`。

- 运行：`ruff check .`（装了 dev 依赖）或 `uvx ruff check --isolated .`（版本随 uvx 缓存，规则以 pyproject 为准）。
- **CI 里跑**（`.github/workflows/ci.yml`）：矩阵 3 平台 × Python 3.11/3.13；ruff 版本来自 `requirements-dev.txt`（该文件还含 pytest，CI 跑测试也靠它）。3.11 是最低支持版本。CI 命令是 `python -m pytest tests/ -q`（不是 `.venv/bin/python`）。
- 规则集是**最小集**（真 bug 类）：`E9,F63,F7,F82,F401,F841,E711,E712,E722,B006,B011,B017,B023,B904`。不用 ruff 默认集（0.17 默认集在本仓库报 288 条风格噪音）。
- 交付任何 Python 改动前跑一次，保持 0 报错。
- `# noqa` 只允许两类，且必须带注释说明：
  1. **测试 monkeypatch 挂载点**：`downloader.py` 等模块里「看似未用」的导入，被 tests 用字符串路径挂桩（如 `"app.downloader.resolve_playlist"`）或 `getattr` 源码检查，删了会静默打红测试。
  2. **动态注入的假阳性**：`config.py` 用 `globals()[key.upper()]` 按 `_FIELDS` 表注入配置项，静态工具看不见。
- 出现第三类之前，先想想能不能让代码自己说明问题（显式引用、改名），noqa 是最后手段。

## 9. 发版

见 [打包与发版](../architecture/08-packaging-release.md)。要点：

- 版本只在 `VERSION`；`release.sh` 同步四处。
- `CHANGELOG` 面向用户写，不是 commit 罗列。
- 发版后人工补 Release 标题/正文。

## 10. 安全编码

- 新路由默认继承同源守卫；不得绕过。
- 新出站请求：走 governor + 确认主机是否该进回源白名单。
- 新文件操作：在下载根内；删除走 taskstore。
- 新日志：不含凭据/token/key。
- 新打包文件：在白名单内且能过扫描。

## 11. 评审清单

**功能**

- [ ] 需求有 FR 编号与验收标准（或明确是 bugfix）。
- [ ] 失败姿态明确：用户看到什么、能否重来。
- [ ] 边界（容量/并发/超时）已考虑。

**正确性**

- [ ] 锁序正确；无 `_tasks_lock` 内慢 IO。
- [ ] 持久化顺序正确（durable-first / 先写后删）。
- [ ] 路径在下载根内；删除按 manifest 白名单。
- [ ] 旧数据/旧状态有兼容或迁移。

**前端**

- [ ] 改了契约测试锁定的字符串，断言已同步。
- [ ] 异步有 generation/abort 守卫。
- [ ] 视图形态不被响应式改变。
- [ ] 状态标记没有被「精简」掉。

**验证**

- [ ] 全量 pytest 绿（落盘后的最终状态）。
- [ ] 新增/修改行为有测试。
- [ ] 文档已更新（架构/需求/规范至少一处）。
- [ ] 打包相关改动跑过本机构建或说明未验证。

## 12. 已知反模式（评审直接打回）

1. 用子串匹配做安全判断（`if "bilibili.com" in url`）。
2. 在 `_tasks_lock` 内写盘/删文件。
3. 先改内存再写盘，写失败不回滚。
4. 静默裁剪容量（「保留最近 N 条」；合集已见集合 300 滚动窗口除外）。
5. 新增第二个路径来源/版本来源/档位来源。
6. ES module import 带 `?v=`。
7. 用数组下标做选择身份。
8. 用 `window.confirm` 替代原生 dialog（降级路径除外）。
9. 把临时状态做成流内胶囊（顶动布局）。
10. 「文档以后再补」。
