---
doc: AGENT-PLAYBOOK
title: Agent 作业手册
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 工作流、验证命令、常见坑、禁区变化
---

# Agent 作业手册

> 给「接手这个仓库的 agent」的操作手册。目标：**不改坏、能验证、交付可读**。
> 先读 `AGENTS.md`（硬规则），再读本文件；具体事实查 `docs/README.md` 的地图。

## 0. 开工前 5 件事

```bash
cd "<仓库根目录>"              # 仓库根即本项目目录
git status -sb                 # 工作区是否干净、ahead/behind
git log --oneline -5           # 最近改了什么
cat VERSION                    # 当前版本
```

1. **确认工作区状态**。有未提交改动时，先判断是你的、还是用户的；不要覆盖别人未提交的工作。
2. **读 `AGENTS.md`**：里面有运行、重启、测试、打包、硬规则的摘要。
3. **按任务读文档**：见 §1 路由表；至少读对应模块的「不变量」。
4. **grep 测试**：改 UI/模板/CSS 前，先 `grep -n "要改的字符串" tests/test_app.py`。
5. **看有没有活跃任务**（要重启/改任务相关时）：

```bash
.venv/bin/python - <<'PY'
import json, pathlib
p = pathlib.Path("data/tasks.json")
if p.exists():
    active = [t for t in json.loads(p.read_text()) if t.get("status") in
              ("queued","downloading","merging","cancelling","retrying")]
    print("active:", len(active), [t.get("title") for t in active][:5])
else:
    print("no tasks.json")
PY
```

## 1. 任务路由表

| 你要改 | 必读 | 主要文件 | 验证 |
|---|---|---|---|
| 单视频/批量下载 | [flows](architecture/05-flows.md) §1–2、[downloader](architecture/01-backend-modules.md) §17 | `downloader.py`、`parsing.py` | `pytest tests/test_downloader.py` |
| 任务状态/持久化 | [data](architecture/03-data-and-state.md) §2、[taskstore](architecture/01-backend-modules.md) §15 | `taskstore.py` | `tests/test_downloader.py`、`test_storage.py` |
| 删除/改名/冲突 | [flows](architecture/05-flows.md) §4、[files](architecture/01-backend-modules.md) §16 | `taskstore.py`、`files.py` | `tests/test_filename_alignment.py` |
| 追更/游标 | [flows](architecture/05-flows.md) §6、[ADR-0012](decisions/ADR-0012-auto-refresh-cursor.md) | `auto_refresh.py`、`up_list.py` | `tests/test_auto_refresh.py`、`test_up_list.py` |
| 在线播放/解析 | [flows](architecture/05-flows.md) §8、[ADR-0005/6/7](decisions/README.md) | `online.py`、`player.js` | `tests/test_app.py`（在线播放区） |
| 登录/账号隔离 | [flows](architecture/05-flows.md) §10、[ADR-0002](decisions/ADR-0002-auth-context.md) | `bilibili_auth.py`、`browser_cookies.py`、`pagecache.py` | `tests/test_auth.py`、`test_browser_cookies.py` |
| 列表页行为 | [frontend](architecture/02-frontend.md) §3–6 | `lib.js`、`pages/*.js` | `tests/test_app.py` + 浏览器 |
| 卡片/样式/覆盖件 | [UX](product/02-ux-spec.md) §4–6、[frontend](architecture/02-frontend.md) §11 | `main.css`、`lib.js`、`pages/downloads.js` | `grep tests` + 浏览器 |
| 设置/配置 | [data](architecture/03-data-and-state.md) §4 | `config.py`、`settings.js`、`index.html` | `tests/test_config.py`、`test_app.py` |
| 新增 API | [API](architecture/04-api.md)、[security](architecture/07-security-privacy.md) | `app.py` + 前端 `net.js` | `tests/test_app.py` |
| 打包/发版 | [packaging](architecture/08-packaging-release.md)、[files](standards/01-files.md) | `scripts/`、`packaging/` | `ARCH=arm64 scripts/build_local.sh` |
| 文档 | [文档规范](standards/02-docs.md) | `docs/` | 链接/一致性人工核对 |

## 2. 四类工作流

### 2.1 加功能

