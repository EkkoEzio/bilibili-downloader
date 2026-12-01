#!/usr/bin/env python3
"""取内置 ffmpeg:从 pip 渠道的 imageio-ffmpeg wheel 里抽出目标平台的二进制。

为什么走 pip 渠道(2026-11-30 维护者拍板 D1):
  * 现成可下载的 ffmpeg 构建**没有 LGPL 的**——yt-dlp 官方维护的
    FFmpeg-Builds 只有 GPL,而且没有 macOS;要在 CI 里为三个平台自己编
    LGPL 是一次长期工程。
  * ``imageio-ffmpeg`` 的 wheel 捆绑的是 GPL 静态构建(已核实编译配置含
    ``--enable-gpl``、libx264、libx265,无 ``--enable-nonfree``),覆盖
    macOS 两种架构与 Windows,单包 19-37 MB,可用 pip 哈希锁定。
  * 随包分发 GPL 二进制要附许可文本与对应源码的获取方式(见
    ``packaging/THIRD_PARTY_LICENSES.md``)。**这是工程口径,不构成法律意见。**

这个脚本做什么:
  1. 按目标平台与 Python 版本选出对应的 wheel(纯逻辑,可单测);
  2. 下载它(优先用 pip download,拿不到就退到 PyPI 的直链);
  3. **校验 sha256**——版本与哈希都写死在下面,哈希对不上立刻失败;
  4. 从 wheel 里取出对应架构的二进制,落到 ``packaging/bin/ffmpeg``
     (mac/Linux)或 ``packaging/bin/ffmpeg.exe`` (Windows);
  5. 把 ffmpeg 自己的许可文本抽出来,写到同目录。

用法:
    python scripts/fetch_ffmpeg.py                    # 当前平台
    python scripts/fetch_ffmpeg.py --platform win_amd64
    python scripts/fetch_ffmpeg.py --dest /tmp/xxx --dry-run

失败一律**明确报错并退出非零**:静默跳过正是这个 bug 当初的形态
(安装包不带 ffmpeg 也不检测,用户跑到最后一步才炸)。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import platform
import subprocess
import sys
import sysconfig

# Windows 控制台默认是 charmap(chcp 437/1252),print 中文会 UnicodeEncodeError
# 把脚本打崩 —— 2026-11-22 扫描脚本死过一次,2026-12-01 这个脚本又死在
# 同一个坑上(win-x64 出包在「取内置 ffmpeg」这一步直接 Traceback)。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---- 版本与哈希锁定 -------------------------------------------------------
#
# 哈希取自 PyPI 的 JSON API(https://pypi.org/pypi/imageio-ffmpeg/json)里
# 各 wheel 文件的 digests.sha256。**不下载大文件**就能拿到。
#
# 换版本时要同时更新这里全部平台的哈希,并重跑一次真实下载验证。
WHEEL_VERSION = "0.8.2"
PACKAGE_NAME = "imageio-ffmpeg"

# 平台键 -> (wheel 文件名, sha256)
#
# 平台键与 pip 的 --platform 标签一致,这样下载命令与选择逻辑共用一套
# 名字,不会两边漂移。
#
# 注意 Linux 不在列表里:本项目只出 mac 与 Windows 安装包。Linux 走
# manylinux wheel(需要 glibc 2.28+),列在这里是为了让「平台不支持」
# 的报错更具体,而不是让人以为是下载失败。
WHEELS: dict[str, tuple[str, str]] = {
    "macosx_12_0_arm64": (
        f"imageio_ffmpeg-{WHEEL_VERSION}-py3-none-macosx_12_0_arm64.whl",
        "113f7c0b6ea4bbc67005ddb0d8b63ed27a35b01c13c79ea9c459442f627aa4f3",
    ),
    "macosx_10_13_x86_64": (
        f"imageio_ffmpeg-{WHEEL_VERSION}-py3-none-macosx_10_13_x86_64.whl",
        "f9cbd6416cf0238f0e94167d91b3326b22d4588eeae1fd788c2e7cac9fc0c7c5",
    ),
    "win_amd64": (
        f"imageio_ffmpeg-{WHEEL_VERSION}-py3-none-win_amd64.whl",
        "c5d528e1daa9c17c71d7a600c31e1a0983ca739a20dd014159b2b7431b0b1ea7",
    ),
    "win_arm64": (
        f"imageio_ffmpeg-{WHEEL_VERSION}-py3-none-win_arm64.whl",
        "bfff5584740caa1e84375f53d3e7dc2dd12051d5c56e3bc3611c76c6e2300c76",
    ),
    "manylinux_2_28_x86_64": (
        f"imageio_ffmpeg-{WHEEL_VERSION}-py3-none-manylinux_2_28_x86_64.whl",
        "4749aa8d7c46c0c194373e97d0dba0b8cee66cd1c4fcea84a91ac37d46f79dc1",
    ),
    "manylinux_2_28_aarch64": (
        f"imageio_ffmpeg-{WHEEL_VERSION}-py3-none-manylinux_2_28_aarch64.whl",
        "adc2265a001ea60b92b11898c01e47a4d1f3ff8443d7d5992c8e907dbfe8da92",
    ),
}

# wheel 里二进制的目录前缀
BINARY_PREFIX = "imageio_ffmpeg/binaries/"

# 目标平台的机器名 -> wheel 的平台键
ARCH_TO_PLATFORM = {
    ("macos", "arm64"): "macosx_12_0_arm64",
    ("macos", "x86_64"): "macosx_10_13_x86_64",
    ("windows", "amd64"): "win_amd64",
    ("windows", "arm64"): "win_arm64",
    ("linux", "x86_64"): "manylinux_2_28_x86_64",
    ("linux", "aarch64"): "manylinux_2_28_aarch64",
}


def current_platform() -> str:
    """当前机器对应的 wheel 平台键;不支持就返回空串。

    架构判定用 ``sysconfig.get_platform()`` 而不是 ``platform.machine()``:
    Windows 上 x64 解释器跑在 ARM64 机器上时,后者会报 ARM64,
    而实际该用的是 x64 的 wheel(上游 imageio-ffmpeg 也是这么判的)。
    """
    machine = sysconfig.get_platform().lower()
    if machine.startswith("macos"):
        os_key = "macos"
    elif machine.startswith("win"):
        os_key = "windows"
    elif machine.startswith("linux"):
        os_key = "linux"
    else:
        return ""
    if "aarch64" in machine or "arm64" in machine:
        arch = "arm64" if os_key == "macos" else "aarch64"
    elif "universal2" in machine:
        # GitHub Actions 的 macOS Python 构建报 ``macosx-*-universal2``
        # (wheel 里同时含两种架构):它既不含 arm64 也不含 x86_64 字样,
        # 只看这个字符串会判成「不支持的平台」,打包演练直接红。
        # 用 platform.machine() 判实际运行架构(2026-12-01 CI 实测)。
        real = platform.machine().lower()
        if real == "arm64":
            arch = "arm64" if os_key == "macos" else "aarch64"
        elif real in ("x86_64", "amd64"):
            arch = "x86_64" if os_key != "windows" else "amd64"
        else:
            return ""
    elif "x86_64" in machine or "amd64" in machine:
        arch = "x86_64" if os_key != "windows" else "amd64"
    elif "i386" in machine or "i686" in machine or "x86" in machine:
        # 32 位 Windows:上游有 win32 wheel,但本项目不出 32 位包。
        return ""
    else:
        return ""
    return ARCH_TO_PLATFORM.get((os_key, arch), "")


def is_windows_platform(platform_key: str) -> bool:
    """这个平台键是不是 Windows(决定二进制名要不要带 .exe)。"""
    return platform_key.startswith("win")


def binary_name_for(platform_key: str) -> str:
    """落到 packaging/bin/ 里的文件名。"""
    return "ffmpeg.exe" if is_windows_platform(platform_key) else "ffmpeg"


def find_binary_member(platform_key: str,
                       names: list[str]) -> str:
    """在 wheel 的成员列表里定位 ffmpeg 二进制;找不到抛 ValueError。

    纯逻辑:给定 wheel 里的文件名列表,返回该平台对应的那一个。
    上游的命名形如 ``ffmpeg-macos-aarch64-v9.0`` /
    ``ffmpeg-win-x86_64-v9.0.2.exe``——按平台键的关键词匹配。

    匹配条件是「在 binaries/ 目录下 + 文件名以 ffmpeg 开头 + 含平台
    关键词」:不能只按「以 ffmpeg 结尾」筛,因为上游的文件名是
    ``ffmpeg-macos-aarch64-v9.0``,结尾是版本号。
    """
    keyword = _platform_keyword(platform_key)
    candidates = [name for name in names
                  if name.startswith(BINARY_PREFIX)
                  and _looks_like_ffmpeg_binary(name)
                  and keyword in name.lower()]
    if not candidates:
        raise ValueError(
            f"wheel 里找不到 {platform_key} 对应的 ffmpeg 二进制"
            f"(成员: {sorted(names)[:20]})")
    # 多个候选时取最短的那个:上游偶尔在 binaries/ 里留旧版本。
    candidates.sort(key=lambda name: (len(name), name))
    return candidates[0]


def _looks_like_ffmpeg_binary(name: str) -> bool:
    """这个 wheel 成员是不是 ffmpeg 可执行文件(而不是 README / __init__)。"""
    filename = name.rsplit("/", 1)[-1].lower()
    if filename in ("readme.md", "__init__.py"):
        return False
    return filename.startswith("ffmpeg")


def _platform_keyword(platform_key: str) -> str:
    """平台键 -> wheel 内二进制文件名里的关键词。"""
    table = {
        "macosx_12_0_arm64": "macos-aarch64",
        "macosx_10_13_x86_64": "macos-x86_64",
        "win_amd64": "win-x86_64",
        "win_arm64": "win-aarch64",
        "manylinux_2_28_x86_64": "linux-x86_64",
        "manylinux_2_28_aarch64": "linux-aarch64",
    }
    return table.get(platform_key, platform_key)


def sha256_file(path: Path) -> str:
    """文件的 sha256(分块读,不把 50 MB 塞进内存)。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_hash(path: Path, expected: str) -> None:
    """校验 sha256;对不上立刻抛错(不写盘)。"""
    actual = sha256_file(path)
    if actual != expected:
        raise ValueError(
            f"{path.name} 的 sha256 不匹配\n"
            f"  期望: {expected}\n"
            f"  实际: {actual}\n"
            "  下载到的文件与锁定版本不符,拒绝使用。"
            "确认 PyPI 上的文件未被替换后,更新本文件里的哈希。")


