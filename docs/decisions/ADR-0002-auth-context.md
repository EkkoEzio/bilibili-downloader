---
doc: decisions/ADR-0002-auth-context
title: 认证上下文 incarnation/generation 与缓存隔离
status: accepted
date: 2026-11
deciders: 技术
---

# ADR-0002：认证上下文 incarnation/generation 与缓存隔离

## 背景

应用支持三种登录来源（扫码 / Edge / cookies.txt），且用户会切换账号。早期缓存只按「有没有登录」区分，导致：

- A 账号的列表/搜索结果被 B 账号看到；
- 旧生命期的页面缓存被新登录复用；
- 慢请求返回时账号已切换，旧数据落到新账号视图。

仅靠「登录/未登录」一个布尔值无法表达「同一个人、不同凭据生命期」与「同一生命期、切换了来源/账号」。

## 决策

引入五元组认证上下文：

```
{source, fingerprint, incarnation, generation, authenticated}
```

- `fingerprint`：账号 mid 或来源的 SHA-256（非敏感，可落盘）。
- `incarnation`：一次凭据生命期的随机 32 hex。状态缺失/损坏/凭据不可恢复 → 换新。
- `generation`：同一生命期内，来源或账号每变化一次 +1。
- 所有内存/磁盘缓存键 = `fingerprint + incarnation + generation`。
- 提交用 CAS：`commit_if_current(ctx, fn)`；响应返回前校验 `is_auth_context_current`，变了抛 `AuthContextChangedError` → 409。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 只用账号 mid 做键 | 简单 | 切来源/换 Cookie 后仍复用旧缓存 | 无法表达生命期 |
| 只用时间戳 | 无需设计 | 无法判定「同一份凭据」 | 不可靠 |
| 每次登录清空所有缓存 | 简单 | 切换回来要全量重拉；误删 | 体验差 |
| 数据库事务 | 强一致 | 引入数据库、迁移成本 | 本地单文件应用不值得 |

## 后果

**正面**

- 账号/来源切换不串缓存。
- 旧代慢响应不会覆盖新账号视图。
- v1 状态迁移会分配新 incarnation，天然不认领旧缓存。

**负面/代价**

- 同一账号切走再切回也会产生新 generation，缓存需重新拉。
- 多了一层 CAS 校验，代码复杂度上升。
- 30 天清理策略会留下一些不会再被读的旧代缓存。

**不变量**：INV-AUTH-01…05、INV-CACHE-01…04。

## 证据

- `bilibili_auth.py`：`_make_context`、`commit_if_current`、`get_auth_snapshot`、`_normalize_stored_context`。
- `pagecache.py`：路径与 CAS 发布。
- `bilibili_api.py`：`_context_key`、`_commit_data_cache`。
- 测试：`tests/test_auth.py`。
- 事故复盘：`docs/agent-notes.md`（换账号串缓存）。