1. 在 [需求全集](product/01-requirements.md) 找到/补 FR 与验收标准；没有编号就先补。
2. 判断属于哪个域；读该域架构文档的「不变量」。
3. 先写测试（或至少列出验证方式），再实现。
4. 改代码：遵守模块边界与锁序。
5. 更新文档：模块手册（若改接口/不变量）、API（若加路由）、UX（若改交互）、数据模型（若加字段）。
6. 跑全量测试；涉及 UI 用浏览器实际点一遍。

### 2.2 修 bug

1. 先复现，拿到证据（日志、网络、DOM、`tasks.json` 状态）。
2. 判断根因层级：路由/业务/存储/前端/上游。
3. 写一条会失败的回归测试（能写就写）。
4. 最小修复；不要顺手重构无关代码。
5. 全量测试 + 原场景复测。
6. 若暴露了架构级问题，补 ADR 或在 `agent-notes.md` 记一条。

### 2.3 改 UI

1. `grep` 契约测试：`grep -n "<选择器/类名/文案>" tests/test_app.py`。
2. 读 [UX 规范](product/02-ux-spec.md) 对应章节；确认没有违反「禁止清单」。
3. 先找同角色既有控件照搬，不要新造。
4. 改 `static/js`/`static/css`：不重启、不 bump 版本号。
5. 改 `templates/index.html`：必须重启（Jinja 缓存）。
6. 更新受影响的测试断言（改实现就改断言，不许删测试了事）。
7. 浏览器验证：宽/窄窗口、浅/深主题、空态/加载/错误。

### 2.4 发版

1. 确认 `## [未发布]` 段已写清面向用户的改动。
2. 全量测试绿。
3. `scripts/release.sh [版本号]`（不带参数 = minor +1）。
4. 复核 diff：VERSION/CHANGELOG/README/iss 四处一致。
5. 确认 Actions 构建与 release job 全绿、五个产物在。
6. Release 标题与正文由 CI 从 CHANGELOG 自动生成；想换标题才手动 `gh release edit`。

## 3. 验证矩阵

| 改动 | 最小验证 | 全量 |
|---|---|---|
| 任意 Python | 对应 `tests/test_*.py` + `ruff check .`（0 报错） | `.venv/bin/python -m pytest tests/ -q` |
| 任务/删除/容量 | `test_downloader` + `test_filename_alignment` | 全量 |
| 追更 | `test_auto_refresh` + `test_up_list` | 全量 |
| 认证/缓存 | `test_auth` + `test_app`（auth 区） | 全量 |
| 路由/错误码 | `test_app` | 全量 |
| 文档 | `pytest tests/test_docs.py -q` | 全量 |
| 前端会话行为 | `pytest tests/test_app.py -q -k pilot` | 全量 |
| 打包 | `ARCH=arm64 scripts/build_local.sh` | 全量 + 构建 |
| Docker 资产 | `pytest tests/test_docker_assets.py -q` | 全量 |

**判定标准**：以**落盘后的最终状态**跑全量；不接受「改之前是绿的」「局部绿」。

## 4. 禁区（红线）

1. 桌面默认监听保持 `127.0.0.1`，不要加其他远程访问开关；远程访问只走 ADR-0014 服务器模式（`BD_HOST` + `BD_ACCESS_TOKEN` + `BD_TRUSTED_HOSTS` 显式环境变量，缺一拒绝启动），不要放宽它的校验或白名单语义；反代信任只走显式 `BD_TRUST_PROXY=1`，不要默认信任 `X-Forwarded-*`。
2. 不要让用户输入进入回源白名单；两份清单不得合并。
3. 不要在 `data/` 之外持久化运行数据；不要提交 `data/`。
4. 不要在 `_tasks_lock` 内做慢 IO；不要反向锁序。
5. 不要绕过 `taskstore` 直接改任务表或删文件。
6. 不要给 ES module import 加 `?v=`。
7. 不要按窗口宽度改列表/网格形态。
8. 不要为了「精简」删状态标记（只降视觉重量）。
9. 不要把 `docs/`/`tests/`/`data/` 加进打包白名单。
10. 不要用 `rm -rf` 删用户文件；用废纸篓/可恢复方式。
11. 不要在服务运行时 `import app`（实例锁）。
12. 不要用 `pkill -f 'python app.py'` 重启（进程名首字母大写，匹配不到）。

