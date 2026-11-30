"""前端契约断言的共享 helper(TECH-16:2026-12-01)。

从 `tests/test_app.py` 拆出来的「读前端产物」那组工具:模板拼接串、
JS/CSS 目录、函数体截取、媒体查询判定、对比度计算。

为什么单独成文件而不是放进 conftest.py:
- conftest.py 是**全局隔离**层(沙盒、任务史、页面缓存、治理器间隔)。
  这里是**前端断言的词汇表**,和隔离无关,混进去会让 conftest 变成
  什么都管的一锅粥。
- 这些 helper 是纯函数(读文件 → 返回字符串/布尔/数值),既不是 fixture
  也不是插件钩子;放 conftest 里 pytest 也不会自动暴露,得再包一层
  fixture 转发,纯属多绕一层。

三个文件共用同一份实现,避免「同一个函数抄三遍、改一处忘两处」:
- `tests/test_frontend.py` —— 前端契约断言(从 test_app.py 迁出)
- `tests/test_app.py` —— 路由/后端断言(仍要用其中的前端 helper)
- `tests/test_player.py` / `tests/test_upstream_calls.py` —— 各自的
  `_js_func_body` 本来就是同一份实现的复制,统一从这里取

注意:`_js_func_body` 的失败文案原本按文件写死("lib.js 里找不到函数" /
"player.js 里找不到函数")。这里改成**按实际查找的文件名**报,信息量更大
且不再与调用方脱节;**断言的判定逻辑一字未改**。
"""
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 模板与静态资源
# ---------------------------------------------------------------------------

def tpl():
    """前端整体包:结构(index.html) + 样式 + 全部脚本模块拼接。

    2026-08-19 前端三分离;2026-08-23 起 app.js 进一步拆成 ES modules
    (公共框架 lib.js + pages/ 页控制器)。既有断言语义不变——仍是
    「整个前端」。not in 断言同样覆盖全部文件,语义更严格(哪里都不该出现)。"""
    import app as app_module
    with app_module.app.test_request_context():
        from flask import render_template
        template_html = render_template("index.html")
    parts = [BASE / "static" / "css" / "main.css",
             *sorted((BASE / "static" / "js").rglob("*.js"))]
    return template_html + "\n" + "\n".join(p.read_text(encoding="utf-8") for p in parts)


def js_dir() -> Path:
    """static/js 目录。"""
    return BASE / "static" / "js"


def css_path() -> Path:
    """main.css 路径。"""
    return BASE / "static" / "css" / "main.css"


def in_media_block(css_text: str, needle: str) -> bool:
    """判断某段 CSS 是否落在 @media 块内部(按花括号配对扫描)。

    不能用「第一个 @media 出现的位置」来判断:页面里任何一处窄屏媒体查询
    都会让后面无关的顶层规则被误判成「在断点内」(2026-11-22 顶栏新增窄屏
    媒体查询后暴露)。
    """
    stack = []
    i = 0
    n = len(css_text)
    while i < n:
        if css_text.startswith("@media", i):
            brace = css_text.find("{", i)
            if brace == -1:
                return False
            stack.append("media")
            i = brace + 1
            continue
        ch = css_text[i]
        if ch == "{":
            stack.append("other")
        elif ch == "}":
            if stack:
                stack.pop()
        elif css_text.startswith(needle, i):
            return "media" in stack
        i += 1
    return False


def strip_block_comments(src: str) -> str:
    """去掉 /* */ 块注释:注释里的示例代码不是真实引用(app.js 的桥说明里
    就有 onclick="xxx()" 这种占位)。"""
    return re.sub(r"/\*.*?\*/", "", src, flags=re.S)


def window_bridge():
    """解析 app.js 的 window 桥,返回 [(全局名, 模块别名, 成员名)]。"""
    app_js = (js_dir() / "app.js").read_text(encoding="utf-8")
    # `name: mod.member,` 或简写 `mod.member,`
    entries = re.findall(r"^\s*(?:(\w+):\s*)?(\w+)\.(\w+),\s*$", app_js, re.M)
    return [(alias or member, mod, member) for alias, mod, member in entries]


def module_files():
    """app.js 的 `import * as X from './y.js'` → {别名: 文件路径}。"""
    app_js = (js_dir() / "app.js").read_text(encoding="utf-8")
    return {alias: js_dir() / rel for alias, rel
            in re.findall(r"import \* as (\w+) from '\./([\w/.]+)'", app_js)}


# ---------------------------------------------------------------------------
# JS 源码切片
# ---------------------------------------------------------------------------

def js_func_body(src: str, name: str, *, where: str = "lib.js") -> str:
    """截出 JS 源码里 `function <name>(...) { ... }` 的函数体(含花括号)。

    整包子串断言看不出「谁在调用」——同一个字符串出现在别处不代表目标
    函数真的用它。这里按花括号配平把断言收窄到具体函数。
    目标函数体内的模板串只含配平的 `${...}`,计数法足够。

    `where` 只影响失败文案(哪份源码里找不到),判定逻辑不变。默认值
    沿用拆文件前的原样("lib.js 里找不到函数")——那是被三处复制的实现,
    文案本身没有信息量,但改它会让失败输出与历史不一致。
    """
    i = src.find(f"function {name}(")
    assert i >= 0, f"{where} 里找不到函数 {name}"
    params_start = src.index("(", i)
    paren_depth = 0
    signature_end = -1
    for j in range(params_start, len(src)):
        if src[j] == "(":
            paren_depth += 1
        elif src[j] == ")":
            paren_depth -= 1
            if paren_depth == 0:
                signature_end = j + 1
                break
    assert signature_end > params_start, f"函数 {name} 参数括号不配平"
    start = src.index("{", signature_end)
    depth = 0
    for j in range(start, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start:j + 1]
    raise AssertionError(f"函数 {name} 花括号不配平")


def js_listener_body(src: str, marker: str) -> str:
    """截出 document.addEventListener('click', ...) 这类匿名处理器的源码片段。

    封面点选切换勾选是委托到 document 上的匿名箭头函数,没有函数名,
    `js_func_body` 用不上;按标志串定位到该处理器闭合的 `});` 即可。"""
    i = src.find(marker)
    assert i >= 0, f"源码里找不到标志串 {marker}"
    end = src.find("});", i)
    assert end > i, f"标志串 {marker} 之后找不到处理器闭合"
    return src[i:end]


# ---------------------------------------------------------------------------
# 对比度
# ---------------------------------------------------------------------------

def css_rgb(block, token):
    """读取 CSS 块里的六位色值,供真实对比度断言使用。"""
    value = re.search(re.escape(token) + r":(#[0-9a-fA-F]{6})", block).group(1)
    return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))


def css_contrast(block, foreground, background):
    def luminance(color):
        linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
                  for v in color]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    text_l = luminance(css_rgb(block, foreground))
    bg_l = luminance(css_rgb(block, background))
    return (max(text_l, bg_l) + 0.05) / (min(text_l, bg_l) + 0.05)
