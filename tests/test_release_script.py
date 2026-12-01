"""发版脚本的行为级测试(TECH-13)。

这个文件盯 `scripts/release.sh` 与 `scripts/release_notes.py` 的五件事:

1. **切版本后未发布段被重建** —— 原先脚本把「## [未发布]」转成版本段
   就不管了,下一次发版会在「找不到未发布段」处退出。
2. **CHANGELOG 版本段能被正确取到** —— Release 正文就靠它,取错就是
   发出去的 Release 正文写的是上一版内容。
3. **标题能从段内第一个加粗短语提取,没有时有兜底** —— v2.12.0 实测
   标题是空的。
4. **iss 版本字段匹配不到必须报错** —— 原先是静默正则,匹配不上也照样
   发版,于是发出去的 Windows 安装包带着上一个版本号。
5. **发版前有测试闸门、推送是原子的** —— 前者漏了就是「发出去的这一版
   测试是红的」,后者漏了就是「提交在远端、tag 在本地」的重跑地狱。

所有演练都在 **临时目录** 里做:真实的 CHANGELOG.md / VERSION /
README.md / packaging/bilibili.iss 一个字都不许被改(下面有断言)。
"""
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parent.parent
TOOL = BASE / "scripts" / "release_notes.py"
RELEASE_SH = BASE / "scripts" / "release.sh"


def _usable_bash():
    """找一个能真正执行的 bash;没有就返回 None(调用方 skip)。

    为什么要探测而不是直接 ``shutil.which("bash")``:Windows runner 上
    PATH 里的 ``bash`` 可能解析到 WSL 的启动器(System32 下的 bash.exe)
    ——那是 **WSL 的启动器**,未装 WSL 时它返回 1 且输出 UTF-16 乱码,
    看起来像「脚本语法错误」(2026-12-01 CI 实测)。发版脚本本就只在
    维护者的 macOS 上运行,CI 的 Windows/macOS job 只负责出包——所以
    这种情况应当跳过,而不是判成脚本有问题。
    """
    exe = shutil.which("bash")
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "-c", "echo bd-bash-ok"],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return exe if proc.returncode == 0 and "bd-bash-ok" in (proc.stdout or "") else None


BASH = _usable_bash()
requires_bash = pytest.mark.skipif(
    BASH is None, reason="没有可用的 bash(Windows runner 上的 bash 可能是未安装的 WSL 启动器)")


# 演练里要盯住「不能被改」的真实文件。
REAL_FILES = (
    BASE / "CHANGELOG.md",
    BASE / "VERSION",
    BASE / "README.md",
    BASE / "packaging" / "bilibili.iss",
)


