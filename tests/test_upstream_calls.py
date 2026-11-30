"""TECH-14 上游调用清单与预解析打点(2026-12-01)。

覆盖三件事:

1. **清单文档的完整性**——`docs/architecture/10-upstream-calls.md` 必须存在、
   front matter 完整、列出的调用点数与代码里真实的上游调用点数量对得上
   (防文档漂移:代码里多一个调用点而清单没登记,测试即红)。
2. **前端打点**——预热 / 悬停 / 点击 / 恢复四条路径必须带 `reason` 参数,
   且取值只在白名单内(白名单外的词一律不发:它会原样进访问日志)。
3. **不含敏感信息**——清单文档里不出现账号指纹、UP 标识、凭据字样。

文件所有权:`tests/test_app.py` 是单写者文件(其它工作包也在改),所以本包
的断言写在这里,不去碰 test_app.py。
"""
import ast
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DOC = BASE / "docs" / "architecture" / "10-upstream-calls.md"
PLAYER_JS = BASE / "static" / "js" / "player.js"

# 前端 reason 的白名单:固定词表,不含任何凭据/标题/ID。
ALLOWED_REASONS = ("hover", "warm", "play", "recover")


# ---------- 工具 ----------

def _doc_text() -> str:
    assert DOC.exists(), f"上游调用清单文档不存在:{DOC}"
    return DOC.read_text(encoding="utf-8")


def _player_js() -> str:
    return PLAYER_JS.read_text(encoding="utf-8")


def _dotted(node) -> str:
    """把 ast.Call.func 还原成点号表达式名(governor.call / _get / ...)。"""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _call_sites(filename: str, names: set) -> list:
    """用 AST 数出文件里对给定函数名的调用点(不含函数定义本身)。"""
    path = BASE / filename
    tree = ast.parse(path.read_text(encoding="utf-8"))
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _dotted(node.func) in names:
            sites.append((filename, node.lineno, _dotted(node.func)))
    return sites


def _upstream_call_sites() -> list:
    """全仓「真正发出一次上游请求」的调用点。口径见清单文档 §1。"""
    return (
        _call_sites("bilibili_api.py", {"_get", "_paged_get", "governor.call"})
        + _call_sites("bilibili_auth.py", {"governed_get"})
        + _call_sites("extras.py", {"governed_get"})
        + _call_sites("online.py", {"getter"})
        + _call_sites("update_check.py", {"requests.get"})
    )


def _js_func_body(src: str, name: str) -> str:
    """截出 JS 源码里 `function <name>(...) { ... }` 的函数体(含花括号)。"""
    i = src.find(f"function {name}(")
    assert i >= 0, f"player.js 里找不到函数 {name}"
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


# ---------- 1. 清单文档的完整性 ----------

def test_upstream_calls_doc_exists_with_complete_front_matter():
    """清单文档必须存在,且 front matter 六个字段齐全、doc 与路径一致。"""
    text = _doc_text()
    assert text.startswith("---\n"), "文档必须以 YAML front matter 开头"
    _, front_matter, _body = text.split("---", 2)
    for field in ("doc:", "title:", "status:", "applies_to:", "verified:",
                  "update_when:"):
        assert field in front_matter, f"front matter 缺字段 {field}"
    assert "doc: architecture/10-upstream-calls" in front_matter, \
        "doc 字段必须等于相对 docs/ 的路径(无 .md)"
    assert "status: current" in front_matter, \
        "新文档状态是 current"


def test_upstream_calls_doc_lists_every_call_site_count():
    """清单列出的调用点数必须与代码里真实的调用点数一致(防文档漂移)。"""
    text = _doc_text()
    sites = _upstream_call_sites()
    assert sites, "没解析到任何上游调用点"

    # 文档用 "UC-NN" 编号登记调用点:编号数必须等于代码里的调用点数。
    uc_ids = set(re.findall(r"\bUC-(\d{2})\b", text))
    assert uc_ids, "清单里没有 UC-NN 编号的调用点条目"
    assert len(uc_ids) == len(sites), (
        "清单登记的调用点数与代码不一致:文档 {doc} 个,代码 {code} 个。"
        "代码新增了上游调用就要在清单里补一行(口径见文档 §1)".format(
            doc=len(uc_ids), code=len(sites)))

    # 编号必须连续(1..N),不留空洞也不重叠
    numbers = sorted(int(n) for n in uc_ids)
    assert numbers == list(range(1, len(numbers) + 1)), \
        f"UC 编号必须从 01 起连续,实际 {numbers}"