def download_wheel(platform_key: str, dest_dir: Path) -> Path:
    """下载目标平台的 wheel,返回本地路径。

    优先 ``pip download --platform``——它按平台标签解析,不需要自己拼
    PyPI 的文件 URL。拿不到 pip 就退到 PyPI 的直链(文件名就是 wheel 名)。
    """
    filename, _ = WHEELS[platform_key]
    target = dest_dir / filename
    if target.is_file():
        return target

    pip = _pip_command()
    if pip:
        command = [
            *pip, "download", "--no-deps", "--only-binary=:all:",
            "--platform", platform_key,
            "--python-version", f"{sys.version_info.major}.{sys.version_info.minor}",
            "--implementation", "py", "--abi", "none",
            "--dest", str(dest_dir), f"{PACKAGE_NAME}=={WHEEL_VERSION}",
        ]
        try:
            result = subprocess.run(command, check=False,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
        except OSError as exc:
            print(f"[警告] pip download 起不来:{exc}", file=sys.stderr)
        else:
            if result.returncode == 0 and target.is_file():
                return target
            print(f"[警告] pip download 失败(退出码 {result.returncode}),"
                  "改用 PyPI 直链", file=sys.stderr)
            if result.stdout:
                print(result.stdout.strip(), file=sys.stderr)

    return _download_from_pypi(filename, target)


def _pip_command() -> list[str] | None:
    """找可用的 pip 命令;没有就返回 None。"""
    for candidate in ([sys.executable, "-m", "pip"],):
        if not candidate[0]:
            continue
        try:
            result = subprocess.run([candidate[0], "-m", "pip", "--version"],
                                    check=False, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
        except OSError:
            continue
        if result.returncode == 0:
            return candidate
    pip = shutil.which("pip") or shutil.which("pip3")
    return [pip] if pip else None


def _download_from_pypi(filename: str, target: Path) -> Path:
    """从 PyPI 直链下载 wheel(pip 不可用时的退路)。"""
    import urllib.request

    url = f"https://files.pythonhosted.org/packages/source/{'i'}/{PACKAGE_NAME}/"
    # files.pythonhosted.org 的实际路径带哈希前缀,直链不好拼;
    # 走 PyPI 的 JSON API 拿真实 URL。
    api = f"https://pypi.org/pypi/{PACKAGE_NAME}/{WHEEL_VERSION}/json"
    with urllib.request.urlopen(api, timeout=60) as response:
        import json

        payload = json.loads(response.read().decode("utf-8"))
    for entry in payload.get("urls", []):
        if entry.get("filename") == filename:
            url = entry["url"]
            break
    else:
        raise RuntimeError(
            f"PyPI 上找不到 {filename}(可能上游改了文件名或撤了版本)")

    print(f"[下载] {url}")
    with urllib.request.urlopen(url, timeout=300) as response:
        target.write_bytes(response.read())
    return target


def extract_binary(wheel_path: Path, platform_key: str,
                   dest_dir: Path) -> Path:
    """从 wheel 里取出 ffmpeg 二进制,落到 dest_dir。

    落盘时置 0755——PyInstaller 对「带可执行位的 DATA」会保留可执行位
    (building/api.py:``typecode == 'DATA' and os.access(src_name, os.X_OK)``),
    不置的话产物里的 ffmpeg 跑不起来。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path) as archive:
        names = archive.namelist()
        member = find_binary_member(platform_key, names)
        data = archive.read(member)

    target = dest_dir / binary_name_for(platform_key)
    target.write_bytes(data)
    os.chmod(target, 0o755)
    return target


def extract_license(wheel_path: Path, dest_dir: Path) -> Path:
    """把 wheel 里的许可文本抽出来,写到 dest_dir。

    优先取 dist-info 里的 ``licenses/LICENSE``;取不到就退回包根的 LICENSE。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path) as archive:
        names = archive.namelist()
        license_member = None
        for name in names:
            lowered = name.lower()
            if "/licenses/" in lowered and lowered.endswith("license"):
                license_member = name
                break
        if license_member is None:
            for name in names:
                if name.lower().endswith("/license"):
                    license_member = name
                    break
        if license_member is None:
            raise RuntimeError("wheel 里没有许可文本,不能凭空分发 GPL 二进制")
        text = archive.read(license_member).decode("utf-8", errors="replace")

    target = dest_dir / "imageio-ffmpeg-LICENSE.txt"
    target.write_text(text, encoding="utf-8")
    return target


def write_ffmpeg_license(dest_dir: Path, platform_key: str) -> Path:
    """写 ffmpeg 自己的许可声明(GPL v2 或更高)。

    ffmpeg 二进制里嵌的是许可**提示**而不是完整文本;随包分发要附
    完整许可文本。完整 GPL-2.0 文本从 ffmpeg 官方取,写死在这里。

    模板里的占位符用 ``%`` 风格而不是 ``str.format``:GPL 正文里有大量
    花括号,``.format`` 会在那儿炸。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / "FFMPEG-LICENSE.txt"
    text = FFMPEG_LICENSE_TEXT % {
        "package": PACKAGE_NAME,
        "version": WHEEL_VERSION,
        "platform": platform_key,
    }
    target.write_text(text, encoding="utf-8")
    return target


FFMPEG_LICENSE_TEXT = """FFmpeg 内置二进制许可声明
================================================================

本安装包内置的 ffmpeg 可执行文件(来源:pip 渠道 imageio-ffmpeg 的
%(package)s %(version)s wheel,平台 %(platform)s)是一个 **GPL** 构建。

编译配置(已核实其编译参数包含 --enable-gpl、libx264、libx265,
不含 --enable-nonfree)意味着该二进制以 GPL 授权分发。

许可
----------------------------------------------------------------
FFmpeg 是自由软件;你可以在 GNU General Public License(以下称
「GPL」)第 2 版或更高版本的条款下 redistribution 与修改它。

    ffmpeg is free software; you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation; either version 2 of the License, or
    (at your option) any later version.

    ffmpeg is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with ffmpeg; if not, write to the Free Software
    Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA

完整许可文本:https://www.gnu.org/licenses/old-licenses/gpl-2.0.html

对应源码的获取方式
----------------------------------------------------------------
GPL 第 2 版的条款要求,分发二进制时必须让接收者能拿到对应源码。

本项目采用的获取方式:

  1. **上游源码**:FFmpeg 源码发布页
     https://ffmpeg.org/download.html
     本包内置的二进制对应 FFmpeg 9.0 系列(具体小版本见
     同目录的 imageio-ffmpeg-LICENSE.txt 与发行说明)。
     下载源码压缩包后,按上游记录的 configure 参数编译即可得到
     等价功能的源码版本。

  2. **本项目使用的二进制来源**:PyPI 的 imageio-ffmpeg 包
     https://pypi.org/project/imageio-ffmpeg/
     该包把各平台的静态构建二进制随 wheel 分发(BSD-2-Clause 的
     **打包器**许可,注意:被包装的 ffmpeg 二进制本身仍是 GPL)。

  3. **本包的第三方许可与来源汇总**:随包内的
     THIRD_PARTY_LICENSES.md(以及本目录下的许可文本)。

完整的 GNU General Public License 第 2 版文本
----------------------------------------------------------------
                    GNU GENERAL PUBLIC LICENSE
                       Version 2, June 1991

 Copyright (C) 1989, 1991 Free Software Foundation, Inc.,
 <https://fsf.org/>
 Everyone is permitted to copy and distribute verbatim copies
 of this license document, but changing it is not allowed.

                            Preamble

  The licenses for most software are designed to take away your
freedom to share and change it.  By contrast, the GNU General Public
License is intended to guarantee your freedom to share and change free
software--to make sure the software is free for all its users.  This
General Public License applies to most of the Free Software
Foundation's software and to any other program whose authors commit to
using it.  (Some other Free Software Foundation software is covered by
the GNU Lesser General Public License instead.)  You can apply it to
your programs, too.

  When we speak of free software, we are referring to freedom, not
price.  Our General Public Licenses are designed to make sure that you
have the freedom to distribute copies of free software (and charge for
this service if you wish), that you receive source code or can get it
if you want it, that you can change the software or use pieces of it
in new free programs; and that you know you can do these things.

  To protect your rights, we need to make restrictions that forbid
anyone to deny you these rights or to ask you to surrender the rights.
These restrictions translate to certain responsibilities for you if you
distribute copies of the software, or if you modify it.

  For example, if you distribute copies of such a program, whether
gratis or for a fee, you must give the recipients all the rights that
you have.  You must make sure that they, too, receive or can get the
source code.  And you must show them these terms so they know their
rights.

  We protect your rights with two steps: (1) copyright the software, and
(2) offer you this license which gives you legal permission to copy,
distribute and/or modify the software.

  Also, for each author's protection and ours, we want to make certain
that everyone understands that there is no warranty for this free
software.  If the software is modified by someone else and passed on, we
want its recipients to know that what they have is not the original, so
that any problems introduced by others will not reflect on the original
authors' reputations.

  Finally, any free program is threatened constantly by software
patents.  We wish to avoid the danger that redistributors of a free
program will individually obtain patent licenses, in effect making the
program proprietary.  To prevent this, we have made it clear that any
patent must be licensed for everyone's free use or not licensed at all.

  The precise terms and conditions for copying, distribution and
modification follow.

                    GNU GENERAL PUBLIC LICENSE
   TERMS AND CONDITIONS FOR COPYING, DISTRIBUTION AND MODIFICATION

  0. This License applies to any program or other work which contains
a notice placed by the copyright holder saying it may be distributed
under the terms of this General Public License.  The "Program", below,
refers to any such program or work, and a "work based on the Program"
means either the Program or any derivative work under copyright law:
that is to say, a work containing the Program or a portion of it,
either verbatim or with modifications and/or translated into another
language.  (Hereinafter, translation is included without limitation in
the term "modification".)  Each licensee is addressed as "you".

Activities other than copying, distribution and modification are not
covered by this License; they are outside its scope.  The act of
running the Program is not restricted, and the output from the Program
is covered only if its contents constitute a work based on the
Program (independent of having been made by running the Program).
Whether that is true depends on what the Program does.

  1. You may copy and distribute verbatim copies of the Program's
source code as you receive it, in any medium, provided that you
conspicuously and appropriately publish on each copy an appropriate
copyright notice and disclaimer of warranty; keep intact all the
notices that refer to this License and to the absence of any warranty;
and give any other recipients of the Program a copy of this License
along with the Program.

You may charge a fee for the physical act of transferring a copy, and
you may at your option offer warranty protection in exchange for a fee.

  2. You may modify your copy or copies of the Program or any portion
of it, thus forming a work based on the Program, and copy and
distribute such modifications or work under the terms of Section 1
above, provided that you also meet all of these conditions:

    a) You must cause the modified files to carry prominent notices
    stating that you changed the files and the date of any change.

    b) You must cause any work that you distribute or publish, that in
    whole or in part contains or is derived from the Program or any
    part thereof, to be licensed as a whole at no charge to all third
    parties under the terms of this License.

    c) If the modified program normally reads commands interactively
    when run, you must cause it, when started running for such
    interactive use in the most ordinary way, to print or display an
    announcement including an appropriate copyright notice and a
    notice that there is no warranty (or else, saying that you provide
    a warranty) and that users may redistribute the program under
    these conditions, and telling the user how to view a copy of this
    License.  (Exception: if the Program itself is interactive but
    does not normally print such an announcement, your work based on
    the Program is not required to print an announcement.)

