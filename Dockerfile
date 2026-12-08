# BiliDownloader 服务器模式镜像(Docker / NAS 部署)。
#
# 桌面安装包(README「打包与发布」)与这个镜像互不影响:桌面走 127.0.0.1,
# 镜像里 app.py 以远程访问模式启动,启动校验强制要求口令与可信主机白名单。
#
# 构建:docker build -t bili-downloader .
# 运行:见仓库根 docker-compose.yml(推荐,含数据卷与必填环境变量说明)。
#
# 隐私:进镜像的文件走**白名单**(下面的 COPY 行),.dockerignore 只是第二道
# 兜底——与桌面打包「白名单进包 + 产物扫描」同一纪律。本地 data/(真实
# 登录态/任务史)、docs/、tests/、scripts/ 等一律不进镜像;新增根目录模块又
# 忘了 COPY 时,tests/test_docker_assets.py 会在 pytest 里先红。
# 构建与启动冒烟在 CI 的 docker-smoke job(本机没有 docker)。
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BD_DATA_DIR=/data \
    BD_DOWNLOAD_DIR=/downloads

# ffmpeg:合并音视频必需(downloader 在 PATH 上找它)。
# util-linux:setpriv——入口脚本以 root 修正挂载目录属主后降权用
# (slim 镜像不保证自带,显式安装;已有时 apt 是空操作)。
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg util-linux \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt

# ---- 白名单:只进运行时必需的文件 ------------------------------------------
# 此前是 `COPY . ./`:能不能进镜像全靠 .dockerignore 的排除清单,漏排一项
# (本机截图、IDE 目录、设计稿、交接笔记)就把开发者的个人信息打进镜像
# (2026-12-07 审查)。根目录 *.py 与桌面打包白名单同源
# (tests/test_packaging_whitelist.py)。
COPY *.py ./
COPY templates/ ./templates/
COPY static/ ./static/
COPY VERSION ./VERSION
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh

# NAS 数据卷习惯 uid/gid 1000(如 fnOS 的 /vol1/1000);应用进程始终以该用户
# 运行。主机用户不同时可用 docker run --user 覆盖(此时入口脚本不再 chown)。
RUN groupadd -g 1000 bd \
    && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin bd \
    && mkdir -p /data /downloads \
    && chown -R bd:bd /data /downloads

# 镜像默认以 root 起动,入口脚本只做一件事:把绑定挂载进来的数据/下载目录的
# 属主改成 bd,然后 setpriv 降权执行 app.py。compose 首次 up 时这两个目录由
# Docker 以 root 建出来,固定 USER bd 的话应用一行都写不进去(2026-12-07 审查)。
USER root

EXPOSE 5050

# 健康检查:本机 HTTP 自探;开启了 BD_ACCESS_TOKEN 时带上 Bearer 头。
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request; req=urllib.request.Request('http://127.0.0.1:%s/' % os.environ.get('BD_PORT','5050')); tok=os.environ.get('BD_ACCESS_TOKEN',''); tok and req.add_header('Authorization','Bearer '+tok); urllib.request.urlopen(req,timeout=4)"]

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "app.py"]
