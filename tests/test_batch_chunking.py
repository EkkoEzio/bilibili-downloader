"""PROD-09 批量上限的出路(2026-12-01)。

现状(改动前):列表页全选 250 条提交时报「最多 100 项」,只能回去重新分批;
新建下载抽屉里粘贴超过 100 条链接/一个 100+ 项的合集链接直接死路。

改动后语义(**后端单请求仍 ≤ 100 项,未改**):

- 一次用户操作由前端自动分批、顺序提交,每批 ≤ 100,批间显示「第 i / n 批」;
- parse_busy(TECH-06 引入的 429,解析并发闸排队超时)按 `Retry-After`
  退避后**重试同一批**,不记成「第 M 批失败」;重试 3 次、累计等待 60s 封顶;
- 提交前用本地 `/api/tasks` 预检队列/任务史容量,装不下在开始前说清;
- 某批失败默认停下并汇总「已提交 N 批、第 M 批失败、原因、其余几批未提交」。

两层断言:
- 静态契约:共用实现只有一份(lib.js)、两个入口都 import 它、预检在提交
  之前、parse_busy 的读取位置(响应头)、镜像常量与后端一致;
- 行为驱动:tests/js_runner/batch_chunk_test.mjs 抽出 lib.js 的真实源码在
  Node 里执行(零 npm 依赖),覆盖 100/101/250、重试成功/耗尽、预检拦截、
  文件夹链接超 100 项的拆分与点名。

文件所有权:本包只改 static/js 下的白名单文件 + 新增本文件与驱动,不碰
tests/test_app.py(其它工作包在改它)。
"""
import os
import re

import parsing
import taskstore

from ._frontend_helpers import js_dir, js_func_body

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(BASE, "tests", "js_runner", "batch_chunk_test.mjs")

LIB_JS = js_dir() / "lib.js"
NEWDL_JS = js_dir() / "newdl.js"
DOWNLOADS_JS = js_dir() / "pages" / "downloads.js"
NET_JS = js_dir() / "net.js"
CSS_PATH = js_dir().parent / "css" / "main.css"


def _src(path) -> str:
    return path.read_text(encoding="utf-8")


def _js_const(source: str, name: str) -> int:
    """读 `const NAME = 123;` 的数值(带 export 也行)。"""
    match = re.search(rf"(?:export\s+)?const\s+{name}\s*=\s*([0-9_]+)\s*;", source)
    assert match, f"找不到常量 {name}"
    return int(match.group(1).replace("_", ""))


# ---------------------------------------------------------------------------
# 1. 共用实现只有一份:两个入口都 import,不各抄一份
# ---------------------------------------------------------------------------

def test_batch_primitives_live_in_lib_only():
    """分批/重试/预检/汇总的实现只在 lib.js,两个入口 import 同一份。"""
    lib_js = _src(LIB_JS)
    for name in ("batchChunks", "submitBatched", "batchPreflight",
                 "requestWithParseBusyRetry", "batchRetryDelayMs",
                 "batchFailureText", "batchProgressText", "batchParseOverflowText",
                 "batchCapacityNotice"):
        assert f"export function {name}(" in lib_js or f"export async function {name}(" in lib_js, \
            f"lib.js 应导出共用件 {name}"

    for path in (NEWDL_JS, DOWNLOADS_JS):
        src = _src(path)
        assert re.search(r"import\s*\{[^}]*\bsubmitBatched\b[^}]*\}\s*from\s*'\.\./lib\.js'", src) \
            or re.search(r"import\s*\{[^}]*\bsubmitBatched\b[^}]*\}\s*from\s*'\./lib\.js'", src), \
            f"{path.name} 应从 lib.js 引入共用分批实现"
        assert re.search(r"import\s*\{[^}]*\bbatchPreflight\b", src), \
            f"{path.name} 应引入共用容量预检"
        # 自己再写一遍切片/退避就是第二份实现(会在「重试哪一批」上漂移)
        assert "slice(i, i + 100)" not in src, f"{path.name} 不得自己写分批切片"
        assert "retryAfter" not in src, \
            f"{path.name} 不得自己读 Retry-After(退避口径只在 lib.js)"


def test_submit_batched_chunks_and_retries_in_one_place():
    """submitBatched 内部:按批顺序提交 + 每批包一层 parse_busy 重试。"""
    body = js_func_body(_src(LIB_JS), "submitBatched", where="lib.js")
    assert "batchChunks(" in body, "分批必须走 batchChunks(唯一口径)"
    assert "requestWithParseBusyRetry(" in body, \
        "每批提交要包 parse_busy 退避(429 不算这一批失败)"
    assert "return summary" in body, "某批失败后返回汇总,不继续往下打"
    # 失败的那一批不能被算进已提交
    fail_at = body.index("summary.error = error")
    submitted_at = body.index("summary.submittedBatches = index + 1")
    assert fail_at < submitted_at, "失败分支必须在「记为已提交」之前返回"