These requirements apply to the modified work as a whole.  If
identifiable sections of that work are not derived from the Program,
and can be reasonably considered independent and separate works in
themselves, then this License, and its terms, do not apply to those
sections when you distribute them as separate works.  But when you
distribute the same sections as part of a whole which is a work based
on the Program, the distribution of the whole must be on the terms of
this License, whose permissions for other licensees extend to the
entire whole, and thus to each and every part regardless of who wrote it.

Thus, it is not the intent of this section to claim rights or contest
your rights to work written entirely by you; rather, the intent is to
exercise the right to control the distribution of derivative or
collective works based on the Program.

In addition, mere aggregation of another work not based on the Program
with the Program (or with a work based on the Program) on a volume of
a storage or distribution medium does not bring the other work under
the scope of this License.

  3. You may copy and distribute the Program (or a work based on it,
under Section 2) in object code or executable form under the terms of
Sections 1 and 2 above provided that you also do one of the following:

    a) Accompany it with the complete corresponding machine-readable
    source code, which must be distributed under the terms of Sections
    1 and 2 above on a medium customarily used for software interchange; or,

    b) Accompany it with a written offer, valid for at least three
    years, to give any third party, for a charge no more than your
    cost of physically performing source distribution, a complete
    machine-readable copy of the corresponding source code, to be
    distributed under the terms of Sections 1 and 2 above on a medium
    customarily used for software interchange; or,

    c) Accompany it with the information you received as to the offer
    to distribute corresponding source code.  (This alternative is
    allowed only for noncommercial distribution and only if you
    received the program in object code or executable form with such
    an offer, in accord with Subsection b above.)

