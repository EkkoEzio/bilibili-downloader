"""服务器模式镜像(Dockerfile / 入口脚本 / CI)的静态契约。

本机没有 docker,构建与启动检查只在 CI 的 docker-smoke job 里跑;这里钉住
「不用构建也能判定」的那部分(2026-12-07 复盘):

1. 进镜像的文件走 COPY 白名单,不再是 `COPY . ./`——此前能不能进镜像全靠
   .dockerignore 的排除清单,漏排一项(本机截图、IDE 目录、设计稿)就把开发者
   的个人信息打进镜像;
2. 白名单漏模块只有真跑镜像才暴露(桌面打包踩过:cleanup.py 漏出白名单,
   冻结产物启动即崩),所以和 tests/test_packaging_whitelist.py 同源,在
   pytest 里先红;
3. 入口脚本必须「root 起动 → 只改挂载根目录属主 → setpriv 降权」,且不能
   退回固定 `USER bd`(compose 首次 up 时挂载目录由 root 建出,应用写不进去)。

全部是读文件 + ast,不依赖 docker,三个平台都能跑。
"""
import ast
import shutil
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DOCKERFILE = BASE / "Dockerfile"
DOCKERIGNORE = BASE / ".dockerignore"
ENTRYPOINT_NAME = "docker-entrypoint.sh"
ENTRYPOINT = BASE / ENTRYPOINT_NAME
CI = BASE / ".github" / "workflows" / "ci.yml"

# 白名单的完整形态:COPY 源 → 目标。加一行 COPY 就要来这里登记一行,
# 「镜像里多了什么」始终是一眼能看完的清单。
EXPECTED_COPIES = [
    ("requirements.txt", "./requirements.txt"),
    ("*.py", "./"),
    ("templates/", "./templates/"),
    ("static/", "./static/"),
    ("VERSION", "./VERSION"),
    (ENTRYPOINT_NAME, "/usr/local/bin/docker-entrypoint.sh"),
]


def _dockerfile_lines():
    text = DOCKERFILE.read_text(encoding="utf-8")
    logical = []
    buffer = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if raw.rstrip().endswith("\\"):
            buffer += raw.rstrip()[:-1] + " "
            continue
        logical.append((buffer + raw).strip())
        buffer = ""
    assert not buffer, "Dockerfile 最后一行以反斜杠结尾(续行没有落点)"
    return logical


def _copies():
    """解析所有 COPY 指令 → [(src, dst), ...],--chown 之类的标志已剔除。"""
    out = []
    for line in _dockerfile_lines():
        parts = line.split()
        if parts[0].upper() != "COPY":
            continue
        args = [p for p in parts[1:] if not p.startswith("--")]
        assert len(args) >= 2, f"COPY 至少要一个源和一个目标: {line}"
        srcs, dst = args[:-1], args[-1]
        out.extend((src, dst) for src in srcs)
    return out


def _root_modules():
    return {p.name for p in BASE.glob("*.py") if p.is_file()}


def _expand(src):
    """COPY 源在仓库里的实际匹配结果(Docker 的通配只认这一层)。"""
    if any(ch in src for ch in "*?["):
        return sorted(BASE.glob(src))
    return [BASE / src]