# ---------------------------------------------------------------------------
# 2. parse_busy:读响应头 Retry-After,退避后重试同一批
# ---------------------------------------------------------------------------

def test_parse_busy_reads_retry_after_header():
    """parse_busy 的 Retry-After 在**响应头**(JSON body 里没有这个字段)。"""
    lib_js = _src(LIB_JS)
    # net.js 把响应头读进 HttpError.retryAfter(既有实现,这里锁住依赖点)
    assert "response.headers.get('Retry-After')" in _src(NET_JS), \
        "net.js 把 Retry-After 响应头带进 HttpError.retryAfter"
    delay = js_func_body(lib_js, "batchRetryDelayMs", where="lib.js")
    assert "error.retryAfter" in delay, "退避时长必须读 HttpError.retryAfter(响应头)"
    assert "2 ** " in delay, "退避要逐次放大,不是固定间隔"

    busy = js_func_body(lib_js, "batchIsParseBusy", where="lib.js")
    assert "parse_busy" in busy, "只认 code=parse_busy(TECH-06 的解析闸排队超时)"
    assert "upstream_rate_limited" not in busy, \
        "B 站风控不是「排不上队」,不能一并重试"

    retry = js_func_body(lib_js, "requestWithParseBusyRetry", where="lib.js")
    assert "attempt >= maxRetries" in retry, "重试次数要有上限"
    assert "waited + delay > totalWaitCapMs" in retry, "累计等待要有上限"
    assert "throw error" in retry, "重试耗尽后把错误交给调用方计入失败"


def test_retry_parameters_have_upper_bounds():
    """重试 3 次、单次等待 30s、累计等待 60s(写在常量里,不是散落魔数)。"""
    lib_js = _src(LIB_JS)
    assert _js_const(lib_js, "BATCH_RETRY_MAX") == 3
    assert _js_const(lib_js, "BATCH_RETRY_WAIT_MAX_MS") == 30000
    assert _js_const(lib_js, "BATCH_RETRY_TOTAL_WAIT_MS") == 60000
    assert _js_const(lib_js, "BATCH_RETRY_FALLBACK_MS") == 5000


# ---------------------------------------------------------------------------
# 3. 两个入口:预检在提交之前,进度与失败汇总都走共用文案
# ---------------------------------------------------------------------------

def test_both_entries_preflight_before_submit_and_report_progress():
    """抽屉与列表页操作条:先预检、再分批提交、批间显示第 i / n 批。"""
    for path, func in ((NEWDL_JS, "batchDownload"), (DOWNLOADS_JS, "libDownload")):
        body = js_func_body(_src(path), func, where=path.name)
        pre_at = body.index("batchPreflight(")
        submit_at = body.index("submitBatched(")
        assert pre_at < submit_at, f"{path.name}.{func} 必须先预检再把任何一批提交出去"
        assert "batchProgressText(" in body, f"{path.name}.{func} 批间要显示「第 i / n 批」"
        assert "batchFailureText(" in body, \
            f"{path.name}.{func} 失败时要用共用汇总(已提交几批 / 第几批 / 原因)"
        assert "created += ids.length" in body, \
            f"{path.name}.{func} 成功提示要按真实入队条数(重复项被后端跳过时不虚报)"
        assert "batchSuccessText(summary, created)" in body, \
            f"{path.name}.{func} 要把真实入队条数交给共用成功文案"
        assert "if (pre.ok)" in body or "if (!pre.ok)" in body, \
            "预检不通过要在开始前说明,而不是继续提交"
        # 已下载过滤与跳过计数保持原契约(tests/test_frontend.py 锁的那几句)
        assert "跳过 ${skipped} 个已下载" in body, "成功提示仍要回报跳过数量"


def test_drawer_parse_also_batches_and_splits_overflow():
    """抽屉版批量解析:多行粘贴按 100 分批;合集自己超 100 项时点名并给出去路。"""
    src = _src(NEWDL_JS)
    body = js_func_body(src, "batchParse", where="newdl.js")
    assert "submitBatched(" in body, "批量解析要复用同一份分批实现"
    assert "splitOnOverflow: true" in body, \
        "一批链接里某个合集自己超 100 项时要拆半重试"
    assert "overflowLink" in body, "分到单条仍超限时要记下是哪条链接"
    assert "batchParseOverflowText(" in body, "单链接超限要给可执行的出路"
    assert "batchIsTooMany(" in body, "识别太多项要用稳定 code,不靠文案匹配"
    assert "/api/batch/parse" in body, "解析仍走既有接口(后端上限不变)"


def test_parse_overflow_copy_is_actionable():
    """「请分批处理」不再是死路文案:要说清单个链接为什么不能分批 + 怎么走。"""
    text = js_func_body(_src(LIB_JS), "batchParseOverflowText", where="lib.js")
    assert "单个链接无法自动分批" in text, "要点明单链接无法分批的原因"
    assert "分行粘贴" in text, "要给出用户能立刻照做的下一步"


