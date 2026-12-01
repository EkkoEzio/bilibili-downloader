---
doc: decisions/ADR-0006-dual-allowlist
title: 输入闸门与回源闸门分离
status: accepted
date: 2026-11
deciders: 技术
---

# ADR-0006：输入闸门与回源闸门分离

## 背景

在线播放有两次「URL 可信吗」的判断：

1. **用户提交的 URL**：`/api/online/qualities?url=...`，来自前端/用户，可能是任意站点。
2. **上游下发的直链**：B 站 playurl 返回的 CDN/PCDN 地址，会随供应商变化。

早期两者共用一份「B 站域名」清单。表面合理，实际有两个问题：

- **SSRF 面随可用性扩大**：每补一个 CDN 域，就等于允许用户提交该域的 URL 给 yt-dlp generic 提取器解析。
- **漏一个域就整段崩**：2026-11-28 实测，B 站新增 PCDN 域 `mountaintoys.cn` 未进清单 → 直链注册抛错 → 直连路径异常被吞 → 回落 yt-dlp 又撞同一堵墙 → 整次解析 500，该视频 100% 播不了。

## 决策

拆成两份独立后缀清单：

```python
_INPUT_HOST_SUFFIXES  = ("bilibili.com",)                    # 用户能喂进来的
_STREAM_HOST_SUFFIXES = ("bilibili.com", "bilivideo.com", "bilivideo.cn",
                         "akamaized.net", "szbdyd.com", "mountaintoys.cn")
```

- 匹配用 `urlparse().hostname` 精确/子域，不用子串。
- 单轨被拒：跳过该轨、记录主机名，其余轨照常。
- 全部视频轨被拒：抛 `StreamHostNotAllowedError`；`resolve` 会再试一次 yt-dlp（两条路径可能落到不同 CDN 族），仍被拒才回 502。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 共用一份清单 | 少维护 | SSRF 面随 CDN 扩大；漏域全崩 | 事故已证明不可接受 |
| 只允许 bilibili.com | 最安全 | PCDN/海外回源全播不了 | 不可用 |
| 允许任意 https | 兼容性最好 | 通用 SSRF/代理 | 绝对不允许 |
| 运行时从上游动态学习域名 | 自动跟进 | 被上游投毒即失守 | 白名单必须人工确认 |

## 后果

**正面**

- 补 CDN 域不再扩大用户输入面。
- 单域漏配只损失一条轨，不是整次解析失败。
- 日志直接给出被拒主机名，下一次换域能主动发现。

**负面/代价**

- 两份清单要分别维护；新增 CDN 域必须记得只加回源那份。
- 仍需人工跟进 B 站供应商变更（空窗期存在）。

**不变量**：INV-SEC-04/05/06、INV-PLAY-02。

## 证据

- `online.py`：`_INPUT_HOST_SUFFIXES`、`_STREAM_HOST_SUFFIXES`、`_host_allowed`、`_register_track`。
- 事故记录：`docs/agent-notes.md`（2026-11-28，实测 4 次 500）。
- 测试：`tests/test_app.py` 的输入白名单负例（`https://evil.com/?x=bilibili.com`）。