def _load_tool():
    """行为级加载 scripts/release_notes.py(非包模块,用 spec 加载)。"""
    spec = importlib.util.spec_from_file_location("release_notes", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rn = _load_tool()


# ---------------------------------------------------------------------------
# 临时目录里的仓库夹具
# ---------------------------------------------------------------------------
CHANGELOG_TEMPLATE = """# CHANGELOG

所有版本的变更记录。

## [未发布]

### ✨ 变更

- **新的下载入口上线了**：面向用户的一句话说明。

### 🐛 修复

- **某个偶发问题修好了**：另一条。

## [v2.13.0] - 2026-11-28
### ✨ 变更

- **旧版的一号条目**：正文。

## [v2.12.0] - 2026-11-24
### ✨ 变更

- **旧版的二号条目**：正文。

[v2.13.0]: https://github.com/EkkoEzio/bilibili-downloader/releases/tag/v2.13.0
[v2.12.0]: https://github.com/EkkoEzio/bilibili-downloader/releases/tag/v2.12.0
"""

README_TEMPLATE = """# bilibili download

本地网页应用。

> **v2.13.0**：旧横幅描述。

## 快速开始
正文。
"""

ISS_TEMPLATE = """#define AppName "B站下载"
#define AppVersion "2.13.0"
#define AppPublisher "bilibili download"
"""


@pytest.fixture()
def repo(tmp_path):
    """在临时目录里搭一个「像仓库」的最小夹具。"""
    (tmp_path / "packaging").mkdir()
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG_TEMPLATE, encoding="utf-8")
    (tmp_path / "VERSION").write_text("2.13.0\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(README_TEMPLATE, encoding="utf-8")
    (tmp_path / "packaging" / "bilibili.iss").write_text(ISS_TEMPLATE, encoding="utf-8")
    return tmp_path


def _run_tool(*args, cwd=None):
    """跑 release_notes.py,返回 (returncode, stdout, stderr)。"""
    proc = subprocess.run(
        [sys.executable, str(TOOL), *args],
        cwd=str(cwd) if cwd else str(BASE),
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# 1) 切版本后未发布段被重建且在顶部
# ---------------------------------------------------------------------------
def test_cut_rebuilds_unreleased_section_on_top(repo):
    """切版本后顶部要有新的「## [未发布]」段,否则下次发版无处落脚。"""
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc == 0, err

    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text.count(rn.UNRELEASED_HEADING) == 1, "未发布段应恰好有一个"
    unreleased_pos = text.find(rn.UNRELEASED_HEADING)
    first_release = text.find("## [v2.14.0]")
    assert unreleased_pos >= 0 and first_release >= 0
    assert unreleased_pos < first_release, "未发布段必须在所有已发布版本之前"

    # 重建出来的段是空的(只有占位说明),不承载旧版本的正文。
    segment = text[unreleased_pos:first_release]
    assert "新的下载入口上线了" not in segment
    assert "旧版的一号条目" not in segment


def test_cut_promotes_unreleased_to_version_section(repo):
    """未发布段的内容要整体搬进新版本段,不能丢。"""
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc == 0, err

    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [v2.14.0] - 2026-12-01" in text
    assert "新的下载入口上线了" in text
    assert "某个偶发问题修好了" in text
    # 旧的版本段不能被挤掉
    assert "## [v2.13.0] - 2026-11-28" in text
    assert "## [v2.12.0] - 2026-11-24" in text


def test_cut_moves_version_body_to_new_unreleased_and_keeps_docs_invariants(repo):
    """切完版本,tests/test_docs.py 的四条不变量仍要成立。"""
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc == 0, err
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")

    # (1) 版本段唯一且降序
    versions = [m.group(1) for m in rn._VERSION_HEADING_RE.finditer(text)]
    assert versions == ["2.14.0", "2.13.0", "2.12.0"]
    assert len(versions) == len(set(versions))

    # (2) 未发布段在最顶
    assert text.find(rn.UNRELEASED_HEADING) < text.find("## [v2.14.0]")

    # (3) 每个已发布版本都有底部链接引用
    for v in versions:
        assert f"[v{v}]: https://github.com/EkkoEzio/bilibili-downloader/releases/tag/v{v}" \
            in text, f"v{v} 缺底部链接引用"

    # (4) README 横幅 = CHANGELOG 最新版本
    readme = (repo / "README.md").read_text(encoding="utf-8")
    banner = rn._BANNER_RE.search(readme[:600])
    assert banner and banner.group(0) == "**v2.14.0**"


def test_cut_syncs_version_readme_and_iss(repo):
    """四处版本号一起改。"""
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc == 0, err
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == "2.14.0"
    assert '**v2.14.0**' in (repo / "README.md").read_text(encoding="utf-8")
    assert '#define AppVersion "2.14.0"' in \
        (repo / "packaging" / "bilibili.iss").read_text(encoding="utf-8")


def test_cut_without_unreleased_section_fails(repo):
    """没有未发布段 → 明确失败,不是静默发一个空版本。"""
    changelog = repo / "CHANGELOG.md"
    changelog.write_text(
        changelog.read_text(encoding="utf-8").replace("## [未发布]", "## [v9.9.9]"),
        encoding="utf-8")
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc != 0
    assert "未发布" in err
    # 失败时不应改任何文件
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == "2.13.0"


def test_cut_with_misplaced_unreleased_section_fails(repo):
    """未发布段不在顶部 → 明确失败(否则切出来的版本段顺序会乱)。"""
    changelog = repo / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    head, sep, tail = text.partition("## [未发布]")
    # 把未发布段搬到 v2.13.0 之后
    body, sep2, rest = tail.partition("## [v2.13.0]")
    changelog.write_text(
        head + sep2 + rest.rstrip("\n") + "\n\n" + sep + body,
        encoding="utf-8")
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc != 0
    assert "未发布" in err
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == "2.13.0"


def test_cut_with_empty_unreleased_section_fails(repo):
    """未发布段只有占位说明(等于没写) → 明确失败。"""
    changelog = repo / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    head, sep, tail = text.partition("## [未发布]")
    body, sep2, rest = tail.partition("## [v2.13.0]")
    changelog.write_text(
        head + "## [未发布]\n\n" + rn.UNRELEASED_PLACEHOLDER + "\n\n" + sep2 + rest,
        encoding="utf-8")
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc != 0
    assert "未发布" in err


def test_cut_dry_run_does_not_write(repo):
    """--dry-run 只算不写。"""
    before = {p: p.read_bytes() for p in
              (repo / "CHANGELOG.md", repo / "VERSION", repo / "README.md",
               repo / "packaging" / "bilibili.iss")}
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo),
                              "--date", "2026-12-01", "--dry-run")
    assert rc == 0, err
    assert "## [v2.14.0]" in out, "dry-run 应打印将要发生的 diff"
    for path, blob in before.items():
        assert path.read_bytes() == blob, f"{path} 被 dry-run 改了"


