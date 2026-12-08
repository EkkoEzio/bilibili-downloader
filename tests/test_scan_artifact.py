"""产物隐私扫描器的行为级测试(TECH-04)。

这个文件专门盯 `packaging/scan_artifact.py` 的四件事:

1. **自家代码不可见** —— 产物扫描看不见自家源码(PyInstaller 先匿名化
   co_filename 再 zlib 压缩),所以必须在**编译前**对暂存源码树扫一遍。
2. **禁入目录只比对第一级** —— `_internal/tests`、`Contents/Resources/docs`
   曾经整个溜过去;现在按任意层级拦。
3. **二进制层笼统跳过** —— `.dll`/`.bin` 一律不读内容曾让自家代码与
   Windows 运行时全部不可见;现在豁免只认上游特征。
4. **CI 上关键词为空** —— `data/` 不入库,动态推导的关键词接近空集,
   扫描器可能空转;所以要有 canary 证明它真的会失败。

这些断言不依赖开发者用户名:测试里的家目录样式字符串一律用
`FAKE_HOME_*` 常量拼出来,不写死任何真实账号指纹。
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SCANNER = BASE / "packaging" / "scan_artifact.py"
BUILD_SCRIPT = BASE / "scripts" / "build_local.sh"


def _load_scanner():
    """行为级加载 packaging/scan_artifact.py(非包模块,用 spec 加载)。"""
    spec = importlib.util.spec_from_file_location("scan_artifact", SCANNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mod_generic_home_names():
    """扫描器里的「通用家目录名」集合(CI runner 的 home 也在其中)。"""
    return _load_scanner().GENERIC_HOME_NAMES


# 假家目录路径:刻意不像任何真实用户,也不指向真实位置。
FAKE_HOME = "/Users/fake-home-probe"
FAKE_HOME_WIN = "C:\\Users\\fake-home-probe"
# 上游发行版烙死的构建者家目录:与开发者无关,必须豁免。
UPSTREAM_HOME = "/Users/nad"


# ---------------------------------------------------------------------------
# 1. 禁入清单:任意层级都拦
# ---------------------------------------------------------------------------

def test_forbidden_dir_blocked_at_any_level(tmp_path):
    """禁入目录在**任意层级**都要被拦,不只是产物根那一级。

    回归(2026-11-30 TECH-04):原实现只看 parts[0],而产物一级目录只有
    BiliDownloader / _internal(.app 下是 Contents)——于是 `_internal/tests`、
    `Contents/Resources/docs` 全都溜过去了,扫描器对 bundle 主体失明。
    """
    mod = _load_scanner()

    # onedir 形态:_internal/tests
    onedir = tmp_path / "BiliDownloader"
    (onedir / "_internal" / "tests").mkdir(parents=True)
    (onedir / "_internal" / "tests" / "test_x.py").write_text("x", encoding="utf-8")
    problems = mod.scan_paths(onedir)
    assert problems, "_internal/tests 必须被拦(不是只看第一级)"
    assert any("tests" in p for p in problems)

    # .app 形态:Contents/Resources/docs
    app = tmp_path / "BiliDownloader.app"
    (app / "Contents" / "Resources" / "docs").mkdir(parents=True)
    (app / "Contents" / "Resources" / "docs" / "d.txt").write_text("x", encoding="utf-8")
    problems = mod.scan_paths(app)
    assert problems, "Contents/Resources/docs 必须被拦"
    assert any("docs" in p for p in problems)


def test_forbidden_names_still_blocked_at_root(tmp_path):
    """既有禁入清单不能因为改成任意层级而失效。"""
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    for name in ("data", "docs", "tests"):
        target = root / name
        target.mkdir(parents=True)
        (target / "x.txt").write_text("x", encoding="utf-8")
    problems = mod.scan_paths(root)
    assert len(problems) >= 3, "data/docs/tests 三个禁入目录都要被报"
    for name in ("data", "docs", "tests"):
        assert any(name in p for p in problems), f"{name} 必须被报"


def test_ds_store_trace_still_blocked(tmp_path):
    """.DS_Store(Finder 痕迹)任何层级都要被拦。"""
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    nested = root / "_internal" / "static"
    nested.mkdir(parents=True)
    (nested / ".DS_Store").write_bytes(b"\x00\x01")
    problems = mod.scan_paths(root)
    assert any(".DS_Store" in p for p in problems)


def test_root_only_names_not_flagged_in_nested_upstream_dirs(tmp_path):
    """通用名字(README.md/build/dist)只在产物根那一级算禁入。

    上游发行版合法使用这些名字(flask 自带 sansio/README.md、wheel 的
    build/ 目录),任意层级拦会误伤第三方内容。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    upstream = root / "_internal" / "flask" / "sansio"
    upstream.mkdir(parents=True)
    (upstream / "README.md").write_text("x", encoding="utf-8")
    (root / "_internal" / "pkg" / "build").mkdir(parents=True)
    problems = mod.scan_paths(root)
    assert not any("README.md" in p for p in problems), \
        "上游 README.md 在嵌套目录不算泄露"
    assert not any("build" in p for p in problems), \
        "上游 build/ 目录不算泄露"

    # 但放在产物根那一级还是要拦
    (root / "README.md").write_text("x", encoding="utf-8")
    problems = mod.scan_paths(root)
    assert any("README.md" in p for p in problems), \
        "产物根的 README.md 是仓库文档,必须拦"