def _reachable_local_modules(entry="app"):
    """从 entry 出发、静态 import 能到达的根目录模块闭包(ast,不执行代码)。"""
    files = {p.stem: p for p in BASE.glob("*.py") if p.is_file()}
    seen, queue = set(), [entry]
    while queue:
        name = queue.pop()
        if name in seen or name not in files:
            continue
        seen.add(name)
        tree = ast.parse(files[name].read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                targets = [node.module]
            for target in targets:
                root = target.split(".")[0]
                if root in files and root not in seen:
                    queue.append(root)
    return seen


# ---------------------------------------------------------------------------
# 1. COPY 白名单
# ---------------------------------------------------------------------------

def test_dockerfile_has_no_catch_all_copy():
    """`COPY .` 把「进不进镜像」交给 .dockerignore 的排除清单:漏排即泄漏。"""
    for src, _dst in _copies():
        assert src not in (".", "./", "*"), (
            f"Dockerfile 出现了整目录 COPY({src}):进镜像的文件必须走白名单")


def test_copy_whitelist_matches_the_registered_list():
    """白名单就是上面那份清单:多一行少一行都要在这里显式登记。"""
    assert _copies() == EXPECTED_COPIES


def test_every_copy_source_resolves_to_something():
    """写错的 COPY 源会被构建静默跳过(或直接让构建失败),两种都不该等到 CI。"""
    for src, _dst in _copies():
        matches = _expand(src)
        assert matches, f"COPY 源 {src!r} 在仓库里匹配不到任何文件"


def test_every_root_module_is_copied_into_image():
    """根目录每个 .py 都要进镜像:漏一个就是 ModuleNotFoundError、容器起不来。"""
    copied = set()
    for src, _dst in _copies():
        for path in _expand(src):
            copied.add(path.relative_to(BASE).parts[0])
    missing = sorted(_root_modules() - copied)
    assert not missing, (
        f"这些模块没被 Dockerfile 的 COPY 白名单覆盖,镜像里会缺: {missing}")


def test_app_import_closure_is_fully_copied():
    """app.py 静态可达的本地模块闭包必须全部落进 /app 根目录。

    和上一条互补:上一条看「根目录的文件」,这一条看「运行时真正 import 的
    名字」——将来白名单若从 `*.py` 收窄成逐个列举,漏掉传递依赖时这里先红。
    """
    root_level = set()
    for src, dst in _copies():
        for path in _expand(src):
            if dst in ("./", ".") and path.is_file():
                root_level.add(path.name)
    reachable = _reachable_local_modules("app")
    assert "app" in reachable and "downloader" in reachable, "闭包计算失效"
    missing = sorted(name + ".py" for name in reachable
                     if name + ".py" not in root_level)
    assert not missing, (
        f"app.py 运行时会 import 这些模块,但它们没被 COPY 到 /app 根: {missing}")


def test_runtime_assets_keep_source_layout():
    """镜像里保持源码态布局:模板在 /app/templates、静态资源在 /app/static、
    VERSION 在 /app/VERSION(检查更新按源码形态回读它)。"""
    copies = dict(_copies())
    assert copies["templates/"] == "./templates/"
    assert copies["static/"] == "./static/"
    assert copies["VERSION"] == "./VERSION"
    workdir = [line for line in _dockerfile_lines()
               if line.upper().startswith("WORKDIR ")]
    assert workdir == ["WORKDIR /app"], workdir


# ---------------------------------------------------------------------------
# 2. 入口脚本:root 起动 → 改挂载根目录属主 → 降权
# ---------------------------------------------------------------------------

def test_image_starts_as_root_and_uses_entrypoint():
    """固定 `USER bd` 会让入口脚本没权限修挂载目录:必须 root 起动 + ENTRYPOINT。"""
    lines = _dockerfile_lines()
    users = [line for line in lines if line.upper().startswith("USER ")]
    assert users == ["USER root"], (
        f"镜像默认用户必须是 root(入口脚本负责降权),实际: {users}")
    assert 'ENTRYPOINT ["' + ENTRYPOINT_NAME + '"]' in lines
    assert 'CMD ["python", "app.py"]' in lines
    assert any("useradd -u 1000 -g 1000 -m" in line for line in lines), \
        "镜像里要有 uid/gid 1000 的运行用户 bd"


def test_entrypoint_chowns_only_mount_roots_then_drops_privileges():
    text = ENTRYPOINT.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n"), "入口脚本必须是 POSIX sh(dash 不认 bash 语法)"
    assert "\r" not in text, "入口脚本必须是 LF 行尾(镜像里 CRLF 的 shebang 起不来)"
    assert "set -eu" in text
    assert 'chown bd:bd "$dir"' in text, "要以 bd 身份修正挂载根目录的属主"
    assert "chown -R" not in text, (
        "不得递归 chown:下载卷可能很大,也不该擅自改用户已有文件的属主")
    assert "--reuid=1000 --regid=1000" in text, "应用进程必须降到 uid/gid 1000"
    assert "--inh-caps=-all" in text, "降权时要清空可继承 capability"
    assert "HOME=/home/bd" in text, (
        "降权后 HOME 仍是 /root,应用按 ~ 解析的路径会落到写不进去的目录"
    )
    assert 'exec setpriv' in text
    assert text.rstrip().endswith('exec "$@"'), (
        "非 root 起动(docker run --user)时必须原样执行命令")
    for var in ("BD_DATA_DIR", "BD_DOWNLOAD_DIR"):
        assert "${" + var + ":-" in text, (
            f"挂载点要跟随 {var}:用户可能把数据/下载目录指到别的路径")


def test_entrypoint_passes_posix_sh_syntax_check():
    shell = shutil.which("sh") or shutil.which("bash")
    if shell is None:
        import pytest
        pytest.skip("本机没有 POSIX sh(Windows runner 可能没有)")
    proc = subprocess.run([shell, "-n", str(ENTRYPOINT)], capture_output=True,
                          text=True)
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 3. .dockerignore 与 CI
# ---------------------------------------------------------------------------

def test_dockerignore_lists_local_junk():
    """.dockerignore 是第二道兜底:本机隐私关键词表、选型稿、截图、IDE 目录。"""
    entries = {line.strip() for line in
               DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.startswith("#")}
    required = {".git", "data/", "downloads/", "docs/", "tests/", "scripts/",
                "packaging/", "dist/", ".scan_keywords.local",
                "design-demos/", "gui-test-screenshots/", ".idea/", ".vscode/"}
    missing = sorted(required - entries)
    assert not missing, f".dockerignore 缺少这些排除项: {missing}"


def test_ci_builds_and_starts_the_image_when_build_inputs_change():
    """本机没有 docker:构建 + 启动检查只能在 CI 验,且要有超时、受触发判定约束。"""
    text = CI.read_text(encoding="utf-8")
    for asset in ("Dockerfile", ".dockerignore", "docker-compose.yml",
                  ENTRYPOINT_NAME):
        # 正则里的 . 可能被转义成 \. ,两种写法都认(不能用 re.escape:
        # Python 3.7+ 连 - 也转义,和 ci.yml 里的写法对不上)。
        assert (asset + "$" in text
                or asset.replace(".", "\\.") + "$" in text), \
            f"触发判定没有纳入 {asset}"
    start = text.index("\n  docker-smoke:")
    job = text[start:]
    assert "needs: detect-package-changes" in job
    assert "needs.detect-package-changes.outputs.changed == 'true'" in job
    assert "docker build" in job and "docker run" in job
    assert "timeout-minutes:" in job, "容器起不来时要按失败处理,不能挂着 runner"
    assert "if: always()" in job, "无论成败都要清理容器与临时目录"
