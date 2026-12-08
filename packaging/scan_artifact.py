#!/usr/bin/env python3
"""产物隐私扫描:安装包里不能出现开发者的个人信息。

扫描口径(2026-11-30 TECH-04 复核后写明)
------------------------------------------------------
「什么进包」由 packaging/bilibili.spec 的 datas 白名单与
scripts/build_local.sh 的暂存白名单决定;扫描器按同一口径覆盖三类内容:

  * **自家源码**(暂存目录文本层)—— 必须扫。
    PyInstaller 对 PYZ 条目先匿名化 co_filename 再逐条 zlib 压缩,
    所以产物里根本看不到自家源码的字符串(实测 BD_DATA_DIR 0 命中)。
    源码里硬编码的家目录路径会随包发布而**扫描器完全看不见** ——
    只能在**编译之前**对暂存源码树跑文本层扫描(见 --source-tree)。
  * **自家资源**(产物里的 templates/ static/)—— 必须扫。
    它们原样进包,文本层与二进制层都过。
  * **上游第三方二进制**(CPython 运行时、OpenSSL、pyobjc、内置 ffmpeg、
    WebView2 载荷)—— 豁免。
    豁免按**上游特征**判定(原生扩展后缀 / 运行时目录 / 上游工具名),
    不按「.dll/.bin 一律跳过」这类笼统规则。

三层检查,任一命中即 exit 1(让构建失败):

  1. 清单层 —— 产物里出现禁止路径(data/ docs/ tests/ .git/ .DS_Store …)
     就失败。这层最先失败、成本最低,也最难绕过。
     禁入清单按**任意层级**匹配(_internal/tests、Contents/Resources/docs
     同样要拦);只有上游发行版合法使用的通用名字(README.md/build/dist)
     才限定在产物根那一级。
  2. 文本层 —— py/pyc/js/css/html/json/txt/md/plist 里的关键词命中。
  3. 二进制层 —— 可执行文件与原生库里 strings 出来的关键词命中。

关键词的来源:
  * 自动:构建机的家目录名、项目目录名、家目录路径正则;
  * 自动:构建机 data/ 里真实的账号指纹、UP UID、真实文件名(不写进仓库,
    否则扫描脚本自己就把个人信息带进了仓库);
  * 手动:--keyword / --keywords-file / 环境变量 SCAN_EXTRA_KEYWORDS。

用法:
    python packaging/scan_artifact.py dist/BiliDownloader
    python packaging/scan_artifact.py dist/B站下载.app --keyword SomeName
    python packaging/scan_artifact.py /tmp/bili-build-xxx --source-tree
"""
from __future__ import annotations

import argparse
import json
import os
import re
import string
import sys
from pathlib import Path

# Windows 控制台默认是 charmap(chcp 437/1252),print 中文会 UnicodeEncodeError
# 直接把扫描脚本打崩 —— 2026-11-22 首次发版时 Windows job 就死在这。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# ---------------------------------------------------------------------------
# 禁入清单:分两层
# ---------------------------------------------------------------------------
# 任意层级:这些是**本项目私有**的名字,产物里任何位置都不该出现。
# 只比对第一级是不够的 —— 产物一级目录只有 BiliDownloader / _internal
# (.app 下是 Contents),于是 _internal/tests、Contents/Resources/docs
# 全都溜过去了(2026-11-30 TECH-04 证据)。
FORBIDDEN_ANY_LEVEL = {
    "data", "docs", "tests", "scripts", "design-demos", "artifacts",
    "gui-test-screenshots", "__pycache__", ".pytest_cache", ".venv",
    ".git", ".DS_Store", ".idea", ".vscode",
}

# 仅产物根:上游发行版合法使用的通用名字。上游包会自带 README.md、
# 发行版目录里也有 build/ dist/,放行到任意层级会误伤第三方内容。
FORBIDDEN_ROOT_ONLY = {
    "CHANGELOG.md", "README.md", "启动.command", "build", "dist",
}