def test_upstream_calls_doc_lists_every_endpoint():
    """清单必须登记代码里出现的每一个上游端点(一个都不能漏)。"""
    text = _doc_text()
    pattern = re.compile(r"https://(?:api|passport)\.bilibili\.com/"
                         r"[A-Za-z0-9/_.\-]+")
    code_endpoints = set()
    for filename in ("bilibili_api.py", "bilibili_auth.py", "extras.py"):
        source = (BASE / filename).read_text(encoding="utf-8")
        code_endpoints.update(pattern.findall(source))
    assert code_endpoints, "代码里没解析到任何 B 站端点"
    doc_endpoints = set(pattern.findall(text))
    missing = sorted(code_endpoints - doc_endpoints)
    assert not missing, "清单漏了这些端点:" + ", ".join(missing)


def test_upstream_calls_doc_lists_non_bilibili_upstream():
    """非 B 站的上游(如检查更新)也必须登记,且写明为何不经 governor。"""
    text = _doc_text()
    if not (BASE / "update_check.py").exists():
        return
    assert "api.github.com" in text, \
        "清单漏了 GitHub 这个非 B 站出站目标"
    assert "update_check" in text, \
        "清单要写明 GitHub 调用点所在模块"
    # 不经 governor 的调用点必须写明理由,不能只标「不经 governor」
    assert "刻意不经 governor" in text or "为什么" in text, \
        "不经 governor 的调用点必须给理由"


def test_upstream_calls_doc_has_accounting_checklist():
    """必须有一节「新增调用前的算账清单」,且是能照着回答的问题清单。"""
    text = _doc_text()
    assert "新增调用前的算账清单" in text, "缺「新增调用前的算账清单」小节"
    section = text.split("新增调用前的算账清单", 1)[1]
    # 七问:调用量、风控分类、缓存、失败姿态都要有落点
    for keyword in ("调用量", "风控", "缓存", "失败"):
        assert keyword in section, f"算账清单里没覆盖「{keyword}」"
    # 每一问都要给出不合格的反例(否则只是口号,不是检查表)
    assert section.count("|") > 20, "算账清单要是一张能逐条核对的表"


def test_upstream_calls_doc_records_measured_baseline():
    """要写明实测调用量基线(聚合数字),且不含任何标题/ID/URL 明文。"""
    text = _doc_text()
    assert "调用量基线" in text, "缺「调用量基线」小节"
    assert re.search(r"\d{2,}", text), "基线里要有聚合数字"
    # 基线允许出现端点路径,但不许出现具体的视频链接
    assert not re.search(r"bilibili\.com/video/", text), \
        "清单文档不得出现具体视频链接"
    assert not re.search(r"\bBV[0-9A-Za-z]{10}\b", text), \
        "清单文档不得出现具体 BV 号"


def test_upstream_calls_doc_documents_governor_categories():
    """清单必须写明每个调用点的 governor 类别,不能只写端点。"""
    text = _doc_text()
    for kind in ("sensitive", "bulk", "media", "auth", "default"):
        assert kind in text, f"清单里没有 governor 类别 {kind}"
    assert "不经 governor" in text, \
        "CDN 取流不经 governor,必须显式写出来(否则清单在骗人)"


# ---------- 2. 前端打点 ----------

def test_player_js_reason_whitelist_is_fixed_vocabulary():
    """reason 取值必须来自固定白名单,白名单外的词一律不发。"""
    src = _player_js()
    assert "PARSE_REASONS" in src, "前端要有 reason 白名单常量"
    whitelist = _js_func_body(src, "parseUrl")
    assert "PARSE_REASONS.includes(reason)" in whitelist, \
        "拼 URL 前必须核对白名单,不能把任意字符串塞进查询串"
    for reason in ALLOWED_REASONS:
        assert f"'{reason}'" in src, f"白名单里应含 {reason}"


def test_player_js_prefetch_paths_carry_reason():
    """悬停与静默预热两条路径必须各带自己的 reason。"""
    src = _player_js()
    prefetch = _js_func_body(src, "prefetchOnline")
    assert "reason" in prefetch, "prefetchOnline 必须接收 reason 参数"
    assert "parseUrl(url, reason)" in prefetch, \
        "prefetchOnline 要用传入的 reason 拼 URL"
    # 悬停:pointerenter 处理器
    assert "prefetchOnline(button.dataset.playOnline || '', 'hover')" in src, \
        "悬停路径必须带 reason=hover"
    # 静默预热:warmVisibleCovers 的 step
    warm = _js_func_body(src, "warmVisibleCovers")
    assert "prefetchOnline(url, 'warm')" in warm, \
        "静默预热路径必须带 reason=warm"


