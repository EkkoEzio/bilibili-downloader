"""桌面窗口壳:原生窗口 + 内嵌本机服务 + 后台常驻。

双击 .app 之后:不开终端、不进浏览器,直接开一个系统原生窗口
(mac 用 WKWebView,Windows 用 WebView2)。

这个应用本质上是个「监控器」——盯住 UP 的新投稿并自动下载。所以:

  * **关窗口 ≠ 退出**:点左上角关闭只是把窗口收起来,服务、追更轮询、
    下载队列全部继续在后台跑(托盘图标常驻,菜单里可再唤出窗口/退出)。
    此前关闭窗口会让进程直接死掉——后台线程被强杀,macOS 还会弹崩溃
    提示,正在下的任务也一起断(2026-11-22 用户报障)。
  * **退出要走托盘菜单**:菜单里的「退出应用」会先优雅停掉 HTTP 服务,
    再关窗口、退出进程,不产生崩溃弹窗。

业务逻辑一行没改——本文件只做四件事:
  1. 把 bundle 内置的可执行目录补进 PATH(ffmpeg/ffprobe 的硬依赖);
  2. 把 app.py 的 Flask 服务跑在后台线程里(用 make_server,便于优雅停);
  3. 等服务 ready 后用 webview 打开窗口;
  4. 接管「关窗口」,改成收起到托盘。

源码运行(开发调试)也能用:python desktop.py。

可观测性(TECH-12):
  * **桌面版没有终端**——`print` 的内容用户根本看不见,打包成 GUI 之后
    stdout/stderr 没有终端可看。所以本模块一律用 `logging.getLogger("bd.desktop")`
    写日志(logging 的配置由 app.py 负责,本模块只取 logger、不自己 basicConfig)。
  * **GUI 层失败表现为静默退出**——没有全局异常钩子时,主线程未捕获异常
    只在 stderr 打一行 traceback,打包版直接闪退,用户什么都看不到。
    这里装 `sys.excepthook` 与 `threading.excepthook`:写日志 + 给用户弹提示。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

APP_TITLE = "B站下载"
READY_TIMEOUT = 60.0

# 桌面壳自己的 logger。日志配置(文件 + 控制台)由 app.py 负责,
# 这里只取 logger:重复 basicConfig 会把 app.py 的轮转文件处理器顶掉。
log = logging.getLogger("bd.desktop")

# ---------------------------------------------------------------------------
# 完成通知:托盘图标的 notify(PROD-17)
# ---------------------------------------------------------------------------
# 托盘图标在 main() 里创建,而完成通知由下载 worker(另一条线程)触发,
# 所以这里保留一个模块级引用当「已就绪托盘」的登记处:
#   * Windows:pystray 的 win32 后端把 notify 映射到 Shell_NotifyIcon 的
#     气泡/通知,复用常驻托盘,零新增二进制依赖;
#   * Linux 等:后端实现了 notify 就用,没实现(HAS_NOTIFICATION=False 或
#     NotImplementedError)就当没有这个能力,安静跳过;
#   * macOS 不走这里——terminal-notifier 的「点击在 Finder 中显示」是它
#     独有的,pystray 的 osascript 版做不到,不能替换。
# 打包态的入口脚本就是本文件,它以 __main__ 身份执行;downloader 查找入口
# 时必须先看 __main__(见 downloader._desktop_notifier),否则 import
# desktop 会拿到另一份模块、看不到这里登记过的图标。
_tray_icon = None


def register_tray(icon) -> None:
    """登记已创建的托盘图标;下载 worker 会从这里取通知通道。"""
    global _tray_icon
    _tray_icon = icon


def unregister_tray(icon=None) -> None:
    """注销托盘图标(退出/停止托盘后不再向已死的图标发通知)。

    传 ``icon`` 时只注销同一枚图标,避免晚到的旧图标顶掉新图标。
    """
    global _tray_icon
    if icon is None or _tray_icon is icon:
        _tray_icon = None


def notify(title: str, message: str) -> bool:
    """用常驻托盘发一条系统通知,返回是否已交给托盘后端;绝不抛异常。

    这是平台无关的完成通知入口(downloader 在非 macOS 分支调用)。
    通知只是下载完成后的附加能力:没有托盘、后端不支持、Shell_NotifyIcon
    失败,都只能记日志并返回 False,不能影响下载任务状态或 worker 线程。
    """
    icon = _tray_icon
    if icon is None:
        log.debug("没有可用的托盘图标,跳过系统通知")
        return False
    try:
        # pystray 用类属性声明后端是否实现通知(xorg 后端显式置 False);
        # 没实现的后端会抛 NotImplementedError,下面一并兜住。
        if not getattr(icon, "HAS_NOTIFICATION", True):
            log.debug("当前托盘后端不支持系统通知")
            return False
        icon.notify(message, title)
        return True
    except NotImplementedError:
        log.debug("当前托盘后端不支持系统通知")
        return False
    except Exception as exc:  # noqa: BLE001 - 通知失败绝不能影响调用方
        log.warning("托盘通知发送失败:%s", exc)
        return False


def prepare_environment() -> None:
    """打包后把 bundle 里的可执行目录补进 PATH。

    ffmpeg/ffprobe 是音视频合并的硬依赖。源码运行时靠系统 PATH(启动器
    启动.command 会检查 command -v);打包后 .app 启动时 PATH 不含
    /opt/homebrew/bin,yt-dlp 找不到 ffmpeg → 合并失败。这里在导入任何
    业务模块之前补上。
    """
    import runtime_paths

    bundled = runtime_paths.bundled_bin_dir()
    if bundled:
        current = os.environ.get("PATH", "")
        os.environ["PATH"] = (f"{bundled}{os.pathsep}{current}"
                              if current else str(bundled))


def show_error(title: str, message: str) -> None:
    """启动失败时给一个能看见的提示(GUI 里没有终端可看日志)。

    日志 + 系统提示双写:日志留证据(给维护者看),系统提示给用户看。
    提示本身失败(没有 osascript、没有 tkinter、权限不足)不能抛——
    这里正处于错误处理路径,再抛一次会把原始错误吃掉。
    """
    log.error("%s: %s", title, message)
    if sys.platform == "darwin":
        try:
            script = (f'display alert {json_quote(title)} '
                      f'message {json_quote(message)}')
            subprocess.run(["osascript", "-e", script], check=False,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
            return
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("系统弹窗(osascript)不可用:%s", exc)
    try:
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror(title, message)
        root.destroy()
    except Exception as exc:  # noqa: BLE001 - 错误路径的兜底,不能再抛
        log.warning("系统弹窗(tkinter)不可用:%s", exc)


def json_quote(text: str) -> str:
    """给 AppleScript 用的引号转义。"""
    return '"' + str(text).replace('\\', '\\\\').replace('"', '\\"') + '"'


def ready_deadline(timeout: float = READY_TIMEOUT) -> float:
    """等后端 ready 的截止时刻(``time.monotonic`` 时基)。

    抽出来是为了能测「截止时间怎么算」而不真的等 60 秒。
    """
    return time.monotonic() + max(0.0, float(timeout))


def wait_ready(port: int, timeout: float = READY_TIMEOUT) -> bool:
    """等后端 ready 再开窗口——否则窗口会先显示一个连接失败页。

    超时是「服务没起来」,在 GUI 里表现为窗口一闪就没了或者一直转圈,
    所以超时后要说一句话(日志 + 之后的系统提示)。
    """
    deadline = ready_deadline(timeout)
    url = f"http://127.0.0.1:{port}/api/config"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                if 200 <= response.status < 400:
                    return True
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # 服务还没起来是启动期的正常状态(重试中),记 debug 不记 warning:
            # warning 级别会在每次启动都刷一串无用的连接失败。
            log.debug("等待服务就绪:%s", exc)
        time.sleep(0.4)
    log.error("服务在 %.0f 秒内没有就绪(port=%s)", float(timeout), port)
    return False


def tray_image():
    """托盘图标:用应用自己的图标,找不到就画一个粉色方块。"""
    try:
        from PIL import Image
        import runtime_paths

        candidates = [
            runtime_paths.bundle_root() / "static" / "icons" / "app-icon-32.png",
            Path(__file__).resolve().parent / "static" / "icons" / "app-icon-32.png",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return Image.open(candidate).convert("RGBA")
        log.info("没找到托盘图标文件,改用默认色块")
        return Image.new("RGBA", (32, 32), (251, 114, 153, 255))
    except Exception as exc:  # noqa: BLE001 - 没有图标不该让应用起不来
        log.warning("托盘图标不可用(将退化为无托盘):%s", exc)
        return None


def start_server(app_module, port: int):
    """起 Flask 服务并返回 (server, 启动函数)。

    用 werkzeug 的 make_server 而不是 app.run():app.run() 把 server 对象
    藏在内部,退出时没法优雅 shutdown——只能靠杀进程,那会连带把后台线程
    强杀(正在下的任务断掉,macOS 还会弹崩溃提示)。
    """
    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", port, app_module.app, threaded=True)

    def loop() -> None:
        try:
            server.serve_forever()
        except Exception:  # noqa: BLE001 - 服务线程退出只记日志
            log.exception("HTTP 服务线程异常退出")

    return server, loop


def _port_is_free(port: int) -> bool:
    """探一下端口能不能绑。

    先探再绑:直接让 werkzeug 去绑,失败时它会 sys.exit(1)
    (SystemExit,不是 OSError)→ GUI 模式下没有任何输出,应用直接静默消失。
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def candidate_ports(preferred: int, attempts: int = 20) -> list[int]:
    """从 preferred 开始、往后 ``attempts`` 个候选端口(到 65535 为止)。

    抽出来是为了能测边界(端口越界、attempts 上限)而不真的起服务。
    """
    ports: list[int] = []
    for offset in range(max(1, int(attempts))):
        port = int(preferred) + offset
        if port > 65535:
            break
        ports.append(port)
    return ports