def test_wheel_data_dir_is_not_treated_as_project_data(tmp_path):
    """setuptools wheel 的 <pkg>.data/data/ 不是本项目的运行数据目录。

    上游 wheel 的安装载荷目录按任意层级匹配会被误判,必须精确放过。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    wheel_data = root / "_internal" / "somepkg-1.0.data" / "data" / "scripts"
    wheel_data.mkdir(parents=True)
    (wheel_data / "x.py").write_text("x", encoding="utf-8")
    problems = mod.scan_paths(root)
    assert not problems, f"wheel 的 .data/data/ 不该被当本项目的 data/: {problems}"


# ---------------------------------------------------------------------------
# 2. 自家源码:暂存目录文本层扫描(编译前)
# ---------------------------------------------------------------------------

def test_source_tree_scan_catches_hardcoded_home_path(tmp_path):
    """暂存源码树里的自家硬编码家目录路径必须被拦。

    这是 TECH-04 的核心盲区:PyInstaller 把 PYZ 条目匿名化 co_filename
    再 zlib 压缩,产物里**看不见**自家源码的任何字符串(实测
    BD_DATA_DIR 这类自有字符串在产物主程序里 0 命中)。
    源码里硬编码的家目录路径会随包发布,而扫描器对自家代码完全失明。

    修法:在暂存目录编译**之前**,对暂存源码树跑同一套关键词的文本层扫描。
    """
    mod = _load_scanner()
    stage = tmp_path / "bili-build-xxx"
    stage.mkdir()
    (stage / "app.py").write_text(
        f'BD_DATA_DIR = "{FAKE_HOME}/Desktop/secret"\n', encoding="utf-8")

    problems = mod.scan_source_tree(stage, [], [])
    assert problems, "暂存源码里的家目录路径必须被拦"
    assert any(FAKE_HOME in p for p in problems)


def test_source_tree_scan_covers_templates_and_static(tmp_path):
    """templates/ 与 static/ 是 spec 的 datas 白名单,原样进包,要被扫。"""
    mod = _load_scanner()
    stage = tmp_path / "bili-build-xxx"
    (stage / "templates").mkdir(parents=True)
    (stage / "static" / "js").mkdir(parents=True)
    (stage / "templates" / "index.html").write_text(
        f'<p>{FAKE_HOME}</p>\n', encoding="utf-8")
    (stage / "static" / "js" / "app.js").write_text(
        f'const home = "{FAKE_HOME}";\n', encoding="utf-8")

    problems = mod.scan_source_tree(stage, [], [])
    assert len(problems) >= 2, \
        f"templates/ 与 static/ 里的家目录路径都要被拦: {problems}"


def test_source_tree_scan_ignores_build_time_only_files(tmp_path):
    """构建期文件(requirements*.txt / VERSION / packaging/)不进包,不该被扫。

    暂存目录里 packaging/ 是构建脚本目录,requirements*.txt 是构建期
    依赖清单——它们都不进产物,扫它们只会制造噪音。
    """
    mod = _load_scanner()
    stage = tmp_path / "bili-build-xxx"
    (stage / "packaging").mkdir(parents=True)
    (stage / "requirements.txt").write_text(
        f"# {FAKE_HOME}\n", encoding="utf-8")
    (stage / "VERSION").write_text("2.13.0\n", encoding="utf-8")

    problems = mod.scan_source_tree(stage, [], [])
    assert not problems, \
        f"构建期文件不该被扫(会制造噪音): {problems}"


def test_source_tree_scan_blocks_forbidden_names(tmp_path):
    """暂存目录里混进禁入目录/文件也要被拦(暂存白名单是第一闸,扫描是兜底)。"""
    mod = _load_scanner()
    stage = tmp_path / "bili-build-xxx"
    stage.mkdir()
    (stage / "data").mkdir()
    (stage / "data" / "tasks.json").write_text("{}", encoding="utf-8")
    problems = mod.scan_source_tree(stage, [], [])
    assert any("data" in p for p in problems)


def test_source_tree_scan_is_clean_on_current_repo_runtime_files(tmp_path):
    """当前仓库的运行时文件本身必须干净(否则这道闸会立刻把构建打红)。

    只扫会被打进包的那部分:根目录 *.py 与 templates/ static/。
    """
    mod = _load_scanner()
    stage = tmp_path / "stage"
    stage.mkdir()
    runtime = ["app.py", "desktop.py", "runtime_paths.py", "config.py",
               "storage.py", "downloader.py", "online.py", "taskstore.py"]
    for name in runtime:
        source = BASE / name
        if source.is_file():
            (stage / name).write_text(source.read_text(encoding="utf-8"),
                                      encoding="utf-8")
    for name in ("templates", "static"):
        source = BASE / name
        if source.is_dir():
            import shutil
            shutil.copytree(source, stage / name)

    problems = mod.scan_source_tree(stage, [], [])
    assert not problems, f"仓库当前运行时文件必须干净: {problems}"


# ---------------------------------------------------------------------------
# 3. 二进制层:豁免只认上游特征
# ---------------------------------------------------------------------------

def test_upstream_binary_exemptions_still_hold(tmp_path):
    """上游第三方二进制的豁免仍然成立(不许回潮成误报)。

    覆盖:.so / .dylib / Python.framework / 内置 ffmpeg / 上游 Windows
    运行时(libcrypto / vcruntime / WebView2 载荷)。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    internal = root / "_internal"
    (internal / "lib").mkdir(parents=True)
    (internal / "lib" / "x.so").write_bytes(b"\x00\xff" + UPSTREAM_HOME.encode() + b"\x00")
    (internal / "lib" / "y.dylib").write_bytes(b"\x00\xff" + UPSTREAM_HOME.encode() + b"\x00")
    (internal / "bin").mkdir(parents=True)
    (internal / "bin" / "ffmpeg").write_bytes(
        b"\x00\xff--prefix=/home/builder/local\x00")
    (internal / "lib" / "libcrypto.3.dll").write_bytes(
        b"\x00\xff" + FAKE_HOME_WIN.encode() + b"\x00")
    (internal / "lib" / "vcruntime140.dll").write_bytes(
        b"\x00\xff" + FAKE_HOME_WIN.encode() + b"\x00")
    webview = internal / "webview" / "lib" / "runtimes" / "win-x64" / "native"
    webview.mkdir(parents=True)
    (webview / "WebView2Loader.dll").write_bytes(
        b"\x00\xff" + FAKE_HOME_WIN.encode() + b"\x00")
    fw = root / "Python.framework" / "V" / "3.13"
    fw.mkdir(parents=True)
    (fw / "upstream.py").write_text(f"# co_filename {UPSTREAM_HOME}/make/x",
                                     encoding="utf-8")

    assert mod.scan_binary(root, ["/home/builder", UPSTREAM_HOME]) == [], \
        "上游 .so/.dylib/ffmpeg 仍要豁免"
    assert mod.scan_binary(root, [FAKE_HOME_WIN]) == [], \
        "上游 Windows 运行时(libcrypto/vcruntime/WebView2)仍要豁免"
    assert mod.scan_text(root, [UPSTREAM_HOME], []) == [], \
        "Python.framework 里的上游 .py 仍要豁免"