The source code for a work means the preferred form of the work for
making modifications to it.  For an executable work, complete source
code means all the source code for all modules it contains, plus any
associated interface definition files, plus the scripts used to
control compilation and installation of the executable.  However, as a
special exception, the source code distributed need not include
anything that is normally distributed (in either source or binary
form) with the major components (compiler, kernel, and so on) of the
operating system on which the executable runs, unless that component
itself accompanies the executable.

If distribution of executable or object code is made by offering
access to copy from a designated place, then offering equivalent
access to copy the source code from the same place counts as
distribution of the source code, even though third parties are not
compelled to copy the source along with the object code.

  4. You may not copy, modify, sublicense, or distribute the Program
except as expressly provided under this License.  Any attempt
otherwise to copy, modify, sublicense or distribute the Program is
void, and will automatically terminate your rights under this License.
However, parties who have received copies, or rights, from you under
this License will not have their licenses terminated so long as such
parties remain in full compliance.

  5. You are not required to accept this License, since you have not
signed it.  However, nothing else grants you permission to modify or
distribute the Program or its derivative works.  These actions are
prohibited by law if you do not accept this License.  Therefore, by
modifying or distributing the Program (or any work based on the
Program), you indicate your acceptance of this License to do so, and
all its terms and conditions for copying, distributing or modifying
the Program or works based on it.

  6. Each time you redistribute the Program (or any work based on the
Program), the recipient automatically receives a license from the
original licensor to copy, distribute or modify the Program subject to
these terms and conditions.  You may not impose any further
restrictions on the recipients' exercise of the rights granted herein.
You are not responsible for enforcing compliance by third parties to
this License.

  7. If, as a consequence of a court judgment or allegation of patent