def start_server_on_free_port(app_module, preferred: int, attempts: int = 20):
    """在 preferred 及之后的端口上找一个能绑定的,返回 (port, server, loop)。

    打包版是双击启动的,不该因为「本机已经跑着一个实例」就打不开——
    源码版、装完的副本、浏览器版都可能占着默认端口(5050)。
    这里往后找一个空闲端口,窗口照常打开(它指向自己的端口)。

    两层判定:先探(``_port_is_free``)再真绑(``start_server``)。探只能
    排除「明确被占」的端口;真绑仍可能失败(端口在 TIME_WAIT、权限不足),
    所以真绑失败也要往后试,不能只试一个就放弃。
    """
    last = None
    for port in candidate_ports(preferred, attempts):
        if not _port_is_free(port):
            last = OSError(f"端口 {port} 已被占用")
            continue
        try:
            server, loop = start_server(app_module, port)
            return port, server, loop
        except (OSError, SystemExit) as exc:
            # werkzeug 绑定失败时走的是 sys.exit(1)(SystemExit);
            # 只接 OSError 会漏掉它 → 整个应用静默退出(2026-11-22 实测)。
            last = exc
            continue
    raise last if last else OSError("没有可用端口")


def probe_url(port: int, path: str, timeout: float = 5.0) -> tuple[bool, str]:
    """探一个本机 URL,返回 (是否可用, 说明)。

    说明里只放状态码或错误类型——**不放响应体**:自检的产物会被 CI 打印,
    响应体可能含用户数据。
    """
    url = f"http://127.0.0.1:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status = int(response.status)
            if 200 <= status < 400:
                return True, f"HTTP {status}"
            return False, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


