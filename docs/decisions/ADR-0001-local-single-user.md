---
doc: decisions/ADR-0001-local-single-user
title: 本机单用户 + loopback 同源边界
status: accepted
date: 2026-08
deciders: 技术
---

# ADR-0001：本机单用户 + loopback 同源边界

## 背景

这是一个要在用户自己电脑上保存视频的工具。最直接的实现是起一个本地 Web 服务，浏览器访问。问题：

- 浏览器里的**任意网页**都能向 `http://127.0.0.1:5050` 发请求；如果没有防护，恶意页面可以调用下载/删除/登录接口。
- 如果用域名访问，存在 **DNS rebinding**：攻击者域名解析到 127.0.0.1，Host 仍是攻击者域名。
- 如果监听 `0.0.0.0`，同一局域网的其他机器也能访问，攻击面从「本机」扩大到「整个网络」。

同时，产品定位是**个人存档工具**，不需要多用户、不需要远程访问。

## 决策

1. 只监听 `127.0.0.1`。
2. `before_request` 强制：
   - Host 必须是 `localhost` / `127.0.0.1` / `[::1]`（可带端口）；
   - `Sec-Fetch-Site` 只能是 `same-origin` / `none`；
   - 有 `Origin` / `Referer` 时必须同源。
3. 三类来源头都缺失时放行（兼容 curl / test_client / 本机脚本）。
4. 不做账号体系、不做 CSRF token（同源 + loopback 已覆盖浏览器跨站场景）。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 监听 0.0.0.0 + 密码 | 可远程 | 需要 TLS、认证、限速、审计 | 与「本机单用户」模型冲突；扩大攻击面 |
| 每个请求带启动时生成的 token | 更强 | 前端要注入、脚本要带、复杂度上升 | 同源守卫已挡住浏览器跨站；本机进程本就可信 |
| Unix socket | 不暴露端口 | 浏览器不能直接访问 | 需要反向代理，复杂 |
| Electron/Tauri 壳 | 无 HTTP 面 | 体积大、跨平台成本高 | pywebview 已够用 |

## 后果

**正面**

- 恶意网页无法跨站调用有副作用的 API。
- DNS rebinding 被 Host 检查挡住。
- 无需维护会话/密码体系。

**负面/代价**

- 同机任意进程都能调用 API（本机用户被视为可信）。
- 不能用手机/另一台电脑访问。
- 三类头都缺失时放行，意味着 curl 可绕过——这是自觉取舍。

**不变量**：INV-SEC-01（不得改监听地址）、INV-SEC-02（新路由继承守卫）。

## 证据

- `app.py`：`local_request_guard`、`_loopback_authority`、`_origin_key`。
- 测试：`tests/test_app.py` 的本机/跨站/Origin 断言。
- 文档：[安全与隐私](../architecture/07-security-privacy.md) §2。