# ---------------------------------------------------------------------------
# 2) CHANGELOG 版本段被正确取到(供 Release 正文用)
# ---------------------------------------------------------------------------
def test_find_version_section_returns_only_that_version():
    text = CHANGELOG_TEMPLATE
    section = rn.find_version_section(text, "2.13.0")
    assert section is not None
    assert "旧版的一号条目" in section
    assert "旧版的二号条目" not in section, "不应串到别的版本段"
    # 段尾的底部链接引用不算正文
    assert "releases/tag/v2.13.0" not in section


def test_find_version_section_missing_returns_none():
    assert rn.find_version_section(CHANGELOG_TEMPLATE, "9.9.9") is None


def test_find_version_section_strips_only_trailing_link_refs():
    """段尾的底部链接引用要被剥掉,但正文中间的不能被吃掉。"""
    text = ("## [v1.0.0] - 2026-01-01\n"
            "### 正文\n\n"
            "- **条目**：说明。\n"
            "\n"
            "[v1.0.0]: https://example.com/releases/tag/v1.0.0\n"
            "[v0.9.0]: https://example.com/releases/tag/v0.9.0\n")
    section = rn.find_version_section(text, "1.0.0")
    assert "条目" in section
    assert "releases/tag/v1.0.0" not in section
    assert "releases/tag/v0.9.0" not in section


def test_find_version_section_on_real_changelog():
    """真实 CHANGELOG 的最新版本段能被取到,正文不含底部链接引用。"""
    changelog = (BASE / "CHANGELOG.md").read_text(encoding="utf-8")
    version = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    section = rn.find_version_section(changelog, version)
    assert section is not None, f"真实 CHANGELOG 里应能找到 v{version} 段"
    assert section.strip(), "版本段正文不应为空"
    assert "releases/tag/" not in section, "正文不应含底部链接引用"
    title = rn.build_title(version, section)
    assert title.startswith(f"v{version} · ")
    assert len(title.split("· ", 1)[1]) > 0, "标题不应为空"


def test_previous_version_picks_the_older_one():
    assert rn.previous_version(CHANGELOG_TEMPLATE, "2.13.0") == "2.12.0"
    assert rn.previous_version(CHANGELOG_TEMPLATE, "2.12.0") is None


