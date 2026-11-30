#!/usr/bin/env bash
# 一条命令发版。
#
#   scripts/release.sh            # 自动把次版本号 +1(2.8.0 → 2.9.0)
#   scripts/release.sh 2.9.1      # 指定版本号
#   scripts/release.sh --dry-run  # 演练:只算不写、不跑测试、不碰 git
#   scripts/release.sh --no-git --skip-tests   # 演练:改文件但不提交/推送
#
# 做的事:跑全量测试 → 版本号落地(VERSION + CHANGELOG + README + Inno 脚本)
#        → 提交 → 打 tag → **原子**推送(main 与 tag 一起推)。
# 之后 GitHub Actions 自动出三个安装包(mac arm64 / mac x86_64 / windows x64)
# 并发布到 Releases 页(Release 的标题与正文由 CI 从 CHANGELOG 自动生成)。
#
# 不做的事:不在本机打安装包、不发布 Release——那些由 CI 负责。
#
# 版本号的唯一来源是仓库根的 VERSION 文件:
#   * CHANGELOG 顶部的「## [未发布]」在发版时转成「## [vX.Y.Z] - 日期」,
#     转完在顶部**重建一个新的空未发布段**(下一次发版才有的落脚点)
#   * PyInstaller spec 读 VERSION 写进 .app 元数据
#   * Inno Setup 脚本里的 AppVersion 同步更新
#
# 逻辑实现放在 scripts/release_notes.py(纯函数,能被 CI 的 release job
# 复用生成 Release 标题与正文,也能被 tests/test_release_script.py 单测)。
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

VERSION_FILE="$ROOT/VERSION"
NOTES_TOOL="$SCRIPT_DIR/release_notes.py"

# ---- 参数 ------------------------------------------------------------------
DRY_RUN=0
NO_GIT=0
SKIP_TESTS=0
VERSION=""

usage() {
  sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)     DRY_RUN=1 ;;
    --no-git)      NO_GIT=1 ;;
    --skip-tests)  SKIP_TESTS=1 ;;
    -h|--help)     usage; exit 0 ;;
    -*)            echo "错误:未知参数 $1" >&2; usage >&2; exit 1 ;;
    *)             VERSION="$1" ;;
  esac
  shift
done

# --skip-tests 只允许在演练模式(--no-git)下用:跳过测试闸门去做真发版
# 是本脚本最想杜绝的事。
if [[ "$SKIP_TESTS" -eq 1 && "$NO_GIT" -eq 0 ]]; then
  echo "错误:--skip-tests 只能与 --no-git 一起用(演练模式)。" >&2
  echo "      真发版必须跑全量测试,这是发版前的第一道闸。" >&2
  exit 1
fi
if [[ "$DRY_RUN" -eq 1 ]]; then
  NO_GIT=1
  SKIP_TESTS=1
fi

# ---- 解释器定位 ------------------------------------------------------------
# 沿用仓库既有口径(解释器一律 .venv/bin/python),但要考虑「干净环境/
# 打包态」下没有 .venv 的情况:此时退到 PATH 上的 python3,并明确检查
# 它带不带 pytest——不带就报错,而不是让 pytest 命令失败在一堆无关的
# ModuleNotFoundError 上。
PY=""
resolve_python() {
  if [[ -n "${BD_PYTHON:-}" ]]; then
    if [[ -x "$BD_PYTHON" ]] || command -v "$BD_PYTHON" >/dev/null 2>&1; then
      PY="$BD_PYTHON"; return 0
    fi
    echo "错误:BD_PYTHON 指向的解释器不可用: $BD_PYTHON" >&2
    exit 1
  fi
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PY="$ROOT/.venv/bin/python"; return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    PY="python3"; return 0
  fi
  echo "错误:找不到 Python 解释器(试过 \$BD_PYTHON、.venv/bin/python、python3)。" >&2
  exit 1
}
resolve_python

# ---- 前置校验 --------------------------------------------------------------
[[ -f "$VERSION_FILE" ]] || { echo "错误:缺少 $VERSION_FILE" >&2; exit 1; }
[[ -f "$NOTES_TOOL" ]] || { echo "错误:缺少 $NOTES_TOOL" >&2; exit 1; }
for required in "$ROOT/CHANGELOG.md" "$ROOT/README.md" "$ROOT/packaging/bilibili.iss"; do
  [[ -f "$required" ]] || { echo "错误:缺少 $required" >&2; exit 1; }
done
CURRENT="$(tr -d '[:space:]' < "$VERSION_FILE")"

if [[ -z "$VERSION" ]]; then
  VERSION="$("$PY" "$NOTES_TOOL" next-version "$CURRENT")" \
    || { echo "错误:算不出下一个版本号" >&2; exit 1; }
fi

if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "错误:版本号格式应为 x.y.z,收到: $VERSION" >&2
  exit 1
fi
if [[ "$VERSION" == "$CURRENT" ]]; then
  echo "错误:版本号与当前版本相同($CURRENT)" >&2
  exit 1
fi

if [[ "$NO_GIT" -eq 0 ]]; then
  if [[ -n "$(git status --porcelain)" ]]; then
    echo "错误:工作区不干净,先提交或 stash" >&2
    git status --short >&2
    exit 1
  fi
  if git rev-parse -q --verify "refs/tags/v$VERSION" >/dev/null; then
    echo "错误:tag v$VERSION 已存在" >&2
    exit 1
  fi
fi

echo "==> 版本号 $CURRENT → $VERSION"

