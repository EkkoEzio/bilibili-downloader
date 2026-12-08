#!/usr/bin/env bash
# 本机构建:mac .app → dmg / Windows onedir → setup.exe,并跑产物隐私扫描。
#
# 关键点:先把源码复制到「不含个人信息的临时目录」再打包。
# .pyc 的 co_filename 会留下编译时的源码路径,直接在
# ~/Desktop/b站视频下载/ 下打包,安装包里就会烧进家目录路径——
# packaging/scan_artifact.py 会因此判定构建失败(这是故意的)。
#
# 用法:
#   ARCH=arm64  scripts/build_local.sh     # mac Apple Silicon
#   ARCH=x86_64 scripts/build_local.sh     # mac Intel
#   ARCH=x64    scripts/build_local.sh     # Windows(在 Git Bash 里跑)
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
ARCH="${ARCH:-arm64}"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
# CI 上没有项目 venv(用 setup-python 装的解释器),回退到 PATH 上的 python。
# 2026-11-22 首次发版时 Windows job 就死在这:找不到 .venv/bin/python 直接退出。
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python 2>/dev/null || command -v python3 2>/dev/null || true)"
fi
# 版本号来自 VERSION 文件(唯一来源)。之前从 CHANGELOG 里 grep,
# 顶部是「## [未发布]」时就会抓到上一个正式版号,产物名跟着错。
VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION" 2>/dev/null || true)"
if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "错误:VERSION 文件里没有合法版本号" >&2
  exit 1
fi

echo "==> 构建 $ARCH (v${VERSION:-未知})"

if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
  echo "错误:找不到 Python 解释器(可用 PYTHON=... 指定)" >&2
  exit 1
fi

# ---- 0. 取内置 ffmpeg(必须在暂存之前) ----
#
# 为什么单独一步、而且拿不到就**明确失败**:
#   内置 ffmpeg 是音视频合并的硬依赖(几乎所有视频档位都要合并)。
#   已发布的安装包既不带 ffmpeg 也不检测,用户跑到最后一步才看到
#   yt-dlp 的英文原文「ffmpeg not found… --ffmpeg-location」——而
#   --ffmpeg-location 是 GUI 用户用不了的参数。
#   「静默跳过」正是这个 bug 当初的形态,所以这里不允许跳过:
#   拿不到 ffmpeg 就**不构建**。
#
# 平台键由 ARCH 决定:构建 mac x86_64 包时不能拿 arm64 的二进制。
case "$ARCH" in
  arm64)   FFMPEG_PLATFORM="macosx_12_0_arm64" ;;
  x86_64)  FFMPEG_PLATFORM="macosx_10_13_x86_64" ;;
  x64)     FFMPEG_PLATFORM="win_amd64" ;;
  *)
    echo "错误:ARCH=$ARCH 无法映射到内置 ffmpeg 的平台" >&2
    echo "      (支持: arm64 / x86_64 / x64)" >&2
    exit 1
    ;;
esac

echo "==> 取内置 ffmpeg(平台 $FFMPEG_PLATFORM)"
if ! "$PYTHON" "$ROOT/scripts/fetch_ffmpeg.py" \
      --platform "$FFMPEG_PLATFORM" --dest "$ROOT/packaging/bin"; then
  echo "" >&2
  echo "错误:取内置 ffmpeg 失败,构建中止。" >&2
  echo "      安装包必须内置 ffmpeg(音视频合并的硬依赖)," >&2
  echo "      静默跳过会重现「用户跑到最后一步才炸」的老问题。" >&2
  echo "      常见原因:网络不通 / PyPI 上该版本被撤 / 哈希不匹配。" >&2
  echo "      排查:python scripts/fetch_ffmpeg.py --platform $FFMPEG_PLATFORM" >&2
  exit 1
fi

# ---- 1. 把源码复制到干净的临时目录 ----
STAGE="$(mktemp -d "/tmp/bili-build-${ARCH}-XXXXXX" 2>/dev/null || mktemp -d)"
CANARY_DIR=""
cleanup() {
  cd "$ROOT" 2>/dev/null || true
  [[ -n "$CANARY_DIR" ]] && rm -rf "$CANARY_DIR" 2>/dev/null || true
  rm -rf "$STAGE" 2>/dev/null || true
}
trap cleanup EXIT

echo "==> 暂存源码到 $STAGE"
mkdir -p "$STAGE/packaging"
# 只复制运行时必需 + 打包所需的东西。data/ docs/ tests/ 等一律不进暂存目录,
# 它们连「被打包的机会」都没有。
for item in app.py desktop.py runtime_paths.py config.py storage.py instance_lock.py \
            browser_cookies.py \
            bilibili_api.py bilibili_auth.py parsing.py downloader.py online.py \
            up_list.py auto_refresh.py extras.py quality.py request_governor.py \
            pagecache.py files.py taskstore.py update_check.py cleanup.py \
            requirements.txt requirements-build.txt \
            VERSION; do
  [[ -f "$ROOT/$item" ]] && cp "$ROOT/$item" "$STAGE/"