# ---------------------------------------------------------------------------
# 4. 提交前预检:口径与后端一致,读不到任务表就跳过
# ---------------------------------------------------------------------------

def test_preflight_mirrors_backend_capacity_limits():
    """预检上限镜像 taskstore 的常量(后端没有接口暴露它,测试锁住漂移)。"""
    lib_js = _src(LIB_JS)
    assert _js_const(lib_js, "TASK_QUEUE_LIMIT") == taskstore.MAX_PENDING_TASKS, \
        "队列上限镜像 taskstore.MAX_PENDING_TASKS;后端改了这里要一起改"
    assert _js_const(lib_js, "TASK_HISTORY_LIMIT") == taskstore.MAX_TOTAL_TASKS, \
        "任务史上限镜像 taskstore.MAX_TOTAL_TASKS;后端改了这里要一起改"
    assert _js_const(lib_js, "BATCH_CHUNK_SIZE") == parsing.MAX_PLAYLIST_ITEMS, \
        "分批大小必须等于后端单请求上限,否则不是「刚好装满」"


def test_preflight_uses_task_snapshot_and_fails_open():
    """/api/tasks 是唯一数据源;读不到就跳过预检(不挡住本来能做的下载)。"""
    body = js_func_body(_src(LIB_JS), "batchPreflight", where="lib.js")
    assert "/api/tasks" in body, "预检只读本地任务快照,零上游请求"
    assert "skipped: true" in body, "读不到任务表时明确「跳过预检」"
    notice = js_func_body(_src(LIB_JS), "batchCapacityNotice", where="lib.js")
    assert "status === 'queued'" in notice, "队列容量按 queued 计数(与 taskstore 同口径)"
    assert "上限" in notice and "本次" in notice, "预检文案要给出上限/现状/本次数量"


def test_capacity_error_learns_real_limits():
    """服务端 409 带回的 limit 会覆盖镜像,镜像漂移不会长期误导预检。"""
    body = js_func_body(_src(LIB_JS), "noteTaskCapacityError", where="lib.js")
    assert "task_capacity_exceeded" in body
    assert "payload.limit" in body
    assert "capacity === 'pending'" in body and "capacity === 'total'" in body


# ---------------------------------------------------------------------------
# 5. 界面复用既有形态(不新造浮层、不改视图形态)
# ---------------------------------------------------------------------------

def test_partial_failure_notice_reuses_existing_page_warn():
    """下载页的批量结果条复用 .page-warn / .warn-close,文案走 textContent。"""
    src = _src(DOWNLOADS_JS)
    css = _src(CSS_PATH)
    for cls in (".page-warn", ".page-warn .warn-close", ".warn{"):
        assert cls in css, f"复用既有样式 {cls},不新增 CSS"
    assert "className = 'page-warn warn'" in src, "结果条用既有 page-warn 形态"
    assert "className = 'ghost warn-close'" in src, "关闭按钮用既有 warn-close 样式"
    assert "insertAdjacentElement('afterend'" in src, \
        "结果条插在页头之后(与 ffmpeg 提示同位置),不是新浮层"
    assert "textContent = body" in src, "文案走 textContent,不拼 innerHTML"


def test_drawer_partial_failure_notice_is_persistent_not_a_toast():
    """抽屉里的失败说明常驻在批量列表上方(3 秒 toast 会看不到「第几批失败」)。"""
    body = js_func_body(_src(NEWDL_JS), "setBatchNotice", where="newdl.js")
    assert "className = 'warn'" in body, "复用抽屉里既有的 .warn 提示形态"
    assert "textContent = text" in body
    assert "el.remove()" in body, "成功提交/重新解析后要能清掉旧说明"
    src = _src(NEWDL_JS)
    batch = js_func_body(src, "batchDownload", where="newdl.js")
    assert "setBatchNotice(message)" in batch, "失败/部分失败要留下常驻说明"
    assert "setBatchNotice('')" in batch, "开始新一轮提交前清掉上一轮说明"


def test_batch_list_hint_promises_auto_chunking():
    """抽屉批量列表的说明里写明「超过 100 项自动分批」,兑现对外承诺。"""
    src = _src(NEWDL_JS)
    assert "超过 100 项时自动分批提交" in src, \
        "界面要说明一次操作会自动分批(对外承诺从「单次 ≤100」改为「自动分批」)"


# ---------------------------------------------------------------------------
# 6. 行为驱动:lib.js 的真实源码在 Node 里跑
# ---------------------------------------------------------------------------

def test_batch_chunk_behavior(node_driver):
    """100/101/250 分批、parse_busy 重试、失败汇总、预检、链接溢出拆分。"""
    assert os.path.isfile(DRIVER), "行为驱动 tests/js_runner/batch_chunk_test.mjs 要存在"
    proc = node_driver(DRIVER, timeout=60)
    assert proc.returncode == 0, (
        f"分批行为断言失败(exit={proc.returncode}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-1500:]}")
    assert "RESULT: ALL PASS" in proc.stdout, "驱动必须显式报告全通过"
