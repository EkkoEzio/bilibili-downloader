#!/bin/sh
# BiliDownloader 服务器模式镜像的入口:修正挂载目录属主 → 降权 → 执行命令。
#
# 为什么需要它:compose 首次 up 时 ./data、./downloads 由 Docker 以 root 建出来,
# 镜像里固定 USER bd(1000)的话应用一行都写不进去,起来即崩(2026-12-07 审查)。
# 这里以 root 起动,只把两个挂载**根目录本身**的属主改成 bd(不递归:下载卷
# 可能很大,也不该擅自改用户已有文件的属主),再用 setpriv 降到 bd 执行。
# 用 --user 指定了非 root 用户时(已是 bd 或别的 uid),直接执行、不碰属主。
#
# 只用 POSIX sh:基础镜像是 Debian,dash 不认 bash 语法。
set -eu

if [ "$(id -u)" = "0" ]; then
    for dir in "${BD_DATA_DIR:-/data}" "${BD_DOWNLOAD_DIR:-/downloads}"; do
        if [ -d "$dir" ]; then
            chown bd:bd "$dir" 2>/dev/null \
                || echo "[entrypoint] 改不了 $dir 的属主(只读挂载或 NFS root_squash),应用可能写不进去" >&2
        fi
    done
    # HOME 必须一起换:降权后环境里的 HOME 仍是 /root,应用按 ~ 解析的路径
    # (yt-dlp 缓存等)会落到一个写不进去的目录。
    HOME=/home/bd
    export HOME
    exec setpriv --reuid=1000 --regid=1000 --init-groups --inh-caps=-all "$@"
fi

exec "$@"