done
cp -R "$ROOT/templates" "$ROOT/static" "$STAGE/"
cp -R "$ROOT/packaging/." "$STAGE/packaging/"
# 内置 ffmpeg(第 0 步取的)与它的许可文本一起进暂存目录。
# 许可文本必须进包:GPL 二进制随包分发时要附许可文本与源码获取方式。
if [[ -d "$ROOT/packaging/bin" ]]; then cp -R "$ROOT/packaging/bin" "$STAGE/packaging/"; fi

# ---- 1b. 暂存源码树扫描(编译之前)----
#
# 为什么必须在编译前扫:PyInstaller 对 PYZ 条目先匿名化 co_filename,
# 再逐条 zlib 压缩,所以产物里**看不见**自家源码的任何字符串
# (实测 BD_DATA_DIR 这类自有字符串在产物主程序里 0 命中)。
# 源码里硬编码的家目录路径会随包发布,而扫描器对自家代码完全失明。
#
# 这一层扫的是「暂存目录里会被打进包的东西」:根目录 *.py(进 PYZ)
# 与 templates/ static/(spec 的 datas 白名单,原样进包)。
# 暂存目录本身已是不含个人信息的临时目录,但它是从仓库复制的——
# 仓库里若有硬编码路径,就该在这里被拦下。
echo "==> 暂存源码树隐私扫描(编译前)"
"$PYTHON" "$STAGE/packaging/scan_artifact.py" "$STAGE" --source-tree \
    --data-dir "$ROOT/data" --project-dir "$ROOT"

# ---- 1c. 扫描器自检(canary)----
#
# CI 上没有 data/(它不入库),动态推导出来的关键词接近空集,
# 扫描器可能「什么都没扫就通过」——空转的绿灯比红灯更危险。
# 所以造一个 canary:临时放一个含「家目录样式路径」的文件,
# 断言扫描器**非零退出**。
#
# 本机与 CI 都跑:本机有 data/ 时关键词是真实推导出来的,canary 同样要跑
# (证明扫描器确实会失败,而不是只在 CI 上假装失败)。
#
# canary 临时生成、用完即删:不进仓库、不进产物、不进暂存目录。
echo "==> 扫描器自检(canary)"
CANARY_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bd-canary-XXXXXX" 2>/dev/null || mktemp -d)"
# 用一个明显是「假的」家目录路径:不指向任何真实用户。
printf 'LEAK = "/Users/canary-probe-user/Desktop/secret"\n' > "$CANARY_DIR/probe.txt"
if "$PYTHON" "$STAGE/packaging/scan_artifact.py" "$CANARY_DIR" \
    --project-dir "$ROOT" >/dev/null 2>&1; then
  echo "错误:扫描器自检失败——canary 含家目录样式路径,扫描器却返回 0(扫描空转)" >&2
  exit 1
fi
echo "    canary 已按预期被拦下"
# 第二枚 canary(上一枚的假用户名测不出它):构建机**自己的**家目录。
# 账户名不通用(开发机)时必须被拦——否则本机构建的「扫描通过」是假绿灯
# (2026-12-07:旧实现把本机家目录无条件放进了豁免前缀)。
"$PYTHON" "$STAGE/packaging/scan_artifact.py" --self-check
# canary 用完即删:不留文件、不进仓库、不进产物。
rm -rf "$CANARY_DIR" 2>/dev/null || true
CANARY_DIR=""

# ---- 2. 构建依赖(装进独立的构建 venv,不碰项目运行时 venv) ----
# 之前直接往 $ROOT/.venv 里装打包依赖:那正是开发/日常运行用的环境,
# 装卸包会打断正在运行的服务(实测服务在构建期间掉线)。构建环境必须独立。
echo "==> 安装构建依赖(独立 venv)"
BUILD_VENV="$STAGE/.venv-build"
"$PYTHON" -m venv "$BUILD_VENV"
BUILD_PY="$BUILD_VENV/bin/python"
[[ -x "$BUILD_PY" ]] || BUILD_PY="$BUILD_VENV/Scripts/python.exe"
"$BUILD_PY" -m pip install -q --upgrade pip
"$BUILD_PY" -m pip install -q -r "$STAGE/requirements.txt" -r "$STAGE/requirements-build.txt"

# ---- 3. 打包 ----
echo "==> PyInstaller"
cd "$STAGE"
"$BUILD_PY" -m PyInstaller --noconfirm --clean \
    --distpath "$STAGE/dist" --workpath "$STAGE/build" \
    "$STAGE/packaging/bilibili.spec"

# macOS 产出 B站下载.app;Windows 产出 BiliDownloader/ 目录。
APP_BUNDLE="$STAGE/dist/BiliDownloader.app"
ONEDIR="$STAGE/dist/BiliDownloader"
if [[ ! -d "$APP_BUNDLE" && ! -d "$ONEDIR" ]]; then
  echo "错误:没找到打包产物" >&2
  exit 1
fi

