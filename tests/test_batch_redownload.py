"""PROD-10 批量重新下载(2026-12-01)。

现状(改动前):应用重启会把进行中的任务改标 `interrupted`(终态、不续传),
之后只能一张卡一张卡点「重新下载」;没有批量入口。

改动后语义:
- 下载页操作条增加「重新下载选中」:逐条调用**既有的**
  `POST /api/task/<id>/redownload`,不新增后端路由、不改 downloader /
  任务状态机,也不做启动时自动重排(决策 P3);
- 可重下集合只有失败 / 已中断 / 已取消;删除选择沿用原来的全量勾选
  (已完成的任务也要能删记录/删文件),两套可选择性分开;
- 顺序逐条提交,按钮显示「重下中…(第 i / n 条)」;一条失败只记自己的
  原因并继续,汇总「成功 N 条 / 跳过 M 条(原因 条数)」;
- 结果条复用 PROD-09 的 `.page-warn` 常驻可关闭形态(独立元素 id);
- 本操作不删文件,不加确认弹窗。

两层断言:
- 静态契约:资格谓词唯一、路由只有既有那一条、按钮契约、无定时器/无确认;
- 行为驱动:tests/js_runner/batch_redownload_test.mjs 抽出真实源码在 Node
  里执行(零 npm 依赖),覆盖资格、5 条顺序与进度、部分失败、错误码翻译。

文件所有权:本包只改 static/js/pages/downloads.js、static/js/lib.js(仅
操作条同步钩子)、templates/index.html、static/css/main.css,新增本文件与
驱动;不碰 app.py / downloader.py / tests/test_app.py。
"""
import os
import re

from ._frontend_helpers import js_dir

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(BASE, "tests", "js_runner", "batch_redownload_test.mjs")

DOWNLOADS_JS = js_dir() / "pages" / "downloads.js"
LIB_JS = js_dir() / "lib.js"
TEMPLATE = os.path.join(BASE, "templates", "index.html")
CSS = js_dir().parent / "css" / "main.css"
APP_PY = os.path.join(BASE, "app.py")


def _src(path) -> str:
    if isinstance(path, str):
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    return path.read_text(encoding="utf-8")


def _func(name: str, path=None, where: str = "downloads.js") -> str:
    from ._frontend_helpers import js_func_body
    return js_func_body(_src(path or DOWNLOADS_JS), name, where=where)


# ---------------------------------------------------------------------------
# 1. 两套可选择性:重新下载收窄,删除语义不动
# ---------------------------------------------------------------------------

def test_redownload_eligibility_is_the_three_terminal_failure_states():
    """只有失败 / 已中断 / 已取消可重下;进行中与已完成一律不可选入。"""
    source = _src(DOWNLOADS_JS)
    match = re.search(r"const REDOWNLOADABLE_STATUS = \[([^\]]*)\];", source)
    assert match, "要有唯一的可重下状态常量"
    statuses = re.findall(r"'([^']+)'", match.group(1))
    assert statuses == ["failed", "interrupted", "cancelled"], statuses

    can = _func("canRedownload")
    assert "REDOWNLOADABLE_STATUS.includes(status)" in can, \
        "资格判定必须用同一份常量,不能就地再写一遍数组"
    assert "task_id" in can, "没有 task_id 的记录不可重下"

    single = _func("taskCardHtml")
    assert "REDOWNLOADABLE_STATUS.includes(status)" in single, \
        "单卡「重新下载」与批量资格共用一套常量,不能各写一份"
    assert 'redownloadTask(${taskArg},this)">重新下载</button>' in single, \
        "单卡「重新下载」行为不变"


def test_delete_selection_semantics_untouched():
    """删除仍按全量勾选取集合:不要因为「重新下载只收三态」而收窄删除。"""
    source = _src(DOWNLOADS_JS)
    body = _func("delSelected")
    assert "selectedVisibleItems()" in body, "删除仍读全量勾选集"
    assert "canRedownload" not in body, "删除不得复用重下的资格谓词"
    assert "REDOWNLOADABLE_STATUS" not in body, "删除不得按重下状态过滤"

    assert "actionBar: 'delete'," in source, "下载页操作条仍是删除式"

    html = _src(TEMPLATE)
    assert 'id="ab-del-rec"' in html and 'id="ab-del-file"' in html, \
        "两枚删除按钮原样保留"
    assert 'onclick="delSelected(false)"' in html and 'onclick="delSelected(true)"' in html