## 5. 常见坑（Top 16）

| 坑 | 现象 | 正确做法 |
|---|---|---|
| 改模板没重启 | 页面还是旧结构/旧 `?v=` | `kill` 旧进程后重启；模板不查 mtime |
| 改 JS 却 bump `?v=` | 播放/暂停互相抵消、双 POST | import 永不带 `?v=`；静态文件 no-cache |
| 模板引号少一个 | 属性被吞进 class，`dataset.value` 为空 | 每个反引号段核对闭合；补行为级解析断言 |
| 用 `pkill -f` 停服务 | 停不掉，旧实例继续服务 | `lsof -ti:5050` 拿 PID 再 kill |
| 服务运行时 import app | `AlreadyRunningError` | 冒烟靠 pytest；不要 import app |
| 新测试写真实 `data/` | 污染用户任务史/缓存 | 用 `tmp_path` + monkeypatch（conftest 已隔离） |
| 在 `_tasks_lock` 内写盘 | 卡死/锁序反转 | 锁外 IO；先快照再写 |
| 异步没 abort | 旧响应覆盖新页面 | AbortController + generation |
| 批量接口宽 `except` | 自己的 400/409 被吞成「某项失败」 | 只包单项；路由级错误原样抛 |
| 容量静默裁剪 | 用户以为旧记录还在 | 明确失败；不删旧项 |
| 改 CSS 不 grep 测试 | 改对了测试也红 | 先 grep `tests/test_app.py` |
| 响应式改形态 | 列表被折成大卡 | 只调密度/列数 |
| 状态造中间态 | 「疑似」「待复核」 | 二元准确；不确定就如实显示未完成 |
| yt-dlp 并发放开 | 整进程被拖住，接口 23s | 预热单飞 + 同 URL 去重 + 缓存 |
| 以为 governor 管所有请求 | yt-dlp 内部不受控 | 文档/UI 不宣称；下载靠 worker gate |
| 重启前有活跃任务 | 任务全变 `interrupted` | 先查 `tasks.json`；必要时等或告知用户 |

## 6. 交付报告模板

```markdown
## 改了什么
- （一句话目标）
- 关键实现（2–4 条）

## 影响面
- 后端/前端/数据/打包
- 兼容性（旧数据、旧 API）

## 验证
- 命令：... → 结果：N passed
- 手动场景：... → 结果：...
- 未验证：...（说明原因）

## 文档
- 更新了：docs/...
- 未更新/待定：...（说明）

## 风险与回滚
- 风险：
- 回滚：git revert / 配置项 / 数据备份位置
```

**不要**只写「已完成」。没有验证结果 = 没完成。

## 7. 命令速查

```bash
# 启动 / 重启
./启动.command
BD_PORT=5051 ./启动.command
lsof -ti:5050                       # 拿 PID
kill <PID>                          # 再重启

# 测试
.venv/bin/python -m pytest tests/ -q
.venv/bin/python -m pytest tests/test_app.py -q -k "keyword"
.venv/bin/python -m pytest tests/test_docs.py -q

# 构建 / 发版
ARCH=arm64 scripts/build_local.sh
scripts/release.sh 2.13.1

# 查数据（只读）
.venv/bin/python -c "import json;print(len(json.load(open('data/tasks.json'))))"

# 日志
tail -f data/app.log
```

## 8. 文档与代码冲突

1. **代码是事实**：以当前代码行为为准。
2. 判断是文档漂移还是代码 bug：
   - 文档写的是「应该」，代码是「实际」→ 可能是 bug；
   - 文档写的是旧行为 → 文档漂移。
3. 修 bug 就改代码 + 补测试；漂移就改文档。
4. 不确定时在交付说明里标注，不要静默选一个。

## 9. 与用户协作

- 用户说「推」= 核对状态 → 中文 conventional commit → push → 验证 0/0。不需要再问。
- 用户说「发版」= 走 `release.sh` 全流程 + 补 Release 文案。
- 内容取舍拿不准：先保留/降级呈现，在交付说明里点出，把删留交给用户。
- 执行节奏在授权范围内不要停下反复问；但不可恢复删除、对外发布、产生费用、账号级操作必须先问。
- 汇报类输出优先小表格；不写背景铺垫、不重复表格内容。