# 家目录/目录名里的通用词:出现在 CI 机器路径中,不能当泄露关键词。
# _home_prefixes() 也用它判定「这台构建机的家目录能不能放行」,所以必须
# 定义在它前面。
GENERIC_HOME_NAMES = {
    "runner", "admin", "user", "root", "build", "host", "ci", "docker",
    "nobody", "github", "actions", "home", "tmp", "temp", "usr", "default",
    "_temp", "work", "project", "src", "app", "runneradmin",
}

# 允许出现的路径前缀(人工评审过)。CI 的工作区在 /home/runner/work 下,
# 那是流水线机器的路径,不含个人信息。
#
# Windows runner 的家目录是 C:\Users\runneradmin(GitHub Actions 的
# Windows 镜像默认用 runneradmin 账户)——缺了它,上游 DLL 里烙的构建路径
# 会把每个 Windows 包都打成红的。但**不只硬编码它**:脚本运行时按本机
# 的家目录动态推导一份前缀(自建 runner、容器、不同版本的镜像都可能
# 换名字),硬编码那份只当兜底。
#
# **只放行通用账户名**(runner / runneradmin / root …,见 GENERIC_HOME_NAMES)。
# 开发机上的家目录是开发者自己的账户名——恰恰是红线要拦的东西。旧实现
# 无条件放行本机家目录,于是本机构建时源码里硬编码自己的家目录路径也能
# 「扫描通过」;canary 用的是假用户名,所以测不出来(2026-12-07 对照实验:
# 同一份含真实家目录路径的文件,真实 HOME 下 exit 0,换假 HOME 立刻 exit 1)。
# 自建 runner 用了非通用账户名时,用 --allow-prefix 显式放行。
def _home_prefixes() -> list:
    """构建机家目录的路径前缀(带尾部分隔符);账户名不通用时返回空表。"""
    try:
        text = str(Path.home()).strip()
    except (OSError, RuntimeError):
        return []
    if not text or text in ("/", chr(92)):
        return []
    # 账户名按两种分隔符取:不依赖运行平台的 Path 口径,Windows 形态的
    # 家目录在 POSIX 上判定结果一致(测试也依赖这一点)。
    name = text.replace(chr(92), "/").rstrip("/").rsplit("/", 1)[-1].lower()
    if name not in GENERIC_HOME_NAMES:
        return []
    sep = chr(92) if chr(92) in text else "/"
    if not text.endswith(sep):
        text += sep
    return [text]


DEFAULT_ALLOW_PREFIXES = [
    "/tmp/", "/var/tmp/", "/home/runner/", "/Users/runner/",
    "C:\\Users\\runneradmin\\", "C:\\Users\\runner\\",
    "/opt/hostedtoolcache/", "/Library/Developer/",
] + _home_prefixes()

# 家目录路径正则:任何开发者用户名都会被这层抓住,不需要把名字写进脚本
HOME_PATH_PATTERNS = [
    re.compile(r"/Users/[A-Za-z0-9._-]+"),
    re.compile(r"/home/[A-Za-z0-9._-]+"),
    re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+"),
]

TEXT_SUFFIXES = {".py", ".pyc", ".js", ".css", ".html", ".json", ".txt",
                 ".md", ".plist", ".cfg", ".ini", ".yaml", ".yml", ".xml",
                 ".spec", ".sh"}

# 上游发行版里烙死的构建者家目录。它们来自上游二进制本身:不可消除、
# 不含开发者信息。红线本意是拦「开发者自己的家目录路径」,所以放过已知
# 上游构建者,其他 /Users/xxx、/home/xxx 照拦。
#   nad     —— CPython 官方 macOS 通用构建(python.org 的发行版)
#   benedikt —— clr_loader/pythonnet 的上游构建(pywebview 在 Windows 的依赖;
#               ClrLoader.dll 里烙着 /home/benedikt。2026-12-01 v2.14.0 实测)
UPSTREAM_HOME_NAMES = {"nad", "benedikt"}

# PyInstaller onedir 里的 CPython 解释器副本(_internal/Python、_internal/python3.x)。
# macOS 上 python.org 发行版里烙着 /Users/nad 这类上游构建者路径,而 .app 形态
# 的 Python.framework 早已豁免——onedir 这条路径形态曾漏掉,导致 CI 上每个 mac
# 包都死在扫描这一步(2026-11-23 发版实测:mac-x86_64 因 /Users/nad 红)。
UPSTREAM_RUNTIME_NAMES = ("python", "pythonw")

