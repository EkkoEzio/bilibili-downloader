#!/usr/bin/env python3
"""发版工具:版本段切分、未发布段重建、Release 标题与正文生成。

为什么把这些逻辑放在一个模块里,而不是散在 shell 脚本里:

* **要能单测**。CHANGELOG 的段结构、标题取「段内第一个加粗短语」、
  Inno 脚本的版本字段匹配不到必须报错——这三条都是「静默出错就会发错版」
  的地方,只有拆成纯函数才锁得住。
* **要被 CI 复用**。GitHub Actions 的 release job 要用同一份逻辑生成
  Release 的标题与正文,不能在 workflow 里再抄一遍正则。

只依赖标准库(packaging/ 与 scripts/ 的规范:不引入第三方依赖)。

用法(在项目根目录):
    python3 scripts/release_notes.py next-version 2.13.0
    python3 scripts/release_notes.py cut 2.14.0 --root .
    python3 scripts/release_notes.py cut 2.14.0 --root . --dry-run
    python3 scripts/release_notes.py notes 2.14.0 --title-file t.txt --body-file b.md
    python3 scripts/release_notes.py notes 2.14.0 --format json

失败一律**明确报错并退出非零**:静默跳过正是「发出去的包带着旧版本号」
「Release 标题是空的」这类 bug 当初的形态。
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import json
import re
import sys
import uuid
from pathlib import Path

#: 仓库地址(与 scripts/release.sh 原有口径一致)。
REPO_URL = "https://github.com/EkkoEzio/bilibili-downloader"

#: 未发布段标题。发版时它被转成「## [vX.Y.Z] - 日期」。
UNRELEASED_HEADING = "## [未发布]"

#: 重建未发布段时写下的占位说明。它是**注释**:不渲染,但告诉人
#: 「下一版的改动写在这一段」。切版本时会被剥掉,不会跟着进 Release 正文。
UNRELEASED_PLACEHOLDER = (
    "<!-- 下一版的改动写在这一段;发版脚本会把它转成「## [vX.Y.Z] - 日期」。 -->"
)

#: 版本段标题:「## [v2.13.0] - 2026-11-28」。
_VERSION_HEADING_RE = re.compile(r"^## \[v(\d+\.\d+\.\d+)\]", re.M)

#: 已发布版本号的链接引用:「[v2.13.0]: https://...」。
_LINK_REF_RE = re.compile(r"^\[v(\d+\.\d+\.\d+)\]:\s*http", re.M)

#: README 顶部的版本横幅:「**v2.13.0**」。
_BANNER_RE = re.compile(r"\*\*v\d+\.\d+\.\d+\*\*")

#: Inno Setup 脚本里的版本字段:「#define AppVersion "2.13.0"」。
_ISS_VERSION_RE = re.compile(r'^(#define\s+AppVersion\s+")([^"]*)(")$', re.M)


class ReleaseError(Exception):
    """发版逻辑的可读失败(会被 CLI 打印成「错误:…」并退出非零)。"""


# ---------------------------------------------------------------------------
# 纯逻辑
# ---------------------------------------------------------------------------
def next_version(current: str) -> str:
    """当前版本号的下一个次版本号:2.13.0 → 2.14.0。"""
    parts = current.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ReleaseError(f"当前版本号格式异常: {current}")
    major, minor, _patch = (int(p) for p in parts)
    return f"{major}.{minor + 1}.0"


def iter_sections(text: str):
    """产出 (标题行, 正文) 的二元组,按文件顺序。

    「## 」开头的一行算一个段的边界;「## [v1.x] 历史」这种汇总段也在内
    (它同样会终止前一个版本段的正文)。
    """
    heads = list(re.finditer(r"^##[ \t].*$", text, re.M))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        yield m.group(0), text[m.end():end]


def find_version_section(text: str, version: str) -> str | None:
    """取出 vX.Y.Z 版本段的**正文**(不含标题行);没有这一段返回 None。

    版本段在文件里的位置就是「下一个 ## 标题之前」。段尾若接着底部
    链接引用区(Keep a Changelog 的惯例:文件最后是 `[vX.Y.Z]: https://…`
    那一串),那一段不算版本正文——它会被切到最后一个版本段里,若直接
    拿去当 Release 正文,发布页底部会挂着一堆裸链接。
    """
    for head, body in iter_sections(text):
        m = _VERSION_HEADING_RE.match(head)
        if m and m.group(1) == version:
            return _strip_link_refs(body)
    return None


def _strip_link_refs(body: str) -> str:
    """剥掉正文**尾部连续的**底部链接引用行。

    只剥尾部那一串:正文中间若出现形如 `[v1.0]: http…` 的行(不该有,
    但不该因此把正文后半段也吃掉)。
    """
    lines = body.splitlines(keepends=True)
    cut = len(lines)
    while cut > 0 and (_LINK_REF_RE.match(lines[cut - 1].rstrip("\n"))
                       or not lines[cut - 1].strip()):
        cut -= 1
    return "".join(lines[:cut])


def previous_version(text: str, version: str) -> str | None:
    """目标版本之后的那个已发布版本号(用于生成 compare 链接)。

    文件按新到旧排列,所以「目标段的下一个版本段」就是上一个版本。
    """
    seen = False
    for head, _body in iter_sections(text):
        m = _VERSION_HEADING_RE.match(head)
        if not m:
            continue
        if seen:
            return m.group(1)
        if m.group(1) == version:
            seen = True
    return None


def extract_bold_phrase(text: str) -> str | None:
    """取文本里第一个加粗短语(**短语**);没有返回 None。"""
    m = re.search(r"\*\*([^*\n]+)\*\*", text)
    if not m:
        return None
    return m.group(1).strip() or None


def _first_bullet_text(text: str) -> str | None:
    """兜底:取第一条列表项的文字(去掉列表符与加粗标记)。"""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(("- ", "* ")):
            continue
        item = stripped[2:].strip()
        item = re.sub(r"\*\*([^*]+)\*\*", r"\1", item)
        item = item.split("：", 1)[0].split(":", 1)[0].strip()
        if item:
            return item[:60] + ("…" if len(item) > 60 else "")
    return None


def build_title(version: str, section_body: str) -> str:
    """Release 标题:「vX.Y.Z · 一句话」。

    一句话取版本段里的第一个加粗短语;段里没有加粗短语时依次兜底到
    第一条列表项的文字,再兜底到固定文案。绝不返回空标题——
    「标题是空的」是 v2.12.0 实测到过的漏。
    """
    phrase = extract_bold_phrase(section_body)
    if not phrase:
        phrase = _first_bullet_text(section_body)
    if not phrase:
        phrase = "更新说明"
    return f"v{version} · {phrase}"


def build_body(version: str, section_body: str, previous: str | None = None) -> str:
    """Release 正文:版本段正文 + 一行「完整变更」链接。

    正文直接取 CHANGELOG 的对应版本段——这是「发布物料不靠人工补」的
    唯一来源。底部给 compare 链接(没有上一个版本时给 tag 页链接)。
    """
    body = section_body.strip()
    if previous:
        link = f"{REPO_URL}/compare/v{previous}...v{version}"
    else:
        link = f"{REPO_URL}/releases/tag/v{version}"
    footer = f"**完整变更**: {link}"
    if body:
        return f"{body}\n\n---\n\n{footer}\n"
    return f"{footer}\n"


def build_unreleased_section() -> str:
    """重建出来的未发布段文本(含占位说明,渲染时不可见)。"""
    return f"{UNRELEASED_HEADING}\n\n{UNRELEASED_PLACEHOLDER}\n\n"


def insert_unreleased(text: str) -> str:
    """在所有已发布版本段之前插入一个新的未发布段。

    tests/test_docs.py 要求未发布段在所有已发布版本之前;插在第一个
    版本段之前正好满足(它在文件正文的最上面)。
    """
    block = build_unreleased_section()
    m = re.search(r"^## \[v\d+\.\d+\.\d+\]", text, re.M)
    if m:
        return text[:m.start()] + block + text[m.start():]
    if not text.endswith("\n"):
        text += "\n"
    return text + "\n" + block


def cut_unreleased(text: str, version: str, date: str) -> str:
    """把「## [未发布]」转成「## [vX.Y.Z] - 日期」,并在顶部重建未发布段。

    找不到未发布段就报错:那一段是这次发布的正文来源,没有它就意味着
    「没人写过这次要发什么」,不该发。

    未发布段**不在顶部**也报错:切完版本后新版本段会留在它原来的位置,
    版本段就成了「v2.14.0 夹在 v2.13.0 与 v2.12.0 之间」——直接破坏
    tests/test_docs.py 的「版本段由新到旧」不变量,当场把仓库发红。
    这种错位要显式报出来让人先把 CHANGELOG 摆正。
    """
    m = re.search(r"^## \[未发布\][ \t]*$", text, re.M)
    if not m:
        raise ReleaseError(
            "CHANGELOG.md 里找不到「## [未发布]」段——"
            "发版前应先把这次要发的改动写进这一段(脚本会把它转成版本段)。")

    first_release = re.search(r"^## \[v\d+\.\d+\.\d+\]", text, re.M)
    if first_release and first_release.start() < m.start():
        raise ReleaseError(
            "CHANGELOG.md 的「## [未发布]」段不在顶部(它排在某个已发布版本之后)——"
            "切版本后新版本段会留在原位,版本顺序会乱。"
            "请先把未发布段移到所有已发布版本之前再发版。")

    body_start = m.end()
    nxt = re.search(r"^##[ \t]", text[body_start:], re.M)
    body_end = body_start + nxt.start() if nxt else len(text)
    body = text[body_start:body_end]

    # 剥掉占位说明:它是给「下一版」用的,不该跟着进本次版本段。
    body = re.sub(r"^[ \t]*" + re.escape(UNRELEASED_PLACEHOLDER) + r"[ \t]*\n?",
                  "", body, flags=re.M)
    # 已发布版本段的历史形态是标题下一行直接是内容(没有空行)。
    body = body.lstrip("\n")
    if not body.strip():
        raise ReleaseError(
            "「## [未发布]」段是空的(只有占位说明)——"
            "先把这一版要发给用户的改动写进这一段,再发版。"
            "确实没有面向用户的改动时,请手工在 CHANGELOG 里补一条再发。")

    released = f"## [v{version}] - {date}\n{body}"
    new_text = text[:m.start()] + released + text[body_end:]
    return insert_unreleased(new_text)


def ensure_link_ref(text: str, version: str) -> str:
    """保证 CHANGELOG 底部有「[vX.Y.Z]: <release url>」链接引用。

    tests/test_docs.py 的 test_changelog_link_refs_cover_released_versions
    要求每个已发布版本都有这条引用,漏了必红。
    """
    line = f"[v{version}]: {REPO_URL}/releases/tag/v{version}"
    if line in text:
        return text
    m = _LINK_REF_RE.search(text)
    if m:
        return text[:m.start()] + line + "\n" + text[m.start():]
    if not text.endswith("\n"):
        text += "\n"
    return text + line + "\n"


def sync_iss_version(content: str, version: str) -> str:
    """同步 Inno Setup 脚本里的 AppVersion。

    **匹配不到就报错**:原先这里是静默正则,匹配不上也照样发版,于是
    发出去的 Windows 安装包带着上一个版本号。匹配不到必须失败。
    """
    matches = list(_ISS_VERSION_RE.finditer(content))
    if not matches:
        raise ReleaseError(
            "packaging/bilibili.iss 里找不到版本字段——"
            '期望一行形如 #define AppVersion "2.13.0"(找不到就手动加一行)。')
    if len(matches) > 1:
        raise ReleaseError(
            f"packaging/bilibili.iss 里有 {len(matches)} 行 #define AppVersion,"
            "无法确定该改哪一行。")
    m = matches[0]
    return content[:m.start()] + m.group(1) + version + m.group(3) + content[m.end():]


def sync_readme_banner(content: str, version: str) -> str:
    """同步 README 顶部横幅的版本号。

    匹配不到就报错:漏同步会让 tests/test_docs.py 的
    test_readme_banner_matches_latest_changelog_version 变红,等���把
    仓库留在「文档与代码不一致」的状态。
    """
    head, tail = content[:600], content[600:]
    m = _BANNER_RE.search(head)
    if not m:
        raise ReleaseError(
            "README.md 顶部 600 字里没找到 **vX.Y.Z** 版本横幅,无法同步版本号。")
    return head[:m.start()] + f"**v{version}**" + head[m.end():] + tail


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
def _read(path: Path) -> str:
    if not path.is_file():
        raise ReleaseError(f"缺少文件: {path}")
    return path.read_text(encoding="utf-8")


def _diff(name: str, old: str, new: str) -> str:
    return "".join(difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=f"a/{name}", tofile=f"b/{name}"))


def apply_version_cut(root: Path, version: str, date: str, dry_run: bool) -> list[str]:
    """切版本:CHANGELOG / VERSION / README / bilibili.iss 四处一起改。

    返回人类可读的变更摘要。dry_run=True 时只算不写。
    """
    changelog_path = root / "CHANGELOG.md"
    version_path = root / "VERSION"
    readme_path = root / "README.md"
    iss_path = root / "packaging" / "bilibili.iss"

    changelog_old = _read(changelog_path)
    version_old = _read(version_path)
    readme_old = _read(readme_path)
    iss_old = _read(iss_path)

    changelog_new = cut_unreleased(changelog_old, version, date)
    changelog_new = ensure_link_ref(changelog_new, version)
    version_new = version + "\n"
    readme_new = sync_readme_banner(readme_old, version)
    iss_new = sync_iss_version(iss_old, version)

    if f"## [v{version}]" not in changelog_new:
        raise ReleaseError(f"切版本后 CHANGELOG 里没有 v{version} 版本段,中止。")

    summary: list[str] = []
    if dry_run:
        for name, old, new in (("CHANGELOG.md", changelog_old, changelog_new),
                               ("VERSION", version_old, version_new),
                               ("README.md", readme_old, readme_new),
                               ("packaging/bilibili.iss", iss_old, iss_new)):
            if old != new:
                summary.append(_diff(name, old, new))
        return summary

    changelog_path.write_text(changelog_new, encoding="utf-8")
    version_path.write_text(version_new, encoding="utf-8")
    readme_path.write_text(readme_new, encoding="utf-8")
    iss_path.write_text(iss_new, encoding="utf-8")
    summary.append(f"CHANGELOG.md → ## [v{version}] - {date}(并重建顶部未发布段)")
    summary.append(f"VERSION → {version}")
    summary.append(f"README.md → 横幅版本号 → v{version}")
    summary.append(f"packaging/bilibili.iss → AppVersion {version}")
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cmd_next_version(args: argparse.Namespace) -> int:
    print(next_version(args.current))
    return 0


def _cmd_cut(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    date = args.date or datetime.date.today().isoformat()
    summary = apply_version_cut(root, args.version, date, args.dry_run)
    if args.dry_run:
        print("==> 演练(不写文件),将要发生的变更:")
        for chunk in summary:
            print(chunk, end="" if chunk.endswith("\n") else "\n")
    else:
        for line in summary:
            print(line)
    return 0


def _cmd_notes(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    changelog = Path(args.changelog) if args.changelog else root / "CHANGELOG.md"
    text = _read(changelog)
    section = find_version_section(text, args.version)
    if section is None:
        raise ReleaseError(
            f"CHANGELOG.md 里没有 v{args.version} 的版本段,无法生成 Release 正文。")
    title = build_title(args.version, section)
    prev = previous_version(text, args.version)
    body = build_body(args.version, section, prev)

    if args.title_file:
        Path(args.title_file).write_text(title + "\n", encoding="utf-8")
    if args.body_file:
        Path(args.body_file).write_text(body, encoding="utf-8")
    if args.github_output:
        delimiter = f"EOF_{uuid.uuid4().hex}"
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"title<<{delimiter}\n{title}\n{delimiter}\n")
            fh.write(f"body<<{delimiter}\n{body}\n{delimiter}\n")

    if args.format == "json":
        print(json.dumps({"title": title, "body": body}, ensure_ascii=False))
    elif not args.title_file and not args.body_file and not args.github_output:
        print(f"TITLE: {title}")
        print("BODY:")
        print(body, end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_notes.py", description="发版工具:切版本段、生成 Release 标题与正文")
    sub = parser.add_subparsers(dest="command", required=True)

    p_next = sub.add_parser("next-version", help="算出下一个次版本号")
    p_next.add_argument("current")
    p_next.set_defaults(func=_cmd_next_version)

    p_cut = sub.add_parser("cut", help="切版本:改 CHANGELOG/VERSION/README/bilibili.iss")
    p_cut.add_argument("version")
    p_cut.add_argument("--root", default=".", help="仓库根目录(默认:当前目录)")
    p_cut.add_argument("--date", default=None, help="版本日期(默认:今天)")
    p_cut.add_argument("--dry-run", action="store_true", help="只打印 diff,不写文件")
    p_cut.set_defaults(func=_cmd_cut)

    p_notes = sub.add_parser("notes", help="生成 Release 标题与正文")
    p_notes.add_argument("version")
    p_notes.add_argument("--root", default=".", help="仓库根目录(默认:当前目录)")
    p_notes.add_argument("--changelog", default=None, help="CHANGELOG 路径(默认:<root>/CHANGELOG.md)")
    p_notes.add_argument("--title-file", default=None, help="把标题写进这个文件")
    p_notes.add_argument("--body-file", default=None, help="把正文写进这个文件")
    p_notes.add_argument("--github-output", default=None,
                         help="把 title/body 追加进这个 GITHUB_OUTPUT 文件")
    p_notes.add_argument("--format", choices=["text", "json"], default="text")
    p_notes.set_defaults(func=_cmd_notes)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ReleaseError as exc:
        print(f"错误:{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