# ---- 4. 产物隐私扫描(失败即构建失败) ----
# --project-dir:打包时 cwd 是暂存目录(名字随机),拿不到真正的仓库名,
# 显式指仓库根才能把「仓库名硬编码在源码里」这类泄露拦下。
echo "==> 产物隐私扫描"
for target in "$APP_BUNDLE" "$ONEDIR"; do
  [[ -d "$target" ]] || continue
  "$BUILD_PY" "$STAGE/packaging/scan_artifact.py" "$target" \
      --data-dir "$ROOT/data" --project-dir "$ROOT"
done

# ---- 5. 输出到 dist/ ----
echo "==> 收集产物"
mkdir -p "$ROOT/dist"
rm -rf "$ROOT/dist/BiliDownloader.app" "$ROOT/dist/BiliDownloader"
rm -f "$ROOT/dist/"*.dmg "$ROOT/dist/"*.exe "$ROOT/dist/"*.pkg
[[ -d "$APP_BUNDLE" ]] && cp -R "$APP_BUNDLE" "$ROOT/dist/"
[[ -d "$ONEDIR" ]] && cp -R "$ONEDIR" "$ROOT/dist/"

# ---- 6. 平台安装包 ----
if [[ "$(uname -s)" == "Darwin" ]]; then
  # 产物文件名全用 ASCII:bash 3.2 处理含中文的绝对路径会出现解析失败
  # (实测 dist 下的中文名文件无法被 cp 打开)。应用在 Finder 里显示的名字
  # 仍是中文(CFBundleDisplayName)。
  DMG="$ROOT/dist/BiliDownloader-${VERSION:-dev}-${ARCH}.dmg"
  STAGE_DMG="$STAGE/dmg"
  mkdir -p "$STAGE_DMG"
  if [[ -d "$ROOT/dist/BiliDownloader.app" ]]; then
    cp -R "$ROOT/dist/BiliDownloader.app" "$STAGE_DMG/"
  else
    echo "错误:没找到 .app,无法打 dmg" >&2
    exit 1
  fi
  # 拖进 Applications 的软链:安装体验跟官方 dmg 一致
  ln -s /Applications "$STAGE_DMG/Applications"
  hdiutil create -volname "B站下载" -srcfolder "$STAGE_DMG" -ov -format UDZO "$DMG"
  echo "==> 产物: $DMG"

  # ---- macOS 安装向导(.pkg)----
  # dmg 是「拖到应用程序」,Windows 那边是安装向导,两边体验不一致。
  # 这里额外出一个 .pkg:双击一步步装进 /Applications,和 Windows 对齐。
  # hostArchitectures:x86_64 包在 Apple Silicon 上也能跑(Rosetta),两个都列;
  # arm64 包只列 arm64,免得装到 Intel 机上根本跑不起来。
  PKG="$ROOT/dist/BiliDownloader-${VERSION:-dev}-${ARCH}.pkg"
  PKG_BUILD="$STAGE/pkg-build"
  PKG_PAYLOAD="$STAGE/pkg-payload"
  rm -rf "$PKG_PAYLOAD" "$PKG_BUILD"
  mkdir -p "$PKG_PAYLOAD/Applications" "$PKG_BUILD"
  cp -R "$ROOT/dist/BiliDownloader.app" "$PKG_PAYLOAD/Applications/"
  if [[ "$ARCH" == "arm64" ]]; then
    HOSTARCH="arm64"
  else
    HOSTARCH="x86_64,arm64"
  fi
  sed -e "s/__VERSION__/$VERSION/g" -e "s/__HOSTARCH__/$HOSTARCH/g" \
      "$ROOT/packaging/pkg/distribution.xml" > "$PKG_BUILD/distribution.xml"
  cp "$ROOT/packaging/pkg/welcome.html" "$ROOT/packaging/pkg/conclusion.html" "$PKG_BUILD/"
  cp "$ROOT/packaging/icon.icns" "$PKG_BUILD/icon.icns"
  pkgbuild --root "$PKG_PAYLOAD" --install-location / \
           --identifier "com.ekko.bilibili.downloader" \
           --version "$VERSION" "$PKG_BUILD/component.pkg"
  productbuild --distribution "$PKG_BUILD/distribution.xml" \
                --resources "$PKG_BUILD" \
                --package-path "$PKG_BUILD" \
                "$PKG"
  echo "==> 产物: $PKG"
else
  # Windows:Inno Setup 出单文件安装程序
  if command -v iscc >/dev/null 2>&1; then
    echo "==> Inno Setup"
    # 绝对路径用 /D 宏传进去(Inno 的路径常量在 6.x 里 {src} 已废弃,
    # 相对路径基准又容易和编译目录混淆)——Git Bash 下用 cygpath 转成 Windows 路径
    ROOT_WIN="$(cygpath -w "$ROOT" 2>/dev/null || echo "$ROOT")"
    (cd "$ROOT" && iscc "/DMyRoot=$ROOT_WIN" packaging/bilibili.iss)
    echo "==> 产物: $ROOT/dist/BiliDownloader-Setup-*.exe"
  else
    echo "==> 跳过安装程序(未找到 iscc;choco install innosetup 可装)"
    echo "    可直接分发 dist/BiliDownloader/ 目录"
  fi
fi

echo "==> 完成。产物在 $ROOT/dist/"