def test_batch_redownload_has_no_confirmation_dialog():
    """不删文件 → 不加确认弹窗(破坏性操作才用原生 dialog)。"""
    body = _func("redownloadSelected")
    assert "confirmAction" not in body, "重新下载不删文件,不该弹确认框"
    assert "confirmDialog" not in body


# ---------------------------------------------------------------------------
# 2. 只走既有路由:不新增后端路由,不改 downloader
# ---------------------------------------------------------------------------

def test_uses_only_the_existing_single_task_redownload_route():
    app_src = _src(APP_PY)
    routes = re.findall(r'@app\.route\("([^"]*redownload[^"]*)"', app_src)
    assert routes == ["/api/task/<task_id>/redownload"], routes

    js = _src(DOWNLOADS_JS)
    assert js.count("+ '/redownload'") == 2, \
        "单卡与批量各一处,且都指向同一条既有路由"
    assert "/api/batch/redownload" not in js, "不得新增批量重下路由"

    batch = _func("runRedownloadBatch")
    assert "postEmpty('/api/task/'" in batch, "批量提交复用单任务路由的 postEmpty"
    assert "fetch(" not in batch, "不要绕过 net.js 直接 fetch"


def test_sequential_submission_with_progress_and_no_timers():
    """逐条顺序提交、进度文案唯一出口;不引入定时器(按需求)。"""
    batch = _func("runRedownloadBatch")
    assert "for (let index = 0" in batch and "await submit(" in batch, \
        "必须逐条 await(串行),不能并发"
    assert "setTimeout" not in batch and "setInterval" not in batch, "不得引入定时器"
    assert "onProgress" in batch

    progress = _func("redownloadProgressText")
    assert "重下中…（第 ${index} / ${count} 条）" in progress

    selected = _func("redownloadSelected")
    assert "redownloadProgressText(" in selected, "进度文案走唯一出口"
    assert "setTimeout" not in selected and "setInterval" not in selected
    assert "await runRedownloadBatch(eligible, skipped" in selected, \
        "失败不中断:交给 runRedownloadBatch 逐条记账"


def test_partial_failure_is_summarized_not_swallowed():
    """部分成功如实汇总:成功 / 跳过 分别报数,跳过按原因分组。"""
    summary = _func("redownloadSummaryText")
    assert "成功 ${done} 条 / 跳过 ${skipped.length} 条" in summary
    assert "counts.get(reason)" in summary, "同一原因要合并计数"
    assert "已重新加入下载队列" in summary, "全成功时给一句确认"

    selected = _func("redownloadSelected")
    assert "await loadDownloads()" in selected, "提交后刷新任务列表"
    assert "state.checked.clear()" in selected, "提交后清空选择,防止重复重下"
    assert "announce(message, results.some((result) => !result.ok))" in selected, \
        "有跳过项时读屏用 assertive 播报"


def test_error_codes_are_translated_to_readable_text():
    """后端结构化错误码 → 可读文案;parse_failed/未知保留后端原文。"""
    body = _func("redownloadErrorText")
    mapping = re.search(r"const REDOWNLOAD_ERROR_TEXT = \{(.*?)\};", _src(DOWNLOADS_JS), re.S)
    assert mapping, "要有一张错误码→文案的映射表"
    table = mapping.group(1)
    for code in ("not_found", "invalid_state", "duplicate_task", "parse_busy",
                 "upstream_rate_limited", "auth_required", "auth_context_changed"):
        assert f"{code}:" in table, f"缺少 {code} 的翻译"
    assert "task_capacity_exceeded" in body and "payload.limit" in body, \
        "容量拒绝要用服务端返回的真实数字"
    assert "error.message" in body, "未覆盖的错误码回后端原文,而不是吞成「失败」"


# ---------------------------------------------------------------------------
# 3. 操作条按钮契约(lib.js 钩子 + 模板 + 样式)
# ---------------------------------------------------------------------------

