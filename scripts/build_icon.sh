#!/usr/bin/env bash
# 生成应用图标的全部尺寸。
#
#   packaging/icon.png  →  packaging/icon.icns (macOS)
#                        →  packaging/icon.ico  (Windows)
#                        →  static/icons/app-icon.png (界面/favicon)
#                        →  static/icons/app-icon-32.png (favicon/顶栏 logo)
#
# 源文件是吉祥物位图主图(1024×1024 RGBA,圆角方块外透明)。
# 全程用 Pillow 缩放,不再依赖 rsvg-convert;产物 .icns / .ico 仍提交进
# 仓库(iconutil 仅 macOS 可用)。
#
# macOS 的 .icns 需要留边(方形图标占画布约 80%),Windows 的 .ico 是满幅,
# 所以两种平台用同一份源文件、不同的留边策略。
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
PKG="$ROOT/packaging"
MASTER="$PKG/icon.png"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"

[[ -f "$MASTER" ]] || { echo "错误:找不到 $MASTER" >&2; exit 1; }
command -v iconutil >/dev/null 2>&1 || { echo "错误:需要 iconutil(仅 macOS)" >&2; exit 1; }

WORK="$(mktemp -d)"
cleanup() { cd "$ROOT" 2>/dev/null || true; rm -rf "$WORK" 2>/dev/null || true; }
trap cleanup EXIT

echo "==> 归一化满幅 PNG(1024,Windows .ico / 界面用)"
FULL="$WORK/full.png"
"$PYTHON" - "$MASTER" "$FULL" <<'PY'
import sys
from PIL import Image

src = Image.open(sys.argv[1]).convert("RGBA")
src.resize((1024, 1024), Image.LANCZOS).save(sys.argv[2])
print("full 1024 from", src.size)
PY

echo "==> 生成 icon.ico(Windows,满幅)"
"$PYTHON" - "$FULL" "$PKG/icon.ico" <<'PY'
import sys
from PIL import Image

src = Image.open(sys.argv[1]).convert("RGBA")
sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
src.save(sys.argv[2], format="ICO", sizes=sizes)
print("icon.ico ->", [f"{w}x{h}" for w, h in sizes])
PY

echo "==> 生成 icon.icns(macOS,方形图标留 80% 边)"
"$PYTHON" - "$FULL" "$WORK/inset.png" <<'PY'
import sys
from PIL import Image

# macOS 图标规范:圆角方块约占画布 80%,四周留透明边,
# 这样在 Dock / 访达里与系统图标视觉重量一致。
src = Image.open(sys.argv[1]).convert("RGBA")
side = int(src.width * 0.82)
inset = src.resize((side, side), Image.LANCZOS)
canvas = Image.new("RGBA", src.size, (0, 0, 0, 0))
canvas.paste(inset, ((src.width - side) // 2, (src.height - side) // 2), inset)
canvas.save(sys.argv[2])
print("inset", side, "in", src.width)
PY

SET="$WORK/icon.iconset"
mkdir -p "$SET"
"$PYTHON" - "$WORK/inset.png" "$SET" <<'PY'
import sys
from PIL import Image

src = Image.open(sys.argv[1]).convert("RGBA")
out = sys.argv[2]
for px, name in [(16, "icon_16x16.png"), (32, "icon_16x16@2x.png"),
                  (32, "icon_32x32.png"), (64, "icon_32x32@2x.png"),
                  (128, "icon_128x128.png"), (256, "icon_128x128@2x.png"),
                  (256, "icon_256x256.png"), (512, "icon_256x256@2x.png"),
                  (512, "icon_512x512.png"), (1024, "icon_512x512@2x.png")]:
    src.resize((px, px), Image.LANCZOS).save(f"{out}/{name}")
print("iconset 10 张写好")
PY
iconutil -c icns "$SET" -o "$PKG/icon.icns"
echo "icon.icns -> $PKG/icon.icns"

echo "==> 生成界面用 PNG"
mkdir -p "$ROOT/static/icons"
"$PYTHON" - "$FULL" "$ROOT/static/icons" <<'PY'
import sys
from PIL import Image

src = Image.open(sys.argv[1]).convert("RGBA")
outdir = sys.argv[2]
src.resize((512, 512), Image.LANCZOS).save(f"{outdir}/app-icon.png")
src.resize((32, 32), Image.LANCZOS).save(f"{outdir}/app-icon-32.png")
print("app-icon.png 512 / app-icon-32.png 32 写好")
PY

echo "==> 完成"
ls -la "$PKG/icon.icns" "$PKG/icon.ico" "$ROOT/static/icons/"
