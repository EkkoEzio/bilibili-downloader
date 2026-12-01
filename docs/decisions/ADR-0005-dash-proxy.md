---
doc: decisions/ADR-0005-dash-proxy
title: 自建 DASH 代理替代 iframe 播放
status: accepted
date: 2026-08
deciders: 产品/技术
---

# ADR-0005：自建 DASH 代理替代 iframe

## 背景

最省事的在线播放方案是嵌 B 站 iframe。实测不可接受：

- iframe 是第三方环境，浏览器默认拦截跨站 Cookie，B 站认不出登录态；
- 结果档位被压到 360P/480P，登录了也白搭；
- 进度条、倍速、清晰度都由对方控制，应用拿不到；
- 无法与本地播放共用一套 UI。

## 决策

后端用**应用已登录的 Cookie** 解析 DASH 直链，前端自己播：

1. `/api/online/qualities`：解析 view + playurl（失败回落 yt-dlp），逐轨注册内存 token。
2. 前端拿 token，不拿 CDN 地址；`<video>` + `<audio>` 双轨同步。
3. `/online/stream/<token>`：按 Range 转发，固定补 Referer/UA。
4. token 有 TTL；解析结果缓存 10 分钟（只缓存成功）。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| iframe | 零开发 | 无登录态、无控制、清晰度低 | 体验不可接受 |
| 前端直接请求 CDN | 少一跳 | 暴露直链、CORS/Referer 限制、无法补头 | 不可行且不安全 |
| 后端完整代理整个播放器 | 统一 | 需实现播放器/字幕/弹幕 | 过重 |
| 只提供「在 B 站打开」 | 简单 | 不满足离线/统一体验 | 不是产品目标 |

## 后果

**正面**

- 登录态生效，档位齐全（实测 2160P/1080P60/1080P/720P/480P/360P）。
- 与本地播放共用一个弹层、一套控制条。
- 可做音画同步、倍速、续播、断流恢复。

**负面/代价**

- 要自己处理双轨同步（DASH 音视频分离）。
- CDN 直链与签发出口绑定，换网络会 403（见 ADR-0007）。
- 多一个转发跳，占用服务器带宽/连接。
- 浏览器不支持的封装（mkv）仍需系统播放器。

**不变量**：INV-PLAY-01…05、INV-SEC-06。

## 证据

- `online.py` 模块 docstring（为什么不用 iframe）。
- `static/js/player.js`：`syncAudioToVideo`、`recoverOnlineStream`。
- 测试：`tests/test_app.py` 的在线播放契约（含 iframe 禁用断言）。
- README「播放」节。
