---
doc: README
title: 文档总入口
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 增删文档、调整阅读路径、改变文档职责
---

# 文档总入口

> 这是一个**本机单用户**的 B 站视频保存工具。代码在仓库根，文档在 `docs/`。
> 本文件是文档地图：先看「我要做什么」，再决定读哪几篇。

## 30 秒上手

```bash
./启动.command                                   # 启动（默认 5050，BD_PORT 可改）
.venv/bin/python -m pytest tests/ -q             # 全量测试
ARCH=arm64 scripts/build_local.sh                # 本机构建（产物在 dist/）
scripts/release.sh                               # 发版（bump → commit → tag → push）
```

解释器一律 `.venv/bin/python`（系统 python3 没装 requests）。

## 我要做什么 → 读什么

| 你的任务 | 先读 | 再读 |
|---|---|---|
| 第一次接触项目 | 本文件 → [系统全景](architecture/00-overview.md) | [术语表](glossary.md) |
| 查 2026-11 优化方案的执行结果 | [技术优化方案](architecture/09-optimization-plan.md)、[产品优化方案](product/05-optimization-plan.md)（已完结降级） | [BACKLOG](BACKLOG.md) 的挂起项与触发条件 |
| 接一个开发任务 | [Agent 作业手册](AGENT-PLAYBOOK.md) | 对应域的架构/产品文档 |
| 改后端模块 | [后端模块手册](architecture/01-backend-modules.md) | [数据模型](architecture/03-data-and-state.md)、[运行时](architecture/06-runtime-limits.md) |
| 改前端/UI | [前端架构](architecture/02-frontend.md) | [UX 规范](product/02-ux-spec.md)、[工程规范](standards/00-engineering.md) §3 |
| 加/改 API | [API 参考](architecture/04-api.md) | [安全](architecture/07-security-privacy.md)、前端调用点 |
| 改下载/任务/删除 | [关键链路](architecture/05-flows.md) | [数据模型](architecture/03-data-and-state.md)、INV-TASK |
| 改播放 | [关键链路](architecture/05-flows.md) §8–9 | ADR-0005/0006/0007 |
| 改追更 | [关键链路](architecture/05-flows.md) §6 | ADR-0012、[数据模型](architecture/03-data-and-state.md) §3 |
| 改打包/发版 | [打包与发版](architecture/08-packaging-release.md) | [文件规范](standards/01-files.md) |
| 写需求/验收 | [需求全集](product/01-requirements.md) | [定位](product/00-positioning.md)、[边界](product/03-boundaries.md) |
| 做产品决策 | [产品定位](product/00-positioning.md) | [边界](product/03-boundaries.md)、[路线](product/04-roadmap.md) |
| 查为什么这样设计 | [ADR 索引](decisions/README.md) | 对应模块的「为什么」 |
| 排查线上/播放问题 | [Agent 作业手册](AGENT-PLAYBOOK.md) §5 | `docs/agent-notes.md`（S1/S5） |
| 写文档 | [文档规范](standards/02-docs.md) | 本文件 §单一事实源 |

## 文档地图

### 入口与工具

| 文件 | 内容 |
|---|---|
| [AGENT-PLAYBOOK.md](AGENT-PLAYBOOK.md) | **Agent 作业手册**：任务路由、四类工作流、验证矩阵、禁区、常见坑 |
| [glossary.md](glossary.md) | 术语表（平台/产品/后端/文档），命名唯一口径 |
| [README.md](README.md) | 本文件 |

### 架构域（系统怎么组成）

| 文件 | 内容 |
|---|---|
| [00-overview.md](architecture/00-overview.md) | 形态、技术栈、进程/线程、依赖图、启动顺序、请求生命周期、数据落盘地图 |
| [01-backend-modules.md](architecture/01-backend-modules.md) | 20 个后端模块：职责、接口、不变量、失败姿态、改动影响面 |
| [02-frontend.md](architecture/02-frontend.md) | 模块地图、启动、页控制器契约、状态模型、缓存优先、SSE、播放器、样式体系 |
| [03-data-and-state.md](architecture/03-data-and-state.md) | 文件清单、tasks/up_list/auth schema、状态机、manifest、迁移、统计口径 |
| [04-api.md](architecture/04-api.md) | 全部路由分组表、错误码、SSE 协议、兼容规则 |
| [05-flows.md](architecture/05-flows.md) | 12 条关键链路：下载/批量/取消/删除/重下/追更/订阅/播放/登录/重启/打包 |
| [06-runtime-limits.md](architecture/06-runtime-limits.md) | 并发全景、锁纪律、容量边界、限流冷却、超时、性能特征、可观测 |
| [07-security-privacy.md](architecture/07-security-privacy.md) | 信任边界、同源、SSRF 双白名单、凭据、路径安全、打包隐私、残余风险 |
| [08-packaging-release.md](architecture/08-packaging-release.md) | 产物矩阵、版本源、构建步骤、隐私扫描、发版流程、检查清单 |
| [09-optimization-plan.md](architecture/09-optimization-plan.md) | 技术优化方案（2026-11）：基线、诊断、17 个工作包、执行波次、明确不做、拍板结果。**已完结降级（2026-12-07）**，保留为历史 |
| [10-upstream-calls.md](architecture/10-upstream-calls.md) | 上游调用清单：每个上游端点 × 治理类别 × 触发时机 × 频率量级；新增上游调用前的算账清单 |

### 产品域（为谁做、做什么）

