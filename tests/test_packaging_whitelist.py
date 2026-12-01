"""打包白名单必须覆盖所有运行时模块。

2026-12-01 v2.15.0 实测:新增的 `cleanup.py` 没进 `scripts/build_local.sh`
的白名单,冻结产物一启动就 `ModuleNotFoundError: No module named 'cleanup'`。
本地源码跑 selftest 完全正常(源码目录里当然有那个文件),所以单测和
源码冒烟都发现不了——只有「打包 → 跑冻结产物」这条路能暴露。

这里把「根目录的 .py 都是运行时必需、必须全部进包」变成断言:新增模块
忘了进白名单时,这条测试直接红,不用等 CI 跑二十分钟才发现。
"""
import os
import re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(BASE, "scripts", "build_local.sh")


def _whitelist() -> set[str]:
    with open(BUILD, encoding="utf-8") as handle:
        script = handle.read()
    start = script.index("for item in")
    # 不能直接 index("do"):downloader.py 里就有 "do",会把循环体截断。
    # 只认「单独一行 do」这个 shell 关键字。
    # do 可能跟在同一条命令末尾(VERSION; do),不能按整行匹配。
    match = re.search(r"(?:^|;)\s*do\s*$", script[start:], re.M)
    assert match, "build_local.sh 的 for 循环没有 do"
    end = start + match.start()
    return set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*\.py)", script[start:end]))


def _root_modules() -> set[str]:
    return {name for name in os.listdir(BASE)
            if name.endswith(".py")
            and os.path.isfile(os.path.join(BASE, name))}


def test_every_root_module_is_in_packaging_whitelist():
    """根目录每个 .py 都要进白名单,否则冻结产物缺模块直接起不来。"""
    missing = sorted(_root_modules() - _whitelist())
    assert not missing, (
        f"这些模块没进 scripts/build_local.sh 的白名单,冻结产物会 "
        f"ModuleNotFoundError: {missing}")


def test_whitelist_entries_all_exist():
    """白名单里写错的模块名同样是坏的:打包时会被静默跳过。"""
    stale = sorted(name for name in _whitelist()
                   if not os.path.isfile(os.path.join(BASE, name)))
    assert not stale, f"白名单里有不存在的文件: {stale}"


def test_smoke_step_has_a_timeout():
    """冒烟自检卡住必须按失败处理,不能无限占着 runner。

    2026-12-01:v2.15.0 的打包发布在冒烟步骤挂了 50 分钟才发现(冻结产物
    启动失败后没有如期退出)。两条流水线的冒烟步骤都要有 timeout-minutes。
    """
    for name in ("ci.yml", "release.yml"):
        path = os.path.join(BASE, ".github", "workflows", name)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        marker = "冒烟自检"
        assert marker in text, f"{name} 里找不到冒烟自检步骤"
        start = text.index(marker)
        # 看这一步到下一步(或文件尾)之间有没有 timeout-minutes
        nxt = text.find("\n      - name:", start)
        block = text[start:nxt if nxt > 0 else len(text)]
        assert "timeout-minutes:" in block, f"{name} 的冒烟步骤缺少 timeout-minutes"