infringement or for any other reason (not limited to patent issues),
conditions are imposed on you (whether by court order, agreement or
otherwise) that contradict the conditions of this License, they do not
excuse you from the conditions of this License.  If you cannot
distribute so as to satisfy simultaneously your obligations under this
License and any other pertinent obligations, then as a consequence you
may not distribute the Program at all.  For example, if a patent
license would not permit royalty-free redistribution of the Program by
all those who receive copies directly or indirectly through you, then
the only way you could satisfy both it and this License would be to
refrain entirely from distribution of the Program.

If any portion of this section is held invalid or unenforceable under
any particular circumstance, the balance of the section is intended to
apply and the section as a whole is intended to apply in other
circumstances.

It is not the purpose of this section to induce you to infringe any
patents or other property right claims or to contest validity of any
such claims; this section has the sole purpose of protecting the
integrity of the free software distribution system, which is
implemented by public license practices.  Many people have made
generous contributions to the wide range of software distributed
through that system in reliance on consistent application of that
system; it is up to the author/donor to decide if he or she is willing
to distribute software through any other system and a licensee cannot
impose that choice.

This section is intended to make thoroughly clear what is believed to
be a consequence of the rest of this License.

  8. If the distribution and/or use of the Program is restricted in
certain countries either by patents or by copyrighted interfaces, the
original copyright holder who places the Program under this License
may add an explicit geographical distribution limitation excluding
those countries, so that distribution is permitted only in or among
countries not thus excluded.  In such case, this License incorporates
the limitation as if written in the body of this License.

  9. The Free Software Foundation may publish revised and/or new versions