# 自检要探的路径。每一项对应 release.yml 注释里声称验证的那一件事:
#   /                      —— 模板能不能渲染(PyInstaller 的 templates/ 落点)
#   /static/css/main.css   —— 静态资源出不出得来
#   /api/app/info          —— 版本/ffmpeg 等运行时形态信息
SELFTEST_PATHS = (
    ("/", "模板渲染"),
    ("/static/css/main.css", "静态资源"),
    ("/api/app/info", "运行时信息"),
)

# 自检还要验「内置 ffmpeg 在不在」:打包产物带 ffmpeg 是为了合并音视频,
# 缺了它绝大多数档位都会下载失败(2026-11-30 TECH-01)。源码形态没有内置
# ffmpeg 目录,那一项按「不适用」跳过,不判失败——自检跑在打包产物里时
# 才是必检项。
def _bundled_ffmpeg_ok() -> tuple[bool, str]:
    """内置 ffmpeg 是否就位(打包态才检查)。"""
    try:
        import runtime_paths

        bundled = runtime_paths.bundled_bin_dir()
    except Exception as exc:  # noqa: BLE001 - 推不出目录就当没内置
        return True, f"推算内置 ffmpeg 目录失败:{exc}"
    if not bundled or not bundled.exists():
        return True, "源码形态(无内置 ffmpeg 目录),不适用"
    exe = bundled / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not exe.is_file():
        return False, f"内置 ffmpeg 缺失:{exe}"
    return True, f"内置 ffmpeg 就位:{exe.name}"


def run_selftest_probes(port: int, paths=SELFTEST_PATHS) -> list[dict]:
    """跑一遍自检探测,返回逐项结果(可 JSON 化)。

    自检跑在打包产物里:此时没有登录态,``/`` 渲染的是未登录的首页——
    这正是要验的(模板在不在、渲染会不会炸)。``/api/app/info`` 不需要登录。
    """
    results: list[dict] = []
    for path, label in paths:
        ok, detail = probe_url(port, path)
        results.append({"path": path, "label": label, "ok": ok, "detail": detail})
        (log.info if ok else log.error)(
            "自检 %s(%s):%s", label, path, detail)
    return results


