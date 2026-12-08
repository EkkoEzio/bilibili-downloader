---
doc: decisions/README
title: 架构决策记录（ADR）索引
status: current
applies_to: 2.15.0
verified: 2026-12-01 @ 2f1aa85
update_when: 新增 ADR、决策被取代
---

# 架构决策记录（ADR）

> 记录**不可逆或高代价**的选择：当时有哪些备选、为什么选这个、代价是什么、什么条件下重评。
> 不要把「实现细节」写成 ADR——那属于模块手册。

## 索引

| ADR | 决策 | 状态 | 影响面 |
|---|---|---|---|
| [ADR-0001](ADR-0001-local-single-user.md) | 本机单用户 + loopback 同源边界 | accepted | 全局安全模型 |
| [ADR-0002](ADR-0002-auth-context.md) | 认证上下文 incarnation/generation 与缓存隔离 | accepted | 登录、缓存、并发 |
| [ADR-0003](ADR-0003-durable-first.md) | 任务创建 durable-first（先写盘再可见） | accepted | 任务模型、可靠性 |
| [ADR-0004](ADR-0004-manifest-artifacts.md) | manifest 作为产物事实源 + 安全删除 | accepted | 文件操作、删除 |
| [ADR-0005](ADR-0005-dash-proxy.md) | 自建 DASH 代理替代 iframe 播放 | accepted | 播放体验 |
| [ADR-0006](ADR-0006-dual-allowlist.md) | 输入闸门与回源闸门分离 | accepted | SSRF、CDN 兼容 |
| [ADR-0007](ADR-0007-token-sliding-ttl.md) | 播放 token 滑动续期 + 403 重签 | accepted | 播放稳定性 |
| [ADR-0008](ADR-0008-single-queue-gate.md) | 单队列 + 固定 worker + 运行时 gate | accepted | 并发、容量 |
| [ADR-0009](ADR-0009-no-build-esm.md) | 零构建 ES modules + 内联事件桥 | accepted | 前端架构 |
| [ADR-0010](ADR-0010-quality-single-source.md) | 订阅档位单一来源（前端 ↔ 后端） | accepted | UI/后端一致性 |
| [ADR-0011](ADR-0011-packaging-privacy.md) | 打包白名单 + 暂存编译 + 产物扫描 | accepted | 分发、隐私 |
| [ADR-0012](ADR-0012-auto-refresh-cursor.md) | 追更复合游标 + 续扫 + 原子预约 | accepted | 追更正确性 |
| [ADR-0013](ADR-0013-update-check-github.md) | 检查更新只查 GitHub 匿名 API，不经 governor | accepted | 诊断、更新 |
| [ADR-0014](ADR-0014-server-mode.md) | 服务器模式：显式环境变量开启的远程访问（Docker/NAS） | accepted | 部署、安全边界 |

## 状态说明

- `proposed`：提议中，未实施。
- `accepted`：已实施，约束当前代码。
- `superseded`：被新 ADR 取代（保留原文，顶部注明）。

## 新增 ADR

1. 复制 `docs/standards/02-docs.md` §7 模板。
2. 序号取当前最大 +1，四位补零。
3. 写清备选方案与**没选的理由**；只写「我们选 A」没有价值。
4. 在本表加一行。
5. 在相关模块文档的「为什么」处链接。