# ---- 闸门一:发版前跑全量测试 ----------------------------------------------
# 为什么放在 bump 之前:这时候仓库还是「上一个已发布版本」的状态,跑红的
# 用例说明这批改动本身有问题,而不是版本号落地导致的漂移(后者要单独用
# tests/test_docs.py 复核)。测试红就中止发版,不留半截状态。
if [[ "$SKIP_TESTS" -eq 1 ]]; then
  echo "==> 跳过全量测试(演练模式)"
else
  [[ -d "$ROOT/tests" ]] || { echo "错误:找不到 $ROOT/tests,无法跑测试" >&2; exit 1; }
  if ! "$PY" -c "import pytest" >/dev/null 2>&1; then
    echo "错误:解释器 $PY 里没有 pytest,无法跑发版前的全量测试。" >&2
    echo "      装依赖:.venv/bin/python -m pip install -r requirements-dev.txt" >&2
    exit 1
  fi
  echo "==> 跑全量测试($PY -m pytest tests/ -q)"
  if ! (cd "$ROOT" && "$PY" -m pytest tests/ -q); then
    echo "错误:全量测试未通过,发版中止(没有改动任何文件)。" >&2
    exit 1
  fi
fi

# ---- 切版本 ----------------------------------------------------------------
# 四处一起改:CHANGELOG(转版本段 + 重建未发布段 + 补底部链接引用)、
# VERSION、README 横幅、Inno Setup 的 AppVersion。
# 任一处匹配不到(例如 bilibili.iss 里没有 #define AppVersion)都在这里
# 明确失败——原先 iss 的版本同步是静默正则,匹配不上也照样发版,于是发出去
# 的 Windows 安装包带着上一个版本号。
echo "==> 落地版本号"
if [[ "$DRY_RUN" -eq 1 ]]; then
  "$PY" "$NOTES_TOOL" cut "$VERSION" --root "$ROOT" --dry-run
else
  "$PY" "$NOTES_TOOL" cut "$VERSION" --root "$ROOT" || {
    echo "错误:切版本失败(没有提交任何东西)。" >&2
    exit 1
  }
fi

# ---- 闸门二:切完版本复核文档不变量 ----------------------------------------
# tests/test_docs.py 的四条不变量(版本段唯一且降序、未发布段在最顶、
# 每个已发布版本有底部链接引用、README 横幅 = CHANGELOG 最新版本)在
# 切版本后必须仍然成立,否则这一版发出去,仓库当场就是红的。
if [[ "$SKIP_TESTS" -eq 1 ]]; then
  echo "==> 跳过文档不变量复核(演练模式)"
elif [[ -f "$ROOT/tests/test_docs.py" ]]; then
  echo "==> 复核文档不变量($PY -m pytest tests/test_docs.py -q)"
  if ! (cd "$ROOT" && "$PY" -m pytest tests/test_docs.py -q); then
    echo "错误:切版本后 tests/test_docs.py 不绿,发版中止。" >&2
    echo "      已改动的文件可用下面这行回退:" >&2
    echo "        git checkout -- CHANGELOG.md VERSION README.md packaging/bilibili.iss" >&2
    exit 1
  fi
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo
  echo "==> 演练结束(没有写文件、没有跑测试、没有碰 git)。"
  exit 0
fi

if [[ "$NO_GIT" -eq 1 ]]; then
  echo
  echo "==> 演练结束:文件已按 v${VERSION} 落地,但没有提交/打 tag/推送。"
  echo "    用 git diff 看变更,git checkout -- 回退。"
  exit 0
fi

# ---- 提交与打 tag ----------------------------------------------------------
git add -A
git commit -m "release: v$VERSION"
git tag -a "v$VERSION" -m "v$VERSION"

# ---- 原子推送 --------------------------------------------------------------
# 一次推 main 与 tag:要么都上去,要么都不上去。
# 原来分两步推,第二步失败时提交已经在远端 main、tag 还在本地——重跑会
# 被「版本号与当前版本相同」拦住,人只能自己去 remote 收拾残局。
echo "==> 推送提交与 tag(原子)"
if ! git push --atomic origin main "v$VERSION"; then
  echo >&2
  echo "错误:原子推送失败,远端 main 与 tag 都没有被改动。" >&2
  echo >&2
  echo "  排查与恢复:" >&2
  echo "    1) 若报「the receiving end does not support --atomic push」:" >&2
  echo "       服务端不支持原子推送。确认远端状态后分两步推:" >&2
  echo "         git push origin main" >&2
  echo "         git push origin \"v$VERSION\"" >&2
  echo "    2) 若报认证/网络错误:修好后直接重推即可(本地提交与 tag 都还在):" >&2
  echo "         git push --atomic origin main \"v$VERSION\"" >&2
  echo "    3) 若想彻底放弃这次发版(回到推之前):" >&2
  echo "         git tag -d \"v$VERSION\"" >&2
  echo "         git reset --hard HEAD~1" >&2
  echo "         git checkout -- CHANGELOG.md VERSION README.md packaging/bilibili.iss" >&2
  echo "    4) 本地 VERSION 文件已经是 $VERSION,重来前先用 git checkout 复位。" >&2
  exit 1
fi

echo
echo "==> 已推送 v${VERSION}。"
echo "    GitHub Actions 会自动出三个安装包并发布到 Releases 页。"
echo "    Release 的标题与正文由 CI 从 CHANGELOG 对应版本段自动生成"
echo "    (scripts/release_notes.py);想换标题可事后 gh release edit。"
echo "    查看进度: https://github.com/EkkoEzio/bilibili-downloader/actions"