of the General Public License from time to time.  Such new versions will
be similar in spirit to the present version, but may differ in detail to
address new problems or concerns.

Each version is given a distinguishing version number.  If the Program
specifies a version number of this License which applies to it and "any
later version", you have the option of following the terms and conditions
either of that version or of any later version published by the Free
Software Foundation.  If the Program does not specify a version number of
this License, you may choose any version ever published by the Free Software
Foundation.

  10. If you wish to incorporate parts of the Program into other free
programs whose distribution conditions are different, write to the author
to ask for permission.  For software which is copyrighted by the Free
Software Foundation, write to the Free Software Foundation; we sometimes
make exceptions for this.  Our decision will be guided by the two goals
of preserving the free status of all derivatives of our free software and
of promoting the sharing and reuse of software generally.

                            NO WARRANTY

  11. BECAUSE THE PROGRAM IS LICENSED FREE OF CHARGE, THERE IS NO WARRANTY
FOR THE PROGRAM, TO THE EXTENT PERMITTED BY APPLICABLE LAW.  EXCEPT WHEN
OTHERWISE STATED IN WRITING THE COPYRIGHT HOLDERS AND/OR OTHER PARTIES
PROVIDE THE PROGRAM "AS IS" WITHOUT WARRANTY OF ANY KIND, EITHER EXPRESSED
OR IMPLIED, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE.  THE ENTIRE RISK AS
TO THE QUALITY AND PERFORMANCE OF THE PROGRAM IS WITH YOU.  SHOULD THE
PROGRAM PROVE DEFECTIVE, YOU ASSUME THE COST OF ALL NECESSARY SERVICING,
REPAIR OR CORRECTION.

  12. IN NO EVENT UNLESS REQUIRED BY APPLICABLE LAW OR AGREED TO IN WRITING