def test_own_binary_still_scanned(tmp_path):
    """自家产物里的二进制必须被扫(豁免不得回潮成「整个 _internal 都跳过」)。

    回归(2026-11-23 遗留项 18):豁免曾按「_internal/ 位置」一刀切,
    静态资源里的家目录路径全漏检。现在豁免只认上游特征。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    internal = root / "_internal" / "static"
    internal.mkdir(parents=True)
    # 可打印占比要低于 is_probably_text 的 0.85 阈值,否则会被文本层接手
    (internal / "blob").write_bytes(
        b"\x00\xff" * 20 + f"path={FAKE_HOME}/token".encode() + b"\x00" * 20)

    problems = mod.scan_binary(root, [FAKE_HOME])
    assert problems, "_internal 下的自家二进制必须被二进制层扫到"
    assert any(FAKE_HOME in p for p in problems)


def test_dll_and_bin_are_no_longer_skipped_whole_class(tmp_path):
    """.dll / .bin 不再被整类跳过——只认上游特征。

    原实现里 `.dll`/`.bin` 从不读内容,`.so`/`.dylib`/`.pyd` 先被豁免:
    本机产物 180 个文件里 107 个被豁免,自家代码与 Windows 运行时
    一起看不见。现在只有**上游特征**的文件才豁免。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    internal = root / "_internal" / "custom"
    internal.mkdir(parents=True)
    (internal / "ours.dll").write_bytes(
        b"\x00\xff" * 20 + f"path={FAKE_HOME}/token".encode() + b"\x00" * 20)
    (internal / "ours.bin").write_bytes(
        b"\x00\xff" * 20 + f"path={FAKE_HOME}/token".encode() + b"\x00" * 20)

    problems = mod.scan_binary(root, [FAKE_HOME])
    assert len(problems) >= 2, \
        f"自家 .dll/.bin 必须被扫(不能整类跳过): {problems}"