def test_player_js_play_and_recover_paths_carry_reason():
    """点击播放与断流恢复两条路径也必须带 reason(否则日志仍分不出来)。"""
    src = _player_js()
    assert "parseUrl(url, 'play')" in src, "播放路径必须带 reason=play"
    assert "parseUrl(url, 'recover')" in src, "恢复路径必须带 reason=recover"


def test_player_js_reason_values_are_only_whitelisted_words():
    """player.js 里出现的 reason 取值必须全在白名单内。"""
    src = _player_js()
    used = set(re.findall(r"parseUrl\([^,]+,\s*'([a-z]+)'\)", src))
    used |= set(re.findall(r"prefetchOnline\([^)]*?,\s*'([a-z]+)'\)", src))
    assert used, "没解析到任何 reason 取值"
    unknown = sorted(used - set(ALLOWED_REASONS))
    assert not unknown, "出现白名单外的 reason:" + ", ".join(unknown)


def test_player_js_stale_ytdlp_comment_is_fixed():
    """预热函数上方的注释仍写「完整 yt-dlp 提取」——直连快速路径上线后已不成立。"""
    src = _player_js()
    warm = _js_func_body(src, "warmVisibleCovers")
    before = src[:src.index(warm)]
    # 预热函数的说明注释在它上方(紧挨着那一段块注释)
    comment = before[-2000:]
    assert "每次解析是一次完整 yt-dlp 提取" not in comment, \
        "预热注释还写着「每次解析是一次完整 yt-dlp 提取」——已过期"
    assert "view + playurl" in comment or "轻接口" in comment, \
        "预热注释应说明现在是 view + playurl 轻接口"


# ---------- 3. 不含敏感信息 ----------

def test_upstream_calls_doc_has_no_account_fingerprint_or_uid():
    """清单文档里不得出现账号指纹、UP 标识或凭据字样。"""
    text = _doc_text()
    # 账号指纹:64 位 hex;UP 标识:长数字串
    assert not re.search(r"\b[0-9a-f]{32,}\b", text), \
        "清单文档不得出现指纹/生命期这类长 hex"
    assert not re.search(r"\b\d{9,}\b", text), \
        "清单文档不得出现 UP 标识这类长数字串"
    # 凭据名:文档里不得出现具体的凭据标识符(技术性提及「凭据」允许)
    for secret_name in ("SESSDATA", "bili_jct", "DedeUserID"):
        assert secret_name not in text, \
            f"清单文档不得出现凭据名 {secret_name}"
    assert not re.search(r"Cookie\s*[:=]\s*\S", text), \
        "清单文档不得出现 Cookie 取值"
    assert not re.search(r"csrf[_a-z]*\s*[:=]\s*\S", text), \
        "清单文档不得出现 CSRF 取值"


def test_upstream_calls_doc_has_no_video_or_account_identifiers():
    """清单文档里不得出现具体视频标识或账号标识。"""
    text = _doc_text()
    assert not re.search(r"\bBV[0-9A-Za-z]{10}\b", text), \
        "清单文档不得出现具体 BV 号"
    assert not re.search(r"bilibili\.com/video/", text), \
        "清单文档不得出现具体视频链接"
    assert not re.search(r"space\.bilibili\.com/\d+", text), \
        "清单文档不得出现具体 UP 主页链接"
    # AV 号(旧式数字 ID)
    assert not re.search(r"bilibili\.com/video/av\d+", text), \
        "清单文档不得出现具体 AV 号"


def test_player_js_reason_param_carries_no_secret():
    """打点参数只含固定词表,不能带凭据(它会原样进访问日志)。"""
    src = _player_js()
    # parseUrl 只接两个入参:URL 与 reason;reason 必须是字面量或白名单变量,
    # 不得是模板串或任何变量拼接(那是注入面)。
    for match in re.finditer(r"parseUrl\(([^)]*)\)", src):
        args = match.group(1)
        parts = [part.strip() for part in args.split(",")]
        assert len(parts) == 2, f"parseUrl 只该接 url 与 reason 两个入参:{args}"
        reason = parts[1]
        assert reason.startswith("'") or reason.startswith("reason"), \
            f"reason 必须是白名单字面量或变量,不得拼接:{reason}"
        assert "`" not in reason and "${" not in reason, \
            f"reason 不得用模板串拼装(注入面):{reason}"
    # 白名单本身只有固定词表
    whitelist = _js_func_body(src, "parseUrl")
    assert "PARSE_REASONS.includes(reason)" in whitelist, \
        "拼 URL 前必须核对白名单"