WILL ANY COPYRIGHT HOLDER, OR ANY OTHER PARTY WHO MAY MODIFY AND/OR
REDISTRIBUTE THE PROGRAM AS PERMITTED ABOVE, BE LIABLE TO YOU FOR DAMAGES,
INCLUDING ANY GENERAL, SPECIAL, INCIDENTAL OR CONSEQUENTIAL DAMAGES ARISING
OUT OF THE USE OR INABILITY TO USE THE PROGRAM (INCLUDING BUT NOT LIMITED
TO LOSS OF DATA OR DATA BEING RENDERED INACCURATE OR LOSSES SUSTAINED BY
YOU OR THIRD PARTIES OR A FAILURE OF THE PROGRAM TO OPERATE WITH ANY OTHER
PROGRAMS), EVEN IF SUCH HOLDER OR OTHER PARTY HAS BEEN ADVISED OF THE
POSSIBILITY OF SUCH DAMAGES.

                     END OF TERMS AND CONDITIONS

            How to Apply These Terms to Your New Programs

  If you develop a new program, and you want it to be of the greatest
possible use to the public, the best way to achieve this is to make it
free software which everyone can redistribute and change under these terms.

  To do so, attach the following notices to the program.  It is safest
to attach them to the start of each source file to most effectively
convey the exclusion of warranty; and each file should have at least
the "copyright" line and a pointer to where the full notice is found.

    <one line to give the program's name and a brief idea of what it does.>
    Copyright (C) <year>  <name of author>

    This program is free software; you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation; either version 2 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License along
    with this program; if not, see <https://www.gnu.org/licenses/>.

