# 第三方组件与许可声明

> 本文件是**工程口径**的合规记录,不是法律意见,也不保证任何具体使用方式
> 合法或无争议。若要公开发行或商业分发,应咨询有执业资格的专业人士。

本项目随安装包分发的第三方二进制与素材列在下面。**安装包内的
`bin/` 目录同时带有各组件自己的许可文本**(`FFMPEG-LICENSE.txt`、
`imageio-ffmpeg-LICENSE.txt`),本文件是汇总与来源说明。

---

## 1. FFmpeg(内置可执行文件)

| 项 | 值 |
|---|---|
| 组件 | FFmpeg 可执行文件(`bin/ffmpeg` / `bin/ffmpeg.exe`) |
| 许可 | **GPL v2 或更高版本**(GNU General Public License) |
| 获取渠道 | pip 渠道:`imageio-ffmpeg` 的 wheel(见下一节) |
| 上游源码 | <https://ffmpeg.org/download.html> |
| 完整许可文本 | 安装包内 `bin/FFMPEG-LICENSE.txt`;GPL-2.0 全文见 <https://www.gnu.org/licenses/old-licenses/gpl-2.0.html> |

### 为什么是 GPL 构建

2026-11-30 核实:现成可下载的 FFmpeg 构建**没有 LGPL 的**——yt-dlp 官方
维护的 FFmpeg-Builds 只有 GPL 且没有 macOS;要在 CI 里为三个平台自行编译
LGPL 版本是另一项长期工程。维护者据此拍板(方案 §7 D1):**检测与提示、
内置都做,内置走 pip 渠道的 GPL 构建**。

已核实该二进制是 GPL 构建且**不含** nonfree 组件:其编译配置包含
`--enable-gpl`、`--enable-libx264`、`--enable-libx265`,
**不含** `--enable-nonfree`。

### 对应源码的获取方式(GPL 第 2 版的分发义务)

随包分发 GPL 二进制时,接收者必须能拿到对应源码。本项目采用的方式:

1. **上游源码**:FFmpeg 源码发布页 <https://ffmpeg.org/download.html>。
   下载源码压缩包并按上游记录的 configure 参数编译,即可得到功能等价的
   源码版本。
2. **本项目实际使用的二进制来源**:PyPI 的 `imageio-ffmpeg` 包
   <https://pypi.org/project/imageio-ffmpeg/>。该包把各平台的静态构建
   二进制随 wheel 分发。
3. **构建脚本**:`scripts/fetch_ffmpeg.py` 记录了 wheel 版本与 sha256,
   可据此复现出完全相同的二进制。

### 不含 ffprobe

`imageio-ffmpeg` 的 wheel **只提供 ffmpeg,不提供 ffprobe**。影响:

- yt-dlp 的**音视频合并只需要 ffmpeg**,不依赖 ffprobe——合并流程正常。
- 少数依赖 ffprobe 的功能不可用(例如 yt-dlp 对某些流做更精细的探测)。
  本项目不使用这些功能。

---

## 2. imageio-ffmpeg(FFmpeg 二进制的分发载体)

| 项 | 值 |
|---|---|
| 组件 | `imageio-ffmpeg` wheel(仅用于构建期取出 ffmpeg,不在运行时 import) |
| 许可 | **BSD 2-Clause**(打包器本身的许可) |
| 来源 | <https://pypi.org/project/imageio-ffmpeg/> |
| 锁定版本 | `0.8.2` |
| 完整许可文本 | 安装包内 `bin/imageio-ffmpeg-LICENSE.txt` |

**注意区分两层许可**:wheel 这个**打包器**是 BSD-2-Clause;它捆绑的
**ffmpeg 二进制本身**是 GPL。随包分发的实际义务来自后者(见上一节)。

各平台 wheel 文件名与 sha256 锁定在 `scripts/fetch_ffmpeg.py` 的
`WHEELS` 表里,构建时逐个校验。

---

## 3. 其他随包分发的第三方组件

安装包内的 Python 依赖由 `requirements.txt` 声明,其许可各自归属上游
项目(Flask:BSD-3-Clause;yt-dlp:Unlicense;qrcode:BSD-3-Clause;
Pillow:HPND;pywebview:BSD-3-Clause;pystray:ISC 等)。
完整的依赖清单与版本见 `requirements.txt` 与 `requirements-build.txt`。

macOS 安装包还随包分发了 `terminal-notifier.app`(来自 `pync` 依赖),
它是一个 macOS 原生应用,许可为 MIT。

---

## 4. 维护约定

- 更换内置 ffmpeg 的版本时,必须同步更新 `scripts/fetch_ffmpeg.py` 里的
  `WHEEL_VERSION` 与**全部平台的 sha256**,并在本文件里更新版本号。
- 构建脚本(`scripts/build_local.sh`)在取不到 ffmpeg 时**明确失败**,
  不会静默跳过——静默跳过会重现「安装包不带 ffmpeg 也不检测」的缺陷。
- 哈希对不上时构建必须中止:那意味着 PyPI 上的文件被替换过,或者
  本地记录的哈希过期了。