# ---------------------------------------------------------------------------
# 3) 标题:段内第一个加粗短语;没有时有兜底
# ---------------------------------------------------------------------------
def test_title_from_first_bold_phrase():
    section = rn.find_version_section(CHANGELOG_TEMPLATE, "2.13.0")
    assert rn.build_title("2.13.0", section) == "v2.13.0 · 旧版的一号条目"


def test_title_takes_the_first_bold_phrase_not_the_last():
    section = "### ✨ 变更\n\n- **第一条**：说明。\n- **第二条**：说明。\n"
    assert rn.build_title("2.14.0", section) == "v2.14.0 · 第一条"


def test_title_falls_back_when_no_bold_phrase():
    """段里没有加粗短语 → 兜底到第一条列表项的文字。"""
    section = "### ✨ 变更\n\n- 普通条目：说明。\n"
    title = rn.build_title("2.14.0", section)
    assert title.startswith("v2.14.0 · ")
    assert "普通条目" in title


def test_title_never_empty_when_section_has_no_content():
    """完全没内容时也不能给出空标题(v2.12.0 实测漏过一次)。"""
    title = rn.build_title("2.14.0", "")
    assert title.strip() == "v2.14.0 · 更新说明"


def test_notes_command_writes_title_and_body(repo):
    rc, out, err = _run_tool("notes", "2.13.0", "--root", str(repo),
                              "--title-file", str(repo / "t.txt"),
                              "--body-file", str(repo / "b.md"))
    assert rc == 0, err
    title = (repo / "t.txt").read_text(encoding="utf-8").strip()
    body = (repo / "b.md").read_text(encoding="utf-8")
    assert title == "v2.13.0 · 旧版的一号条目"
    assert "旧版的一号条目" in body
    assert "compare/v2.12.0...v2.13.0" in body


def test_notes_command_json_output(repo):
    rc, out, err = _run_tool("notes", "2.13.0", "--root", str(repo), "--format", "json")
    assert rc == 0, err
    import json
    data = json.loads(out)
    assert data["title"] == "v2.13.0 · 旧版的一号条目"
    assert "旧版的一号条目" in data["body"]


def test_notes_command_writes_github_output(repo):
    """CI 的 release job 用 GITHUB_OUTPUT 传标题与正文。"""
    out_file = repo / "gh_output.txt"
    rc, out, err = _run_tool("notes", "2.13.0", "--root", str(repo),
                              "--github-output", str(out_file))
    assert rc == 0, err
    content = out_file.read_text(encoding="utf-8")
    assert "title<<" in content and "body<<" in content
    assert "旧版的一号条目" in content


def test_notes_command_fails_on_missing_version(repo):
    rc, out, err = _run_tool("notes", "9.9.9", "--root", str(repo))
    assert rc != 0
    assert "9.9.9" in err


# ---------------------------------------------------------------------------
# 4) iss 版本字段匹配不到时报错而不是静默通过
# ---------------------------------------------------------------------------
def test_iss_version_match_failure_is_loud():
    """iss 里没有 AppVersion → 报错,不能静默发出去。"""
    with pytest.raises(rn.ReleaseError) as exc:
        rn.sync_iss_version("#define AppName \"x\"\n", "2.14.0")
    assert "bilibili.iss" in str(exc.value)
    assert "AppVersion" in str(exc.value)


def test_iss_version_ambiguous_is_loud():
    """两行 AppVersion → 报错(不知道该改哪一行)。"""
    content = "#define AppVersion \"2.13.0\"\n#define AppVersion \"2.12.0\"\n"
    with pytest.raises(rn.ReleaseError):
        rn.sync_iss_version(content, "2.14.0")


def test_iss_version_sync_ok():
    out = rn.sync_iss_version(ISS_TEMPLATE, "2.14.0")
    assert '#define AppVersion "2.14.0"' in out
    assert out.count("AppVersion") == 1


