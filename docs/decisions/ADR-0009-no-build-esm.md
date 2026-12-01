---
doc: decisions/ADR-0009-no-build-esm
title: 零构建 ES modules + 内联事件桥
status: accepted
date: 2026-08
deciders: 技术
---

# ADR-0009：零构建 ES modules + 内联事件桥

## 背景

项目早期是单文件脚本 + 大量 `onclick="foo()"`。拆模块时有两个选择：

- 引入打包器（Vite/esbuild）：模块化干净，但多一套构建链、产物、缓存与调试映射；
- 浏览器原生 ES modules：零构建，改完刷新即生效，但内联 `onclick` 拿不到模块作用域。

另外，静态资源用 `?v=` 做版本号（no-cache 之前的习惯），导致同一模块被两个 specifier 加载。

## 决策

1. **不引入构建工具**。`index.html` 一个入口 `app.js`，其余原生 `import`。
2. **import 路径永不带 `?v=`**。两个 specifier = 两个模块实例 = document 级监听器注册两遍。
3. `app.js` 用 `Object.assign(window, {...})` 建**内联事件桥**，只为兼容 `index.html` 与旧动态 HTML 里的 `onclick`。
4. 新代码模块之间一律 `import`，**不得再往 window 挂东西**。
5. 静态资源用 `Cache-Control: no-cache` + ETag，不需要版本号；只有入口 `app.js?v=` 与 `main.css?v=` 保留（单次加载，不冲突）。

## 备选方案

| 方案 | 优点 | 缺点 | 没选的原因 |
|---|---|---|---|
| Vite/esbuild | 模块/压缩/HMR | 构建链、产物、CI、调试复杂度 | 个人工具不值得 |
| 继续单文件 | 简单 | 无法维护 | 已到瓶颈 |
| Web Components | 封装好 | 改造成本大、与现有 CSS 体系冲突 | 收益低 |
| 全量事件委托替代 onclick | 干净 | 要改所有模板，风险高 | 渐进式：桥 + 新代码 import |

## 后果

**正面**

- 改 JS 刷新即生效，无构建等待。
- 调试直接看源文件。
- 依赖为零，打包体积小。

**负面/代价**

- 内联 `onclick` 与模块作用域的桥需要维护；新增内联函数必须同时挂桥。
- 没有 tree-shaking/压缩。
- 曾经的 `?v=` 双实例 bug 需要靠纪律 + 测试防止复发。
- 浏览器必须是现代版本（ES modules）。

**不变量**：前端铁律（[工程规范](../standards/00-engineering.md) §3.3）。

## 证据

- `app.js` 顶部注释（桥只用于兼容）。
- `static/js` 已零 `?v=`；入口两处保留（契约测试锁定）。
- 事故复盘：`docs/agent-notes.md`（播放/暂停互相抵消、双 POST、双搜索）。
- 测试：`tests/test_app.py` 的 `app.js?v=`/`main.css?v=` 断言。