def test_native_suffix_matching_is_exact_not_substring(tmp_path):
    """原生模块判定用精确后缀,不能按路径片段 —— 否则自家文件误伤。

    `tabs.something.js` 这类自家文件名字符串含 ".so",按片段匹配会被
    当成原生模块跳过。
    """
    mod = _load_scanner()
    assert not mod.is_upstream_binary("Contents/MacOS/_internal/static/js/tabs.something.js"), \
        "自家 JS 文件名含 .so 片段不得被当原生模块豁免"
    assert mod.is_upstream_binary("Contents/MacOS/_internal/lib/x.so")
    assert mod.is_upstream_binary("Contents/MacOS/_internal/lib/y.dylib")
    assert mod.is_upstream_binary("Contents/MacOS/_internal/lib/z.pyd")


def test_terminal_notifier_upstream_payload_is_exempt(tmp_path):
    """pync 附带的 terminal-notifier.app 是上游二进制,必须豁免。

    实测(2026-11-30 TECH-04):该二进制里烙着上游构建者路径
    /Users/julien。它会被 TECH-12 收进产物(通知功能),
    不豁免就会把 mac 包打成红的 —— 而这条路径与开发者无关。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    app = (root / "_internal" / "pync" / "vendor" / "terminal-notifier-2.0.0"
           / "terminal-notifier.app" / "Contents" / "MacOS")
    app.mkdir(parents=True)
    (app / "terminal-notifier").write_bytes(
        b"\x00\xff" * 20 + b"built-by=/Users/julien/Desktop/x" + b"\x00" * 20)

    assert mod.scan_binary(root, ["/Users/julien"]) == [], \
        "上游 terminal-notifier 必须豁免(TECH-12 会把它收进产物)"


def test_upstream_framework_modules_are_exempt(tmp_path):
    """mac .app 的 Frameworks/ 下的系统框架模块必须豁免。

    实测:AppKit/Foundation/Quartz/WebKit/CoreFoundation/objc 的
    .so 里都烙着上游构建者路径(/Users/ronald),与开发者无关。
    """
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader.app"
    for name in ("AppKit", "Foundation", "WebKit", "objc"):
        d = root / "Contents" / "MacOS" / "_internal" / name
        d.mkdir(parents=True)
        (d / f"_{name}.cpython-314-darwin.so").write_bytes(
            b"\x00\xff" * 20 + b"built-by=/Users/ronald/Desktop/x" + b"\x00" * 20)
    assert mod.scan_binary(root, ["/Users/ronald"]) == [], \
        "上游系统框架模块必须豁免"


# ---------------------------------------------------------------------------
# 4. canary:扫描器必须真的会失败
# ---------------------------------------------------------------------------

def _run_scanner(args, cwd=None):
    """跑扫描器并返回退出码(用真实解释器,验证 CLI 契约)。"""
    return subprocess.run(
        [sys.executable, str(SCANNER)] + args,
        cwd=str(cwd) if cwd else None,
        capture_output=True, text=True)


def test_canary_home_path_makes_scanner_exit_nonzero(tmp_path):
    """含家目录样式路径的文件 → 扫描器非零退出。

    这条是「扫描器没有空转」的证明:CI 上 `data/` 不入库,动态推导的
    关键词接近空集,若扫描器恒返回 0,整个隐私闸门就是装饰。
    """
    canary = tmp_path / "canary"
    canary.mkdir()
    (canary / "probe.txt").write_text(
        f'LEAK = "{FAKE_HOME}/Desktop/secret"\n', encoding="utf-8")

    result = _run_scanner([str(canary)])
    assert result.returncode != 0, \
        "canary 必须让扫描器非零退出(否则扫描是空转)"
    assert "家目录" in result.stderr or "家目录" in result.stdout


def test_clean_artifact_exits_zero(tmp_path):
    """干净产物必须 0 退出(canary 有效性的另一半:绿灯也要正常亮)。"""
    root = tmp_path / "BiliDownloader"
    internal = root / "_internal" / "static"
    internal.mkdir(parents=True)
    (internal / "app.css").write_text("body{margin:0}", encoding="utf-8")
    result = _run_scanner([str(root)])
    assert result.returncode == 0, \
        f"干净产物必须通过: {result.stdout} {result.stderr}"


def test_home_prefix_only_allowed_for_generic_ci_accounts(monkeypatch):
    """本机家目录只在账户名是通用 CI 账户时才进豁免前缀。

    回归(2026-12-07):旧实现无条件把 Path.home() 加进 DEFAULT_ALLOW_PREFIXES,
    开发机上开发者自己的家目录路径因此被放行——本机构建时源码里硬编码
    自己的家目录也能「扫描通过」。home 全部打桩,不依赖任何真实用户名。

    断言必须与平台无关(2026-12-08 发版实测):Windows 上 pathlib 把
    ``/home/runner`` 规范化成 ``\\home\\runner``,``_home_prefixes`` 输出
    ``\\home\\runner\\`` 是**正确**行为——扫描器只关心「带尾分隔符的本机
    家目录前缀」,POSIX/NTFS 两种分隔符形态都合法。期望值改为「该平台
    真实会产生的那一种」,不再锁死 POSIX 形态;发版闸门(win-x64)验证过
    旧断言在 Windows 上必红。
    """
    import pathlib
    from pathlib import PureWindowsPath

    def prefixes_for(home_text):
        monkeypatch.setattr(pathlib.Path, "home", lambda: pathlib.Path(home_text))
        return _load_scanner()._home_prefixes()

    def with_trailing_sep(pure):
        text = str(pure)
        sep = chr(92) if chr(92) in text else "/"
        return text + ("" if text.endswith(sep) else sep)

    assert prefixes_for("/home/runner") == \
        [with_trailing_sep(PureWindowsPath("/home/runner")) \
         if str(pathlib.Path("/x")) != "/x" else "/home/runner/"]
    assert prefixes_for("C:\\Users\\runneradmin") == \
        ["C:\\Users\\runneradmin\\"]
    # 开发者自己的账户名:不放行
    assert prefixes_for("/Users/some-developer") == []
    assert prefixes_for("/home/some-developer") == []
    assert prefixes_for("C:\\Users\\some-developer") == []


def test_scanner_is_not_blind_to_build_machine_own_home(tmp_path, monkeypatch):
    """端到端:构建机家目录是非通用账户名时,含该家目录路径的文件必须被拦。

    对照实验(2026-12-07):同一份文件,旧实现在真实 HOME 下 exit 0、换假
    HOME 立刻 exit 1。这里把 Path.home 打成「非通用账户名」并重新加载
    扫描器(让它按这个家目录算 DEFAULT_ALLOW_PREFIXES),再走真实的文本层。
    """
    import pathlib

    stage = tmp_path / "stage"
    stage.mkdir()

    def problems_for(home_text):
        monkeypatch.setattr(pathlib.Path, "home", lambda: pathlib.Path(home_text))
        (stage / "app.py").write_text(
            f'DEFAULT = "{home_text}/Desktop/secret.png"\n', encoding="utf-8")
        mod = _load_scanner()
        return mod.scan_text(stage, [], mod.DEFAULT_ALLOW_PREFIXES)

    assert problems_for("/Users/some-developer"), "构建机自己的家目录路径必须被拦"
    assert problems_for("C:\\Users\\some-developer"), "Windows 形态同样要拦"
    # CI 通用账户照旧放行:否则每个包都会被上游二进制里烙的构建路径打红
    assert problems_for("/home/runner") == []


def test_self_check_runs_green_on_this_machine():
    """--self-check(构建脚本调用):用真实家目录验一次,退出码 0。"""
    result = _run_scanner(["--self-check"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[通过]" in result.stdout


def test_self_check_turns_red_when_scanner_is_blind(monkeypatch):
    """扫描器对自己的家目录失明时,--self-check 必须返回 1(让构建失败)。"""
    import os
    import pathlib

    # 桩必须是「平台原生可用」的家目录形态(2026-12-08 发版 CI 实测):
    # Windows 上 pathlib.Path("/Users/some-developer") 是 WindowsPath,str()
    # 得到不带盘符的 \Users\some-developer —— HOME_PATH_PATTERNS 的 POSIX
    # 模式(要前导 /)与 Windows 模式(要盘符)都抓不到,canary 变成谁也
    # 匹配不上的字符串,self_check 在「应拦下」分支反而报失明。POSIX 用
    # /Users 形态、Windows 用带盘符形态,与真实两平台一致。
    if os.name == "nt":
        fake_home = pathlib.Path("C:\\Users\\some-developer")
        fake_prefix = "C:\\Users\\some-developer\\"
    else:
        fake_home = pathlib.Path("/Users/some-developer")
        fake_prefix = "/Users/some-developer/"

    monkeypatch.setattr(pathlib.Path, "home", lambda: fake_home)
    mod = _load_scanner()
    assert mod.self_check() == 0

    # 复现旧实现的失明:把本机家目录硬塞回豁免前缀
    mod.DEFAULT_ALLOW_PREFIXES = list(mod.DEFAULT_ALLOW_PREFIXES) + [
        fake_prefix]
    assert mod.self_check() == 1


def test_build_script_has_canary_self_check():
    """构建脚本里必须有 canary 自检(且 canary 是临时生成、用完即删)。"""
    src = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "canary" in src.lower(), "构建脚本必须做 canary 自检"
    assert "--source-tree" in src, \
        "构建脚本必须在编译前扫暂存源码树(自家代码的唯一可见处)"
    assert "--project-dir" in src, \
        "构建脚本要显式传项目目录(打包时 cwd 是随机名的暂存目录)"
    # canary 必须用完即删:脚本里要有删除它的动作
    assert "rm -rf" in src and "CANARY_DIR" in src, "canary 必须被删除"
    # canary 文件不能进仓库:脚本里不能出现把 canary 写进仓库根的动作
    assert 'CANARY_DIR="$ROOT' not in src, "canary 不能写进仓库目录"
    # 假用户名的 canary 测不出「本机家目录被豁免」:构建脚本还要用真实家目录自检一次
    assert "--self-check" in src, "构建脚本必须跑扫描器的 --self-check(真实家目录)"


def test_build_script_scans_source_tree_before_compile():
    """暂存源码扫描必须发生在 PyInstaller 之前。

    顺序反了就没意义:编译之后源码已经进了 PYZ,扫描器看不见。
    """
    src = BUILD_SCRIPT.read_text(encoding="utf-8")
    scan_at = src.find("--source-tree")
    # 找真正的构建调用(不是注释里提到 PyInstaller 的那句解释)
    build_at = src.find("-m PyInstaller")
    assert scan_at != -1, "构建脚本必须有暂存源码扫描"
    assert build_at != -1, "构建脚本必须调 PyInstaller"
    assert scan_at < build_at, "暂存源码扫描必须在 PyInstaller 之前"


def test_container_resources_are_scanned(tmp_path):
    """进容器但不在被扫目录里的文件(pkg 安装向导资源)也要被扫。

    dmg / Windows exe 的容器内容就是被扫过的目录,但 mac 的 .pkg 额外
    带了 distribution.xml / welcome.html / conclusion.html 与图标——
    它们不在 .app 里,产物扫描看不见,却随安装包发给用户。
    """
    mod = _load_scanner()
    stage = tmp_path / "stage"
    (stage / "packaging" / "pkg").mkdir(parents=True)
    (stage / "packaging" / "pkg" / "welcome.html").write_text(
        f"<p>{FAKE_HOME}</p>\n", encoding="utf-8")

    problems = mod.scan_container_resources(stage, [], [])
    assert problems, "pkg 的安装向导资源必须被扫"
    assert any(FAKE_HOME in p for p in problems)


def test_container_resources_clean_on_current_repo(tmp_path):
    """仓库当前的容器资源必须干净(否则构建会立刻红)。"""
    mod = _load_scanner()
    problems = mod.scan_container_resources(BASE, [], [])
    assert not problems, f"当前容器资源必须干净: {problems}"


def test_build_script_is_bash32_compatible():
    """scripts/ 的规范:bash 3.2 兼容(不用 mapfile/关联数组/[[ -v ]])。"""
    src = BUILD_SCRIPT.read_text(encoding="utf-8")
    for banned in ("mapfile", "readarray", "declare -A", "local -A", ";&"):
        assert banned not in src, f"bash 3.2 不支持 {banned}"


# ---------------------------------------------------------------------------
# 5. 扫描器自身不得含开发者个人信息
# ---------------------------------------------------------------------------

def test_scanner_has_no_developer_identity():
    """扫描器里不得写死开发者用户名/家目录名/账号指纹。

    关键词必须**动态推导**:把真实名字写进脚本,等于把个人信息带进仓库。

    检查对象是「当前这台机器的家目录名」——测试本身不写死任何真实
    用户名(那等于把个人信息带进仓库,与被检查的对象犯同一个错)。
    """
    src = SCANNER.read_text(encoding="utf-8")
    home_name = Path.home().name
    if not home_name or home_name.lower() in mod_generic_home_names():
        # CI runner 的家目录是 /home/runner —— 这类通用名字在扫描器里
        # 本来就该出现(它是允许前缀与关键词过滤的依据),不是泄露。
        return
    assert home_name not in src, \
        f"扫描脚本里不能写死当前构建者的家目录名({home_name})"
    # 家目录路径形态同样不许出现具体用户名
    assert f"/Users/{home_name}" not in src
    assert f"/home/{home_name}" not in src


def test_scanner_keeps_required_contract_strings():
    """契约红线:扫描器必须含这些标识(test_app.py 也在断言一部分)。"""
    src = SCANNER.read_text(encoding="utf-8")
    for required in ("data", "docs", "tests", "gui-test-screenshots",
                     ".DS_Store", "HOME_PATH_PATTERNS", "data_dir"):
        assert required in src, f"扫描清单必须保留 {required}"


def test_keywords_are_derived_dynamically(tmp_path):
    """关键词从环境推导,不是写死:换一台机器,关键词跟着变。"""
    mod = _load_scanner()
    project = tmp_path / "my-project-name"
    project.mkdir()
    keywords = mod.collect_keywords([], None, project)
    assert "my-project-name" in keywords, \
        "项目目录名必须被推导成关键词(否则仓库名硬编码拦不住)"


def test_home_path_patterns_still_active(tmp_path):
    """HOME_PATH_PATTERNS 仍是兜底:不依赖关键词也能拦家目录路径。"""
    mod = _load_scanner()
    root = tmp_path / "BiliDownloader"
    root.mkdir()
    (root / "x.txt").write_text(f'p = "{FAKE_HOME}/x"\n', encoding="utf-8")
    problems = mod.scan_text(root, [], [])
    assert problems, "家目录路径必须被文本层拦下"