def selftest() -> int:
    """打包后冒烟自检:起服务 → 探活 → 退出。

    打包成 GUI 之后 stdout/stderr 没有终端可看,所以用退出码 + 数据目录里
    的 selftest.json 汇报:
        0 = 服务已就绪(模板/静态资源/运行时信息都正常)
        3 = 服务没起来
        4 = 导入 app 失败(单实例锁拿不到等)
        5 = 服务起来了但探测项没过(模板/静态资源/接口有问题)

    CI 用它验证「冻结后的包真的能启动」——这是打包链路唯一能自动判定的
    端到端检查:模板能不能找到、静态资源能不能出、数据目录有没有被外置。

    注意:自检在打包产物里跑,此时**没有登录态**,也没有 data/ 以外的东西。
    所以探测项必须是「不需要登录就能通」的,也不能假设数据目录里有什么。

    自检跑在 CI 上(没有图形会话),所以异常钩子只记日志不弹窗——
    弹窗既没意义,也可能把构建挂住。
    """
    install_excepthooks(notify=False)
    prepare_environment()
    try:
        import app as app_module
    except SystemExit as exc:
        log.error("自检:导入 app 失败:%s", exc)
        return 4

    import config
    import pagecache
    import auto_refresh

    try:
        port, server, loop = start_server_on_free_port(app_module,
                                                      int(config.PORT))
    except OSError as exc:
        # 端口被占用是自检最常见的失败:直接给出可判定的退出码,别抛栈
        log.error("自检:端口不可用:%s", exc)
        return 3

    def run() -> None:
        try:
            pagecache.purge_stale()
            auto_refresh.start_loop()
        except Exception as exc:  # noqa: BLE001 - 自检不因后台线程失败而中止
            log.warning("自检:后台任务启动失败:%s", exc)
        loop()

    threading.Thread(target=run, daemon=True, name="bd-selftest").start()
    if not wait_ready(port, timeout=30):
        server.shutdown()
        return 3

    probes = run_selftest_probes(port)
    ok = all(item["ok"] for item in probes)

    # 内置 ffmpeg:打包产物带它是为了合并音视频,缺了绝大多数档位下载不了。
    # 源码形态没有内置目录 → 不适用,不判失败(2026-11-30 TECH-01)。
    ff_ok, ff_detail = _bundled_ffmpeg_ok()
    probes.append({"path": "bundle/bin/ffmpeg", "label": "内置 ffmpeg",
                   "ok": ff_ok, "detail": ff_detail})
    ok = ok and ff_ok

    try:
        report = config.DATA_DIR / "selftest.json"
        report.write_text(
            json.dumps({"ok": ok, "data_dir": str(config.DATA_DIR),
                        "port": port, "probes": probes,
                        "ffmpeg": {"ok": ff_ok, "detail": ff_detail}},
                       ensure_ascii=False),
            encoding="utf-8")
        log.info("自检报告已写入:%s", report)
    except OSError as exc:
        # 报告写不出去(数据目录不可写)不能让自检失败:探测结果才是判据
        log.warning("自检:报告写不出去:%s", exc)

    server.shutdown()
    if not ok:
        failed = ", ".join(item["path"] for item in probes if not item["ok"])
        log.error("自检:以下探测项未通过:%s", failed)
        return 5
    log.info("自检通过(port=%s,data_dir=%s)", port, config.DATA_DIR)
    return 0


def instance_info_path():
    """桌面实例的运行时信息(端口等),给「第二个实例」用。"""
    import runtime_paths

    return runtime_paths.data_dir() / "instance.json"