def test_action_bar_button_wired_through_page_hook():
    html = _src(TEMPLATE)
    idx_button = html.index('id="ab-redownload-btn"')
    button = html[idx_button - 60: idx_button + 200]
    assert 'class="ghost"' in button, "复用既有 ghost 按钮类"
    assert "disabled" in button and "重新下载选中" in button, "默认不可用,文案固定"
    assert 'id="ab-del-rec"' in html and html.index('id="ab-redownload-btn"') \
        < html.index('id="ab-del-rec"'), "重下按钮排在删除按钮之前"

    bar = _func("updateActionBar", LIB_JS, where="lib.js")
    assert "show('ab-redownload-btn', isDelete)" in bar, \
        "换页时要显式收起,否则会漏进收藏/合集的选择条"
    assert "ctrl.actionBarSync" in bar, "本页专属启用态交给页控制器同步"

    assert "actionBarSync: syncRedownloadButton," in _src(DOWNLOADS_JS)


def test_button_enable_state_counts_only_redownloadable():
    body = _func("syncRedownloadButton")
    assert "selectedVisibleItems().filter(canRedownload)" in body, \
        "数量口径只数可重下项"
    assert "button.disabled = eligible === 0" in body, "无可用项时禁用"
    assert "重新下载选中（${eligible}）" in body, "数量显示在按钮上"


def test_action_bar_button_listener_is_delegated_once():
    js = _src(DOWNLOADS_JS)
    html = _src(TEMPLATE)
    assert 'id="ab-redownload-btn"' in html, "按钮由模板静态提供"
    assert "document.getElementById('ab-redownload-btn')" in js, \
        "启用态同步按 id 找按钮"
    assert "closest?.('#ab-redownload-btn')" in js, "点击走 document 委托(addEventListener)"
    assert js.count("closest?.('#ab-redownload-btn')") == 1, "监听只注册一次"
    # 不允许往 window 桥加成员(app.js 不在本包所有权内)
    assert "window.redownloadSelected" not in js


def test_action_bar_ghost_button_matches_bar_control_height():
    css = _src(CSS)
    assert ".ab-actions .ghost{height:28px" in css, "与删除钮同档 28px"
    assert ".ab-actions .ghost:disabled{opacity:.5;cursor:default}" in css, \
        "禁用态要有可见的重量下降"


# ---------------------------------------------------------------------------
# 4. 结果条复用 PROD-09 的 .page-warn 形态(独立 id)
# ---------------------------------------------------------------------------

def test_notice_bar_reuses_page_warn_shape_with_own_id():
    source = _src(DOWNLOADS_JS)
    assert "const REDOWNLOAD_NOTICE_ID = 'dl-redownload-notice';" in source
    assert "const REDOWNLOAD_NOTICE_TEXT = 'dl-redownload-notice-text';" in source
    assert "const BATCH_NOTICE_ID = 'dl-batch-notice';" in source, \
        "两套结果条各用各的 id,互不覆盖"
    create = _func("createNotice")
    assert "el.className = 'page-warn warn';" in create, "复用既有提示条形态"
    assert "el.setAttribute('role', 'status')" in create
    assert "warn-close" in create, "常驻但可关闭"

    notice = _func("setRedownloadNotice")
    assert "REDOWNLOAD_NOTICE_ID" in notice and "REDOWNLOAD_NOTICE_TEXT" in notice
    selected = _func("redownloadSelected")
    assert "setRedownloadNotice(message)" in selected, "汇总落在常驻提示条上"
    assert "setBatchNotice" not in selected, "不要覆盖 PROD-09 的批量下载结果条"


# ---------------------------------------------------------------------------
# 5. 行为驱动:真实源码在 Node 里执行
# ---------------------------------------------------------------------------

def test_batch_redownload_behavior(node_driver):
    """资格、5 条顺序与进度、部分失败、错误码翻译、空选择。"""
    assert os.path.isfile(DRIVER), "行为驱动 tests/js_runner/batch_redownload_test.mjs 要存在"
    proc = node_driver(DRIVER, timeout=60)
    assert proc.returncode == 0, (
        f"批量重下行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}")
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"