# ---------------------------------------------------------------------------
# 上游二进制豁免:按**上游特征**判定,不按位置一刀切
# ---------------------------------------------------------------------------
# 2026-11-23 审查(遗留项 18)收窄过一次:不再按「_internal/ 位置」整体豁免,
# 因为 PyInstaller 6+ onedir 把我们自己的代码与静态资源也放 _internal/,
# 整体跳过等于对 bundle 主体失明(自家静态资源里的家目录路径全漏检)。
#
# 2026-11-30 TECH-04 再收窄一次:原生模块的判定从「路径里含 .so/.dylib/.pyd
# 子串」改成**精确后缀**(路径片段 ".so" 会误伤 tabs.something.js 这类自家
# 文件名),并把上游 Windows 运行时载荷的识别依据写清楚。
UPSTREAM_NATIVE_SUFFIXES = {".so", ".dylib", ".pyd"}

# 路径特征(小写、斜杠分隔后匹配):
#   frameworks/            —— mac .app 的 Frameworks/ 与 Python.framework
#   python.framework       —— mac 的 CPython 运行时
#   contents/resources/python —— .app 里的运行时资源
#   webview/               —— pywebview 的 WebView2 载荷(Windows)
#   runtimes/              —— NuGet 风格的原生载荷目录(Windows)
#   pync/vendor/terminal-notifier —— pync 附带的 terminal-notifier.app
UPSTREAM_PATH_MARKERS = (
    "frameworks/", "python.framework", "contents/resources/python",
    "webview/", "runtimes/", "pync/vendor/terminal-notifier",
)

# 文件名特征:
#   ffmpeg / ffprobe       —— 内置的第三方工具(上游构建路径)
#   libcrypto* / libssl*   —— python.org Windows 版自带的 OpenSSL
#   vcruntime* / ucrtbase* / msvcp* / concrt* / vcomp* —— MSVC 运行时
#   api-ms-win*            —— Windows API set
#   webbrowserinterop*     —— pywebview 的 .NET 互操作 shim
#   terminal-notifier      —— pync 附带的通知工具(上游构建者路径)
UPSTREAM_BINARY_STEMS = (
    "ffmpeg", "ffprobe",
    "libcrypto", "libssl",
    "vcruntime", "ucrtbase", "msvcp", "concrt", "vcomp",
    "webbrowserinterop", "terminal-notifier",
)

# 二进制层要读的扩展名(其余按「不是文本」判定)。
# 注意:不要再把 .dll/.bin 整类跳过 —— 那是 2026-11-30 之前的笼统做法,
# 结果是「自家代码与 Windows 运行时全部不可见」。豁免现在只认上游特征。
BINARY_SUFFIXES = {".so", ".dylib", ".dll", ".pyd", ".bin"}
TEXT_CHARS = set(string.printable.encode("ascii"))

# 暂存源码扫描的范围:只有这些会进包。
#   根目录 *.py      —— PyInstaller 编译进 PYZ(源码里的硬编码路径会随包
#                       发布,而字节码里的字符串扫描器看不见);
#   templates/ static/ —— spec 的 datas 白名单,原样进包。
# packaging/ 与 requirements*.txt 是构建期文件,不打进产物,不扫。
SHIPPED_SOURCE_DIRS = ("templates", "static")