def write_instance_info(port: int) -> None:
    """记录本实例的端口。

    再双击一次时,第二个实例靠它找到已有实例的服务端口,
    于是变成「只开窗口的客户端」,而不是弹一句「已有实例在运行」
    (2026-11-22 用户报障:退不出去也打不开)。
    """
    try:
        instance_info_path().write_text(
            json.dumps({"pid": os.getpid(), "port": int(port)},
                       ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        # 写不进去只影响「再双击一次时能连上」,不影响本次运行;
        # 但必须留痕——否则现象是「第二次双击打不开」,无从查起。
        log.warning("写 instance.json 失败(再双击一次将连不上):%s", exc)


def read_instance_port(default: int = 5050) -> int:
    """已有实例的端口:优先读 instance.json,读不到就试默认端口。"""
    try:
        payload = json.loads(instance_info_path().read_text(encoding="utf-8"))
        port = int(payload.get("port") or 0)
        if 1 <= port <= 65535:
            return port
        log.warning("instance.json 里的端口不合法:%r,回退到默认端口", port)
    except FileNotFoundError:
        # 正常态:还没有别的实例在跑(没写过 instance.json)。
        log.debug("没有 instance.json,用默认端口 %s", default)
    except (OSError, ValueError, TypeError) as exc:
        log.warning("读 instance.json 失败,回退到默认端口 %s:%s", default, exc)
    return int(default)


def make_closing_handler(window, state):
    """生成「关窗口」的处理器:收进后台,而不是退出。

    返回 False 表示「这次关闭不算数」——进程继续跑,下载与追更都不受影响
    (2026-11-22 用户要求:这东西本质是个监控器)。

    用**最小化**而不是隐藏:最小化的窗口留在 Dock 里,点一下 Dock 图标
    就回来了;隐藏掉则窗口凭空消失,用户不知道去哪找、也以为应用死了
    (用户报障「退不出去」就是这么来的)。最小化不可用时才回退到隐藏。
    """
    def on_closing():
        if state.get("quitting"):
            return True
        try:
            window.minimize()
        except Exception as exc:  # noqa: BLE001 - 最小化不可用才回退隐藏
            log.warning("最小化窗口失败,改用隐藏:%s", exc)
            try:
                window.hide()
            except Exception as exc:  # noqa: BLE001 - 隐藏也不行就真退出
                log.warning("隐藏窗口也失败,按退出处理:%s", exc)
                return True
        return False

    return on_closing


def _open_client_window() -> int:
    """已有实例在跑时的行为:开一个连到它的窗口,而不是报错退出。

    这样「再双击一次」一定有反应:第二个进程只是个窗口客户端,
    关掉它不影响已有实例(服务、下载、追更都还在那里跑)。
    (2026-11-22 用户报障:双击后弹「已有另一个实例在运行」,打不开。)
    """
    try:
        import webview
    except ImportError as import_error:
        show_error("缺少依赖", f"pywebview 未安装:{import_error}")
        return 1

    port = read_instance_port()
    window = webview.create_window(APP_TITLE, f"http://127.0.0.1:{port}/",
                                   width=1320, height=900, min_size=(960, 640))

    def quit_client() -> None:
        try:
            window.destroy()
        except Exception as exc:  # noqa: BLE001 - 客户端关窗失败不影响退出
            log.warning("客户端窗口销毁失败:%s", exc)

    # 窗口客户端也盯着退出请求:界面上按「退出应用」时,
    # 所有窗口一起关掉,不留一个连着已停服务的空壳。
    threading.Thread(target=watch_quit_request, args=(quit_client,),
                     daemon=True, name="bd-quit-watch").start()

    try:
        webview.start()
    except Exception as exc:  # noqa: BLE001 - 客户端窗口起不来就退出
        log.exception("客户端窗口启动失败:%s", exc)
    return 0


def quit_request_path():
    """退出请求标记文件的位置(数据目录里的 quit.request)。"""
    import runtime_paths

    return runtime_paths.data_dir() / "quit.request"


def watch_quit_request(on_quit, poll_interval: float = 0.4) -> None:
    """盯着数据目录里的 quit.request:界面里的「退出应用」按下去时,
    桌面壳优雅停服务、关窗口、退出进程。

    走文件而不是直接 os._exit:直接退出会打断任务记录的持久化。
    """
    path = quit_request_path()
    while True:
        try:
            if path.exists():
                # 不删这个文件:守护进程与窗口客户端都要看到它,
                # 谁先删谁就把信号吃掉了。残留由下次启动清理。
                log.info("收到退出请求,开始优雅退出")
                on_quit()
                return
        except OSError as exc:
            log.debug("检查退出请求时出错(继续等):%s", exc)
        time.sleep(poll_interval)


def clear_stale_quit_request() -> None:
    """启动时清掉上一次的退出请求残留。

    只在**主实例**启动时调用(拿到单实例锁之后):客户端实例不能清,
    否则会把主实例的退出信号吃掉(见 main 里的说明)。
    """
    path = quit_request_path()
    try:
        if path.exists():
            path.unlink()
            log.info("已清掉上一次的退出请求残留")
    except OSError as exc:
        log.warning("清退出请求残留失败:%s", exc)


def find_ffmpeg() -> str:
    """找到可用的 ffmpeg 可执行文件;找不到返回空串。

    查找顺序:PATH 优先(用户自己装的),其次是 bundle 内置的
    (``runtime_paths.bundled_bin_dir()``)——``prepare_environment`` 会把
    内置目录补进 PATH,所以打包形态下第一条路径通常就能命中。
    """
    import shutil

    found = shutil.which("ffmpeg")
    if found:
        return found

    import runtime_paths

    bundled = runtime_paths.bundled_bin_dir()
    if bundled:
        name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        candidate = bundled / name
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError as exc:
            log.debug("检查内置 ffmpeg 失败:%s", exc)
    return ""


# ffmpeg 检测结果缓存:``ffmpeg -version`` 要起一个子进程,
# 不能每个接口请求都跑一次。缓存带 TTL:用户中途装了 ffmpeg,
# 过一会儿就能被发现,不用重启应用。
_FFMPEG_CACHE_TTL = 300.0
_ffmpeg_cache: dict | None = None
_ffmpeg_cached_at = 0.0


def detect_ffmpeg(refresh: bool = False) -> dict:
    """检测 ffmpeg 的可用性与版本:``{ok, version}``。

    缺 ffmpeg 是安装包形态的高频故障——凡是要合并音视频的下载(几乎所有
    视频档位)都会在最后一步失败,用户看到的是 yt-dlp 的英文原文。

    这里给结构化结果而不是布尔,让界面能说出「有但版本多少」。
    结果里**不含可执行文件路径**:那是本机信息,不该从接口出去。
    """
    global _ffmpeg_cache, _ffmpeg_cached_at
    now = time.monotonic()
    if (_ffmpeg_cache is not None and not refresh
            and now - _ffmpeg_cached_at < _FFMPEG_CACHE_TTL):
        return dict(_ffmpeg_cache)

    info = {"ok": False, "version": ""}
    executable = find_ffmpeg()
    if executable:
        try:
            result = subprocess.run(
                [executable, "-version"], check=False,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=10,
            )
            first = ""
            if result.stdout:
                lines = result.stdout.splitlines()
                first = lines[0] if lines else ""
            # 输出形如 "ffmpeg version 6.1.1 Copyright (c) ..."
            parts = first.split()
            version = ""
            if len(parts) >= 3 and parts[0] == "ffmpeg" and parts[1] == "version":
                version = parts[2]
            info = {"ok": result.returncode == 0, "version": version}
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("检测 ffmpeg 失败:%s", exc)
            info = {"ok": False, "version": ""}
    else:
        log.info("没找到 ffmpeg(音视频合并会失败)")

    _ffmpeg_cache = info
    _ffmpeg_cached_at = now
    return dict(info)


def app_version() -> str:
    """读应用版本号;读不到返回空串(不猜、不硬编码)。

    打包形态下 VERSION 文件在 bundle 里(``runtime_paths.base_dir()``),
    源码形态下在项目根。两条路径都试一遍。

    这个值会在 app.py 的 ``_app_version()`` 里被优先采用——桌面壳是
    打包入口,由它来读比让 app.py 自己找更可靠(见交付说明里的方案 b)。
    """
    import runtime_paths

    candidates = []
    try:
        candidates.append(runtime_paths.base_dir() / "VERSION")
    except Exception as exc:  # noqa: BLE001 - 路径推不出来就当没有
        log.debug("推算 bundle 目录失败:%s", exc)
    try:
        candidates.append(Path(__file__).resolve().parent / "VERSION")
    except Exception as exc:  # noqa: BLE001
        log.debug("推算源码目录失败:%s", exc)
    for version_file in candidates:
        try:
            if version_file.is_file():
                value = version_file.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except OSError as exc:
            log.debug("读 VERSION 失败(%s):%s", version_file, exc)
    return ""


# 启动时算一次,放进模块级常量:app.py 的 /api/app/info 直接用它,
# 不必再自己找 VERSION 文件(打包形态下那条路径并不可靠)。
APP_VERSION = app_version()


def _format_exception(exc_type, exc_value, exc_tb) -> str:
    """把异常格式化成一行可读的说明(给日志与用户提示用)。"""
    try:
        return "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).strip()
    except Exception:  # noqa: BLE001 - 格式化失败也不能再抛
        return f"{exc_type.__name__}: {exc_value}"


def _handle_uncaught(exc_type, exc_value, exc_tb, *, where: str,
                     notify: bool = True) -> None:
    """未捕获异常的统一处理:写日志 + 给用户一个可见提示。

    GUI 形态没有终端:未捕获异常原本只在 stderr 打一行 traceback,
    打包版直接闪退,用户看不到任何东西。这一层就是把那行 traceback
    变成「日志留证据 + 系统提示给用户」。

    提示走 ``osascript``(mac)——``show_error`` 已经封装了这套逻辑,
    这里直接复用,不重复实现。

    ``notify=False`` 时只记日志不弹窗:自检跑在 CI 上(没有图形会话),
    弹窗既没意义也会挂住构建。
    """
    if issubclass(exc_type, KeyboardInterrupt):
        # Ctrl-C 是用户的正常操作,不是崩溃:不弹提示。
        log.info("收到中断信号,退出")
        return
    detail = _format_exception(exc_type, exc_value, exc_tb)
    log.critical("未捕获异常(%s):\n%s", where, detail)
    if not notify:
        return
    try:
        show_error("B站下载发生错误",
                   f"{where}出现未处理的异常:\n{exc_value}\n\n"
                   "详细信息已写入日志文件。")
    except Exception:  # noqa: BLE001 - 提示失败不能掩盖原始异常
        log.exception("弹出错误提示失败")


def install_excepthooks(notify: bool = True) -> None:
    """装上全局异常钩子(主线程 + 后台线程)。

    主线程走 ``sys.excepthook``;后台线程(下载 worker、追更轮询、
    托盘线程)走 ``threading.excepthook``——Python 3.8 起后台线程的
    未捕获异常默认只打到 stderr,同样在 GUI 里等于消失。

    只装一次:重复安装会把钩子套娃(钩子里再抛异常 → 无限递归)。
    """
    if getattr(install_excepthooks, "_installed", False):
        return
    previous_hook = sys.excepthook
    previous_threading_hook = getattr(threading, "excepthook", None)

    def _hook(exc_type, exc_value, exc_tb):
        _handle_uncaught(exc_type, exc_value, exc_tb, where="主线程",
                         notify=notify)
        previous_hook(exc_type, exc_value, exc_tb)

    def _threading_hook(args):
        # 先记日志 + 提示用户,再交给原来的钩子:原来的钩子负责保留
        # Python 默认行为(打 traceback),以及 pytest 这类框架的异常收集。
        # 两步都要做——只调原来的钩子就等于没加这层防护。
        _handle_uncaught(args.exc_type, args.exc_value, args.exc_traceback,
                         where=f"后台线程 {args.thread.name if args.thread else '?'}",
                         notify=notify)
        if previous_threading_hook is not None:
            previous_threading_hook(args)

    sys.excepthook = _hook
    if previous_threading_hook is not None:
        threading.excepthook = _threading_hook
    install_excepthooks._installed = True
    log.debug("全局异常钩子已安装(notify=%s)", notify)


def main() -> int:
    # 异常钩子要先装:后面任何一步崩了都要留下日志 + 用户提示,
    # 而不是 GUI 形态下的静默退出。
    install_excepthooks()
    prepare_environment()

    try:
        import app as app_module
    except SystemExit as exc:
        # SystemExit 有两种来源,类型上分不开,靠 app.py 打上的标记区分:
        #   1)「已有另一个实例在跑」——不是错误,改成只开窗口的客户端,
        #      再双击一次应该能打开窗口,而不是弹一句「已有另一个实例在运行」。
        #      注意:这一步不能清退出请求,否则会把主实例的退出信号吃掉。
        #   2)「状态文件无法加载」(tasks.json 超出安全上限)——这才是错误,
        #      必须弹系统提示告诉用户文件在哪、怎么办,不能裸崩。
        import storage

        message = str(exc)
        if storage.STARTUP_DATA_ERROR_MARKER in message:
            show_error("无法启动:任务历史无法加载", message)
            return 1
        return _open_client_window()

    # 拿到单实例锁 = 本进程是主实例,这时才清上一次的退出请求残留
    clear_stale_quit_request()

    import config
    import pagecache
    import auto_refresh
    import storage

    # 启动自检:状态文件被损坏备份过 / 超限 / 迁移过,都写进日志。
    # 桌面版没有终端,用户看不到 stdout,所以主提示由前端从 /api/health 拿。
    for _notice in storage.get_startup_notices():
        log.warning("[启动自检] %s", _notice.get("detail", _notice))

    try:
        port, server, loop = start_server_on_free_port(app_module,
                                                      int(config.PORT))
    except OSError as exc:
        show_error("无法启动", f"找不到可用端口:{exc}")
        return 1

    def run() -> None:
        try:
            pagecache.purge_stale()          # 清掉超 30 天没更新的缓存
            auto_refresh.start_loop()        # 订阅追更轮询
        except Exception as exc:  # noqa: BLE001 - 后台任务失败不该拖垮应用
            log.exception("后台任务启动失败:%s", exc)
        loop()

    threading.Thread(target=run, daemon=True, name="bd-server").start()

    if not wait_ready(port):
        show_error("无法启动",
                   f"服务在 {int(READY_TIMEOUT)} 秒内没有就绪。"
                   "端口可能已被占用,或依赖缺失。")
        return 1

    # 记录端口:再双击一次时,第二个实例靠它连到我们
    write_instance_info(port)

    try:
        import webview
    except ImportError as exc:
        show_error("缺少依赖", f"pywebview 未安装:{exc}")
        return 1

    window = webview.create_window(APP_TITLE, f"http://127.0.0.1:{port}/",
                                   width=1320, height=900, min_size=(960, 640))

    state = {"tray": None, "quitting": False}

    def show_window() -> None:
        try:
            window.show()
        except Exception as exc:  # noqa: BLE001 - 唤出窗口失败不致命
            log.warning("显示窗口失败:%s", exc)

    def open_download_dir() -> None:
        try:
            import config as cfg
            from downloader import open_dir
            open_dir(cfg.DOWNLOAD_DIR)
        except Exception as exc:  # noqa: BLE001 - 打开目录失败不致命
            log.warning("打开下载目录失败:%s", exc)

    def quit_app() -> None:
        """优雅退出:先停 HTTP 服务,再关窗口。"""
        if state["quitting"]:
            return
        state["quitting"] = True
        tray = state.get("tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception as exc:  # noqa: BLE001 - 托盘停不掉也要继续退
                log.warning("停止托盘失败:%s", exc)
            finally:
                # 托盘已停,通知通道随之失效:不清掉会让并发 worker 继续
                # 往一枚死图标发通知(失败虽被吞掉,但日志会误导)。
                unregister_tray(tray)
        try:
            server.shutdown()
        except Exception as exc:  # noqa: BLE001 - 同上
            log.warning("停止 HTTP 服务失败:%s", exc)
        # 2026-11-23 审查(遗留项 17):HTTP 已停、窗口未关,先给运行中/排队
        # 任务一次有界 drain(写取消意图+等 worker 静默),避免退出把网络写入
        # /文件重命名拦腰截断。超时或异常都放行——worker 是 daemon 线程,
        # 遗留活跃态由启动恢复兜底,退出不能被卡住。
        try:
            from downloader import drain_for_shutdown
            drain_for_shutdown()
        except Exception as exc:  # noqa: BLE001 - 退出不能被卡住
            log.warning("退出前的任务收尾失败(继续退出):%s", exc)
        try:
            window.destroy()
        except Exception as exc:  # noqa: BLE001 - 同上
            log.warning("销毁窗口失败:%s", exc)


    window.events.closing += make_closing_handler(window, state)

    # 界面里的「退出应用」:后端写 quit.request,这里收信号后优雅退出
    threading.Thread(target=watch_quit_request, args=(quit_app,),
                     daemon=True, name="bd-quit-watch").start()

    # 托盘:没有它就没有「再唤出窗口」和「真正退出」的入口。
    #
    # 两个坑(实测踩过):
    #  1. 必须在**主线程**建 —— AppKit 的 NSStatusBar 项不允许在别的线程创建;
    #  2. macOS 上只能用 run_detached(),不能用 run()。pystray 的 run() 会
    #     再跑一次 NSApp.run(),和 pywebview 的事件循环撞车 → 直接 SIGTRAP
    #     崩溃(状态项本身在构造时就已挂进共享的 NSApp,run_detached 只是
    #     「标记就绪」,不另起循环)。
    try:
        import pystray

        image = tray_image()
        if image is not None:
            menu = pystray.Menu(
                pystray.MenuItem("显示窗口", lambda icon, item: show_window(),
                                 default=True),
                pystray.MenuItem("打开下载目录",
                                 lambda icon, item: open_download_dir()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出应用", lambda icon, item: quit_app()),
            )
            tray = pystray.Icon("bili-download", image, APP_TITLE, menu)
            state["tray"] = tray
            # 完成通知(Windows 的气泡/通知)复用这枚常驻托盘:登记之后
            # 下载 worker 才能找到它。见本文件顶部 notify()。
            register_tray(tray)
            if sys.platform == "darwin":
                tray.run_detached()
            else:
                threading.Thread(target=tray.run, daemon=True,
                                 name="bd-tray").start()
    except Exception as exc:      # 没有托盘也不该起不来
        log.warning("托盘不可用(关闭窗口将直接退出):%s", exc)
        state["tray"] = None

    try:
        webview.start()
    finally:
        if state.get("tray") is not None:
            try:
                state["tray"].stop()
            except Exception as exc:  # noqa: BLE001 - 退出路径,只记日志
                log.warning("停止托盘失败:%s", exc)
            finally:
                unregister_tray(state["tray"])
        try:
            server.shutdown()
        except Exception as exc:  # noqa: BLE001 - 同上
            log.warning("停止 HTTP 服务失败:%s", exc)
    return 0


def entry(argv=None) -> int:
    """打包产物的入口:先判 --selftest,再装会弹窗的异常钩子。

    顺序不能反。自检内部装的是「只记日志不弹窗」的钩子,而钩子只装一次:
    先装默认钩子(notify=True)再进自检,自检里的
    ``install_excepthooks(notify=False)`` 会因为「已装过」直接返回,弹窗钩子
    留在原地——CI 上没有图形会话,自检主线程一旦抛出未捕获异常,osascript
    弹窗就把构建挂住(2026-12-07 审查)。
    """
    args = sys.argv if argv is None else argv
    if "--selftest" in args:
        return selftest()
    install_excepthooks()
    return main()


if __name__ == "__main__":
    raise SystemExit(entry())