def test_cut_fails_when_iss_has_no_version_field(repo):
    """走整条命令:iss 缺字段 → 非零退出,其余文件也不该被改。"""
    (repo / "packaging" / "bilibili.iss").write_text(
        '#define AppName "B站下载"\n', encoding="utf-8")
    rc, out, err = _run_tool("cut", "2.14.0", "--root", str(repo), "--date", "2026-12-01")
    assert rc != 0
    assert "bilibili.iss" in err
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == "2.13.0"
    assert "## [v2.14.0]" not in (repo / "CHANGELOG.md").read_text(encoding="utf-8")


def test_readme_banner_match_failure_is_loud():
    with pytest.raises(rn.ReleaseError):
        rn.sync_readme_banner("# 标题\n\n没有横幅。\n", "2.14.0")


# ---------------------------------------------------------------------------
# 5) release.sh 的闸门与原子推送(静态 + 行为)
# ---------------------------------------------------------------------------
def _release_sh_text():
    return RELEASE_SH.read_text(encoding="utf-8")


@requires_bash
def test_release_sh_is_syntactically_valid():
    """bash 3.2 语法检查(系统 bash 就是 3.2)。"""
    proc = subprocess.run([BASH, "-n", str(RELEASE_SH)],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr


def test_release_sh_runs_full_test_suite_before_bump():
    """发版前必须跑全量 pytest,且位置在切版本之前。"""
    src = _release_sh_text()
    assert "-m pytest tests/ -q" in src, "发版前必须跑全量测试"
    pytest_at = src.index("-m pytest tests/ -q")
    cut_at = src.index('"$NOTES_TOOL" cut')
    assert pytest_at < cut_at, "测试闸门必须在切版本(bump)之前"


def test_release_sh_uses_atomic_push():
    """main 与 tag 一次推,要么都成要么都不成。"""
    src = _release_sh_text()
    assert "git push --atomic origin main" in src
    assert "git push origin main\n" not in src.replace(
        "git push --atomic origin main", ""), "不应再有非原子的分步 push"


def test_release_sh_push_failure_prints_recovery_steps():
    """原子推送失败要给出可读提示与恢复步骤。"""
    src = _release_sh_text()
    assert "恢复" in src
    assert "git tag -d" in src


@requires_bash
def test_release_sh_never_silently_ignores_iss_mismatch():
    """iss 版本同步失败必须中断(脚本里走的是 release_notes.py 的严格实现)。"""
    src = _release_sh_text()
    assert "release_notes.py" in src or "NOTES_TOOL" in src
    # 脚本自身不再内联静默正则
    assert "re.sub(r'(#define AppVersion" not in src


@requires_bash
def test_release_script_rejects_skip_tests_without_no_git():
    """--skip-tests 只允许演练模式用。"""
    proc = subprocess.run(
        [BASH, str(RELEASE_SH), "--skip-tests"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(BASE))
    assert proc.returncode != 0
    assert "skip-tests" in proc.stderr


@requires_bash
def test_release_script_dry_run_does_not_touch_real_repo():
    """--dry-run 在真实仓库里跑一遍也不能改任何文件。"""
    before = {p: p.read_bytes() for p in REAL_FILES}
    proc = subprocess.run(
        [BASH, str(RELEASE_SH), "--dry-run", "9.9.9"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(BASE))
    for path, blob in before.items():
        assert path.read_bytes() == blob, f"{path} 被 --dry-run 改了"
    # 演练要么暴露「发版物料没准备好」(非零退出),要么完整演练一遍并说清
    # 版本号怎么变。**不要依赖仓库当前有没有「## [未发布]」段**——那是
    # 仓库状态,不是发版脚本的行为;仓库里有未发布段时演练本就该成功。
    assert proc.returncode != 0 or "9.9.9" in proc.stdout, (
        "演练成功时必须给出计划中的版本号(9.9.9);既没失败也没说清要做什么,"
        f"演练是空的:\n{proc.stdout[-1500:]}")


# ---------------------------------------------------------------------------
# 7) release.sh 整段跑一遍(临时仓库)
# ---------------------------------------------------------------------------
def _make_shell_repo(tmp_path):
    """搭一个能被 release.sh 认得的最小仓库(含 scripts/ 与 tests/)。"""
    root = tmp_path / "repo"
    (root / "packaging").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "tests").mkdir()
    (root / "CHANGELOG.md").write_text(CHANGELOG_TEMPLATE, encoding="utf-8")
    (root / "VERSION").write_text("2.13.0\n", encoding="utf-8")
    (root / "README.md").write_text(README_TEMPLATE, encoding="utf-8")
    (root / "packaging" / "bilibili.iss").write_text(ISS_TEMPLATE, encoding="utf-8")
    # 测试闸门要能在这临时仓库里找到「测试」。
    (root / "tests" / "test_dummy.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    # 脚本本体与工具复制过去(脚本按自身位置推算 ROOT)。
    shutil.copy2(RELEASE_SH, root / "scripts" / "release.sh")
    shutil.copy2(TOOL, root / "scripts" / "release_notes.py")
    return root


@requires_bash
def test_release_sh_no_git_rehearsal_in_temp_repo(tmp_path):
    """整段跑 release.sh --no-git:四个文件落地、未发布段重建、不碰 git。"""
    root = _make_shell_repo(tmp_path)
    proc = subprocess.run(
        [BASH, str(root / "scripts" / "release.sh"), "--no-git", "--skip-tests", "2.14.0"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(root))
    assert proc.returncode == 0, proc.stdout + proc.stderr

    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [v2.14.0]" in changelog
    assert changelog.index("## [未发布]") < changelog.index("## [v2.14.0]")
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == "2.14.0"
    assert '**v2.14.0**' in (root / "README.md").read_text(encoding="utf-8")
    assert '#define AppVersion "2.14.0"' in \
        (root / "packaging" / "bilibili.iss").read_text(encoding="utf-8")

    # 没有 git 仓库 → 不能因为 git 步骤炸掉(演练模式不碰 git)
    assert "演练结束" in proc.stdout


@requires_bash
def test_release_sh_dry_run_in_temp_repo_writes_nothing(tmp_path):
    """--dry-run:不写文件、不跑测试。"""
    root = _make_shell_repo(tmp_path)
    before = {p: p.read_bytes() for p in
              (root / "CHANGELOG.md", root / "VERSION", root / "README.md",
               root / "packaging" / "bilibili.iss")}
    proc = subprocess.run(
        [BASH, str(root / "scripts" / "release.sh"), "--dry-run", "2.14.0"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(root))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "演练结束" in proc.stdout
    for path, blob in before.items():
        assert path.read_bytes() == blob, f"{path} 被 --dry-run 改了"


def test_release_sh_runs_tests_in_temp_repo(tmp_path):
    """真发版路径上,脚本会先跑 tests/ 下的全量测试。

    用 BD_PYTHON 指定带 pytest 的解释器(临时仓库里没有 .venv,
    脚本会退到系统 python3——那台机器上没装 pytest,会在闸门处
    明确报错,那正是「找不到能跑测试的解释器」这条路径)。
    """
    root = _make_shell_repo(tmp_path)
    # 放一个会红的测试:发版必须被它拦住。
    (root / "tests" / "test_failing.py").write_text(
        "def test_fail():\n    assert False, '故意红'\n", encoding="utf-8")
    env = dict(os.environ, BD_PYTHON=sys.executable)
    proc = subprocess.run(
        [BASH, str(root / "scripts" / "release.sh"), "--no-git", "2.14.0"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(root), env=env)
    assert proc.returncode != 0, "测试红时必须中止发版"
    combined = proc.stdout + proc.stderr
    assert "跑全量测试" in combined, "应先跑测试闸门"
    assert "故意红" in combined, "失败原因应来自测试本身,不是解释器缺失"
    # 中止时不能改任何文件
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == "2.13.0"
    assert "## [v2.14.0]" not in (root / "CHANGELOG.md").read_text(encoding="utf-8")


def test_release_sh_fails_loudly_when_interpreter_has_no_pytest(tmp_path):
    """解释器里没有 pytest → 明确报错,不是让 pytest 命令炸在一堆无关栈上。"""
    root = _make_shell_repo(tmp_path)
    fake = tmp_path / "fake-python"
    fake.write_text(
        "#!/bin/sh\n"
        "# 假装是 python:支持 -c 与脚本调用,但 import pytest 会失败\n"
        "case \"$1\" in\n"
        "  -c) case \"$2\" in *\"import pytest\"*) exit 1 ;; esac; exit 0 ;;\n"
        "esac\n"
        "exec " + sys.executable + " \"$@\"\n",
        encoding="utf-8")
    fake.chmod(0o755)
    env = dict(os.environ, BD_PYTHON=str(fake))
    proc = subprocess.run(
        [BASH, str(root / "scripts" / "release.sh"), "--no-git", "2.14.0"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(root), env=env)
    assert proc.returncode != 0
    assert "pytest" in proc.stdout + proc.stderr


def test_release_sh_notes_tool_is_reachable_from_repo_root(tmp_path):
    """脚本按自身位置找 release_notes.py,临时仓库里也能用。"""
    root = _make_shell_repo(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "release_notes.py"),
         "notes", "2.13.0", "--root", str(root), "--format", "json"],
        capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=str(root))
    assert proc.returncode == 0, proc.stderr
    import json
    assert json.loads(proc.stdout)["title"].startswith("v2.13.0 · ")


# ---------------------------------------------------------------------------
# 6) 真实仓库的文件不许被这些测试改动
# ---------------------------------------------------------------------------
def test_real_repo_files_untouched():
    """仓库里真实的 CHANGELOG/VERSION/README/iss 不该有「演练残留」。

    这些文件由人维护(版本号唯一来源是 VERSION),测试只允许读。
    """
    version = (BASE / "VERSION").read_text(encoding="utf-8").strip()
    assert version.count(".") == 2, f"VERSION 文件格式异常: {version}"

    readme = (BASE / "README.md").read_text(encoding="utf-8")[:600]
    banner = rn._BANNER_RE.search(readme)
    assert banner, "README 顶部应能找到版本横幅"

    changelog = (BASE / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = [m.group(1) for m in rn._VERSION_HEADING_RE.finditer(changelog)]
    assert headings, "CHANGELOG 应有版本段"
    assert headings == sorted(headings, key=lambda v: [int(x) for x in v.split(".")],
                              reverse=True), "版本段应降序"
    assert headings[0] == version, f"CHANGELOG 最新版本 {headings[0]} 与 VERSION {version} 不一致"

    iss = (BASE / "packaging" / "bilibili.iss").read_text(encoding="utf-8")
    m = rn._ISS_VERSION_RE.search(iss)
    assert m, "bilibili.iss 应有 #define AppVersion"
    assert m.group(2) == version, "bilibili.iss 的版本应与 VERSION 一致"


def test_release_notes_tool_is_importable_from_python3():
    """工具本身不依赖第三方库,系统 python3 也能跑。"""
    assert os.path.exists(TOOL)
    proc = subprocess.run(
        [sys.executable, str(TOOL), "next-version", "2.13.0"],
        capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "2.14.0"


def test_tool_file_is_not_packaged_into_the_app():
    """scripts/ 不进安装包,新增脚本不该改变这一点。"""
    spec = (BASE / "packaging" / "bilibili.spec").read_text(encoding="utf-8")
    assert "scripts/" in spec, "spec 应继续把 scripts/ 排除在包外"


@pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")
def test_release_sh_uses_bash3_compatible_syntax():
    """脚本里不得出现 bash 4+ 专有语法(mapfile / ${var,,} / associative array)。"""
    src = _release_sh_text()
    assert "mapfile" not in src
    assert "declare -A" not in src
    assert "${VERSION,,}" not in src
    assert "&>>" not in src