def is_probably_text(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            chunk = handle.read(4096)
    except OSError:
        return False
    if not chunk:
        return True
    printable = sum(1 for byte in chunk if byte in TEXT_CHARS)
    return printable / len(chunk) > 0.85


def _public_repo_names(project: Path) -> set[str]:
    """从 .git/config 的 remote URL 里取仓库名(公开标识)。

    仓库名是**公开信息**(GitHub 上的 repo 名),写进源码是正常的:
    比如 update_check.py 要访问 Releases 接口就必须带仓库坐标。
    它不属于开发者隐私,不能当泄露关键词——否则每次发版都会在
    「源码树扫描」这一步红(2026-12-01 实测:CI 的工作目录就叫
    bilibili-downloader,update_check.py 里的 REPO_NAME 直接命中)。

    只取 URL 的最后一段并去掉 .git 后缀;取不到就返回空集合。
    """
    config = project / ".git" / "config"
    if not config.is_file():
        return set()
    try:
        text = config.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    names: set[str] = set()
    for matched in re.finditer(
            r"^\s*url\s*=\s*\S*?/([^/\s]+?)(?:\.git)?\s*$", text, re.M):
        name = matched.group(1).strip()
        if name:
            names.add(name)
    return names


def collect_keywords(extra: list[str], data_dir: Path | None,
                     project_dir: Path | None = None) -> list[str]:
    """汇总关键词。开发者标识从构建机环境推导,不写死在仓库里。"""
    keywords: set[str] = set(extra)
    env_extra = os.environ.get("SCAN_EXTRA_KEYWORDS", "")
    keywords.update(part.strip() for part in env_extra.split(",") if part.strip())

    # 构建机的家目录名与项目目录名
    #
    # 家目录名要排除通用词:CI 上家目录是 /home/runner,"runner" 这种词在
    # 产物里到处都是(/home/runner/work/...),拿它当关键词会误伤整条构建
    # (2026-11-22 首次发版 mac 与 Windows 同时死在扫描这一步)。
    # 路径形式的泄露由 HOME_PATH_PATTERNS 负责,这里只补「路径之外的裸名字」。
    home = Path.home()
    if home.name and home.name.lower() not in GENERIC_HOME_NAMES:
        keywords.add(home.name)
    # 项目目录名:默认取当前工作目录。打包时 cwd 是暂存目录(名字是随机的),
    # 拿不到真正的仓库名 —— 所以构建脚本用 --project-dir 显式传仓库根,
    # 「仓库名硬编码在源码里」这类泄露才拦得住。
    project = project_dir or Path.cwd()
    project_name = project.name
    # 公开仓库名不算泄露:那是 GitHub 上的 repo 名,写进源码是正常的
    # (update_check.py 就要带它访问 Releases)。见 _public_repo_names。
    public_names = _public_repo_names(project)
    if (project_name
            and project_name.lower() not in GENERIC_HOME_NAMES
            and project_name not in public_names):
        keywords.add(project_name)

    # data/ 里的真实标识:账号指纹、UP UID、真实文件名
    if data_dir and data_dir.is_dir():
        for path in data_dir.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix.lower() in {".json", ".txt"}:
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                try:
                    payload = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    continue
                for fingerprint in _walk_strings(payload):
                    if len(fingerprint) >= 16 and re.fullmatch(r"[0-9a-f]+", fingerprint):
                        keywords.add(fingerprint)
                    if re.fullmatch(r"\d{6,12}", fingerprint):
                        keywords.add(fingerprint)
    return sorted(k for k in keywords if k)


def _walk_strings(payload) -> list[str]:
    out: list[str] = []
    if isinstance(payload, str):
        out.append(payload)
    elif isinstance(payload, dict):
        for value in payload.values():
            out.extend(_walk_strings(value))
    elif isinstance(payload, list):
        for item in payload:
            out.extend(_walk_strings(item))
    return out


def _in_wheel_data_scheme(parts: tuple[str, ...], index: int) -> bool:
    """parts[index] 是否位于某个 <pkg>.data/ 目录之下。

    setuptools wheel 的 <pkg>-<ver>.data/ 是上游安装载荷目录,它的下一层
    通常叫 data/ 或 scripts/ —— 按名字看像本项目的东西,其实是上游 wheel
    的安装脚本/数据载荷。精确放过「.data 方案目录下的整棵子树」,
    但不影响别处的同名目录。
    """
    return any(ancestor.endswith(".data") for ancestor in parts[:index])


def _forbidden_component(parts: tuple[str, ...]) -> str | None:
    """路径里第一个不该出现的目录/文件;没有则 None。"""
    for index, part in enumerate(parts):
        if part not in FORBIDDEN_ANY_LEVEL:
            continue
        if _in_wheel_data_scheme(parts, index):
            continue
        return part
    return None


def scan_paths(root: Path) -> list[str]:
    """禁入清单层。任意层级都匹配本项目私有的目录/文件名。"""
    problems = []
    for current, dirnames, filenames in os.walk(root):
        rel_dir = Path(current).relative_to(root)
        parts = rel_dir.parts
        if parts:
            if parts[0] in FORBIDDEN_ROOT_ONLY:
                problems.append(f"[清单] 禁止的顶层路径: {rel_dir}")
                dirnames[:] = []
                continue
            bad = _forbidden_component(parts)
            if bad is not None:
                problems.append(f"[清单] 禁止的路径: {rel_dir} (命中 {bad!r})")
                dirnames[:] = []
                continue
        for name in filenames:
            rel = Path(current, name).relative_to(root)
            rel_parts = rel.parts
            if rel_parts[0] in FORBIDDEN_ROOT_ONLY:
                problems.append(f"[清单] 禁止的文件: {rel}")
                continue
            if name == ".DS_Store":
                problems.append(f"[清单] Finder 痕迹: {rel}")
                continue
            bad = _forbidden_component(rel_parts)
            if bad is not None:
                problems.append(f"[清单] 禁止的文件: {rel} (命中 {bad!r})")
    return problems


def _allowed_hit(text: str, index: int, length: int, allowed: list[str]) -> bool:
    """命中处是否落在允许前缀内(如 CI 的 /home/runner/work/...)。"""
    window = text[max(0, index - 80):index + length + 80]
    return any(prefix in window for prefix in allowed)


def _text_problems(root: Path, path: Path, text: str, keywords: list[str],
                   allowed: list[str]) -> list[str]:
    """单个文件的文本层检查(关键词 + 家目录路径)。"""
    problems = []
    rel = path.relative_to(root)
    for keyword in keywords:
        if not keyword:
            continue
        # 命中处若落在允许前缀内(如 CI 的 /home/runner/work/...),
        # 不算泄露——否则 CI 机器自己的路径会让每次构建都失败。
        index = text.find(keyword)
        while index != -1:
            if not _allowed_hit(text, index, len(keyword), allowed):
                problems.append(
                    f"[文本] {rel} 命中关键词 {keyword!r}")
                break
            index = text.find(keyword, index + 1)
    for pattern in HOME_PATH_PATTERNS:
        # 上游发行版烙死的构建者家目录(/Users/nad)与开发者无关,放过;
        # CI 机器自己的家目录(/home/runner、C:\Users\runneradmin)同样放过。
        hit = None
        for match in pattern.finditer(text):
            if is_upstream_home_path(match.group(0)):
                continue
            if _allowed_hit(text, match.start(), len(match.group(0)), allowed):
                continue
            hit = match.group(0)
            break
        if hit:
            problems.append(f"[文本] {rel} 含家目录路径 {hit!r}")
            break
    return problems


def scan_text(root: Path, keywords: list[str],
              allowed: list[str] | None = None) -> list[str]:
    allowed = allowed or []
    problems = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix not in TEXT_SUFFIXES and not is_probably_text(path):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        # 上游 Python 运行时与动态库里的构建机路径(如 python.org 发行版的
        # /Users/nad)与开发者无关,两路扫描都要豁免。
        if is_upstream_binary(str(path.relative_to(root))):
            continue
        problems += _text_problems(root, path, text, keywords, allowed)
    return problems


# 上游二进制与运行时豁免(2026-11-23 审查,遗留项 18 收窄;2026-11-30
# TECH-04 再收窄):里面嵌的是 CPython/依赖/ffmpeg 自己的构建机路径
# (python.org 发行版里就是 /Users/nad),与开发者无关,不能算泄露。
# 不豁免的话,CI 上每个 mac 包都会因为这条误判失败(2026-11-22 实测)。
# 豁免按「上游特征」判定——原生扩展后缀(.so/.dylib/.pyd)、运行时目录
# (frameworks/、python.framework)、上游工具与运行时文件名(ffmpeg、
# libcrypto、vcruntime…)、Windows 的 WebView2 载荷目录——不再按
# _internal/ 位置整体豁免:PyInstaller 6+ onedir 把我们自己的代码与静态
# 资源也放 _internal/,整体跳过等于对 bundle 主体失明。
def is_upstream_binary(rel_path: str) -> bool:
    low = rel_path.lower().replace("\\", "/")
    name = low.rsplit("/", 1)[-1]
    suffix = Path(name).suffix
    # 原生扩展模块:精确后缀。路径片段匹配会误伤 tabs.something.js。
    if suffix in UPSTREAM_NATIVE_SUFFIXES:
        return True
    # 上游运行时目录
    if any(marker in low for marker in UPSTREAM_PATH_MARKERS):
        return True
    stem = name.split(".")[0]
    # onedir 的解释器副本按文件名判定:_internal/Python、_internal/python3.13
    if stem in UPSTREAM_RUNTIME_NAMES or stem.startswith("python3"):
        # 只有非文本形态才算运行时副本:自家 static/python.js 不豁免
        return suffix not in TEXT_SUFFIXES
    # 上游工具与上游运行时库
    if any(stem == known or stem.startswith(known) for known in UPSTREAM_BINARY_STEMS):
        return True
    if stem.startswith("api-ms-win"):
        return True
    return False


def is_upstream_home_path(path: str) -> bool:
    """这条家目录路径是不是上游发行版构建者的(与开发者无关)。"""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name.lower() in UPSTREAM_HOME_NAMES


def scan_binary(root: Path, keywords: list[str],
                allowed: list[str] | None = None) -> list[str]:
    """二进制层:扫**所有不是文本**的文件(不再整类跳过 .dll/.bin)。

    豁免只认上游特征(is_upstream_binary);自家产物里的二进制
    (可执行文件、被 datas 白名单带进去的资源)一律要过这一层。
    """
    allowed = allowed or []
    problems = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = str(path.relative_to(root))
        if is_upstream_binary(rel):
            continue
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES or is_probably_text(path):
            # 文本层的活:文本层已经逐个关键词查过了
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        blob = data
        for keyword in keywords:
            if keyword and keyword.encode("utf-8", "ignore") in blob:
                problems.append(f"[二进制] {rel} 命中关键词 {keyword!r}")
        blob_text = blob.decode("latin-1", "ignore")
        for pattern in HOME_PATH_PATTERNS:
            hit = None
            for match in pattern.finditer(blob_text):
                if is_upstream_home_path(match.group(0)):
                    continue
                if _allowed_hit(blob_text, match.start(), len(match.group(0)), allowed):
                    continue
                hit = match.group(0)
                break
            if hit:
                problems.append(f"[二进制] {rel} 含家目录路径 {hit!r}")
                break
    return problems


def iter_source_files(root: Path):
    """暂存目录里**会被打进包**的自家源码与资源文件。

    - 根目录 *.py:PyInstaller 把它们编译进 PYZ。源码里硬编码的家目录
      路径会随包发布,而编译后的字节码里字符串是压缩的、扫描器看不见 ——
      所以必须在编译前扫原文。
    - templates/ 与 static/:spec 的 datas 白名单,原样进包。
    """
    for path in sorted(root.glob("*.py")):
        if path.is_file():
            yield path
    for name in SHIPPED_SOURCE_DIRS:
        base = root / name
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                if path.is_file():
                    yield path


# 暂存目录里**不打进产物**的子树:构建期工具(packaging/ 的 spec/iss/
# 扫描器/图标)。它们不进产物,不该按「会被发布的代码」来扫。
#
# packaging/ 之所以要单独排除:本机仓库里 packaging/__pycache__/ 存在
# (gitignore 掉但本地有),cp -R 会把它一起复制进暂存目录 —— 按名字拦
# 会在本机构建时误报。packaging/bin(内置 ffmpeg)是唯一例外,它的内容
# 由产物扫描那一层负责(第三方的构建路径要豁免)。
BUILD_TIME_ONLY_DIRS = ("packaging",)

# **进容器但不在被扫目录里**的文件:pkg 的安装向导资源。
#
# dmg/exe 的容器内容就是被扫过的 .app / onedir 目录(逐字节相同),
# 但 mac 的 .pkg 额外带了 distribution.xml、welcome.html、conclusion.html
# 与 icon.icns —— 它们**不在** .app 里,产物扫描看不见它们,却会随安装包
# 发给用户。所以这里单独纳入文本层扫描(2026-11-30 TECH-04 评估
# 「容器从未被扫过」时发现)。
CONTAINER_RESOURCE_FILES = (
    "packaging/pkg/distribution.xml",
    "packaging/pkg/welcome.html",
    "packaging/pkg/conclusion.html",
    "packaging/icon.icns",
    "packaging/icon.ico",
    "packaging/bilibili.iss",
)


def scan_source_tree(root: Path, keywords: list[str],
                     allowed: list[str] | None = None) -> list[str]:
    """暂存源码树扫描(编译前)。

    这是自家代码唯一能被看见的地方:产物里的 PYZ 条目是压缩的,
    文本层与二进制层都对自家源码失明。

    两件事:
      1. 清单层 —— 暂存目录里混进禁入目录/文件(data/ docs/ tests/ …)
         就要拦(暂存白名单是第一闸,这一层是兜底);
      2. 文本层 —— 会被打进包的那部分源码与资源的关键词命中。
    """
    allowed = allowed or []
    problems = []

    # 1. 清单层:整棵暂存树按任意层级找禁入名字
    for current, dirnames, filenames in os.walk(root):
        rel_dir = Path(current).relative_to(root)
        parts = rel_dir.parts
        if parts and parts[0] in BUILD_TIME_ONLY_DIRS:
            dirnames[:] = []
            continue
        if parts:
            bad = _forbidden_component(parts)
            if bad is not None:
                problems.append(f"[清单] 禁止的路径: {rel_dir} (命中 {bad!r})")
                dirnames[:] = []
                continue
        for name in filenames:
            rel = Path(current, name).relative_to(root)
            if name == ".DS_Store":
                problems.append(f"[清单] Finder 痕迹: {rel}")
                continue
            bad = _forbidden_component(rel.parts)
            if bad is not None:
                problems.append(f"[清单] 禁止的文件: {rel} (命中 {bad!r})")

    # 2. 文本层:会被打进包的那部分
    for path in iter_source_files(root):
        rel = path.relative_to(root)
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        problems += _text_problems(root, path, text, keywords, allowed)
    return problems


def scan_container_resources(root: Path, keywords: list[str],
                             allowed: list[str] | None = None) -> list[str]:
    """扫描「进容器但不在被扫目录里」的文件(pkg 的安装向导资源等)。

    dmg / Windows exe 的容器内容就是被扫过的 .app / onedir 目录,
    逐字节相同,风险低。但 mac 的 .pkg 额外带了 distribution.xml、
    welcome.html、conclusion.html 与图标 —— 它们不在 .app 里,
    产物扫描看不见,却会随安装包发给用户。这一层把它们纳入覆盖。
    """
    allowed = allowed or []
    problems = []
    for relative in CONTAINER_RESOURCE_FILES:
        path = root / relative
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        text = data.decode("utf-8", errors="ignore")
        problems += _text_problems(root, path, text, keywords, allowed)
    return problems


def self_check() -> int:
    """扫描器自检:证明它对「构建机自己的家目录路径」不是失明的。

    build_local.sh 的 canary 用的是假用户名,测不出「本机家目录被放进了
    豁免前缀」这种失明(2026-12-07 对照实验)。这里用**真实的** Path.home()
    再验一次:
      * 账户名不通用(开发机):含本机家目录路径的文件必须被判失败;
      * 账户名通用(CI):必须放行,否则每个包都会被上游二进制里烙的
        构建路径打红。
    任何一边不符合预期都返回 1(让构建失败)。输出里不打印账户名。
    """
    import tempfile

    home = Path.home()
    generic = (home.name or "").lower() in GENERIC_HOME_NAMES
    with tempfile.TemporaryDirectory(prefix="bd-scan-selfcheck-") as tmp:
        root = Path(tmp)
        # canary 路径必须用平台原生的 pathlib 拼接(2026-12-08 发版实测):
        # Windows 上 f"{home}/probe/..." 会产出「反斜杠家目录 + 正斜杠子路径」
        # 的混合分隔符形态,而豁免前缀是纯反斜杠 —— _allowed_hit 的子串匹配
        # 匹配不上,CI 通用账户的自检误报「应被放行却报命中」。真实产物里
        # PyInstaller 写的也是平台原生形态,pathlib 拼接与之一致。
        probe = str(home / "probe" / "secret")
        (root / "probe.txt").write_text(
            'LEAK = "' + probe + '"\n', encoding="utf-8")
        problems = scan_text(root, [], DEFAULT_ALLOW_PREFIXES)
    if generic and problems:
        print("[失败] 扫描器自检:CI 通用账户的家目录应被放行,却报了命中",
              file=sys.stderr)
        return 1
    if not generic and not problems:
        print("[失败] 扫描器自检:扫描器对构建机自己的家目录路径失明"
              "(本机家目录被放进了豁免前缀)", file=sys.stderr)
        return 1
    print("[通过] 扫描器自检:" + ("CI 通用账户的家目录按预期放行" if generic
                                else "构建机自己的家目录路径会被拦下"))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="安装包个人信息扫描")
    parser.add_argument("artifact", nargs="?", default="",
                        help="产物目录(.app / onedir 目录),或 --source-tree 的暂存目录")
    parser.add_argument("--self-check", action="store_true",
                        help="扫描器自检:用真实的本机家目录验一次它不是失明的")
    parser.add_argument("--keyword", action="append", default=[],
                        help="额外关键词(可重复)")
    parser.add_argument("--keywords-file", default="",
                        help="额外关键词文件(每行一个)")
    parser.add_argument("--data-dir", default="",
                        help="构建机的运行数据目录,用于提取真实指纹/UID")
    parser.add_argument("--project-dir", default="",
                        help="项目根目录,用于推导项目名关键词"
                             "(打包时 cwd 是暂存目录,得显式指)")
    parser.add_argument("--allow-prefix", action="append", default=[],
                        help="允许出现的路径前缀(可重复)")
    parser.add_argument("--source-tree", action="store_true",
                        help="扫描暂存源码树(编译前),而不是产物目录")
    args = parser.parse_args()

    if args.self_check:
        return self_check()

    if not args.artifact:
        parser.error("缺少要扫描的目录(或使用 --self-check)")
    artifact = Path(args.artifact).resolve()
    if not artifact.exists():
        print(f"[失败] 产物不存在: {artifact}", file=sys.stderr)
        return 1

    extra = list(args.keyword)
    if args.keywords_file:
        for line in Path(args.keywords_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                extra.append(line)

    data_dir = Path(args.data_dir) if args.data_dir else None
    project_dir = Path(args.project_dir) if args.project_dir else None
    keywords = collect_keywords(extra, data_dir, project_dir)
    allowed = DEFAULT_ALLOW_PREFIXES + list(args.allow_prefix)

    if args.source_tree:
        print(f"[扫描] 暂存源码树: {artifact}")
        print(f"[扫描] 关键词 {len(keywords)} 个(含构建机环境推导)")
        problems = scan_source_tree(artifact, keywords, allowed)
        # 容器资源(pkg 的安装向导资源等)就在暂存树的 packaging/ 下,
        # 不在 .app 里 —— 产物扫描看不见它们,这一层补上。
        problems += scan_container_resources(artifact, keywords, allowed)
    else:
        print(f"[扫描] 产物: {artifact}")
        print(f"[扫描] 关键词 {len(keywords)} 个(含构建机环境推导)")
        problems = scan_paths(artifact)
        problems += scan_text(artifact, keywords, allowed)
        problems += scan_binary(artifact, keywords, allowed)

    problems = [item for item in problems
                if not any(prefix in item for prefix in allowed)]

    if problems:
        print("[失败] 产物含个人信息或禁止内容:", file=sys.stderr)
        for item in problems:
            print("  " + item, file=sys.stderr)
        return 1
    print("[通过] 未发现个人信息")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
