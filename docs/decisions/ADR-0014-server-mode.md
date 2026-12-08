---
doc: decisions/ADR-0014-server-mode
title: 服务器模式：显式环境变量开启的远程访问（Docker/NAS）
status: accepted
date: 2026-12
deciders: 技术
---

# ADR-0014：服务器模式（Docker/NAS 远程访问）

## 背景

ADR-0001 把产品定位锁在「本机单用户 + loopback」，当时把「监听 0.0.0.0 + 密码」列为备选并否决。但 Docker/NAS 部署（飞牛等家用 NAS）需要容器内进程监听非回环地址，局域网设备经端口映射访问——这是 ADR-0001 写下时不存在的新部署形态。桌面安装包用户（主形态）不应受任何影响。

## 决策

1. 桌面默认行为不变：仍监听 `127.0.0.1`，白名单为空，无口令，守卫判定与 ADR-0001 完全一致。
2. 服务器模式只经**显式环境变量**开启，三个条件缺一不可：
   - `BD_HOST`：非回环监听地址（容器内 `0.0.0.0`）；
   - `BD_ACCESS_TOKEN`：远程访问口令，仅允许可打印 ASCII 字符（HTTP 头按 latin-1 传输）。设置后所有请求须持 `Authorization: Bearer` 头或 `bd_access` cookie；`GET /` 可用 `?token=` 一次性换取 HttpOnly cookie（SameSite=Lax），其余路径不收查询串口令；
   - `BD_TRUSTED_HOSTS`：允许出现在 Host/Origin/Referer 里的主机名/IP 显式白名单（逗号分隔，解析期归一化）。回环三名永远放行；**不支持通配符**。
3. 启动硬校验：`BD_HOST` 非回环而口令或白名单缺失时 `validate_server_mode()` 拒绝启动（SystemExit，提示缺什么）。
4. 守卫结构不变：仍是 Host 白名单判定 → Sec-Fetch-Site → Origin/Referer 同源 → 口令门，全部在 `before_request` 内；新路由自动继承。
5. 部署资产：仓库提供 Dockerfile、.dockerignore、docker-compose.yml 示例（数据卷 /data、下载卷 /downloads，`BD_DOWNLOAD_DIR` 覆盖默认下载目录）。
6. 反代信任显式开：`BD_TRUST_PROXY=1` 才给 WSGI 应用套 ProxyFix，且只允许与非回环监听同时出现（与回环监听同时设置直接拒绝启动）。只信任 `X-Forwarded-Proto` / `X-Forwarded-Host`（`x_proto=1`、`x_host=1`），显式 `x_for=0`——不信任转发链里的 `X-Forwarded-For`（werkzeug 默认 `x_for=1`，不显式置零就等于把客户端可伪造的头当真实来源）。经 HTTPS 代理换取的口令 cookie 带 `Secure`。
7. Docker 首启权限：镜像按白名单 COPY（`*.py`、`templates/`、`static/`、`VERSION`、`docker-entrypoint.sh`）+ `.dockerignore` 兜底；入口脚本以 root 只 chown 两个挂载根目录（不递归）后用 `setpriv` 降权到 uid/gid 1000（`HOME=/home/bd`），非 root 环境直接 `exec`；本机无 docker，真实构建由 CI 的 `docker-smoke` job 验证，仓库侧以 `tests/test_docker_assets.py` 静态契约兜底。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| 信任网段自动放行（如整个 /24） | 免配置 | 攻击面随网段扩大，白名单形同虚设 | 与 ADR-0001 的显式边界哲学冲突 |
| HTTP Basic Auth | 标准简单 | 浏览器弹原生框、退出困难、SSE/媒体流体验差 | cookie + Bearer 更贴合既有前端与流媒体 |
| 反向代理层做认证 | 应用零改动 | 用户要多装组件、配置分散 | 应用内置口令最简单且不依赖部署拓扑 |
| 通配符子域白名单 | 灵活 | DNS rebinding 防护被削弱 | 白名单必须逐项显式 |

## 后果

**正面**

- 桌面形态与安全模型零变化（测试 `tests/test_server_mode.py` 同时锁两边）。
- NAS/Docker 成为受支持的一等部署形态；启动校验拒绝「裸奔上局域网」的配置。
- 守卫仍是单点：口令门只是 `before_request` 里的一段，不产生第二套路由机制。

**负面/代价**

- 家庭局域网内明文 HTTP 传输口令 cookie——内网威胁模型可接受，公网暴露必须加反向代理 TLS。
- 口令是静态环境变量，无失败锁定/限速；换口令需重启容器。
- cookie 值即口令本体（HttpOnly 缓解脚本读取），不是哈希——单用户工具可接受。
- 反代信任不认 `X-Forwarded-For`：开 `BD_TRUST_PROXY` 后日志里的客户端地址是代理地址；要真实来源 IP 需在代理侧记录并自行核对。

**不变量**：INV-SEC-01（修订：桌面默认回环不变；非回环监听必须同时满足 ADR-0014 三条件，由启动校验强制）、INV-SEC-02（不变）、INV-SEC-05（新增：服务器模式必须同时设置 `BD_ACCESS_TOKEN` 与 `BD_TRUSTED_HOSTS`，缺一拒绝启动）。

## 证据

- `config.py`：`_parse_bind_host`、`_parse_trusted_hosts`、`TRUST_PROXY`、`validate_server_mode`（含口令可打印 ASCII 校验、`BD_TRUST_PROXY` × 回环互斥）。
- `app.py`：`_allowed_authority`、`_host_allowed`、`_supplied_access_token`、`local_request_guard` 口令门、`trusted_proxy_wsgi`（ProxyFix 显式 `x_for=0, x_proto=1, x_host=1`）。
- 测试：`tests/test_server_mode.py`（解析/校验/Host 白名单/口令流/反代信任/Secure cookie，28 条）与 `tests/test_docker_assets.py`（Docker 资产静态契约，14 条）。
- 部署：`Dockerfile`（白名单 COPY）、`docker-entrypoint.sh`（root chown 挂载根 → setpriv 降权）、`.dockerignore`、`docker-compose.yml`。