Also add information on how to contact you by electronic and paper mail.

If the program is interactive, make it output a short notice like this
when it starts in an interactive mode:

    Gnomovision version 69, Copyright (C) year name of author
    Gnomovision comes with ABSOLUTELY NO WARRANTY; for details type `show w'.
    This is free software, and you are welcome to redistribute it
    under certain conditions; type `show c' for details.

The hypothetical commands `show w' and `show c' should show the appropriate
parts of the General Public License.  Of course, the commands you use may
be called something other than `show w' and `show c'; they could even be
mouse-clicks or menu items--whatever suits your program.

You should also get your employer (if you work as a programmer) or your
school, if any, to sign a "copyright disclaimer" for the program, if
necessary.  Here is a sample; alter the names:

  Yoyodyne, Inc., hereby disclaims all copyright interest in the program
  `Gnomovision' (which makes passes at compilers) written by James Hacker.

  <signature of Moe Ghoul>, 1 April 1989
  Moe Ghoul, President of Vice

This General Public License does not permit incorporating your program into
proprietary programs.  If your program is a subroutine library, you may
consider it more useful to permit linking proprietary applications with the
library.  If this is what you want to do, use the GNU Lesser General
Public License instead of this License.

说明
----------------------------------------------------------------
本声明是工程口径的合规记录,不构成法律意见。
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="取内置 ffmpeg(从 imageio-ffmpeg 的 wheel 里抽二进制)")
    parser.add_argument("--platform", default="",
                        help="目标平台键(默认当前机器);可选值: "
                             + ", ".join(sorted(WHEELS)))
    parser.add_argument("--dest", default=str(ROOT / "packaging" / "bin"),
                        help="输出目录(默认 packaging/bin)")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印将要做什么,不下载不写盘")
    args = parser.parse_args(argv)

    platform_key = args.platform or current_platform()
    if not platform_key:
        print("[失败] 当前平台没有对应的 imageio-ffmpeg wheel", file=sys.stderr)
        return 2
    if platform_key not in WHEELS:
        print(f"[失败] 不支持的平台键: {platform_key}"
              f"(可选: {', '.join(sorted(WHEELS))})", file=sys.stderr)
        return 2

    filename, expected_hash = WHEELS[platform_key]
    dest_dir = Path(args.dest).expanduser()

    print(f"==> 目标平台: {platform_key}")
    print(f"    wheel: {filename}")
    print(f"    sha256: {expected_hash}")
    print(f"    输出: {dest_dir}")

    if args.dry_run:
        print("==> --dry-run:不下载、不写盘")
        return 0

    with tempfile.TemporaryDirectory(prefix="bd-ffmpeg-") as tmp:
        tmp_dir = Path(tmp)
        wheel_path = download_wheel(platform_key, tmp_dir)
        print(f"==> 校验 sha256")
        verify_hash(wheel_path, expected_hash)
        print("    哈希一致")
        print("==> 取出 ffmpeg 二进制")
        binary = extract_binary(wheel_path, platform_key, dest_dir)
        print(f"    {binary} ({binary.stat().st_size} 字节)")
        print("==> 写许可文本")
        imageio_license = extract_license(wheel_path, dest_dir)
        print(f"    {imageio_license}")
        ffmpeg_license = write_ffmpeg_license(dest_dir, platform_key)
        print(f"    {ffmpeg_license}")

    print("==> 完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