| 文件 | 内容 |
|---|---|
| [00-positioning.md](product/00-positioning.md) | 定位、目标/非目标用户、场景、价值、竞品差异、成功指标、产品原则 |
| [01-requirements.md](product/01-requirements.md) | FR/NFR 全集、验收标准、状态、未实现项 |
| [02-ux-spec.md](product/02-ux-spec.md) | IA、顶栏、8 页面规格、卡片解剖、状态标记、沙发、抽屉、播放器、交互规则、无障碍 |
| [03-boundaries.md](product/03-boundaries.md) | 使用前提、Non-goals、合规边界、风险登记、重评触发条件 |
| [04-roadmap.md](product/04-roadmap.md) | 版本主线、当前状态、未排期事项、路线主题、发布策略 |
| [05-optimization-plan.md](product/05-optimization-plan.md) | 产品优化方案（2026-11）：使用画像、现状矩阵、17 个条目、版本编组、拍板结果。**已完结降级（2026-12-07）**，保留为历史 |

### 规范域（怎么写、放哪）

| 文件 | 内容 |
|---|---|
| [standards/00-engineering.md](standards/00-engineering.md) | Python/JS/CSS 规范、模块边界、错误/日志、并发、测试、提交、依赖、评审清单、反模式 |
| [standards/01-files.md](standards/01-files.md) | 目录结构、新文件放哪、命名、生命周期、清理口径、文档目录、图标、检查清单 |
| [standards/02-docs.md](standards/02-docs.md) | 文档分层、front matter、ID、写作规则、单一事实源矩阵、更新责任、ADR 模板、校验 |

### 决策记录

| 文件 | 内容 |
|---|---|
| [decisions/README.md](decisions/README.md) | ADR 索引与模板 |
| [ADR-0001](decisions/ADR-0001-local-single-user.md) | 本机单用户 + loopback 同源 |
| [ADR-0002](decisions/ADR-0002-auth-context.md) | 认证上下文与缓存隔离 |
| [ADR-0003](decisions/ADR-0003-durable-first.md) | 任务创建 durable-first |
| [ADR-0004](decisions/ADR-0004-manifest-artifacts.md) | manifest 产物事实源 |
| [ADR-0005](decisions/ADR-0005-dash-proxy.md) | 自建 DASH 代理 |
| [ADR-0006](decisions/ADR-0006-dual-allowlist.md) | 输入/回源双白名单 |
| [ADR-0007](decisions/ADR-0007-token-sliding-ttl.md) | token 滑动续期 + 403 重签 |
| [ADR-0008](decisions/ADR-0008-single-queue-gate.md) | 单队列 + 固定 worker + gate |
| [ADR-0009](decisions/ADR-0009-no-build-esm.md) | 零构建 ES modules |
| [ADR-0010](decisions/ADR-0010-quality-single-source.md) | 订阅档位单一来源 |
| [ADR-0011](decisions/ADR-0011-packaging-privacy.md) | 打包隐私三道闸 |
| [ADR-0012](decisions/ADR-0012-auto-refresh-cursor.md) | 追更复合游标 |
| [ADR-0013](decisions/ADR-0013-update-check-github.md) | 检查更新走 GitHub，不经 B 站的 governor |
| [ADR-0014](decisions/ADR-0014-server-mode.md) | 服务器模式：显式环境变量开启的远程访问（Docker/NAS） |

### 存量文档（保持原位，职责已登记）

| 文件 | 角色 | 与本文档集的关系 |
|---|---|---|
| [REQUIREMENTS.md](REQUIREMENTS.md) | 实现约束 R1–R26 | 架构文档引用它；本集不再重复 |
| [BACKLOG.md](BACKLOG.md) | 产品待办 + 历史批次 | 路线文档只保留主题，细节看它 |
| [COMPLIANCE.md](COMPLIANCE.md) | 合规与平台条款 | 产品边界引用它 |
| [agent-notes.md](agent-notes.md) | 踩坑知识库（S1–S7） | 改相关模块前**必读**；架构文档引用它 |

## 单一事实源速查

| 想知道 | 看 |
|---|---|
| 功能做了没有 / 验收标准 | [需求全集](product/01-requirements.md) |
| 实现必须遵守的硬约束 | `docs/REQUIREMENTS.md` |
| 这个数字上限是多少 | `docs/architecture/06-runtime-limits.md` + 代码常量 |
| API 字段/错误码 | [API 参考](architecture/04-api.md) |
| 数据文件长什么样 | [数据模型](architecture/03-data-and-state.md) |
| 文件该放哪 | [文件规范](standards/01-files.md) |
| 为什么这样设计 | [ADR](decisions/README.md) |
| 改这个要跑哪些测试 | [Agent 作业手册](AGENT-PLAYBOOK.md) §3 |
| 最近改了什么 | `CHANGELOG.md` |

## 文档维护

- 新增文档：按域放，`NN-topic.md`，加 front matter，在本文件地图加一行。
- 修改结论：同步更新所有引用它的地方；不要留两份真相。
- 发版：更新 `applies_to` 与 `verified`（日期 @ commit）。
- 详细规则见 [文档规范](standards/02-docs.md)。

## 版本

当前文档对应应用 **2.15.0 + 未发布改动**（服务器模式等，见 CHANGELOG；2026-12-07 复盘批次已追平）。代码优先：文档与代码冲突时，以代码为准，并提 issue/改动记录修正文档。
