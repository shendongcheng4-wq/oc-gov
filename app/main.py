"""AI 市长工作台 —— 把指标罗盘、问数、督办预警拼到一个页面上。

只做聚合与转发，不产生任何数值：
- 罗盘数字   → workbench.kpis() / workbench.boards()  → mockdata.query_metric
- 问数对话   → core/metrics/ask.ask()                 → 模型解析 + 指标接口取数
- 追踪预警   → workbench.alerts()                     → oversight.scan()

HTTP 层只管三件事：校验入参、调 core、把异常映射成状态码。业务规则不写在这里。

会话与模型：
- 会话存在 core/chat.py，一轮结束一次性落库（流式过程中不写）
- 模型配置在 core/modelcfg.py，标识统一为 "provider/model"
- `/api/ask/stream` 是 SSE，推的是**真实阶段**（start / plan / done），
  不是把答案按字切开的假打字机 —— 模型只输出结构化计划，没有可读的正文流

会议助手：
- 会议主档与议定事项在 core/meeting/ledger.py，抽取校验在 core/meeting/extract.py
- 解析（parse）和落库（commit）是两个独立请求，中间隔着人工确认这一步
"""

from __future__ import annotations

import base64
import gzip
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import traceback
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import workbench as wb

APP = Path(__file__).resolve().parent
ROOT = APP.parent
WEB = APP / "web"
CORE = ROOT / "core"
METRICS_DIR = CORE / "metrics"
MEETING_DIR = CORE / "meeting"
CONFIG_ENV = ROOT / "config" / "local.env"

# 进行中轮次的「停止」开关。key = turn_id（每次流式请求生成一个），value = 登记时间。
#
# 为什么不用「写 socket 失败」来判断：客户端关页面和点停止在传输层是同一件事，
# 而这两者的语义**相反** —— 关页面要照常算完落库（断开不杀 turn），点停止要真的停。
# 靠 BrokenPipe 分不出来，所以改成前端显式调 /api/ask/cancel。
#
# 用时间戳而不是布尔：停止请求可能早于轮次登记、也可能晚于轮次结束，
# 留一个 TTL 窗让两端都能对上，过期的当作没发生，不会误杀下一轮。
_CANCELS: dict[str, float] = {}
_CANCEL_LOCK = threading.Lock()
CANCEL_TTL = 300.0


def _load_local_env() -> None:
    """读取 config/local.env；同名环境变量优先。"""
    if not CONFIG_ENV.exists():
        return
    try:
        lines = CONFIG_ENV.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


_load_local_env()

sys.path.insert(0, str(CORE))
sys.path.insert(0, str(METRICS_DIR))
sys.path.insert(0, str(MEETING_DIR))
sys.path.insert(0, str(CORE / "oversight"))

import ask as ask_mod  # noqa: E402
import agent as agent_mod  # noqa: E402
import attach as ov_attach  # noqa: E402  —— 佐证原件仓库（core/oversight/attach.py）
import chat  # noqa: E402
import compass_rules as compass_mod  # noqa: E402
import docparse  # noqa: E402
import directives as directives_mod  # noqa: E402
import extdata as extdata_mod  # noqa: E402  —— 附件表格 × 指标库逐期对照
import extract as meeting_extract  # noqa: E402
import ledger as meetings  # noqa: E402
import notice as meeting_notice  # noqa: E402
import llm  # noqa: E402
import llmclient  # noqa: E402
import memory as memory_mod  # noqa: E402
import materials as materials_mod  # noqa: E402
import mockdata as md  # noqa: E402
import modelcfg  # noqa: E402
import polish as polish_mod  # noqa: E402
import oversight as ov  # noqa: E402
import people  # noqa: E402
import watch_limits as wl  # noqa: E402
import proposals as proposals_mod  # noqa: E402
import saved as saved_mod  # noqa: E402
import schedule as schedule_mod  # noqa: E402
import notify as notify_mod  # noqa: E402
import briefdoc as brief_mod  # noqa: E402
import proofread as proofread_mod  # noqa: E402
import wenshu as wenshu_mod  # noqa: E402
import docxgen as docx_mod  # noqa: E402
import knowledge as knowledge_mod  # noqa: E402
import experts as expert_mod  # noqa: E402
import meetplan as meetplan_mod  # noqa: E402
import rag as rag_mod  # noqa: E402
import lawbook as law_mod  # noqa: E402  —— 法规条文（按条检索、可引用到第几条）
import govcrawl as govcrawl_mod  # noqa: E402  —— 政策文件采集（知识库里的「采集更新」）
import autocrawl as autocrawl_mod  # noqa: E402  —— 项目内置的周期采集线程
import harness as harness_mod  # noqa: E402
import wemeet as wemeet_mod  # noqa: E402
import auth  # noqa: E402
import audit  # noqa: E402
import authz  # noqa: E402
import credentials  # noqa: E402
import directory  # noqa: E402


def _plugin_command(question: str) -> tuple[str, str] | None:
    """识别「/插件名 参数」形式的显式插件调用。

    返回 (plugin_id, 参数文本)；不是插件命令返回 None。斜杠全角半角都认。
    只匹配「已启用」的插件，停用或未识别的都不拦，让问题照常走主链路。
    """
    q = (question or "").strip()
    if not q or (q[0] != "/" and q[0] != "／"):
        return None
    rest = q[1:].strip()
    if not rest:
        return None
    # 第一个空白之前是插件标识；之后是参数（可能为空）
    parts = rest.split(None, 1)
    token = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    for p in harness_mod.list_plugins():
        if not p.get("enabled", True):
            continue
        # 用 id、name 匹配；name 里可能带「·」或空格，也拿归一化后比一下
        name_norm = (p.get("name") or "").strip().lower().replace("·", "").replace(" ", "")
        if token == p["id"].lower() or token == name_norm or token == (p.get("name") or "").lower():
            return p["id"], arg
    return None


def _harness_fallback(question: str, result: dict, atts: list | None = None) -> dict | None:
    """问数/知识库/资料库都没命中（refused）时，用 octop_harness 引擎兜底。

    只在装了 octop_harness 时才走这条路；没装或调用失败都返回 None，让上层
    保持原拒答结果不变。HarnessAgent 是异步的，这里用 asyncio.run 在请求线程
    里起一个独立事件循环跑（ThreadingHTTPServer 每请求一线程，互不干扰）。

    **带了材料就不走这条**（含本会话早前挂着的、标了 `archived` 的那几份）。
    HarnessAgent 那条路没有 compare_material、也拿不到材料正文（`harness.ask`
    只收一个问题字符串），它给出的答案会和用户手里那份文件无关，甚至相反 ——
    而用户看到的是一个正常回答，以为系统读过文件。宁可保留「没查到」这句实话。要它也能对照，得先把材料接进 harness，那是另一件事。
    """
    if atts:
        return None
    if result.get("intent") == "web_search" or not result.get("refused"):
        return None
    if not harness_mod.available():
        return None
    try:
        import asyncio
        ans = asyncio.run(harness_mod.ask(question))
    except Exception:  # noqa: BLE001 —— 引擎兜底失败绝不打断主链路
        return None
    if not ans or not ans.get("text"):
        return None
    return {
        "refused": False,
        "question": question,
        "planner": "harness",
        "intent": "harness",
        "headline": ans["text"],
        "harness": {
            "plugin_count": ans.get("plugin_count", 0),
        },
        "sources": [],
        "notes": [],
        "trace": [
            {
                "step": len(result.get("trace") or []) + 1,
                "tool": "harness.ask",
                "call": f"HarnessAgent.call({question!r})",
                "status": "ok",
                "summary": "octop_harness 引擎兜底回答",
            }
        ],
    }


def _run_plugin_command(plugin_id: str, arg: str, question: str) -> dict | None:
    """执行「/插件名 参数」：只挂该插件的工具，把参数交给它回答。失败返回 None。"""
    if not harness_mod.available():
        return None
    try:
        import asyncio
        ans = asyncio.run(harness_mod.run_plugin(plugin_id, arg))
    except Exception:  # noqa: BLE001
        return None
    if not ans or not ans.get("text"):
        return None
    return {
        "refused": False,
        "question": question,
        "planner": "harness",
        "intent": "harness",
        "headline": ans["text"],
        "harness": {
            "plugin_id": plugin_id,
            "explicit": True,
        },
        "sources": [],
        "notes": [],
        "trace": [
            {
                "step": 1,
                "tool": "harness.run_plugin",
                "call": f"run_plugin({plugin_id!r}, {arg!r})",
                "status": "ok",
                "summary": f"显式调用插件 {plugin_id}",
            }
        ],
    }


def request_cancel(turn_id: str) -> None:
    turn_id = str(turn_id or "").strip()
    if not turn_id:
        return
    now = time.time()
    with _CANCEL_LOCK:
        # 顺手清过期的：这张表只有一个写入点，在这里清最省事
        for key in [k for k, ts in _CANCELS.items() if now - ts > CANCEL_TTL]:
            _CANCELS.pop(key, None)
        _CANCELS[turn_id] = now


def cancel_requested(turn_id: str) -> bool:
    with _CANCEL_LOCK:
        return turn_id in _CANCELS


def clear_cancel(turn_id: str) -> None:
    with _CANCEL_LOCK:
        _CANCELS.pop(turn_id, None)


# ── 轮次事件日志（断线续流） ──────────────────────────────────────────────
#
# 以前每轮只往 socket 写 data:，没有 id:，也没留底 —— 手机切个网、笔记本合盖再
# 打开，前端就永远停在「正在解析」。turn 本身还在后台跑完并落库，但用户看到的
# 是一段死界面，只能在侧栏重新点一次会话才看得到答案。
#
# 现在每个事件都进这个内存表，并在 SSE 里带 `id: {turn_id}-{seq}`。前端断线后
# 从最后收到的 seq 接着拉，不必重算，也不会漏掉 done（答案就在 done 里）。
#
# 只放内存不落盘：一轮的事件顶多十几条、几 KB，服务重启后本来也没有「正在跑的
# 轮次」可续；需要看历史结果就走 /api/threads/<id>。
_TURNS: dict[str, dict] = {}
_TURN_LOCK = threading.Lock()
TURN_TTL = 600.0      # 一轮结束后事件留多久（够一次断线重连和切后台回来）
TURN_MAX = 40         # 同时留存的轮次数上限，防止长时间运行把内存吃满


def turn_open(thread_id: str, owner: str) -> str:
    turn_id = secrets.token_hex(8)
    now = time.time()
    with _TURN_LOCK:
        for key in [k for k, v in _TURNS.items() if now - v["ts"] > TURN_TTL]:
            _TURNS.pop(key, None)
        # 还是太多就丢最老的：续流是尽力而为，不能为了它把内存拖垮
        while len(_TURNS) >= TURN_MAX:
            _TURNS.pop(min(_TURNS, key=lambda k: _TURNS[k]["ts"]), None)
        _TURNS[turn_id] = {
            "thread_id": thread_id,
            "owner": owner,
            "events": [],
            "done": False,
            "ts": now,
        }
    return turn_id


def turn_push(turn_id: str, payload: dict) -> int:
    """记一条事件并返回它的 seq（1 起）。turn 已被清理时返回 0。"""
    with _TURN_LOCK:
        turn = _TURNS.get(turn_id)
        if turn is None:
            return 0
        turn["events"].append(payload)
        turn["ts"] = time.time()
        return len(turn["events"])


def turn_close(turn_id: str) -> None:
    with _TURN_LOCK:
        turn = _TURNS.get(turn_id)
        if turn is not None:
            turn["done"] = True
            turn["ts"] = time.time()


# ── 阶段流水（落库，供回放） ──────────────────────────────────────────────
#
# 阶段提示以前只活在 socket 里：前端 `stage()` 写一行字，下一行把它顶掉，刷新之后
# 一个字都不剩。用户能看到的只有答案，「这一轮到底做了什么」全靠回忆 —— 而事后
# 被问起的偏偏是后者（这份答案是查了指标还是查了台账？参谋到底发没发言？）。
#
# 所以每条阶段事件顺手收一条流水，随 done 一起落进 `meta.steps`。四条规矩：
#
# - **只收用户看得懂的阶段**（plan / experts / rewrite / tool），不收 start/done：
#   那两个是传输层的事（连上了、算完了），对读历史的人没有信息量。
# - **存事件，不存文案**。文案在 `_step_extra` 里都只挑字段，中文由前端
#   `stepText()` 一处生成 —— 后端也拼一份的话，实时和回放看到的措辞迟早不一样，
#   而「同一轮在两种视图里说法不同」比缺这个功能更糟。
# - **`t` 是相对这一轮开始的毫秒偏移**，`ms` 由 phase=end 补齐。绝对时间戳对回放
#   没用（看不出先后间隔），偏移才看得出「解析花了 1 秒、参谋花了 6 秒」。
# - **不进模型上下文**：`chat.context()` 只回灌 content，这份 meta 只有界面读。
#
# 体积：一轮最多 _STEP_MAX 条，每条几十字节，几 KB 封顶。
_STEP_KINDS = ("plan", "experts", "rewrite", "tool")
_STEP_MAX = 40          # 一轮最多记这么多条；再多说明有循环在刷，不该撑进会话文件
_STEP_NAMES = 4         # plan 事件里的指标名只留前几个，其余前端写「等 N 个」


def _step_extra(kind: str, ev: dict) -> dict:
    """挑该阶段要回放的那几个字段。

    白名单而不是整包塞进去：事件里还带着完整降级对象、期次明细这类东西，
    几十条累计下来体积翻倍，而界面上一个都不显示。
    """
    if kind == "plan":
        x: dict = {
            "planner": str(ev.get("planner") or ""),
            "intent": str(ev.get("intent") or ""),
            "names": [str(n) for n in (ev.get("names") or [])[:_STEP_NAMES] if n],
        }
        # 降级只留 kind（rules / fallback），前端据此写「规则解析」「备用模型」
        dg = ev.get("degraded")
        if isinstance(dg, dict) and dg.get("kind"):
            x["dg"] = str(dg["kind"])
        return x
    if kind == "experts":
        x = {"name": str(ev.get("name") or "")}
        if ev.get("index") is not None:
            x["index"] = int(ev.get("index") or 0)
            x["total"] = int(ev.get("total") or 0)
        return x
    if kind == "tool":
        return {"name": str(ev.get("name") or "")}
    return {}


class StepLog:
    """把一轮的阶段事件收成可落库的流水。只在单轮内使用，不加锁。

    start / end 按 `(kind, name)` 配对：同一个工具连查两次是两条，不是一条被
    覆盖 —— 用户点开「处理过程」看到的应该是「查了两次」，而不是「查了一次」。
    """

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self.items: list[dict] = []
        self._open: dict[tuple[str, str], int] = {}

    def _ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def close_open(self, *, cut: bool = False) -> None:
        """把还开着的步骤收尾。

        两种场景都要收：正常出结果时兜底（某个工具抛异常没发 end、事件丢了），
        以及用户点停止。`cut` 让前端写「已中断」而不是「进行中」—— 一轮已经结束
        了还挂着一行「进行中」，回看的人会以为系统卡在那儿。
        """
        now = self._ms()
        for idx in self._open.values():
            item = self.items[idx]
            item["ms"] = max(0, now - int(item["t"]))
            if cut:
                item["cut"] = True
        self._open.clear()

    def feed(self, ev: dict) -> None:
        kind = str(ev.get("type") or "")
        if kind not in _STEP_KINDS or len(self.items) >= _STEP_MAX:
            return
        now = self._ms()
        key = (kind, str(ev.get("name") or ""))
        phase = ev.get("phase")
        if phase == "start":
            self._open[key] = len(self.items)
            self.items.append({"k": kind, "t": now, "x": _step_extra(kind, ev)})
        elif phase == "end":
            idx = self._open.pop(key, None)
            if idx is None:
                # 没有配对的 start（事件丢了、或者这一条本来就是别的路径发的）。
                # 照样记下来：丢掉等于让回放少一步，而丢的那步恰好可能是有问题的那步。
                item = {"k": kind, "t": now, "ms": 0, "x": _step_extra(kind, ev)}
            else:
                item = self.items[idx]
                item["ms"] = max(0, now - int(item["t"]))
                item["x"].update(_step_extra(kind, ev))
            if "ok" in ev:
                # ok 放条目顶层：前端判颜色只认这一个字段，不去 x 里翻
                item["ok"] = bool(ev.get("ok"))
            if idx is None:
                self.items.append(item)
        else:
            # plan 这类一次性事件没有 phase。
            #
            # plan 到达 = 「意图已解析」，顺手把还开着的 rewrite 收掉：改写成功那条
            # 路上后端不发 end（没有第二个事件可发，直接往下走命中结果），不收的
            # 话回放里会永远挂着一行「进行中」—— 而它明明已经成功结束了。
            if kind == "plan":
                idx = self._open.pop(("rewrite", ""), None)
                if idx is not None:
                    item = self.items[idx]
                    item["ms"] = max(0, now - int(item["t"]))
                    item["ok"] = True
            item = {"k": kind, "t": now, "x": _step_extra(kind, ev)}
            if "ok" in ev:
                item["ok"] = bool(ev.get("ok"))
            self.items.append(item)


def _step_pusher(log: StepLog):
    """把 StepLog 包成 core 层要的 `on_step(name, data)` 回调。

    core 那边发的是 `(name, data)` 两个参数，SSE 这边发的是 `{"type": name, **data}`
    一个包 —— 两种形状之间的转换只写这一处，非流式那条路也能收同一份流水。
    """
    return lambda name, data=None: log.feed({"type": name, **(data or {})})


def _wemeet_display(payload: object, fallback: str) -> str:
    """给人看的结果文本：有业务对象就格式化它，没有才退回原串。

    真服务端的 content[].text 是三层信封（含 headers、trace id、版本提示），
    原样甩进界面等于让人读日志。信封留给「原始 JSON」折叠区。
    """
    if isinstance(payload, (dict, list)):
        try:
            return json.dumps(payload, ensure_ascii=False, indent=2)[:8000]
        except (TypeError, ValueError):
            pass
    return fallback


def turn_events(turn_id: str, after: int, owner: str) -> dict | None:
    """取 seq > after 的事件。turn 不存在或不属于这个人时返回 None。"""
    with _TURN_LOCK:
        turn = _TURNS.get(turn_id)
        if turn is None or (owner and turn["owner"] and turn["owner"] != owner):
            return None
        events = list(turn["events"])
        return {
            "thread_id": turn["thread_id"],
            "done": turn["done"],
            "last": len(events),
            "events": events[max(0, int(after)) :],
        }


EXAMPLES = [
    {"q": "今年1-9月全市规上工业增加值是多少？同比增速如何？", "tag": "图上这句"},
    {"q": "1-9 月全社会固定资产投资下降了多少", "tag": "对比时序"},
    {"q": "民生实事 20 项里哪几项还没完成", "tag": "督办"},
    {"q": "新增城镇就业 1.5 万人完成到多少了", "tag": "进度"},
    {"q": "今年财政收入增长多少", "tag": "已注册"},
    {"q": "全市 GDP 是多少", "tag": "总量"},
]


def _tail(path: str, prefix: str) -> str:
    """取路径最后一段，但不接受空值（/api/models/ 不算合法 id）。"""
    if not path.startswith(prefix):
        return ""
    rest = path[len(prefix):].lstrip("/")
    return rest if rest and "/" not in rest else ""


def _parts(path: str, prefix: str) -> list[str]:
    """按段切开，用于 /api/meetings/<id>/items/<iid> 这类多段路径。"""
    if not path.startswith(prefix):
        return []
    return [p for p in path[len(prefix):].split("/") if p]


def _expert_ids(body: dict) -> list[str]:
    """召唤了哪几位专家。传单个 `expert` 或数组 `experts` 都认，最多三位。

    单选总参谋时由 `expand_for_chief` 展开成全部分管参谋 + 总参谋（排最后）。
    展开必须放在 [:3] **之后**：先展开再截断，7 个 id 会被这一步自己砍掉。

    **AI秘书团不是参谋团，一位参谋都不召唤。** 秘书受令办事（拟办、派活、催办、
    查指示），解读归参谋 —— 团模式下弹出三张参谋卡，用户会以为秘书在替他做判断，
    而且那三次调用没人看。传上来也不认：这一层返回空，交办权仍按 `_is_team` 判。
    """
    if _is_team(body):
        return []
    raw = body.get("experts")
    if not isinstance(raw, list):
        single = str(body.get("expert") or "").strip()
        raw = [single] if single else []
    ids = [str(x).strip() for x in raw if str(x).strip()][:3]
    return expert_mod.expand_for_chief(ids)


def _is_team(body: dict) -> bool:
    """这一轮是不是「AI秘书团」（团模式）。

    只看前端显式给的 `expert_mode`，不从 `experts` 的长度反推：团模式不召唤参谋
    （`experts` 是空数组），跟「用户没选参谋」在请求里长得一模一样，靠数量猜必然猜错。

    交办（拟办 / 查指示办理情况）只对团模式开放 —— 见 core/agent.py 的 _DIRECTIVE_TOOLS。
    前端漏传就是 False，宁可少给权限。
    """
    mode = str(body.get("expert_mode") or "").strip().lower()
    return mode in ("team", "__all", "all")


_MAX_ATT_FILES = 5
_MAX_ATT_EACH = 12000      # 单份材料最多带多少字
_MAX_ATT_TOTAL = 30000     # 合计上限，超了就不再收

# 请求体上限。分两档：普通 JSON 和文件上传（base64 比原始字节胖约 33%）。
_MAX_JSON_BODY = 4 * 1024 * 1024
_MAX_UPLOAD_BODY = 16 * 1024 * 1024
_MAX_UPLOAD_FILE = 9 * 1024 * 1024     # 单个文件解码后的大小
# 一次请求最多带几份佐证。一次传整个文件夹（50 张照片）会让请求体顶到上限，
# 全部失败；分成几次传，每份单独报结果，反而都能进去。
_MAX_EVIDENCE_FILES = 10
_DRAIN_MAX = 24 * 1024 * 1024          # 超限时最多还愿意读掉多少字节再回 413


class _TooBig(Exception):
    """请求体超过上限。"""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"body 超过 {limit} 字节")


# ── 写接口登记表（(方法, 路径正则, 动作)）────────────────────────────────
# 为什么要有这张表：do_POST/do_PATCH/do_DELETE 是靠一串 if 路由的。闸门如果
# 也写成「想起来就在 handler 里调一次 _require」，那新加接口忘了调 = 默认
# 可匿名调用 —— 这正是这张表出现之前的样子（11 个写口裸着）。这里反过来：
# **表里没登记的写路径一律 403**，忘了登记得到的是「被拒」，不是「裸奔」。
#
# 第三列三档：
#   None                → 演示态放行。不登录也能用：问数、会话、工作台、日程、
#                         材料装配、文件解析。这是「双击打开就能演示」的底线，
#                         写死在这个白名单里，不靠默认值。
#   authz.GATE_SESSION  → 只要求登录。行级权限业务层 _require 再判一次 ——
#                         「能登录」不等于「能签收某个单位的事项」。
#   <动作名>            → 交给 authz.can()：配置类=市领导，资料库写=登录即可。
#
# 路径按 re.fullmatch 匹配，末尾斜杠会被规范化掉（/api/models/ 等同 /api/models）。
WRITE_POLICY: tuple[tuple[str, str, str | None], ...] = (
    # ── 演示态放行（PUBLIC）──
    ("POST", r"/api/auth/login", None),          # 登录自己当然不能要求先登录
    ("POST", r"/api/auth/logout", None),         # 幂等，且过期 sid 也要能退
    ("POST", r"/api/attachments/parse", None),   # 解析并入库，返回材料 id
    ("POST", r"/api/materials", None),           # 纯文本材料入库（按 owner 隔离）
    ("POST", r"/api/ask", None),
    ("POST", r"/api/ask/stream", None),
    ("POST", r"/api/ask/cancel", None),          # handler 内按 turn 归属自查
    ("POST", r"/api/ask/polish", None),          # 只改写输入框里的文本，不落盘不取数
    ("POST", r"/api/schedule/brief", None),
    ("POST", r"/api/briefdoc", None),
    ("POST", r"/api/briefdoc/docx", None),      # 只生成字节流，不落盘
    ("POST", r"/api/briefdoc/review", None),    # 只读：把材料回查一遍，不写存储
    ("POST", r"/api/wenshu", None),             # 文种稿：装配 + 体例检查，不落盘
    ("POST", r"/api/wenshu/docx", None),        # 只生成字节流
    ("POST", r"/api/wenshu/review", None),      # 只读：体例检查
    ("POST", r"/api/threads", None),
    ("POST", r"/api/threads/[^/]+/pick", None),  # 换一版答案：只改 picks，不删消息
    ("POST", r"/api/workspace/(watch|follow|layout|feed-seen)", None),
    # 个人警戒线：按人按指标，谁都能设自己那份（登录后身份由 session 钉住，
    # 别人的改不了）—— 这是「我的提醒」，不是全市口径，所以不走市领导那一档。
    ("POST", r"/api/workspace/watch-limits", None),
    # 罗盘阈值：登记为「登录后按角色判」，闸门这里不拦（None），判断放在 handler 里。
    # 原因是有两种情况要走同一条路：登录了的人必须是市领导；纯演示浏览（没有 session）
    # 时按演示身份记账放行 —— 否则「打开就能改一版阈值看看」这件事在演示态就没了。
    # 一旦登录，身份就是后端签发、改不了的，那时候谁都不能绕过市领导这一档。
    ("POST", r"/api/compass/rules", None),
    # 出厂默认关注：和罗盘阈值同一套权限口径 —— 登录后只有市领导能改，
    # 纯演示浏览按演示身份放行（否则「打开就能试一版默认关注」也没了）。
    ("POST", r"/api/workspace/watch-defaults", None),
    ("POST", r"/api/saved", None),
    ("POST", r"/api/notify/read", None),
    ("PATCH", r"/api/threads/[^/]+", None),      # handler 内按 owner 过滤
    ("DELETE", r"/api/threads/[^/]+", None),

    # ── 办公室务：登录 + 行级判定 ──
    ("POST", r"/api/oversight", authz.GATE_SESSION),
    ("POST", r"/api/oversight/urge", authz.GATE_SESSION),
    ("POST", r"/api/oversight/[^/]+/action", authz.GATE_SESSION),
    # 佐证原件：上传和删除都按「能不能动这条事项」在业务层再判一次，
    # 闸门这里只回答「有没有登录」。
    ("POST", r"/api/oversight/[^/]+/evidence", authz.GATE_SESSION),
    ("DELETE", r"/api/oversight/[^/]+/evidence/[^/]+", authz.GATE_SESSION),
    # 给历史事件补挂原件：改的是已经发生过的记录，除了登录还要在业务层按
    # 「这条事项当前是什么状态」再过一遍（已办结只给市级）。
    ("POST", r"/api/oversight/[^/]+/backfill", authz.GATE_SESSION),
    # 对话层生成的待确认动作。粗闸门只要求登录，行级判定在 handler 里按
    # 「这条提议动的是哪条事项」再过一次 —— 和 /api/oversight/[id]/action 同构。
    ("POST", r"/api/proposal/confirm", authz.GATE_SESSION),
    ("POST", r"/api/proposal/cancel", authz.GATE_SESSION),
    # 指示下发：一次落成「一条令 + N 条督办事项」。粗闸门只要求登录，
    # 逐条的行级判定在 handler 里做 —— 一条不过就整批不办，不留半份交办。
    ("POST", r"/api/directive", authz.GATE_SESSION),
    # 个人交办「标记已办」：只动自己那条，行级判定（本人 / 市领导）在 handler 里。
    ("POST", r"/api/assignment/done", authz.GATE_SESSION),

    # ── 会议：市级动作，市领导或秘书（秘书替领导排会、发通知是本职） ──
    ("POST", r"/api/meetings", authz.MEETING_COMMIT),
    ("POST", r"/api/meetings/[^/]+/parse", authz.MEETING_COMMIT),
    # 会后补录纪要：落原文 + 就地解析。写的是会议主档，权限同建会。
    ("POST", r"/api/meetings/[^/]+/minutes", authz.MEETING_COMMIT),
    ("POST", r"/api/meetings/[^/]+/commit", authz.MEETING_COMMIT),
    # 调腾讯会议建会 / 拉转写：会真的往外部系统写东西，也真的把会议全文拉回来
    ("POST", r"/api/meetings/[^/]+/wemeet", authz.MEETING_COMMIT),
    # 凭证自检 / 调 MCP 工具。调用可能建会，所以按写操作管
    ("POST", r"/api/wemeet/test", authz.MEETING_COMMIT),
    ("POST", r"/api/wemeet/call", authz.MEETING_COMMIT),
    ("POST", r"/api/wemeet/preset", authz.MEETING_COMMIT),
    ("POST", r"/api/meetplan", authz.MEETING_COMMIT),
    ("PATCH", r"/api/meetings/[^/]+/items/[^/]+", authz.MEETING_EDIT),
    ("DELETE", r"/api/meetings/[^/]+", authz.MEETING_EDIT),
    # 导出通知会往本机磁盘写文件（默认桌面）。不往外发，但发文口径是市级的事。
    ("POST", r"/api/meetings/[^/]+/notice/export", authz.MEETING_NOTICE),
    # 发站内信到参会单位：只写本系统的收件箱，不碰外部通道。权限同发文口径 ——
    # 定时间地点、发出去、收回执本来就是秘书的活。
    ("POST", r"/api/meetings/[^/]+/notice/send", authz.MEETING_NOTICE),

    # ── 配置类：全局共享状态，只有市领导 ──
    ("POST", r"/api/models", authz.CONFIG_MODEL),
    ("POST", r"/api/models/test", authz.CONFIG_MODEL),
    ("POST", r"/api/models/fetch", authz.CONFIG_MODEL),
    ("POST", r"/api/active-model", authz.CONFIG_MODEL),
    ("DELETE", r"/api/models/[^/]+", authz.CONFIG_MODEL),
    ("POST", r"/api/experts", authz.CONFIG_EXPERT),
    ("POST", r"/api/plugins/call", None),        # 只读工具直调，handler 内按白名单再挡一次
    ("POST", r"/api/plugins/toggle", authz.CONFIG_PLUGIN),

    # ── 群发：真的会往外发消息，只有市领导 ──
    ("POST", r"/api/notify/dispatch", authz.NOTIFY_DISPATCH),
    ("POST", r"/api/notify/test", authz.NOTIFY_DISPATCH),
    # 改通道地址：能改这个 URL 的人，既能让真提醒发不出去，也能把提醒导到
    # 自己建的群里。和模型 api_key 同档 —— 市领导独占。
    ("POST", r"/api/notify/config", authz.NOTIFY_CONFIG),

    # ── 共享资料库：读不限，写要登录 ──
    # 采集更新也是往里写（会新增政策文件与法规），口径同上：登录即可。
    ("POST", r"/api/knowledge/crawl", authz.KNOWLEDGE_WRITE),
    ("POST", r"/api/rag/bases", authz.KNOWLEDGE_WRITE),
    ("POST", r"/api/rag/bases/[^/]+/upload", authz.KNOWLEDGE_WRITE),
    ("POST", r"/api/rag/bases/[^/]+/doc/validity", authz.KNOWLEDGE_WRITE),
    ("DELETE", r"/api/rag/bases/[^/]+", authz.KNOWLEDGE_WRITE),
    ("DELETE", r"/api/rag/bases/[^/]+/doc", authz.KNOWLEDGE_WRITE),
)


def _match_policy(method: str, path: str) -> tuple[bool, str | None]:
    """查表。返回 (是否已登记, 动作)。动作 None = PUBLIC。"""
    norm = path.rstrip("/") or "/"
    for m, pattern, action in WRITE_POLICY:
        if m == method and re.fullmatch(pattern, norm):
            return True, action
    return False, None


# 未登录能访问的 API：登录入口 + 公开数据。其余一律 401，见 Handler._locked_down。
# 宁可多拦一个，也不默认放行 —— 这份名单和 WRITE_POLICY 是同一个原则：
# 忘登记的接口得到「要登录」。
_LOCKED_ANON: tuple[str, ...] = (
    "/api/auth/",      # 登录、登出、whoami
    "/api/health",
    "/api/people",     # 登录框要列可选身份
    "/api/overview",   # 公开的指标与罗盘
    "/api/focus",
    "/api/metric/",
)


def _att_meta(a: dict) -> dict:
    """落库用的材料清单项。

    带 id 是有用的：刷新之后会话里那一行「参考 N 份材料」还在，点开能看到
    是哪几份、还能不能追问；更重要的是前端的芯片要靠 id 重建 —— 只留名字的话，
    同一份文件改了两个数再传，两个芯片长得一模一样，用户分不出在说哪一份。
    `archived` 也留着：回看历史时能看出「这轮用的是早前传的那份」。
    """
    out = {
        "name": a.get("name"),
        "chars": a.get("chars"),
        "truncated": a.get("truncated"),
    }
    if a.get("id"):
        out["id"] = a["id"]
    if a.get("archived"):
        out["archived"] = True
    return out


def _attach_external(result: dict, atts: list[dict]) -> None:
    """给对话层的答案补一张「外部数据 × 指标库」逐期对照表。

    为什么不在 `ask()` 里做完了事：那条链路只在对话层没答出来时才走到。实测
    「这份月报和系统里的数对得上吗」这句话，对话层自己会逐个指标查库、在正文里
    把每一格核一遍（结论还对），但它不产出那张表 —— 界面下方「外部数据 × 指标库」
    整块就不出现，用户以为文件只被读了一眼。表是这一轮的主证据，不能靠运气。

    只补**本轮新传**的材料：会话早前挂着的那几份（archived）进上下文是为了让追问
    能翻原文，不是为了每轮把同一张表重对一遍。数字仍不回流进正文 —— 这一步在
    正文生成之后。
    """
    if "external" in result:
        return
    fresh = [a for a in atts if not a.get("archived")]
    if not fresh:
        return
    try:
        ext = extdata_mod.analyze(fresh, date.today())
    except Exception:  # noqa: BLE001 对照表是加分项，坏了不该让整轮问答失败
        return
    if ext and ext.get("metrics"):
        result["external"] = ext
        # 正文可能只念了其中一个指标（问「这份月报对不对」时模型会自己挑一个），
        # 不点一句的话，用户看到正文讲 GDP、下面一张三指标的对照表，会以为答偏了。
        ms = ext.get("metrics") or []
        rows = sum(len(m.get("rows") or []) for m in ms)
        if rows:
            same = sum(int(m.get("same") or 0) for m in ms)
            result.setdefault("notes", [])
            if len(result["notes"]) < 6:
                result["notes"].append(
                    f"附件表格已按「期次 + 指标」与指标库对齐：{len(ms)} 项指标、"
                    f"{rows} 期里有 {same} 期一致，逐期对照见下方。"
                )


def _drop_materials(body: dict) -> list[str]:
    """本轮要摘掉的材料 id（用户点了芯片上的 ✕）。

    只是从会话清单上摘掉，材料本身留在库里 —— 别的会话可能还在用，而且用户
    后悔了（切回来再点一次那份材料）不该需要重新上传一遍。
    """
    raw = body.get("drop_materials")
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw[:20] if str(x).strip()]


def _attachments(body: dict, owner: str | None = None) -> list[dict]:
    """校验并裁剪前端送来的参考材料。

    前端已经按同样的额度截过一遍，这里仍然要再截一次：`/api/ask/stream` 是
    公开接口，curl 直接塞一个 200MB 的字符串进来，前端那层挡不住。

    **每份材料都进材料库、带一个 id 出去**（`core/materials.py`）。这是这一版
    最大的行为变化：以前材料只活一轮，追问「表里第 7 行」时后端手里已经没有了。
    现在正文落盘一次，会话记 id，之后按 `archived` 标记每轮带上。

    进来时有两种形状：
    - 带 `id`：前端已经存过了（上传时存 / 或这份是本会话早前传的），只按 id 取正文，
      请求体里那三万字的 text 就不必再传一遍；
    - 只有 `text`：老的调用方式（curl、离线脚本、旧前端），就地存一份换 id。
    """
    raw = body.get("attachments")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    total = 0
    for item in raw[:_MAX_ATT_FILES]:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        stored = materials_mod.get(mid, owner=owner) if mid else None
        text = (stored or {}).get("text") or item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        room = _MAX_ATT_TOTAL - total
        if room <= 0:
            break
        cap = min(_MAX_ATT_EACH, room)
        cut = len(text) > cap
        text = text[:cap]
        total += len(text)
        name = str(item.get("name") or (stored or {}).get("name") or "未命名").strip()[:120]
        name = name or "未命名"
        rec = {
            "name": name,
            "text": text,
            "chars": len(text),
            "truncated": bool(cut or item.get("truncated") or (stored or {}).get("truncated")),
        }
        if stored:
            rec["id"] = stored["id"]
            rec["kind"] = stored.get("kind") or ""
        else:
            saved = materials_mod.save(
                owner, name, text, kind=str(item.get("kind") or ""), truncated=rec["truncated"]
            )
            if saved.get("id"):
                rec["id"] = saved["id"]
                rec["kind"] = saved.get("kind") or ""
        out.append(rec)
    return out


# ---- 知识库清单里的「上传文档」 ----
# 知识库收系统自己产出的记录（knowledge.py），资料库收人上传的文件（rag.py），
# 两者在 core 层互不依赖 —— 谁也不该成为对方的下游。清单要合成一页，就在
# 这一层拼：多一条 import 边，好过让 core 里两个模块互相知道对方。

_KB_DOC_LABEL = "上传文档"


def _kb_doc_kind_label(doc: dict[str, Any]) -> str:
    """清单卡片上那个小标签。

    分类库改成按参谋域建之后，「域」由左栏的 chip 表达，卡片上再写一遍域是重复；
    这里写**材料类型**，补上按域建库丢掉的那一维 —— 用户扫清单时要分得清哪份
    是可以引为依据的制度、哪份只是政策解读。
    """
    role = str(doc.get("role") or "")
    mode = str(doc.get("chunk_mode") or "")
    if role == "news":
        return "政策解读"
    if mode == "article":
        return "法规"
    if mode == "chapter":
        return "制度文件"
    return _KB_DOC_LABEL


def _kb_doc_kinds() -> dict[str, str]:
    """清单页的「文件类」chip：归类 → 中文名，兜底的「上传文档」永远在。

    归类挂在分类库上（rag.create_base 的 kind/label），这里只做汇总：库多挂
    一个归类，清单页就多一个 chip，前端不用改。顺序把兜底类放最后 —— 具体
    归类比「其他文件」先出现，人才会先看到「重点领域」再看到「上传文档」。
    """
    named: dict[str, str] = {}
    for b in rag_mod.list_bases():
        k = str(b.get("kind") or "").strip()
        if not k or k == "doc":
            continue
        # 同一归类挂了多个库（比如「规范性文件」和「政府文件」都归到「政策文件」）
        # 时以先出现的 label 为准：库的顺序是建库顺序，稳定，chip 名不会随
        # 遍历顺序变来变去。
        named.setdefault(k, str(b.get("label") or k).strip() or k)
    return {**named, "doc": _KB_DOC_LABEL}


_KB_LAW_LEVELS = ("法律", "行政法规", "地方性法规", "地方政府规章", "行政规范性文件", "党内法规")
_KB_LAW_REGIONS = ("national", "jiangsu", "changzhou", "liyang")


def _kb_law_entries(
    q: str = "",
    limit: int = 0,
    level: str = "",
    region: str = "",
    only_valid: bool = False,
) -> list[dict[str, Any]]:
    """法条库的条目，装成知识库条目的形状。

    清单模式（不带 q）列**书**：一部法规一条，展开是全书目录太长，正文给前三条
    当预览。检索模式列**条**：命中哪一条就出哪一条，标题写成「《条例》第三十三条」
    —— 用户要的是那一条，不是「这本书里有」。

    `level` / `region` / `only_valid` 是界面上的筛选：只作用于法条，别的类目
    不受影响。清单模式按书筛，检索模式按条筛。
    """
    if not q:
        out = []
        # 直接遍历一次内存里的书（含条文）。`list_books()` + 每本 `get_book()`
        # 是 O(n²)，91 部要 2 秒；清单页只需要每本前三条预览，一次遍历就够。
        for b in law_mod._state()["books"]:
            v = rag_mod.validity(b)
            if level and (b.get("level") or "") != level:
                continue
            if region and law_mod.region_of(b) != region:
                continue
            if only_valid and not rag_mod.is_active(v):
                continue
            arts = b.get("articles") or []
            body = "\n".join(f"{a['no_cn']} {a['text']}" for a in arts[:3])
            if len(arts) > 3:
                body += f"\n……（全书 {len(arts)} 条，检索时按条给出）"
            out.append(
                {
                    "kind": "lawbook",
                    "kind_label": "法条",
                    "id": b["id"],
                    "title": f"《{b['title']}》",
                    "text": body,
                    "quote": None,
                    "validity": v,
                    "source": {
                        "department": b.get("issuer") or "",
                        "report": " · ".join(
                        x for x in (b.get("level"), law_mod.region_label(b), b.get("doc_no")) if x
                    ),
                        "period": v.get("detail") or b.get("effective_from") or "",
                        "note": f"{len(b.get('chapters') or [])} 章 {len(arts)} 条",
                    },
                    "ref": {
                        "type": "law",
                        "id": b["id"],
                        "kb_id": b.get("kb_id") or "",
                        "doc_id": b.get("doc_id") or "",
                    },
                }
            )
        return out

    hits = law_mod.search(
        q,
        limit=max(1, int(limit or 6)),
        level=level,
        region=region,
        only_valid=only_valid,
    )
    pairs = _kb_pair_index()
    out = []
    for h in hits:
        book = law_mod.get_book(h["book_id"]) or {}
        entry = {
            "kind": "lawbook",
            "kind_label": "法条",
            "id": f"{h['book_id']}#{h['no']}",
            "title": f"《{h['book_short']}》{h['no_cn']}",
            "text": h["text"],
            "quote": None,
            "validity": h["validity"],
            "score": h["score"],
            "source": {
                "department": h.get("chapter_title") or "",
                "report": " · ".join(
                    x for x in (h.get("level"), h.get("region_label"), h.get("doc_no")) if x
                ),
                "period": h["validity"].get("detail") or "",
                "note": f"{h['cite']}｜{h['chapter_title']}",
            },
            "ref": {
                "type": "law",
                "id": h["book_id"],
                "no": h["no"],
                "no_cn": h["no_cn"],
                "cite": h["cite"],
                "kb_id": book.get("kb_id") or "",
                "doc_id": book.get("doc_id") or "",
            },
        }
        # 这部法规有配套的政策解读时，把解读挂到条目上：读条文的人常常想先
        # 知道「这条改了什么、为什么这么定」，解读是官方写的背景材料。
        pair = pairs.get(h["book_id"])
        if pair:
            entry["pair"] = {**pair, "title": _kb_strip_ext(pair.get("title") or "")}
            # 备注只留两个字：完整书名按钮上有，重复一遍会把这一行撑成流水账
            entry["source"]["note"] = f"{entry['source']['note']} · 另有政策解读"
        out.append(entry)
    return out


def _kb_loc_label(meta: dict[str, Any] | None) -> str:
    """命中位置的人话：「第二章 · 第五条」「第一章 · 四、严格控制会议」。

    按章切的文件说不出条号，按条切的又不必重复书名 —— 所以只报层级里最有用的
    那一级：有条号报条号，没有就报小标题，章名两边都带上做定位。
    """
    if not meta:
        return ""
    chap = str(meta.get("chapter") or "").strip()
    no = str(meta.get("no_cn") or "").strip()
    head = str(meta.get("heading") or "").strip()
    tail = no or head
    if chap and tail:
        return f"{chap} · {tail}"
    return chap or tail


# ── 政策解读 ↔ 原文 ───────────────────────────────────────────────────
# 采集时（tools/gov_crawl.py）把解读页上「相关文件」那一栏带了出来，写成
# data/crawl/pairs.json。存的是两个网址，不是文档 id —— 文档 id 每重建一次
# 索引就变，网址不会。这里现算成 id，读的时候才对得上。
_PAIRS_FILE = ROOT / "data" / "crawl" / "pairs.json"
_CRAWL_ID_RE = re.compile(r"-\d{5,}\s*$")


def _load_pairs() -> list[dict[str, str]]:
    try:
        got = json.loads(_PAIRS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [p for p in got if isinstance(p, dict) and p.get("news") and p.get("doc")]


def _kb_pair_index() -> dict[str, dict[str, Any]]:
    """文档 id → 对应的那一边（解读→原文，原文→解读）。

    按文档上的 `source_url` 匹配：采集入库时都带了这个字段，手插的文件没有，
    那就配不上 —— 宁可不配，也不按书名猜。

    两侧的 id 命名空间不同：解读是 rag 库里的 doc id，原文若条款齐全则进了
    法条库（`law.json`），id 是 `law_xxx`。所以这里同时索引两张表 —— 只按
    rag 的文档找，配上的原文永远是找不着的那一半。
    """
    pairs = _load_pairs()
    if not pairs:
        return {}
    by_url: dict[str, list[dict[str, Any]]] = {}
    for d in rag_mod.browse_documents():
        url = str(d.get("source_url") or "").strip()
        if url:
            by_url.setdefault(url, []).append(
                {
                    "id": d["id"],
                    "kind": "rag",
                    "title": d.get("name") or "",
                    "kb_id": d["kb_id"],
                    "kb_name": d.get("kb_name") or "",
                }
            )
    # 库名一次性取齐：91 部法规逐部 get_base()，每次都要把 rag.json 读一遍
    # （实测 92 次读、65 ms）。同文件 _experts_payload 早就是这么写的。
    bases = {str(b.get("id") or ""): b for b in rag_mod.list_bases()}
    for b in law_mod.list_books():
        url = str(b.get("source_url") or "").strip()
        if url:
            # 法规全文已经按参谋域分散进各域库，库名不能再写死「法律法规」；
            # 取书自己记的 kb_id 反查库名，查不到（书没挂全文）就叫「法条」。
            book_base = bases.get(str(b.get("kb_id") or "")) or {}
            by_url.setdefault(url, []).append(
                {
                    "id": b["id"],
                    "kind": "law",
                    "title": b.get("title") or "",
                    "kb_id": str(b.get("kb_id") or ""),
                    "kb_name": str(book_base.get("name") or "法条"),
                }
            )
    out: dict[str, dict[str, Any]] = {}
    for p in pairs:
        left = by_url.get(str(p["news"])) or []
        right = by_url.get(str(p["doc"])) or []
        for a in left:
            for b in right:
                out[a["id"]] = {"side": "news", **{k: b[k] for k in ("title", "id", "kind", "kb_id", "kb_name")}}
        for b in right:
            for a in left:
                out[b["id"]] = {"side": "doc", **{k: a[k] for k in ("title", "id", "kind", "kb_id", "kb_name")}}
        # 对端没入库也要给个去处。多数解读配的原文是一纸「现将《某办法》印发
        # 给你们」的通知，正文太薄进不了制度库（进了也只是噪音），可它仍是这份
        # 解读的出处 —— 只留一句「另有原文」却不给链接，等于让人自己去搜。
        # 站外链接不参与本库检索，所以只放在按钮上，不写进条目正文。
        for a in left:
            if str(a["id"]) not in out:
                out[str(a["id"])] = {
                    "side": "news", "external": True, "url": str(p["doc"]),
                    "title": str(p.get("doc_title") or ""), "id": "", "kind": "url",
                    "kb_id": "", "kb_name": "",
                }
        for b in right:
            if str(b["id"]) not in out:
                out[str(b["id"])] = {
                    "side": "doc", "external": True, "url": str(p["news"]),
                    "title": str(p.get("news_title") or ""), "id": "", "kind": "url",
                    "kb_id": "", "kb_name": "",
                }
    return out


def _kb_strip_ext(name: str) -> str:
    """去掉 `.md` / `.txt` 这类**存储格式**后缀，其余后缀原样留着。

    和前端 `kbTitle()` 同一条判据，只是这里在服务端先做一遍：知识库条目
    标题、配对按钮上写的名称都走这里，前端那份是给文件头用的。`.txt` 与
    `.md` 是一回事 —— 采集进来的政策解读就是存成 txt 的，不该让读的人看见。
    pdf / docx / xlsx 反而要留：那是用户自己文件的名字，去掉就认不出了。
    """
    s = str(name or "").strip()
    low = s.lower()
    for ext in (".md", ".markdown", ".txt", ".rst"):
        if low.endswith(ext):
            s = s[: -len(ext)]
            break
    # 采集器为了不撞名，把栏目里的文章 id 缀在文件名尾巴上
    # （「《某办法》政策解读-623425」）。那是磁盘上的去重手段，不是标题的
    # 一部分 —— 一屏条目全带着六位数，看着像没处理完的中间文件。
    # 只认五位以上的纯数字：四位常是年份（「…工作规则-2020」），别误剥。
    return _CRAWL_ID_RE.sub("", s)


def _kb_doc_entry(
    doc: dict[str, Any],
    body: str,
    meta: dict[str, Any] | None = None,
    hits: list[dict[str, Any]] | None = None,
    pairs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把一篇上传文档装成知识库条目的形状，好让前端一套渲染吃到两种来源。

    `meta` 是命中块的位置（见 rag.chunk_structured）—— 法规给「第X条」、制度给
    「第几部分」。定长切的老文件没有这一项，就什么都不说，不编。

    `pairs` 是「解读↔原文」索引：清单页要装几百篇，逐篇调 `_kb_pair_index()`
    会每次全量重扫一遍，200 多篇就是十几秒。调用方算一次传进来复用。
    """
    ts = int(doc.get("created_at") or 0)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"
    # 300 字节的文件写「1 KB」是假话，小文件保留一位小数
    kb_size = int(doc.get("byte_size") or 0) / 1024
    size = f"{kb_size:.1f} KB" if kb_size < 10 else f"{kb_size:.0f} KB"
    pages = doc.get("pages") or {}
    if pages.get("scanned"):
        # 扫描件索引是空的，「0 字 · 关键词索引」会让人以为是解析坏了。
        # 说清它是能看不能搜，才知道该拿它干什么。
        note = f"{int(pages.get('count') or 0)} 页 · 扫描件，仅页面图"
    else:
        note = f"{doc.get('chars') or 0} 字" + (" · 已向量化" if doc.get("embedded") else " · 关键词索引")
        if pages.get("count"):
            note = f"{int(pages['count'])} 页 · " + note
    v = rag_mod.validity(doc)
    # 时效与文号挤进备注：依据卡片、清单、落库回放三处都在读 `source.note`，
    # 塞进这里等于一次改完三处；另起字段就得三处各改一遍，还会漏。
    # 「现行有效」不写 —— 九成文件都是这个状态，写上去只是噪音；
    # 「已废止」「尚未施行」必须写，那是看的人唯一能立刻发现的信号。
    lead = []
    if v["state"] in ("expired", "upcoming"):
        lead.append(v["label"])
    if doc.get("doc_no"):
        lead.append(str(doc["doc_no"]))
    # 政策动态只作背景，不作出处：报道里「预计」「力争」常被读成规定，
    # 这一行是提醒也是交代 —— 真要引依据，得去「法条」里找那一条。
    if doc.get("role") == "news":
        lead.append("政策动态·仅作参考")
    where = _kb_loc_label(meta)
    if where:
        lead.append(where)
    pair = (pairs if pairs is not None else _kb_pair_index()).get(str(doc.get("id") or ""))
    pair_label = ""
    if pair:
        # 配对写在备注里，理由是「这个库还有一份对应材料」属于出处信息，
        # 不该让阅读的人自己去找。前端照 ref 跳到那一份。
        # 备注是「子 · 文号 · 字数」这种一行短标签，塞进整条标题会把这一行
        # 撑成两行流水账 —— 所以只留「原文 / 解读」两个字的标记，具体是哪份
        # 由按钮上写（按钮底下有 title）。
        pair_label = "原文" if pair["side"] == "news" else "解读"
        lead.append(pair_label)
    note = " · ".join(lead + [note])
    entry = {
        "kind": doc.get("kb_kind") or "doc",
        "kind_label": _kb_doc_kind_label(doc),
        "id": doc["id"],
        "title": _kb_strip_ext(doc["name"]),
        "text": body,
        "quote": None,
        "validity": v,
        "source": {
            "department": doc.get("kb_name") or "",
            "report": size,
            "period": stamp,
            "chunks": doc.get("chunk_count") or 0,
            "note": note,
        },
        "ref": {"type": "rag", "kb_id": doc["kb_id"], "doc_id": doc["id"]},
    }
    if pair:
        # 标题给人看的版式名（按钮上也用得上），路径里的名字留着不动
        entry["pair"] = {**pair, "title": _kb_strip_ext(pair.get("title") or "")}
    return entry


def _kb_doc_entries(
    q: str = "", limit: int = 0, kind: str = "", only_valid: bool = False
) -> list[dict[str, Any]]:
    """资料库里的文档，按知识库条目的形状列出来。

    - 不带 q：清单模式，取每篇开头三块当预览。**不设阈值、不过滤** —— 和
      knowledge.browse 同一个立场，翻目录漏一篇会让人以为文件没上传成功。
    - 带 q：走向量检索，命中的那一块当正文。**按文档去重** —— 一篇文件命中
      十块，列十遍没有意义；取分最高的那块，并把分数留在条目上供排序。
    - `kind` 非空时只列挂了这个归类的库（清单页的 chip 收窄）。注意「上传文档」
      也是归类的一种（没挂归类的库都算它），所以两边都按归类精确比，不是「全都要」。
    - `only_valid=True` 时只列现行有效的文件（`state=valid`）；已废止、尚未施行、
      未标时效的都排除。默认视图不过滤，三者都会如实标出。
    """
    bases = rag_mod.list_bases()
    all_docs = rag_mod.browse_documents()
    if kind:
        bases = [b for b in bases if (str(b.get("kind") or "").strip() or "doc") == kind]
        all_docs = [d for d in all_docs if (d.get("kb_kind") or "doc") == kind]
    if only_valid:
        all_docs = [d for d in all_docs if rag_mod.is_active(rag_mod.validity(d))]
    if not bases:
        return []

    if not q:
        # 按库批量取预览：逐篇开 SQLite 时 200 多篇要约 12 秒，清单页打开像卡死。
        by_kb: dict[str, list[dict[str, Any]]] = {}
        for d in all_docs:
            by_kb.setdefault(str(d["kb_id"]), []).append(d)
        previews: dict[str, list[str]] = {}
        for kb_id, docs_in_kb in by_kb.items():
            previews.update(
                rag_mod.preview_chunks_many(kb_id, [d["id"] for d in docs_in_kb], 3)
            )
        pairs = _kb_pair_index()
        return [
            _kb_doc_entry(d, "\n\n".join(previews.get(d["id"], [])), pairs=pairs)
            for d in all_docs
        ]

    k = max(1, int(limit or rag_mod.DEFAULT_K))
    docs = all_docs
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    pairs = _kb_pair_index()

    # 文件名的字面命中先放进来，并给一个高于正文余弦的分：用户打全名时想找的
    # 就是这份文件，不该因为它排在正文命中后面而翻第二页。
    for d in docs:
        if rag_mod.name_hit(d["name"], q):
            e = _kb_doc_entry(
                d, "\n\n".join(rag_mod.preview_chunks(d["kb_id"], d["id"], 2)), pairs=pairs
            )
            e["score"] = 2.5
            out.append(e)
            seen.add(d["id"])

    hits = rag_mod.search(
        [b["id"] for b in bases], q, k=k, only_valid=only_valid
    )
    if not hits:
        return out
    by_id = {d["id"]: d for d in docs}
    best: dict[str, dict[str, Any]] = {}
    for h in hits:  # search() 已按分降序，第一篇即为该文档的最高分
        if h["doc_id"] in best:
            continue
        best[h["doc_id"]] = h

    for doc_id, h in best.items():
        if doc_id in seen:
            continue
        doc = by_id.get(doc_id)
        if doc is None:  # 索引里有、控制面没有：已经删过，跳过
            continue
        e = _kb_doc_entry(doc, h["text"], h.get("meta"), pairs=pairs)
        e["score"] = h["score"]
        out.append(e)
    out.sort(key=lambda e: e["score"], reverse=True)
    return out


def _experts_payload(person_id: str | None) -> dict[str, Any]:
    """每位参谋「域内能读到几条」+ 分类库绑定情况。

    这个数一直只有跑测试的人知道：界面上只能看到参谋说「本域内无记录」，
    分不清是库里真没有、还是域配错了、还是库名对不上。把三件事拆开报出来：
    记录条数（按类型）、挂上的库和文档数、绑了但库里找不到的库名。

    现算不缓存：台账/会议/上传库随时在变，缓存一份就会出现「面板说 5 条、
    参谋说本域无记录」。这点数据量（几十条）重建索引是微秒级。
    """
    person = people.meta(person_id)
    idx = knowledge_mod.index(person)
    bases = rag_mod.list_bases()
    by_name = {b["name"]: b for b in bases}
    by_id = {b["id"]: b for b in bases}
    out: dict[str, Any] = {}
    for e in expert_mod.all_experts():
        dom = e.get("domain") or None
        rows = [r for r in idx if knowledge_mod.in_domain(r, dom)] if dom else idx
        counts = {k: 0 for k in ("metric", "oversight", "meeting", "decision")}
        for r in rows:
            if r.get("kind") in counts:
                counts[r["kind"]] += 1
        bound: list[str] = []
        missing: list[str] = []
        docs = 0
        for name in (dom or {}).get("bases") or []:
            base = by_name.get(name) or by_id.get(name)
            if base is None:
                missing.append(name)
                continue
            bound.append(base["name"])
            docs += int(base.get("doc_count") or 0)
        out[e["id"]] = {
            "total": len(rows),
            "counts": counts,
            "docs": docs,
            "bases": bound,
            "missing": missing,
        }
    return out


def _bases_brief() -> list[dict[str, Any]]:
    """面板里可勾的分类库清单。只给渲染要用的三个字段，不传正文。"""
    return [
        {"id": b["id"], "name": b["name"], "doc_count": b["doc_count"]}
        for b in rag_mod.list_bases()
    ]


class Handler(BaseHTTPRequestHandler):
    server_version = "OcGovWorkbench/0.2"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # 安静一点
        # 注意：send_error() 也会回调到这里，此时 args[0] 是状态码（int），
        # 直接 `"/api/" in args[0]` 会抛 TypeError。所以先格式化成字符串再判断。
        try:
            line = fmt % args if args else str(fmt)
        except Exception:
            return
        if "/api/" in line:
            print(f"[workbench] {line}", flush=True)

    # ---------------- 基础设施 ----------------
    # 响应压缩。这条链路经常是「公网小带宽入口 → 本机 8090」：首页是一整份
    # 近 1 MB 的内联 HTML，接口 JSON 动辄 20 KB 起，全部裸传的话打开一次页面
    # 要十几秒。这一段只要抖一下，浏览器对 fetch 只会抛一句
    # TypeError: Failed to fetch —— 页面上就成了「日程读取失败：Failed to fetch」。
    # 文本类响应压一遍普遍到 1/6，是这一层最便宜也最有效的修法。
    _GZIP_MIN = 512          # 更小的响应压了反而更慢，不值得
    _GZIP_PREFIX = (
        "application/json",
        "application/javascript",
        "application/xml",
        "text/",
        "image/svg+xml",
    )
    # 首页压缩结果按 (mtime, size) 缓存：970 KB 压一次几十毫秒，重压没必要。
    _GZIP_CACHE: dict[str, tuple[float, int, bytes]] = {}
    _GZIP_CACHE_LOCK = threading.Lock()

    def _accepts_gzip(self) -> bool:
        return "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()

    def _send_body(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache: str = "no-store",
        etag: str = "",
        gz_key: tuple[str, float, int] | None = None,
    ) -> None:
        """统一的响应出口：带上压缩、ETag 与缓存策略。

        所有走文本的响应（JSON / HTML）都从这里出去，别再各写一份
        send_header —— 两处写法迟早会有一处忘了 Content-Length。

        gz_key = (路径, mtime, size)：静态文件按内容版本缓存压缩结果，
        内容一变 mtime 就变，缓存自然失效。
        """
        payload = body
        gz: bytes | None = None
        ctype = content_type.split(";")[0].strip().lower()
        compressible = any(ctype.startswith(p) for p in self._GZIP_PREFIX)
        if status == 200 and compressible and len(body) >= self._GZIP_MIN and self._accepts_gzip():
            if gz_key:
                with self._GZIP_CACHE_LOCK:
                    hit = self._GZIP_CACHE.get(gz_key[0])
                if hit and hit[0] == gz_key[1] and hit[1] == gz_key[2]:
                    gz = hit[2]
            if gz is None:
                gz = gzip.compress(body, 6)
                if gz_key:
                    with self._GZIP_CACHE_LOCK:
                        self._GZIP_CACHE[gz_key[0]] = (gz_key[1], gz_key[2], gz)
            # 压缩反而变大（极小响应或已经压过的内容）就别发
            if len(gz) >= len(body):
                gz = None

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        if etag:
            self.send_header("ETag", etag)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if gz is not None:
            self.send_header("Content-Encoding", "gzip")
            payload = gz
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command == "HEAD":
            return
        self.wfile.write(payload)

    def _json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_body(body, "application/json; charset=utf-8", status)

    def _body(self, max_bytes: int = _MAX_JSON_BODY) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > max_bytes:
            # 超限但不算离谱：把 body 读完再回 413。不读就关连接，Windows 会给
            # 对端发 RST，浏览器那边看到的是「连接被重置」而不是一句人话。
            # 真离谱的（几十上百 MB）不替它读，直接断。
            if length <= _DRAIN_MAX:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass
            else:
                self.close_connection = True
            raise _TooBig(max_bytes)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def _person(self, body: dict | None = None) -> str:
        """当前身份：有 session 用 session，没有就是访客。

        有有效 session 就用 session 里的身份 —— 这是后端签发、前端改不了的。
        没有 session 一律 `people.VISITOR_ID`：**不认 `X-Person-Id` 头/请求体/
        查询串**。那个头谁都能写，认它就等于「匿名即市长」——能读市长的会话、
        全部督办台账与指示原文。个人数据只从 session 来。
        """
        s = self._session_scope()
        if s is not None:
            pid = str(s.get("person") or "")
            return people.resolve(pid)
        return people.VISITOR_ID

    def _session_scope(self) -> dict | None:
        """从请求里读 session，返回授权用的 scope（含 person/role/units）。

        凭据从两个头里找，按顺序：`Authorization: Bearer <sid>` 或 `X-Session: <sid>`。
        没有有效 session 返回 None —— 这和 `_person()` 的「回落默认身份」是本质区别：
        写操作需要的是「能证明的身份」，不是「前端声称的身份」。

        返回的 scope 是 directory.person_scope 的形状，直接喂 authz.can。
        """
        sid = ""
        auth_h = str(self.headers.get("Authorization") or "").strip()
        if auth_h.lower().startswith("bearer "):
            sid = auth_h[7:].strip()
        if not sid:
            sid = str(self.headers.get("X-Session") or "").strip()
        if not sid:
            return None
        s = auth.resolve(sid)
        if s is None:
            return None
        return directory.person_scope(s.get("person") or "")

    def _require(self, action: str, resource: dict | None = None) -> tuple[dict | None, bool, str]:
        """写操作鉴权闸门。返回 (scope, allowed, reason)。

        没有 session → (None, False, 未登录)。有 session 但越权 → (scope, False, reason)。
        调用方拿到 allowed=False 要立即 401/403，绝不落到业务层。
        """
        scope = self._session_scope()
        if scope is None:
            return None, False, "未登录：请先在右上角登录身份。"
        allowed, reason = authz.can(scope, action, resource)
        return scope, allowed, reason

    def _locked_down(self, path: str) -> bool:
        """未登录时，这个请求是否该直接 401。

        未登录只留登录入口与公开数据，其余一概拒绝。前端 boot 未登录会停在
        登录页，正常走不到这里；这一层防的是绕过页面直接调接口的人。
        默认拒绝，白名单写死 —— 新接口忘了登记得到的是「要登录」，不是
        「匿名可读」。
        """
        if self._session_scope() is not None:
            return False
        if not path.startswith("/api/"):
            return False
        return not any(path == p or path.startswith(p) for p in _LOCKED_ANON)

    def _gate_write(self, method: str) -> dict | None:
        """写接口总闸门。返回 None = 放行；返回 dict = 调用方直接 403 回出去。

        这是**粗粒度**闸门：只回答「这个身份能不能碰这一类接口」。细粒度
        （能不能动这个单位的这一条）仍在业务层用 `_require(action, resource)`
        判 —— 闸门拿不到 units，硬把行级判定塞进来就变成两处各判一半。

        三个方法都在路由之前调它一次。没登记的写路径一律拒绝：新增接口必须
        先来这张表登记，忘了就是「被拒」，而不是「匿名可调」。
        """
        path = urlparse(self.path).path
        registered, action = _match_policy(method, path)
        if not registered:
            audit.user_event(
                None, "access.denied",
                target="write.unregistered",
                payload={"method": method, "path": path},
            )
            return {
                "ok": False,
                "error": f"未登记的写接口：{method} {path}",
                "code": "write_unregistered",
            }
        if action is None:
            return None  # 演示态放行

        scope, allowed, why = self._require(action)
        if allowed:
            return None
        audit.user_event(
            scope.get("person") if scope else None, "access.denied",
            target=action,
            payload={"method": method, "path": path, "reason": why},
        )
        return {"ok": False, "error": why, "code": "write_denied", "action": action}

    def _compass_rules(self, body: dict) -> None:
        """改城市罗盘的阈值（基准线 / 关注线 / 预警线），可整份恢复默认。

        权限分两种情形，刻意不是一句 `_gate_write` 能表达的：

        - **有 session**：必须是市领导（authz.COMPASS_CONFIG）。这条线一改，
          这一屏上「正常/关注/预警」对所有人同时变，属于市级配置。
        - **没有 session**（纯演示浏览）：按演示身份放行，改动记进审计。
          演示态本来就没有可信身份，硬拦会让「打开就能试一版阈值」这件事消失；
          一旦登录，身份来自后端签发的 session，这条路就走不通了。

        业务校验（两条线的大小关系、基准模式是否合法）全在 core/compass_rules.py，
        这里只把中文原因映射成 400。
        """
        scope = self._session_scope()
        pid = self._person(body)
        if scope is not None:
            allowed, why = authz.can(scope, authz.COMPASS_CONFIG)
            if not allowed:
                audit.user_event(
                    str(scope.get("person") or ""), "access.denied",
                    target=authz.COMPASS_CONFIG,
                    payload={"path": "/api/compass/rules", "reason": why},
                )
                return self._json(
                    {"ok": False, "error": why, "code": "write_denied",
                     "action": authz.COMPASS_CONFIG},
                    403,
                )

        if body.get("action") == "reset":
            result = compass_mod.reset(pid)
            action = "reset"
        else:
            result = compass_mod.set_rules(body.get("rules"), pid)
            action = "set"
        if not result.get("ok"):
            return self._json(result, 400)

        # 审计记「改了哪几条线」，不是只记"点了一下"：事后要能回答
        # 「3 月把招商的预警线从 3 改到 8 的是谁」。
        audit.user_event(
            pid, "compass.rules", target=action,
            payload={"rules": result.get("rules")},
        )
        return self._json({"ok": True, "action": action, **result})

    def _watch_defaults(self, body: dict) -> None:
        """改某个身份的「出厂默认关注」——新看的人先看到哪几项。

        权限口径刻意与 `_compass_rules` 一致，理由也一致：

        - **有 session**：必须是市领导（authz.WATCH_DEFAULTS）。这条改的是
          「每个身份打开工作台先看到什么」，属于全市默认编排，不该由一个局替别人定。
        - **没有 session**（纯演示浏览）：按演示身份放行并记审计。演示态本来就没有
          可信身份，硬拦会让「打开就能试一版默认关注」这件事消失。

        注意边界：**它不覆盖已经自己挑过关注的人**（`people.watch_of` 先看有没有
        存过 watch）。所以这里改的是「默认」，不是「所有人的现在」—— 想改自己的
        关注仍然走 /api/workspace/watch。
        """
        scope = self._session_scope()
        # 目标身份来自 body.person：这是「替某个身份改出厂默认」的配置动作，
        # 不是身份冒充 —— 调用者已经过了 WATCH_DEFAULTS（市领导）的闸门。
        # 不传就改自己的。不能再从 _person(body) 取目标：那个函数现在只认
        # session，会把「改局长默认」悄悄改成「改市长默认」。
        target = str(body.get("person") or "").strip()
        target_person = people.find(target) if target else None
        pid = target_person["id"] if target_person else self._person()
        if scope is not None:
            allowed, why = authz.can(scope, authz.WATCH_DEFAULTS)
            if not allowed:
                audit.user_event(
                    str(scope.get("person") or ""), "access.denied",
                    target=authz.WATCH_DEFAULTS,
                    payload={"path": "/api/workspace/watch-defaults", "reason": why},
                )
                return self._json(
                    {"ok": False, "error": why, "code": "write_denied",
                     "action": authz.WATCH_DEFAULTS},
                    403,
                )

        if body.get("action") == "reset":
            result = people.reset_watch_default(pid, pid)
            action = "reset"
        else:
            result = people.set_watch_default(pid, body.get("codes"), pid)
            action = "set"
        if not result.get("ok"):
            return self._json(result, 400)

        # 审计记「默认表变成了哪一组」，不是只记点了一下：事后要能回答
        # 「谁把市长的默认关注改成了只看三项」。
        audit.user_event(
            pid, "workspace.watch_defaults", target=action,
            payload={"codes": result.get("codes"), "customized": result.get("customized")},
        )
        return self._json({"ok": True, "action": action, **result})

    def _watch_limits(self, body: dict) -> None:
        """设/清某个人的「关注指标警戒线」。

        为什么不用市领导那一档权限：这不是全市口径，是「我自己盯着这个数，
        掉到多少我要知道」。每个人给自己的关注画线，互不影响 —— 拿全市统一
        判定去约束个人提醒，等于把两件事混成一件。

        登录后身份由 session 钉住（`_person` 优先取 session），所以改不到别人那份；
        纯演示浏览按声称的身份放行并记审计，和 /api/workspace/watch 一个口径。
        """
        pid = self._person(body)
        code = str(body.get("code") or "").strip()
        if body.get("action") == "clear":
            result = wl.clear(pid, code or None)
            action = f"clear:{code}" if code else "clear:all"
        else:
            result = wl.set_line(pid, code, body.get("line"))
            action = f"set:{code}"
        if not result.get("ok"):
            return self._json(result, 400)
        # 记「谁的哪一项画到多少」，不是只记点了一下 —— 事后要能回答
        # 「这条线是谁设的、什么时候设的」。
        audit.user_event(
            pid, "workspace.watch_limit", target=action,
            payload={"code": code, "line": body.get("line")},
        )
        return self._json(result)

    def _read_scope(self) -> tuple[str | None, set[str] | None]:
        """读收窄用的 (pid, scope)。

        - 有有效 session：返回 (person_id, scope)。scope 是责任单位集合；
          市领导（is_citywide）返回 None = 全量，局长/分管领导返回 set(units)。
        - 没有 session：返回 (访客, 空集合)。空集合不是「全量」，是「一条都不
          匹配」—— 匿名读不到任何督办事项。方向必须是「默认最小」。
        """
        scope = self._session_scope()
        if scope is None:
            return people.VISITOR_ID, set()
        if scope.get("is_citywide"):
            return scope.get("person"), None
        units = set(scope.get("units") or ())
        return scope.get("person"), (units or None)

    def _directive_scope(self) -> dict[str, object]:
        """指示可见性的输入。

        有 session → 用 session 里的角色与分管单位（可信）；没有 → 访客：
        角色最窄、分管单位为空、非全市，指示一条都不可见。
        """
        scope = self._session_scope()
        if scope is not None:
            return scope
        return {
            "person": people.VISITOR_ID,
            "role": directory.ROLE_BUREAU,
            "units": (),
            "is_citywide": False,
        }

    def _serve_file(self, path: Path, content_type: str) -> None:
        """发一份静态文件。

        原来这里写的是 Cache-Control: no-store —— 首页近 1 MB，等于每次刷新都
        整份重传一遍，走公网小带宽入口时十几秒才出得来，中间断一次就是白屏。
        改成 no-cache + ETag：浏览器留着副本，但每次都回源核对，没变就 304
        （几百字节），改了就自动拿新的，既不卡也不给你看旧版本。
        """
        try:
            st = path.stat()
        except OSError:
            self.send_error(404)
            return
        etag = f'W/"{int(st.st_mtime)}-{st.st_size}"'
        if str(self.headers.get("If-None-Match") or "").strip() == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        body = path.read_bytes()
        self._send_body(
            body,
            content_type,
            200,
            cache="no-cache",
            etag=etag,
            gz_key=(str(path), float(int(st.st_mtime)), float(st.st_size)),
        )

    def _delete_ok(self, ok: bool, **extra) -> None:
        self._json({"ok": ok, **extra})

    def _parse_attachments(self, body: dict) -> None:
        """把上传的 Office 文件转成纯文本，交回前端走原有的材料通道。

        为什么在服务端做：xlsx / docx 都是 zip + XML，前端要写一遍解压和格式还原，
        服务端再写一遍 —— 两份实现迟早跑偏，而且是「一边读出 7.2%、另一边读出
        0.072」这种最难发现的跑偏。这里只留一份。

        返回的是**文本**，不是答案：前端拿到之后和读本地 txt 的结果走同一条路，
        额度截断、进 planner、材料对照都不用改。

        `extract_only`：只取文字、不入材料库。会议纪要补录用它 —— 那份文件的正主
        是会议记录（原文落在 meetings.json），不该在「材料助手」里再留一份同名材料，
        否则同一份纪要在两处各有一份、删了一处另一处还在。
        """
        raw = body.get("files")
        if not isinstance(raw, list):
            one = {"name": body.get("name"), "data": body.get("data")}
            raw = [one] if body.get("data") else []
        if not raw:
            return self._json({"ok": False, "error": "no_file"}, 400)
        if len(raw) > _MAX_ATT_FILES:
            return self._json(
                {"ok": False, "error": "too_many_files", "limit": _MAX_ATT_FILES}, 400
            )
        extract_only = bool(body.get("extract_only"))

        items: list[dict] = []
        for it in raw[:_MAX_ATT_FILES]:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "未命名").strip()[:120] or "未命名"
            b64 = it.get("data")
            if not isinstance(b64, str) or not b64.strip():
                items.append({"name": name, "ok": False, "error": "文件是空的"})
                continue
            # base64 比原始字节胖约 4/3，超长的不解码，省一次大内存分配
            if len(b64) > _MAX_UPLOAD_FILE * 4 // 3 + 4096:
                items.append({"name": name, "ok": False, "error": "文件超过 9MB"})
                continue
            try:
                blob = base64.b64decode(b64, validate=False)
            except (ValueError, TypeError):
                items.append(
                    {"name": name, "ok": False, "error": "base64 解不开，文件可能在传输中损坏"}
                )
                continue
            if len(blob) > _MAX_UPLOAD_FILE:
                items.append({"name": name, "ok": False, "error": "文件超过 9MB"})
                continue

            out = docparse.parse_book(blob, name, limit=_MAX_ATT_EACH)
            if not out.get("ok"):
                items.append(
                    {
                        "name": name,
                        "ok": False,
                        "error": out.get("error") or "解析失败",
                        "code": out.get("code") or "",
                    }
                )
                continue
            text = str(out["text"] or "")
            if extract_only:
                items.append(
                    {
                        "name": name,
                        "ok": True,
                        # 没有 id：这份正文没入库，调用方（会议纪要补录）自己负责
                        # 把它写到该去的地方，别指望这里还能按 id 找回来
                        "id": "",
                        "kind": out.get("kind") or "",
                        "text": text,
                        "chars": out["chars"],
                        "truncated": out["truncated"],
                        "pages": out.get("pages") or 0,
                        "note": out.get("note") or "",
                    }
                )
                continue
            saved = materials_mod.save(
                self._person(body), name, text, kind=str(out.get("kind") or ""),
                truncated=bool(out.get("truncated")),
            )
            items.append(
                {
                    "name": name,
                    "ok": True,
                    # 解析完就地入库：Office 文件离开原始字节就再也解析不出这份
                    # 正文了，解析是唯一能存住它的时刻。前端拿着这个 id 之后
                    # 每轮只发 id，不再把一万多字重复塞进请求体。
                    "id": saved.get("id") or "",
                    "kind": out.get("kind") or "",
                    "text": text,
                    "chars": out["chars"],
                    "truncated": out["truncated"],
                    "sheets": out.get("sheets") or [],
                    "rows": out.get("rows") or 0,
                    "paras": out.get("paras") or 0,
                    "tables": out.get("tables") or 0,
                    "pages": out.get("pages") or 0,
                    "note": out.get("note") or "",
                }
            )
        self._json({"ok": True, "items": items})

    def _materials_save(self, body: dict) -> None:
        """把纯文本材料存进材料库，返回 id。

        为什么要单独一个接口：txt / md / csv 是前端直接读的（要按 GBK 试解码，
        服务端拿不到原始字节的解码意图），读完如果要等「发送」时才上传，那
        用户删掉这份芯片、或者刷新页面，材料就没了 —— 上传那一刻入库，
        芯片上才有一个稳定的身份。
        """
        name = str(body.get("name") or "未命名").strip()[:120] or "未命名"
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return self._json({"ok": False, "error": "材料是空的"}, 400)
        if len(text) > _MAX_ATT_EACH:
            text = text[: _MAX_ATT_EACH]
        saved = materials_mod.save(
            self._person(body), name, text, kind=str(body.get("kind") or "")
        )
        if not saved.get("id"):
            return self._json({"ok": False, "error": "落盘失败"}, 500)
        self._json(
            {"ok": True, "id": saved["id"], "chars": saved.get("chars") or len(text)}
        )

    # ---------------- GET ----------------
    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path in ("/", "/index.html"):
            return self._serve_file(WEB / "index.html", "text/html; charset=utf-8")
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if self._locked_down(path):
            return self._json(
                {"ok": False, "error": "请先登录后再使用。", "need_login": True}, 401
            )

        try:
            if path == "/api/health":
                return self._json(
                    {
                        "ok": True,
                        "city": wb.CITY,
                        "metrics": wb.overview()["metric_count"],
                        "planner": llm.llm_info(),
                        "model_ready": modelcfg.available(),
                        "harness": harness_mod.status(),
                        "mock": True,
                    }
                )

            if path == "/api/plugins":
                return self._json({"ok": True, **harness_mod.status()})

            if path == "/api/overview":
                return self._json({"ok": True, **wb.overview()})

            if path == "/api/compass/rules":
                # 和 /api/overview 里的 compass_rules 同源（都是 workbench.compass_view），
                # 设置面板单独刷新时不会拿到另一份默认值。
                return self._json({"ok": True, **wb.compass_view()})

            if path == "/api/focus":
                # 民情焦点明细：罗盘卡只给标题和标签，弹窗要详情/工单/渠道/焦点词/走势。
                # 与 /api/overview 里的 focus 同源（都是 workbench.focus()），不会两处不一致。
                return self._json({"ok": True, **wb.focus()})

            if path == "/api/workspace":
                return self._json({"ok": True, **wb.workspace(self._person())})

            if path == "/api/workspace/watch-defaults":
                # 出厂默认关注：这一身份「新看的人先看到什么」。和 /api/workspace
                # 里 person.watch_default 同源（都走 people.watch_default_view）。
                pid = self._person()
                return self._json(
                    {
                        "ok": True,
                        "max_watch": people.MAX_WATCH,
                        "catalog": wb.metric_catalog(people.watch_of(pid)),
                        "person": people.find(pid) or {},
                        **people.watch_default_view(pid),
                    }
                )

            if path == "/api/workspace/watch-limits":
                # 关注指标的个人警戒线（按人按指标）。和罗盘阈值不是一回事：
                # 那套是全市统一判定，这套是「我自己的提醒」，所以不要求市领导。
                return self._json({"ok": True, **wl.view(self._person())})

            if path == "/api/people":
                # 带上 role：前端据此决定要不要显示「城市罗盘」。登录态以 session 里的
                # 角色为准，但演示浏览（未登录）也要能按身份收口，所以这里一并给出。
                return self._json(
                    {
                        "ok": True,
                        "people": [
                            {**p, "role": directory.role_of(str(p["id"]))}
                            for p in people.all_people()
                        ],
                        "current": people.resolve(self._person()),
                        "max_watch": people.MAX_WATCH,
                    }
                )

            if path == "/api/auth/whoami":
                return self._whoami()

            if path == "/api/experts":
                return self._json(
                    {
                        "ok": True,
                        "experts": expert_mod.all_experts(),
                        "max": expert_mod.MAX_PER_CALL,
                        "model_ready": expert_mod.llmclient.available(),
                        # 域内条数 + 库绑定：面板据此显示「这位参谋现在能读到什么」，
                        # 不用再靠「本域内无记录」这句话猜是库空还是域配错了。
                        "knowledge": _experts_payload(self._person()),
                        "bases": _bases_brief(),
                        "rule": "专家可以引用给定数值，也可以写算式推算（如 1024.8 - 882.6 = 142.2）；"
                        "出现清单外、或等式不成立的数字会被整段丢弃。"
                        "记录正文里的数字仍不许复述。",
                    }
                )

            # ---- 督办台账 ----
            # 读和写都在这一块：预警条上的每一条都能点开、能签收、能催办。
            # 风险等级不在这里算，全部来自 core/oversight 的 assess()。
            if path == "/api/oversight":
                q = parse_qs(urlparse(self.path).query)
                try:
                    window = max(0, min(30, int((q.get("window") or ["5"])[0])))
                except ValueError:
                    window = 5
                _pid, scope = self._read_scope()
                return self._json(
                    {
                        "ok": True,
                        "items": ov.list_items(
                            status=(q.get("status") or [""])[0] or None,
                            assignee=(q.get("assignee") or [""])[0] or None,
                            only_risk=(q.get("only_risk") or [""])[0] in ("1", "true", "yes"),
                            scope=scope,
                        ),
                        "stats": ov.stats(scope),
                        "scan": ov.scan(window, scope=scope),
                        "statuses": ov.STATUSES,
                        "today": ov.today().isoformat(),
                    }
                )

            parts = _parts(path, "/api/oversight/")
            if len(parts) == 1:
                sess = self._session_scope()
                _pid, scope = self._read_scope()
                # 三个参数各管一件事：scope 管看不看得见（主办 ∪ 协办），
                # auth_scope 管按钮画不画（签收/进展/办结只认主办）。
                one = ov.detail(parts[0], scope=scope, auth_scope=sess)
                if one is None:
                    return self._json({"ok": False, "error": "item_not_found", "item_id": parts[0]}, 404)
                # 补挂历史凭证的按钮该不该亮，由后端算 —— 规则要看角色 + 事项状态
                one["backfill"] = ({"allowed": False, "why": "未登录"} if sess is None
                                   else self._with_backfill(one, sess)["backfill"])
                return self._json({"ok": True, "item": one})
            # 佐证原件下载：/api/oversight/<事项>/evidence/<id>。返回的是字节流，
            # 不是 JSON —— 所以走 _send_file，不能落到下面的 _json 分支。
            if len(parts) == 3 and parts[1] == "evidence":
                return self._download_evidence(parts[0], parts[2])

            # ---- 指示（受令 → 拟办 → 分办 → 回执）----
            # 可见性在 directives._visible 里按身份收窄：非分管的令连标题都不会
            # 出现在列表里，而不是"能看列表、点开 403"。未登录时按演示全量 ——
            # 和台账、会议那几处读口的既有口径一致，不搞第二套规矩。
            if path == "/api/directive":
                return self._json(
                    {
                        "ok": True,
                        "items": directives_mod.list_all(self._directive_scope()),
                        "units": directives_mod.units(),
                        # 能接个人交办的人（现在只有市长秘书）。卡片上这一列
                        # 既能填单位也能填人，下拉里两种情况都要有。
                        "people": people.assignable(),
                    }
                )
            dparts = _parts(path, "/api/directive/")
            if len(dparts) == 1:
                one = directives_mod.summary(dparts[0], self._directive_scope())
                if one is None:
                    return self._json(
                        {"ok": False, "error": "directive_not_found", "id": dparts[0]}, 404
                    )
                return self._json({"ok": True, "directive": one})

            # ---- AI 日程 ----
            # 全部由已有时间派生（督办时限/状态、会议时间、披露日），这里不生成任何新事实。
            # 模型简报走单独的 POST：日程本身要先秒开，不能让模型拖住整个弹窗。
            if path == "/api/schedule":
                q = parse_qs(urlparse(self.path).query)
                try:
                    days = int((q.get("days") or [str(schedule_mod.WINDOW_DEFAULT)])[0])
                except ValueError:
                    days = schedule_mod.WINDOW_DEFAULT
                return self._json({"ok": True, **schedule_mod.build(self._person(), days)})

            # ---- 消息提醒 ----
            # 每次现算，不落盘：提醒是台账状态的投影，存一份就会有「面板说逾期、
            # 台账说已办结」这种对不上的画面。已读状态另存，只影响显示。
            if path == "/api/notify":
                # 配置表单只发给有权改的人。对没权限的人把地址输入框摆出来，
                # 等于让人填完一屏再被 403 打回 —— 不如直接说「要市领导」。
                view = notify_mod.build(self._person())
                scope = self._session_scope()
                can_cfg = bool(scope) and authz.can(scope, authz.NOTIFY_CONFIG)[0]
                view["channels"]["can_config"] = can_cfg
                view["channels"]["form"] = notify_mod.form_state() if can_cfg else None
                return self._json(view)

            # ---- 材料助手 ----
            # 材料是只读装配：数字带出处、事项带台账编号，服务端算好后前端只负责排版。
            # options 单独一个端点，是因为弹窗要先秒开配置项，不能让模型拖住。
            if path == "/api/briefdoc/options":
                return self._json(brief_mod.options(self._person()))

            # ---- 开文种：请示 / 通知 ----
            # 文种的可选项很少（两个文种、几类锚点），一次性给全比按文种分次取省事，
            # 也省掉「切文种要等一次网络」的停顿。
            if path == "/api/wenshu/options":
                return self._json(wenshu_mod.options())

            # ---- 知识库 ----
            # 只读检索：返回的是原文条目，不是模型生成的答案。
            # 不带 q 就是清单（`knowledge.browse`）：知识库页面先列目录再搜。
            # 两条路共用一个端点，因为对页面来说它们是同一个列表的两种填充方式，
            # 分成两个接口会让「搜完清空搜索框」变成一次额外的请求。
            if path == "/api/knowledge/crawl":
                # 采集是异步的：起进程就返回，前端轮询这条查进度
                st = govcrawl_mod.status()
                try:
                    st["auto"] = autocrawl_mod.status()
                except Exception:  # noqa: BLE001 —— 调度状态坏了不该连累采集状态
                    st["auto"] = {"enabled": False}
                return self._json(st)

            if path == "/api/knowledge":
                qs = parse_qs(urlparse(self.path).query)
                q = str((qs.get("q") or [""])[0]).strip()
                kind = str((qs.get("kind") or [""])[0]).strip()
                try:
                    limit = max(1, min(200, int((qs.get("limit") or ["6"])[0])))
                except ValueError:
                    limit = 6
                # 法条的层级/地域筛选。只认白名单里的值，乱传就当没筛 ——
                # 传错一个值就返回空库，用户会以为库里没有，而不是筛选值写错了。
                level = str((qs.get("level") or [""])[0]).strip()
                region = str((qs.get("region") or [""])[0]).strip()
                only_valid = str((qs.get("only_valid") or [""])[0]).strip().lower() in (
                    "1", "true", "yes", "on",
                )
                if level not in _KB_LAW_LEVELS:
                    level = ""
                if region not in _KB_LAW_REGIONS:
                    region = ""
                filters = {"level": level, "region": region, "only_valid": only_valid}
                person = people.meta(self._person())
                idx = knowledge_mod.index(person)
                counts: dict[str, int] = {}
                for e in idx:
                    counts[e["kind"]] = counts.get(e["kind"], 0) + 1
                # 法条是系统里的一套结构（不是上传文件），单独计数、单独一个 chip。
                # 计数单位是「部」不是「条」：清单里一部法规占一行，算 56 条会让
                # chip 上的数看着像有 56 份文件。
                law_books = law_mod.list_books()
                if law_books:
                    counts["lawbook"] = len(law_books)
                # 上传文档不受身份收窄（沿用资料库原有的读口径：演示态不收窄），
                # 所以单独数一遍，不从 idx 里推。按归类分别数：挂了「重点领域」的
                # 库不该再算进「上传文档」，否则 chip 上的数加起来比「全部」还多。
                doc_kinds = _kb_doc_kinds()
                for d in rag_mod.browse_documents():
                    dk = d.get("kb_kind") or "doc"
                    counts[dk] = counts.get(dk, 0) + 1
                kinds_meta = [{"id": k, "label": v} for k, v in doc_kinds.items()]
                is_doc_kind = kind in doc_kinds
                is_law = kind == "lawbook"
                if not q:
                    if is_law:
                        items = _kb_law_entries(level=level, region=region, only_valid=only_valid)
                    else:
                        items = [] if is_doc_kind else knowledge_mod.browse(person, kind or None)
                        if is_doc_kind or not kind:
                            items += _kb_doc_entries(kind=kind, only_valid=only_valid)
                        # 「全部」里也要出现法条，否则它只能靠 chip 才找得到，
                        # 等于默认视图里没有法规这一层。
                        if not kind:
                            items += _kb_law_entries(level=level, region=region, only_valid=only_valid)
                    return self._json(
                        {
                            "ok": True,
                            "query": "",
                            "kind": kind,
                            "total": len(items),
                            "index_size": len(idx),
                            "counts": counts,
                            "doc_kinds": kinds_meta,
                            "filters": filters,
                            "items": knowledge_mod.to_meta(items),
                            # 保留 hits 字段：老调用方（测试、脚本）读的是它。
                            # 清单不是检索结果，这里如实给空。
                            "hits": [],
                        }
                    )
                if is_law:
                    items = _kb_law_entries(q, limit, level, region, only_valid)
                else:
                    pool = [e for e in idx if e["kind"] == kind] if kind else idx
                    items = [] if is_doc_kind else knowledge_mod.search_in(pool, q, limit)
                    if is_doc_kind or not kind:
                        # 两路分数不同源：系统记录是「余弦 + 硬信号」（编号精确命中能
                        # 加到 1.0），上传文档是纯余弦。合并排序时系统记录天然靠前，
                        # 这是想要的次序 —— 台账/口径是现成的答案，文件是要读的原文。
                        items = items + _kb_doc_entries(q, limit, kind=kind, only_valid=only_valid)
                        items.sort(key=lambda e: float(e.get("score") or 0), reverse=True)
                    if not kind:
                        # 法条一路是 BM25，分值和上面两路不同源，但都在 0—2 之间，
                        # 混排后法规原文往往正是用户要的依据，排前面不冤。
                        # 限 3 条：法规命中常常是连续的几条（同章同主题），一次把
                        # 六格占满，台账和口径就挤没了 —— 那是「依据齐了、事没答」。
                        laws = _kb_law_entries(q, min(limit, 3), level, region, only_valid)
                        # 同一部法规会同时以「法条」和「全文」两种形态命中：法条说
                        # 「第五十九条写了什么」，全文句说「这份文件里有」。问的人
                        # 要的是前者，后者在六格里占位纯属重复。命中法条的那几部，
                        # 把它的全文条目去掉 —— 想读全文，法条条目上就有入口。
                        cited = {str((e.get("ref") or {}).get("doc_id") or "") for e in laws}
                        cited.discard("")
                        if cited:
                            items = [e for e in items if str(e.get("id") or "") not in cited]
                        items = items + laws
                        items.sort(key=lambda e: float(e.get("score") or 0), reverse=True)
                return self._json(
                    {
                        "ok": True,
                        "query": q,
                        "kind": kind,
                        "total": len(items),
                        "index_size": len(idx),
                        "counts": counts,
                        "doc_kinds": kinds_meta,
                        "filters": filters,
                        "items": knowledge_mod.to_meta(items),
                        "hits": knowledge_mod.to_meta(items),
                    }
                )

            # ---- 资料库（通用文档 RAG）----
            # 只读检索：返回的是上传文档里的原文片段，不是模型生成的答案。
            if path == "/api/rag":
                qs = parse_qs(urlparse(self.path).query)
                q = str((qs.get("q") or [""])[0]).strip()
                ids = [str(x).strip() for x in (qs.get("kb") or []) if str(x).strip()]
                try:
                    k = max(1, min(20, int((qs.get("k") or [str(rag_mod.DEFAULT_K)])[0])))
                except ValueError:
                    k = rag_mod.DEFAULT_K
                if not q:
                    return self._json({"ok": False, "error": "q_required"}, 400)
                if not ids:
                    ids = [b["id"] for b in rag_mod.list_bases()]
                hits = rag_mod.search(ids, q, k=k)
                return self._json(
                    {
                        "ok": True,
                        "query": q,
                        "total": len(hits),
                        "vector": rag_mod.embedding_available(),
                        "hits": hits,
                    }
                )

            if path == "/api/rag/bases":
                return self._json({"ok": True, "bases": rag_mod.list_bases(), "stats": rag_mod.stats()})

            if path == "/api/rag/bases/new":
                return self._json({"ok": True, "stats": rag_mod.stats()})

            parts = _parts(path, "/api/rag/bases/")
            if len(parts) == 1:
                base = rag_mod.get_base(parts[0])
                if base is None:
                    return self._json({"ok": False, "error": "base_not_found"}, 404)
                return self._json(
                    {
                        "ok": True,
                        "base": {
                            "id": base["id"],
                            "name": base["name"],
                            "description": base.get("description") or "",
                            "created_at": base.get("created_at"),
                        },
                        "documents": rag_mod.list_documents(base["id"]),
                    }
                )
            if len(parts) == 2 and parts[1] == "search":
                qs = parse_qs(urlparse(self.path).query)
                q = str((qs.get("q") or [""])[0]).strip()
                if not q:
                    return self._json({"ok": False, "error": "q_required"}, 400)
                hits = rag_mod.search([parts[0]], q)
                return self._json({"ok": True, "query": q, "total": len(hits), "hits": hits})

            # 阅读视图：?doc=<id>&q=<关键词>。不给 q 是整篇（章节 + 全文），
            # 给 q 再附上命中章节 —— 页面要展示的是"这份文件的这一节"，
            # 不是一个 800 字的切片。
            if len(parts) == 2 and parts[1] == "doc":
                qs = parse_qs(urlparse(self.path).query)
                doc_id = str((qs.get("doc") or [""])[0]).strip()
                if not doc_id:
                    return self._json({"ok": False, "error": "doc_required"}, 400)
                q = str((qs.get("q") or [""])[0]).strip()
                view = rag_mod.doc_view(parts[0], doc_id, q)
                if view is None:
                    return self._json({"ok": False, "error": "doc_not_found"}, 404)
                # 阅读视图也要能告诉人「这份解读有配套原文」。配对按文档 id 算，
                # 和清单用的是同一张表，不另写一套匹配规则。
                pair = _kb_pair_index().get(doc_id)
                if pair and isinstance(view.get("doc"), dict):
                    view["doc"]["pair"] = pair
                return self._json(view)

            # 页面图：?doc=<id>&p=<页码>，回 PNG。
            # 前端 <img src> 直接指过来，所以失败时只能回状态码 —— 图片位置没法
            # 塞一段 JSON 进去。真要给人看的提示放在 doc_view 的 pages 里。
            if len(parts) == 2 and parts[1] == "page":
                qs = parse_qs(urlparse(self.path).query)
                doc_id = str((qs.get("doc") or [""])[0]).strip()
                try:
                    pno = int(str((qs.get("p") or ["1"])[0]))
                except ValueError:
                    pno = 1
                if not doc_id:
                    return self._json({"ok": False, "error": "doc_required"}, 400)
                if pno < 1:
                    return self._json({"ok": False, "error": "page_out_of_range"}, 400)
                try:
                    png = rag_mod.page_image(parts[0], doc_id, pno)
                except IndexError:
                    return self._json({"ok": False, "error": "page_out_of_range"}, 404)
                except RuntimeError as exc:  # 没装 PDF 组件
                    return self._json({"ok": False, "error": str(exc)}, 503)
                if png is None:
                    return self._json({"ok": False, "error": "doc_not_found"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                # 页面图是原文件的纯函数，同一份文件同一页不会变，可以缓。
                # 但删了文档要能失效，所以只给几分钟而不是 immutable。
                self.send_header("Cache-Control", "private, max-age=300")
                self.end_headers()
                self.wfile.write(png)
                return

            if path.startswith("/api/metric/"):
                code = path.rsplit("/", 1)[-1].upper()
                detail = wb.metric_detail(code)
                if detail is None:
                    return self._json({"ok": False, "error": "unknown_metric", "code": code}, 404)
                return self._json({"ok": True, **detail})

            if path == "/api/ask/examples":
                return self._json({"ok": True, "items": EXAMPLES})

            # 断线续流：取某一轮已经产生、但客户端还没收到的事件。
            # 优先级：`?after=N` > 标准头 `Last-Event-ID: turn-N` > 从头给。
            # 支持标准头是因为浏览器 EventSource 重连时只发这个，不认自定义参数。
            turn_id = _tail(path, "/api/ask/turn/")
            if turn_id:
                qs = parse_qs(urlparse(self.path).query)
                after = str((qs.get("after") or [""])[0]).strip()
                if not after:
                    last_id = self.headers.get("Last-Event-ID") or ""
                    after = last_id.rsplit("-", 1)[-1] if "-" in last_id else ""
                try:
                    after_n = max(0, int(after or 0))
                except ValueError:
                    after_n = 0
                found = turn_events(turn_id, after_n, self._person())
                if found is None:
                    # 过期、或者不是自己的轮次 —— 两种情况回同一个错，别让人拿 id
                    # 挨个试就能探出「哪些轮次存在过」。前端按 404 收场即可。
                    return self._json(
                        {"ok": False, "error": "turn_not_found", "turn_id": turn_id}, 404
                    )
                return self._json({"ok": True, "turn_id": turn_id, **found})

            # ---- 模型配置 ----
            if path == "/api/models":
                providers = modelcfg.list_providers()
                resolved = modelcfg.resolved()
                return self._json(
                    {
                        "ok": True,
                        "providers": providers,
                        "resolved": resolved,
                        "active": modelcfg.active_ref(),
                        "ready": bool(resolved),
                    }
                )

            if path == "/api/models/resolved":
                # 选择器专用，不含任何 provider 内部信息
                return self._json({"ok": True, "items": modelcfg.resolved(), "active": modelcfg.active_ref()})

            # ---- 会话 ----
            if path == "/api/threads":
                qs = parse_qs(urlparse(self.path).query)
                q = str((qs.get("q") or [""])[0]).strip()
                # 只回当前身份的会话。以前不分身份，切到副市长看到的还是市长
                # 那一屏 —— 演示能糊过去，接权限就是事故。
                pid = self._person()
                return self._json(
                    {
                        "ok": True,
                        "query": q,
                        "owner": pid,
                        "items": chat.list_threads(q or None, owner=pid),
                        "stats": chat.stats(pid),
                    }
                )

            tid = _tail(path, "/api/threads/")
            if tid:
                thread = chat.get(tid, owner=self._person())
                if thread is None:
                    return self._json({"ok": False, "error": "thread_not_found"}, 404)
                # 回放时补「这张草稿卡已经建过会」——否则刷新后又变成可点按钮
                meetplan_mod.annotate(thread["id"], thread.get("messages") or [])
                # 本会话挂着的材料（元数据，不含正文）。前端靠它重建输入框上那一排
                # 芯片 —— 刷新之后芯片凭空消失，用户就以为材料白传了，然后重传一遍。
                mats = materials_mod.describe(
                    thread.get("material_ids") or [], owner=self._person()
                )
                return self._json(
                    {
                        "ok": True,
                        # 只回屏幕上该显示的那些：每条问句 + 它当前选中的那一版答案。
                        # 同一问的其它几版仍在库里（切回去就还在），但一起发过去的话，
                        # 界面要么把同一问画两遍，要么自己再实现一遍"选哪版"——
                        # 两份选择逻辑必然走偏。多于两版时消息上带 alts={n,i}。
                        "thread": {**thread, "messages": chat.visible(thread)},
                        "usage": chat.usage_total(thread),
                        "materials": mats,
                    }
                )

            # ---- 会议助手 ----
            if path == "/api/meetings":
                return self._json(
                    {
                        "ok": True,
                        "items": meetings.list_meetings(),
                        "stats": meetings.stats(),
                        "units": meeting_extract.known_units(),
                        "model_ready": modelcfg.available(),
                        # 只回「有没有配好、缺哪项」，凭证本身永不出现在响应里
                        "wemeet": wemeet_mod.public_config(),
                    }
                )

            # 腾讯会议 MCP 的工具清单（含 inputSchema）。界面据此渲染参数表单 ——
            # 工具名与参数不硬编码，服务端给什么就是什么。
            if path == "/api/wemeet/tools":
                res = wemeet_mod.probe()
                if res.get("ok"):
                    return self._json(res)
                if res.get("error") == "not_configured":
                    return self._json({**res, "error": "wemeet_not_configured"}, 503)
                return self._json(res, 502)

            parts = _parts(path, "/api/meetings/")
            if len(parts) == 2 and parts[1] == "notice":
                one = meetings.get(parts[0])
                if one is None:
                    return self._json({"ok": False, "error": "meeting_not_found"}, 404)
                # 只读：纯拼装，不落盘、不改数据。导出才走 POST。
                return self._json({"ok": True, "notice": meeting_notice.build(one)})

            if len(parts) == 1:
                one = meetings.get(parts[0])
                if one is None:
                    return self._json({"ok": False, "error": "meeting_not_found"}, 404)
                return self._json({
                    "ok": True,
                    "meeting": one,
                    # 发过的通知与回执。正文是发出时的快照，不和会议当前值联动。
                    "notices": meetings.notices_for_meeting(parts[0]),
                    "units": meeting_extract.known_units(),
                    "wemeet": wemeet_mod.public_config(),
                })

            self.send_error(404)
        except Exception as exc:  # noqa: BLE001 统一兜住，别让异常变成空响应
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    # ---------------- POST ----------------
    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if self._locked_down(path):
            return self._json(
                {"ok": False, "error": "请先登录后再使用。", "need_login": True}, 401
            )
        # 上传是 base64 包在 JSON 里的，9MB 的文件会变成 12MB 请求体 —— 按普通
        # JSON 的 4MB 卡会把「单文件不超过 9MB」这句承诺自己吃掉：3MB 以上的
        # 文件一律 413，而界面还写着 9MB。
        is_upload = path == "/api/attachments/parse" or (
            path.startswith("/api/rag/bases/") and path.endswith("/upload")
        ) or (
            path.startswith("/api/oversight/") and path.endswith("/evidence")
        ) or (
            # 补挂历史凭证可以直接带文件（已办结的事项没有「先上传」这一步）
            path.startswith("/api/oversight/") and path.endswith("/backfill")
        )
        limit = _MAX_UPLOAD_BODY if is_upload else _MAX_JSON_BODY
        try:
            body = self._body(limit)
        except _TooBig as exc:
            return self._json(
                {"ok": False, "error": "body_too_large", "limit": exc.limit}, 413
            )

        # 闸门在路由之前：先判「这类接口你能不能碰」，再进具体 handler 判
        # 「这一条你能不能动」。顺序不能反 —— 反了就是先干活再拦人。
        denied = self._gate_write("POST")
        if denied is not None:
            return self._json(denied, 403)

        try:
            if path == "/api/auth/login":
                return self._login(body)

            if path == "/api/auth/logout":
                return self._logout()

            if path == "/api/attachments/parse":
                return self._parse_attachments(body)

            if path == "/api/materials":
                return self._materials_save(body)

            if path == "/api/ask":
                return self._ask(body)

            if path == "/api/ask/stream":
                return self._ask_stream(body)

            # 提问整理：只把输入框里那句话改写得更像指标问法，不发出去。
            if path == "/api/ask/polish":
                return self._ask_polish(body)

            # 腾讯会议自检：握手 + 列工具，不建会、不改任何东西
            if path == "/api/wemeet/test":
                return self._wemeet_test()

            # 调一个 MCP 工具。只回结果，落库走 /api/meetings/<id>/wemeet
            if path == "/api/wemeet/call":
                return self._wemeet_call(body)

            # 预设动作：一键建会 / 一键取纪要（参数拼装在服务端）
            if path == "/api/wemeet/preset":
                return self._wemeet_preset(body)

            # 停止一轮。只登记标记，真正的停发生在 ask 的下一个步骤边界；
            # 返回 ok 只代表"收到了"，不代表"已经停了"——界面不该等这个结果。
            if path == "/api/ask/cancel":
                turn_id = str(body.get("turn_id") or "").strip()
                if not turn_id:
                    return self._json({"ok": False, "error": "turn_id_required"}, 400)
                # 只允许停自己的轮次。turn_id 随机且短命，但「能停别人的」这件事
                # 没有任何正当代价 —— 别处都在按身份隔离，这里留个口子没道理。
                seen = turn_events(turn_id, 0, self._person(body))
                if seen is None:
                    return self._json({"ok": False, "error": "turn_not_found"}, 404)
                request_cancel(turn_id)
                return self._json({"ok": True})

            # 直接调一个只读工具。给脚本/调试/前端按钮用。
            # 只放行 toolhost.READONLY_TOOLS 里登记过的工具：写操作必须走各自的
            # 写口（WRITE_POLICY + 状态机守卫），这里给的是「查」，不是「办」。
            if path == "/api/plugins/call":
                name = str(body.get("tool") or "").strip()
                args = body.get("args")
                if not name:
                    return self._json({"ok": False, "error": "tool_required"}, 400)
                if args is None:
                    args = {}
                if not isinstance(args, dict) or len(args) > 8:
                    return self._json({"ok": False, "error": "bad_args"}, 400)
                import toolhost as toolhost_mod  # noqa: PLC0415

                person = self._person()
                actor = str(person or "")
                res = toolhost_mod.call_sync(name, actor=actor, **args)
                return self._json(res, 200 if res.get("ok") else 400)

            if path == "/api/plugins/toggle":
                plugin_id = str(body.get("id") or "").strip()
                enabled = bool(body.get("enabled"))
                if not plugin_id:
                    return self._json({"ok": False, "error": "id_required"}, 400)
                # 只允许切换「已经识别到的」插件，避免把任意字符串写进状态文件
                known = {p["id"] for p in harness_mod.list_plugins()}
                if plugin_id not in known:
                    return self._json({"ok": False, "error": "plugin_not_found"}, 404)
                # 底线只读工具所在的插件不可停用。这里拦的是绕过前端直接 POST 的路。
                try:
                    harness_mod.set_enabled(plugin_id, enabled)
                except harness_mod.BaselineLocked:
                    return self._json(
                        {
                            "ok": False,
                            "error": "baseline_locked",
                            "message": "该插件提供底线只读工具，不允许停用",
                        },
                        403,
                    )
                return self._json({"ok": True, "id": plugin_id, "enabled": enabled})

            # 专家名单整体替换（增/删/改一体）。前端把编辑后的完整名单 POST 回来，
            # 后端校验字段后整体落盘。id 留空 = 新增（这里给个兜底 id），
            # 名单里缺了谁 = 删除。
            if path == "/api/experts":
                items = body.get("experts")
                if not isinstance(items, list):
                    return self._json({"ok": False, "error": "experts_required"}, 400)
                if len(items) > 20:
                    return self._json({"ok": False, "error": "too_many"}, 400)
                # 这个接口是「整体替换」语义：前端要把完整名单提交回来。所以结构不对
                # 必须当场拒，不能让它一路走到落盘 —— 元素不是对象（比如传了
                # `["economy"]`）会被 save_experts 静默跳过，最后把**空名单**写下去，
                # 七位参谋的域配置一起被移进 _removed/，界面只表现为「参谋读不到东西」。
                bad = [
                    i + 1
                    for i, e in enumerate(items)
                    if not isinstance(e, dict) or not str(e.get("id") or "").strip()
                ]
                if bad:
                    return self._json(
                        {
                            "ok": False,
                            "error": f"experts 第 {bad[0]} 项缺少 id；名单须整体提交（对象数组，每项带 id）",
                            "bad_index": bad,
                        },
                        400,
                    )
                # 空数组等于清空全部参谋，属于危险操作：要清就显式说一声。
                if not items and not (body.get("clear") is True or body.get("confirm_empty") is True):
                    return self._json(
                        {
                            "ok": False,
                            "error": "empty_experts",
                            "detail": "提交空名单会清空全部参谋配置；确需清空请带 clear=true",
                        },
                        400,
                    )
                # 指标代码写错（少一个字母、写成指标名）要当场拒，不能静默存进去：
                # 存进去之后这位参谋域内永远少一份口径，界面上只是「没读到」。
                unknown: set[str] = set()
                for e in items:
                    dom = e.get("domain") if isinstance(e, dict) else None
                    if not isinstance(dom, dict):
                        continue
                    codes = dom.get("codes") if isinstance(dom.get("codes"), list) else []
                    for c in codes:
                        if str(c).strip() and str(c).strip() not in md.METRICS:
                            unknown.add(str(c).strip())
                if unknown:
                    return self._json(
                        {
                            "ok": False,
                            "error": "未知指标代码：" + "、".join(sorted(unknown)),
                            "unknown_codes": sorted(unknown),
                        },
                        400,
                    )
                try:
                    saved = expert_mod.save_experts(items)
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
                return self._json(
                    {
                        "ok": True,
                        "experts": saved,
                        # 保存后立刻把新映射的条数带回去，面板不用再拉一次
                        "knowledge": _experts_payload(self._person()),
                        "bases": _bases_brief(),
                    }
                )

            if path == "/api/models":
                provider = modelcfg.upsert_provider(body)
                return self._json(
                    {
                        "ok": True,
                        "provider": next((p for p in modelcfg.list_providers() if p["id"] == provider.get("id")), None),
                        "resolved": modelcfg.resolved(),
                        "active": modelcfg.active_ref(),
                    }
                )

            if path == "/api/models/test":
                return self._json(modelcfg.probe(body))

            if path == "/api/models/fetch":
                return self._json(modelcfg.fetch_models(body))

            if path == "/api/active-model":
                ref = str(body.get("ref") or "").strip()
                if not ref:
                    return self._json({"ok": False, "error": "ref_required"}, 400)
                modelcfg.set_active(ref)
                return self._json({"ok": True, "active": modelcfg.active_ref()})

            # ---- 政策文件采集：知识库里那个「采集更新」按钮 ----
            # 起子进程就返回，不等抓完（一次两三分钟，等在这里会把整个服务卡住）。
            # 已在跑时不会起第二个：两站打的是同一批网址，并行只会更快被 WAF 拦。
            if path == "/api/knowledge/crawl":
                scope = self._session_scope()
                who = str((scope or {}).get("person") or self._person() or "")
                raw_due = body.get("due")
                try:
                    due_hours = max(0.0, float(raw_due)) if raw_due not in (None, "") else 0.0
                except (TypeError, ValueError):
                    due_hours = 0.0
                got = govcrawl_mod.start_all(due_hours=due_hours, who=who, limit=20)
                if got.get("started"):
                    audit.user_event(who or "anonymous", "knowledge.crawl", "gov_crawl+policy",
                                     {"due_hours": due_hours})
                    return self._json({
                        **got,
                        **govcrawl_mod.status(),
                        "auto": autocrawl_mod.status(),
                    })
                return self._json(got)

            # ---- 资料库（通用文档 RAG）----
            if path == "/api/rag/bases":
                name = str(body.get("name") or "").strip()
                if not name:
                    return self._json({"ok": False, "error": "name_required"}, 400)
                base = rag_mod.create_base(name, body.get("description") or "")
                return self._json({"ok": True, "base": base, "bases": rag_mod.list_bases()})

            parts = _parts(path, "/api/rag/bases/")
            if len(parts) == 2 and parts[1] == "upload":
                base = rag_mod.get_base(parts[0])
                if base is None:
                    return self._json({"ok": False, "error": "base_not_found"}, 404)
                name = str(body.get("name") or "未命名").strip()[:120] or "未命名"
                b64 = body.get("data")
                if not isinstance(b64, str) or not b64.strip():
                    return self._json({"ok": False, "error": "文件是空的"}, 400)
                if len(b64) > rag_mod.MAX_DOC_BYTES * 4 // 3 + 4096:
                    return self._json({"ok": False, "error": "文件超过 9MB"}, 400)
                try:
                    blob = base64.b64decode(b64, validate=False)
                except (ValueError, TypeError):
                    return self._json({"ok": False, "error": "base64 解不开，文件可能在传输中损坏"}, 400)
                if len(blob) > rag_mod.MAX_DOC_BYTES:
                    return self._json({"ok": False, "error": "文件超过 9MB"}, 400)
                try:
                    doc = rag_mod.upload_document(
                        parts[0], name, blob,
                        content_type=str(body.get("content_type") or ""),
                        doc_no=str(body.get("doc_no") or ""),
                        effective_from=str(body.get("effective_from") or ""),
                        effective_to=str(body.get("effective_to") or ""),
                        superseded_by=str(body.get("superseded_by") or ""),
                    )
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
                except LookupError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 404)
                return self._json({"ok": True, "doc": doc, "documents": rag_mod.list_documents(parts[0])})

            # ---- 资料库：政策时效 ----
            # 「这份文件还算不算数」不能靠上传那一刻定死：废止是后来才知道的。
            # 所以单开一个口子，随时能改，改完检索与依据立刻跟着变。
            if len(parts) == 3 and parts[1] == "doc" and parts[2] == "validity":
                if rag_mod.get_base(parts[0]) is None:
                    return self._json({"ok": False, "error": "base_not_found"}, 404)
                doc_id = str(body.get("doc") or "")
                if not doc_id:
                    return self._json({"ok": False, "error": "doc_required"}, 400)
                try:
                    doc = rag_mod.set_validity(
                        parts[0], doc_id,
                        effective_from=body.get("effective_from"),
                        effective_to=body.get("effective_to"),
                        superseded_by=body.get("superseded_by"),
                        doc_no=body.get("doc_no"),
                    )
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
                if doc is None:
                    return self._json({"ok": False, "error": "doc_not_found"}, 404)
                return self._json(
                    {"ok": True, "doc": doc, "validity": rag_mod.validity(doc)}
                )

            # ---- 会话 ----
            if path == "/api/threads":
                thread = chat.create(
                    title=body.get("title"),
                    model_ref=body.get("model_ref") or modelcfg.active_ref(),
                    # 归属必须在这里就给：漏了的话新会话 owner=""，谁都读不到，
                    # 建完立刻 404 —— 比不隔离更让人摸不着头脑
                    owner=self._person(body),
                )
                return self._json({"ok": True, "thread": thread})

            # ---- 会话：换一版答案 ----
            # 同一问可以留几版（重答 / 重试都往后加一版），这里切换显示哪一版。
            # 只换"用哪一版"，一条消息都不删 —— 用户看过的那版随时能切回来，
            # 这是他敢去点「换一版」的前提。只允许最后一轮（core/chat.pick_answer）。
            parts = _parts(path, "/api/threads/")
            if len(parts) == 2 and parts[1] == "pick":
                got = chat.pick_answer(
                    parts[0], str(body.get("message_id") or ""), owner=self._person(body)
                )
                if not got:
                    # 中间轮不给换（换了之后后面几轮就是照着另一版说的，整段历史
                    # 自相矛盾），不是答案、不是这个人的会话，一律到这里。
                    return self._json({"ok": False, "error": "answer_not_switchable"}, 404)
                return self._json({"ok": True, **got})

            # ---- 城市罗盘：阈值规则（基准 / 关注线 / 预警线） ----
            # 权限与校验都在 _compass_rules 里，这里只做分发。
            if path == "/api/compass/rules":
                return self._compass_rules(body)

            # ---- 个人工作台：出厂默认关注（每个身份默认看哪几项） ----
            if path == "/api/workspace/watch-defaults":
                return self._watch_defaults(body)

            # ---- 个人工作台：关注指标的警戒线（按人按指标） ----
            if path == "/api/workspace/watch-limits":
                return self._watch_limits(body)

            # ---- 个人工作台：关注列表整份替换 ----
            # 校验全在 core/people.set_watch 里，这里只把中文原因映射成 400。
            if path == "/api/workspace/watch":
                result = people.set_watch(self._person(body), body.get("codes"))
                if not result.get("ok"):
                    return self._json(result, 400)
                return self._json({"ok": True, **result, "person_meta": people.meta(result["person"])})

            # ---- 个人工作台：手动跟进清单整份替换 ----
            # 和关注列表一样的形状：前端手里有完整清单，整份写是幂等的。
            if path == "/api/workspace/follow":
                result = people.set_follow(self._person(body), body.get("ids"))
                if not result.get("ok"):
                    return self._json(result, 400)
                return self._json({"ok": True, **result, "person_meta": people.meta(result["person"])})

            # ---- 个人工作台：收藏 / 取消收藏一条回答 ----
            # 只收 (thread_id, message_id)，正文由 core/saved.py 回 chats 取 ——
            # 信前端传来的正文，收藏夹就能塞进任何一句话，那就不是"依据"了。
            if path == "/api/saved":
                action = str(body.get("action") or "add").strip()
                if action == "remove":
                    result = saved_mod.remove(self._person(body), body.get("message_id"))
                else:
                    result = saved_mod.add(self._person(body), body.get("thread_id"), body.get("message_id"))
                if not result.get("ok"):
                    return self._json(result, 400)
                return self._json({"ok": True, **result})

            # ---- 个人工作台：板块顺序与显隐 ----
            if path == "/api/workspace/layout":
                result = people.set_layout(self._person(body), body.get("blocks"))
                if not result.get("ok"):
                    return self._json(result, 400)
                return self._json({"ok": True, **result, "person_meta": people.meta(result["person"])})

            # ---- 个人工作台：把提醒标为已读 ----
            # 不传 keys 就是"当前这几条全读了"。已读只是显示状态，不改任何数据口径，
            # 所以这里不做权限判断（本来也没有权限）。
            if path == "/api/workspace/feed-seen":
                pid = self._person(body)
                posted = body.get("keys")
                if not isinstance(posted, list) or not posted:
                    posted = [f["key"] for f in wb.workspace(pid)["feed"]]
                result = people.mark_seen(pid, posted)
                if not result.get("ok"):
                    return self._json(result, 400)
                ws = wb.workspace(pid)
                return self._json({"ok": True, **result, "unread": ws["unread"], "feed": ws["feed"]})

            # ---- 消息提醒：标已读 ----
            # 和工作台的 feed-seen 分开存：那边是「关注动态」，这边是「待办提醒」，
            # 混在一个列表里，标了这边那边也变已读，人会对不上自己到底看过什么。
            if path == "/api/notify/read":
                pid = self._person(body)
                result = notify_mod.mark_read(pid, body.get("ids"), all_=body.get("all") is True)
                if not result.get("ok"):
                    return self._json(result, 400)
                view = notify_mod.build(pid)
                return self._json({"ok": True, **result, "unread": view["unread"], "total": view["total"]})

            # ---- 消息提醒：现在执行一次巡检 ----
            # 走全部闸门（静默时段、重复批次、日限额）。这里不提供 force：
            # 页面没有登录态，一个能强制群发的按钮等于把责任单位的群交给任何人。
            if path == "/api/notify/dispatch":
                return self._json(notify_mod.dispatch())

            # ---- 消息提醒：通道连通性测试 ----
            # 发一条固定文案，不掺业务内容。配好通道后先点这个，别拿真提醒试错。
            if path == "/api/notify/test":
                return self._json(notify_mod.test_channel(str(body.get("channel") or "webhook")))

            # ---- 消息提醒：外发通道配置 ----
            # 写完立即生效（config() 每次现读文件），不用重启。校验在这里返回 400：
            # 前端 handleWriteDeny 认 error 字段，能直接把哪一项填错说出来。
            if path == "/api/notify/config":
                result = notify_mod.save_config(body)
                return self._json(result, 200 if result.get("ok") else 400)

            # ---- 督办台账 ----
            if path == "/api/oversight":
                # 建档（交办）是写操作，必须登录 + 有权限。资源单位取 assignee ∪ co_assignees。
                co = [str(x) for x in (body.get("co_assignees") or []) if str(x).strip()]
                assignee = str(body.get("assignee") or "").strip()
                scope, allowed, why = self._require(
                    authz.OVERSIGHT_CREATE, {"units": tuple([assignee] + co)}
                )
                if not allowed:
                    audit.user_event(
                        scope.get("person") if scope else None, "access.denied",
                        target="oversight.create", payload={"reason": why},
                    )
                    return self._json({"ok": False, "error": why}, 403)
                res = ov.create_item(
                    title=str(body.get("title") or ""),
                    assignee=assignee,
                    deadline=str(body.get("deadline") or ""),
                    standard=str(body.get("standard") or ""),
                    source=str(body.get("source") or "市政府办交办"),
                    source_ref=str(body.get("source_ref") or ""),
                    co_assignees=co,
                    priority=str(body.get("priority") or "一般"),
                    # actor 由登录身份定，不再信前端字符串
                    actor=scope["person"],
                )
                audit.user_event(scope["person"], "oversight.create",
                                 target=res.get("item_id"), payload={"ok": res.get("ok")})
                return self._json(res, 200 if res.get("ok") else 400)

            if path == "/api/oversight/urge":
                return self._urge(body)

            # ---- 对话层生成的待确认动作 ----
            if path == "/api/proposal/confirm":
                return self._confirm_proposal(body)
            if path == "/api/proposal/cancel":
                return self._cancel_proposal(body)

            # ---- 指示下发：一条令 + N 条督办事项，要么全成要么全不写 ----
            if path == "/api/directive":
                return self._issue_directive(body)

            # ---- 个人交办：标记已办 / 撤销 ----
            if path == "/api/assignment/done":
                return self._complete_assignment(body)

            # ---- AI 日程：今日简报 ----
            # 模型只写一句重点和几条理由；事项、时间全部由服务端重算，前端传什么都不作数。
            if path == "/api/schedule/brief":
                try:
                    days = int(body.get("days") or schedule_mod.WINDOW_DEFAULT)
                except (TypeError, ValueError):
                    days = schedule_mod.WINDOW_DEFAULT
                return self._json(
                    schedule_mod.brief(self._person(body), days, use_model=body.get("use_model") is not False)
                )

            # ---- 材料助手：装配 ----
            # 骨架、章节、期次、指标都由请求指定，但每处数字仍由服务端重新查一遍，
            # 前端传进来的只有「选什么」，传不进「写什么」。
            if path == "/api/briefdoc":
                return self._json(
                    brief_mod.compose(
                        self._person(body),
                        kind=str(body.get("kind") or "report"),
                        period=(str(body["period"]) if body.get("period") else None),
                        sections=body.get("sections"),
                        codes=body.get("codes"),
                        meeting_id=(str(body["meeting_id"]) if body.get("meeting_id") else None),
                        use_model=body.get("use_model") is not False,
                    )
                )

            parts = _parts(path, "/api/oversight/")
            if len(parts) == 2 and parts[1] == "action":
                return self._advance(parts[0], body)
            if len(parts) == 2 and parts[1] == "evidence":
                return self._upload_evidence(parts[0], body)
            if len(parts) == 2 and parts[1] == "backfill":
                return self._backfill_evidence(parts[0], body)

            # ---- 材料助手：出 .docx ----
            # 两个出口（Markdown / Word）共用同一次 compose()。如果各自查一遍数，
            # 迟早出现「纸面 8.9、Word 里 8.5」——这类不一致比排版难看严重得多。
            # 这里只做排版，不取数、不校验事实。
            if path == "/api/briefdoc/docx":
                if isinstance(body.get("meta"), dict) and isinstance(body.get("blocks"), list):
                    # 纸面回灌：前端把刚刚「服务端算出来的」那份 meta/blocks 原样送回来排版。
                    # 为什么允许：材料是投影，导出的 Word 必须和屏幕上一字不差；重新调一次
                    # 模型会让「下一步」那段换一种说法，用户看到的就是「文件跟纸面不一样」。
                    # 这里不产生任何事实，只把这些字段排进 docx，所以不存在「前端改数」的风险。
                    # 红头通报也走这条：版头四件在 meta.paper 里，由人填、系统不编。
                    try:
                        data = brief_mod.to_docx(body["meta"], body["blocks"])
                    except (KeyError, TypeError, AttributeError, ValueError):
                        return self._json({"ok": False, "error": "blocks 结构不对，无法排版"}, 400)
                    name = brief_mod.docx_filename(body["meta"])
                else:
                    res = brief_mod.compose(
                        self._person(body),
                        kind=str(body.get("kind") or "report"),
                        period=(str(body["period"]) if body.get("period") else None),
                        sections=body.get("sections"),
                        codes=body.get("codes"),
                        meeting_id=(str(body["meeting_id"]) if body.get("meeting_id") else None),
                        use_model=body.get("use_model") is not False,
                    )
                    if not res.get("ok"):
                        return self._json(res, 400)
                    data = brief_mod.to_docx(res["meta"], res["blocks"])
                    name = brief_mod.docx_filename(res["meta"])
                return self._json({
                    "ok": True,
                    "filename": name,
                    "bytes": len(data),
                    "docx": docx_mod.to_base64(data),
                })

            # ---- 材料助手：审校 ----
            # 审的是「当前纸面」，所以收的是前端手上的 meta/blocks，而不是重新 compose：
            # 重新装配会得到另一份材料，审出来的问题跟用户看着的那一份对不上。
            # 只读：不写任何存储，也不改请求里的内容。
            if path == "/api/briefdoc/review":
                meta = body.get("meta")
                blocks = body.get("blocks")
                if not isinstance(meta, dict) or not isinstance(blocks, list):
                    return self._json({"ok": False, "error": "审校要传 meta 和 blocks"}, 400)
                try:
                    res = proofread_mod.review(meta, blocks)
                except (KeyError, TypeError, AttributeError, ValueError) as exc:
                    return self._json({"ok": False, "error": f"材料结构不对，无法审校（{type(exc).__name__}）"}, 400)
                if not res.get("ok"):
                    return self._json(res, 400)
                return self._json(res)

            # ---- 开文种：装配 ----
            # 前端只交「要素」和「勾了哪几个编号」。事实句由服务端按编号重新取一遍，
            # 所以前端传不进一段自己编的话——这是文种稿唯一要紧的防线。
            if path == "/api/wenshu":
                fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
                return self._json(
                    wenshu_mod.build(
                        str(body.get("kind") or "qingshi"),
                        fields,
                        use_model=body.get("use_model") is not False,
                    )
                )

            # ---- 开文种：出 .docx ----
            # 和材料出口同一个立场：把刚排好的那份 doc 原样回灌，
            # 不重新装配。重新装配会让文件里的措辞和屏幕上的对不上，
            # 而这份稿子是要打印出来送签的。
            if path == "/api/wenshu/docx":
                meta = body.get("meta")
                doc = body.get("doc")
                if not isinstance(meta, dict) or not isinstance(doc, dict):
                    return self._json({"ok": False, "error": "导出要传 meta 和 doc"}, 400)
                try:
                    data = wenshu_mod.to_docx(meta, doc)
                except (KeyError, TypeError, AttributeError, ValueError):
                    return self._json({"ok": False, "error": "doc 结构不对，无法排版"}, 400)
                return self._json({
                    "ok": True,
                    "filename": wenshu_mod.filename(meta),
                    "bytes": len(data),
                    "docx": docx_mod.to_base64(data),
                })

            # ---- 开文种：体例检查 ----
            # 审的是屏幕上这一份。和材料审校一样只读，不改请求里的内容。
            if path == "/api/wenshu/review":
                meta = body.get("meta")
                doc = body.get("doc")
                if not isinstance(meta, dict) or not isinstance(doc, dict):
                    return self._json({"ok": False, "error": "体例检查要传 meta 和 doc"}, 400)
                try:
                    res = wenshu_mod.review(meta, doc)
                except (KeyError, TypeError, AttributeError, ValueError) as exc:
                    return self._json({"ok": False, "error": f"文稿结构不对，无法检查（{type(exc).__name__}）"}, 400)
                return self._json(res)

            # ---- 对话里约会议：确认草稿才落库 ----
            # 单独一个写口，不并进 POST /api/meetings：那条是「粘纪要建记录」，
            # 正文必填；这条是「确认草稿建待召开的会」，正文必须为空。
            # 两个语义塞一个入口，将来谁看一眼都分不清哪个字段对哪种会有效。
            if path == "/api/meetplan":
                # 对话里约会议是写操作，需登录 + 领导权限。
                scope, allowed, why = self._require(authz.MEETING_COMMIT)
                if not allowed:
                    audit.user_event(scope.get("person") if scope else None, "access.denied",
                                     target="meeting.commit", payload={"reason": why})
                    return self._json({"ok": False, "error": why}, 403)
                draft = body.get("draft") or {}
                if not isinstance(draft, dict):
                    return self._json({"ok": False, "error": "draft 必须是对象"}, 400)
                # 这里**不做「回原消息里补 topics」的兜底**。想过，也写过，最后删了：
                # 唯一的数据源是旧卡片落进会话历史的那一份，而那份的议题是旧切分
                # 逻辑的产物（「工业支撑与投资拖累」被按「与」切成「工业托」「固投拖
                # 的判断」）。把它们补进会议，等于系统自己把读不通的句子写进通知
                # 正文，还绕过了人看一眼的机会 —— 比「这场会暂时没有议题」更糟。
                # 现在的卡片自己会提交 topics（见 index.html 的 commitMeet）。
                res = meetplan_mod.commit(
                    draft,
                    thread_id=str(body.get("thread_id") or ""),
                    message_id=str(body.get("message_id") or ""),
                    # 谁约的记成身份职务（「市长」），不是 internal id：
                    # 这条要显示在会议详情里给人看，myor/mayor 那种值没用
                    actor=str(body.get("actor") or people.meta(scope["person"]).get("post") or ""),
                )
                audit.user_event(scope["person"], "meeting.commit",
                                 target=(res.get("meeting") or {}).get("id") if res.get("ok") else None,
                                 payload={"ok": res.get("ok")})
                if not res.get("ok"):
                    return self._json(res, 400)
                res["meeting"] = meetings.brief(res["meeting"])
                res["items"] = meetings.list_meetings()
                return self._json(res, 200)

            if path == "/api/meetings" or path.startswith("/api/meetings/"):
                return self._post_meeting(path, body)

            self.send_error(404)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    def _post_meeting(self, path: str, body: dict) -> None:
        # ---- 会议助手 ----
        if path == "/api/meetings":
            # 建会议（粘纪要）是写操作，需登录 + 领导权限。
            scope, allowed, why = self._require(authz.MEETING_COMMIT)
            if not allowed:
                audit.user_event(scope.get("person") if scope else None, "access.denied",
                                 target="meeting.create", payload={"reason": why})
                return self._json({"ok": False, "error": why}, 403)
            meeting = meetings.create(
                title=str(body.get("title") or ""),
                text=str(body.get("text") or ""),
                held_at=str(body.get("held_at") or ""),
                host=str(body.get("host") or ""),
                attendees=body.get("attendees") or [],
                source=str(body.get("source") or "manual"),
            )
            audit.user_event(scope["person"], "meeting.create",
                             target=meeting.get("id"), payload={"ok": True})
            return self._json({"ok": True, "meeting": meetings.brief(meeting)})

        parts = _parts(path, "/api/meetings/")
        if len(parts) == 3 and parts[1] == "notice" and parts[2] == "send":
            scope, allowed, why = self._require(authz.MEETING_NOTICE)
            if not allowed:
                audit.user_event(scope.get("person") if scope else None, "access.denied",
                                 target="meeting.notice_send", payload={"reason": why})
                return self._json({"ok": False, "error": why}, 403)
            one = meetings.get(parts[0])
            if one is None:
                return self._json({"ok": False, "error": "meeting_not_found"}, 404)
            issuer = str(body.get("issuer") or "").strip() or meeting_notice.DEFAULT_ISSUER
            built = meeting_notice.build(one, issuer=issuer)
            # 正文以页面上改过的那版为准。没带这个键（脚本调用）才用系统原稿；
            # 带了但是空的，就是人把正文删干净了，不能悄悄换回原稿替他发出去。
            raw = body.get("text")
            if raw is None and "text" not in body:
                text = built["text"]
            elif isinstance(raw, str):
                text = raw
            else:
                return self._json({"ok": False, "error": "通知正文必须是文本。"}, 400)
            sender = people.meta(scope["person"])
            res = meetings.send_notice(
                parts[0],
                text=text,
                title=built["title"],
                issuer=issuer,
                held_at=one.get("held_at") or "",
                place=one.get("place") or "",
                by=scope["person"],
                by_name=str(sender.get("name") or scope["person"]),
            )
            if not res.get("ok"):
                if res.get("error") == "meeting_not_found":
                    return self._json(res, 404)
                # 正文空着不是冲突，是请求本身不对
                return self._json(res, 400 if str(res.get("error") or "").startswith("通知正文") else 409)
            n = res.get("notice") or {}
            audit.user_event(scope["person"], "meeting.notice_send", target=parts[0],
                             payload={"notice": n.get("id"), "to": n.get("total"),
                                      "uncovered": n.get("uncovered") or [],
                                      "repeated": bool(res.get("repeated"))})
            # 回执留在会议详情里，前端发完立刻刷新那一段
            res["notices"] = meetings.notices_for_meeting(parts[0])
            return self._json(res)

        if len(parts) == 3 and parts[1] == "notice" and parts[2] == "export":
            scope, allowed, why = self._require(authz.MEETING_NOTICE)
            if not allowed:
                audit.user_event(scope.get("person") if scope else None, "access.denied",
                                 target="meeting.notice_export", payload={"reason": why})
                return self._json({"ok": False, "error": why}, 403)
            one = meetings.get(parts[0])
            if one is None:
                return self._json({"ok": False, "error": "meeting_not_found"}, 404)
            try:
                res = meeting_notice.export(
                    one,
                    issuer=str(body.get("issuer") or "").strip() or meeting_notice.DEFAULT_ISSUER,
                    text=body.get("text") if isinstance(body.get("text"), str) else None,
                )
            except OSError as exc:
                # 桌面被安全软件锁了、路径不存在、磁盘满 —— 如实报，别假装导出成功
                return self._json({"ok": False, "error": f"写入桌面失败：{exc}"}, 500)
            audit.user_event(scope["person"], "meeting.notice_export",
                             target=one.get("id"), payload={"path": res.get("path")})
            return self._json({
                "ok": True,
                "path": res.get("path"),
                "filename": res.get("filename"),
                "warnings": res.get("warnings") or [],
            })

        if len(parts) == 2 and parts[1] == "parse":
            return self._parse_meeting(parts[0], body)
        if len(parts) == 2 and parts[1] == "minutes":
            return self._meeting_minutes(parts[0], body)
        if len(parts) == 2 and parts[1] == "wemeet":
            return self._wemeet_apply(parts[0], body)
        if len(parts) == 2 and parts[1] == "commit":
            # 议定事项落库也是写操作，需登录 + 领导权限。
            scope, allowed, why = self._require(authz.MEETING_COMMIT)
            if not allowed:
                audit.user_event(scope.get("person") if scope else None, "access.denied",
                                 target="meeting.commit_items", payload={"reason": why})
                return self._json({"ok": False, "error": why}, 403)
            result = meetings.commit(parts[0], body.get("item_ids") or [], actor=scope["person"])
            audit.user_event(scope["person"], "meeting.commit_items",
                             target=parts[0], payload={"ok": result.get("ok")})
            return self._json(result, 200 if result.get("ok") else 409)

        self.send_error(404)

    # ---------------- DELETE ----------------
    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if self._locked_down(path):
            return self._json(
                {"ok": False, "error": "请先登录后再使用。", "need_login": True}, 401
            )
        denied = self._gate_write("DELETE")
        if denied is not None:
            return self._json(denied, 403)
        try:
            pid = _tail(path, "/api/models/")
            if pid:
                existing = next((p for p in modelcfg.list_providers(True) if p["id"] == pid), None)
                if existing is None:
                    return self._delete_ok(False, error="provider_not_found")
                removed = modelcfg.delete_provider(pid)
                touched = modelcfg.prune_thread_refs(existing["name"])
                return self._delete_ok(removed, threads_reset=touched, active=modelcfg.active_ref())

            tid = _tail(path, "/api/threads/")
            if tid:
                # 先判存在 + 归属：chat.delete 对不存在的 id 也返回 True（"删完确实没有"），
                # 直接透出会让前端把"别人已经删了"显示成"删除成功"，列表白等一次刷新
                if chat.get(tid, owner=self._person()) is None:
                    return self._json({"ok": False, "error": "thread_not_found"}, 404)
                removed = chat.delete(tid, owner=self._person())
                # 会话没了，指向它的收藏也得清 —— 否则收藏夹里留点点开是空白的条目
                if removed:
                    saved_mod.purge_thread(tid)
                return self._delete_ok(removed)

            parts = _parts(path, "/api/meetings/")
            if len(parts) == 1:
                # 删不存在的会议要如实回 404。core 里 delete 对不存在的 id 返回 True
                # （「删完确实没有」），直接透出会让界面把「本来就没有」显示成「已删
                # 除」，用户以为删掉了一场并不存在的会。与 PATCH .../items/<iid> 的
                # item_not_found 404 保持一致的语义。
                if meetings.get(parts[0]) is None:
                    return self._json({"ok": False, "error": "meeting_not_found"}, 404)
                return self._delete_ok(meetings.delete(parts[0]))

            # ---- 督办：删一份还没报送过的佐证原件 ----
            parts = _parts(path, "/api/oversight/")
            if len(parts) == 3 and parts[1] == "evidence":
                return self._delete_evidence(parts[0], parts[2])

            # ---- 资料库：删文档（库/文档两级）----
            parts = _parts(path, "/api/rag/bases/")
            if len(parts) == 1:
                return self._delete_ok(rag_mod.delete_base(parts[0]))
            if len(parts) == 2 and parts[1] == "doc":
                # 文档 id 在查询串里：/api/rag/bases/<kb>/doc?doc=<id>
                qs = parse_qs(urlparse(self.path).query)
                doc_id = str((qs.get("doc") or [""])[0]).strip()
                if not doc_id:
                    return self._delete_ok(False, error="doc_required")
                return self._delete_ok(rag_mod.delete_document(parts[0], doc_id))

            self.send_error(404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    # ---------------- PATCH ----------------
    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        if self._locked_down(path):
            return self._json(
                {"ok": False, "error": "请先登录后再使用。", "need_login": True}, 401
            )
        body = self._body()
        denied = self._gate_write("PATCH")
        if denied is not None:
            return self._json(denied, 403)
        try:
            # ---- 会话重命名 ----
            tid = _tail(path, "/api/threads/")
            if tid:
                title = str(body.get("title") or "").strip()
                if not title:
                    return self._json({"ok": False, "error": "empty_title"}, 400)
                pid = self._person(body)
                if not chat.rename(tid, title, owner=pid):
                    return self._json({"ok": False, "error": "thread_not_found"}, 404)
                # 回显截断后的标题：MAX_TITLE=24，前端要按实际值改 DOM，
                # 否则它会显示自己提交的全文，刷新后才突然变短
                return self._json(
                    {"ok": True, "id": tid, "title": (chat.get(tid, owner=pid) or {}).get("title")}
                )

            parts = _parts(path, "/api/meetings/")
            if len(parts) == 3 and parts[1] == "items":
                result = meetings.update_item(parts[0], parts[2], body)
                if not result.get("ok"):
                    return self._json({"ok": False, "error": result.get("error")}, 404 if "not_found" in str(result.get("error")) else 409)
                return self._json({"ok": True, "item": result["item"]})

            # ---- 资料库：改库名 / 说明 / 归类 ----
            # 归类只影响清单页分到哪个 chip。传 kind:"" 是「摘掉归类」，
            # 不传是「不动」—— 两者语义不同，不能合并成同一个默认值。
            parts = _parts(path, "/api/rag/bases/")
            if len(parts) == 1:
                base = None
                try:
                    base = rag_mod.update_base(
                        parts[0],
                        name=body.get("name"),
                        description=body.get("description"),
                        kind=body.get("kind"),
                        label=body.get("label"),
                    )
                except ValueError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
                if base is None:
                    return self._json({"ok": False, "error": "base_not_found"}, 404)
                return self._json({"ok": True, "base": base, "bases": rag_mod.list_bases()})
            self.send_error(404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    # ---------------- 督办台账 ----------------
    def _advance(self, iid: str, body: dict) -> None:
        """单条流转。守卫规则全在 core/oversight，这里只整形入参、映射状态码。

        不在这里复刻「什么状态能做什么」——两份规则一定会漂移，届时页面允许
        而接口拒绝，或者反过来跳过守卫。

        鉴权闸门在业务守卫之前：先判「这个人能不能对这个单位做这个动作」，
        再判「这个状态能不能做这个动作」。两道都过才落数据。
        """
        item = ov.get(iid)
        if item is None:
            return self._json({"ok": False, "error": "item_not_found", "item_id": iid}, 404)

        action = str(body.get("action") or "").strip()
        if not action:
            one = ov.detail(iid) or {}
            allowed = one.get("allowed_actions") or []
            return self._json(
                {
                    "ok": False,
                    "error": "action_required",
                    "detail": f"要执行哪个操作？当前可选：{'、'.join(allowed) or '（无可执行操作）'}",
                    "allowed_actions": allowed,
                },
                400,
            )

        # 动作 → 授权动作名（authz.ACTION_FROM_ZH）。资源里给两样：
        # `host` = 主办单位（签收/进展/办结/佐证只认它），`units` = 主办 ∪ 协办
        # （催办/退回按「涉及单位」判 —— 协办催得动主办，但签不了主办的字）。
        az_action = authz.ACTION_FROM_ZH.get(action)
        if az_action is None:
            return self._json({"ok": False, "error": f"未注册的操作：{action}"}, 400)
        resource = {
            "host": item.assignee,
            "units": tuple([item.assignee, *item.co_assignees]),
            "status": item.status,
        }
        scope, allowed, why = self._require(az_action, resource)
        if not allowed:
            audit.user_event(
                scope.get("person") if scope else None, "access.denied",
                target=az_action, payload={"item_id": iid, "reason": why},
            )
            return self._json({"ok": False, "error": why}, 403)

        text = str(body.get("text") or "").strip()
        reason = str(body.get("reason") or "").strip()
        # 界面上只有一个输入框（"办理说明 / 退回理由"），用户不会区分 text 和 reason。
        # 补齐由 core/oversight.advance 统一做，这里不再复制一份，免得两处规则漂移。

        evidence = body.get("evidence") or []
        if isinstance(evidence, str):
            evidence = re.split(r"[,，、;；\n]", evidence)
        evidence = [str(x).strip() for x in evidence if str(x).strip()]

        result = ov.advance(
            iid,
            action,
            # actor 由登录身份定，不再信前端；写进事件流的是**显示名**而不是 pid：
            # 台账上「u-zhujian 已签收」没人看得懂，「市住建局 已签收」才是公文口径。
            # 授权与审计仍用 pid（见上一段 az_action 与下面的 user_event）。
            actor=str(people.meta(scope["person"]).get("name") or scope["person"]),
            text=text,
            reason=reason,
            evidence=evidence,
            percent=body.get("percent"),
        )
        audit.user_event(scope["person"], az_action,
                         target=iid, payload={"ok": result.get("ok")})
        if not result.get("ok"):
            return self._json(result, 409)
        # 详情回包一律带 `backfill`：前端拿到 item 就直接重绘，不再回读一次详情。
        # 少了这个字段，刚做完动作的那一刻「补原件」按钮会凭空消失 —— 而它最该在
        # 的时机恰恰是「确认办结之后」（已办结事项只能靠补挂补历史凭证）。
        return self._json(
            {**result, "item": self._with_backfill(ov.detail(iid, auth_scope=scope), scope), "stats": ov.stats()}
        )

    # ---------------- 佐证材料原件 ----------------
    def _evidence_gate(self, iid: str) -> tuple[dict | None, dict | None]:
        """佐证的原件级鉴权。返回 (拒绝体, scope)：二者必有一个为 None。

        佐证是主办单位对外报送的材料，别人替它传一份「现场照片」等于替它伪造
        报送材料 —— 所以和签收/报送同口径，**只认主办单位**（`host`）。
        协办单位看得见这条账、催得动，但不往里递材料：协办报送走线下汇总，
        台账上只有主办一个报送口。
        """
        item = ov.get(iid)
        if item is None:
            return {"ok": False, "error": "item_not_found", "item_id": iid}, None
        resource = {
            "host": item.assignee,
            "units": tuple([item.assignee, *item.co_assignees]),
            "status": item.status,
        }
        scope, allowed, why = self._require(authz.OVERSIGHT_EVIDENCE, resource)
        if not allowed:
            audit.user_event(
                scope.get("person") if scope else None, "access.denied",
                target=authz.OVERSIGHT_EVIDENCE, payload={"item_id": iid, "reason": why},
            )
            return {"ok": False, "error": why}, None
        return None, scope

    def _upload_evidence(self, iid: str, body: dict) -> None:
        """收佐证原件（base64 包在 JSON 里，和资料库上传同一种投递方式）。

        **逐份报结果，不整体回滚**：一次选 5 张照片，其中一张是 12MB，另外
        4 张不该跟着失败。失败项连同原因一起回给前端，用户只补那一张。
        """
        denied, scope = self._evidence_gate(iid)
        if denied is not None:
            return self._json(denied, 404 if denied.get("error") == "item_not_found" else 403)
        assert scope is not None  # 上面已经判过

        raw = body.get("files")
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            # 兼容单文件的写法 {name, data}：脚本和 curl 更愿意这么传
            raw = [{"name": body.get("name"), "data": body.get("data")}] if body.get("data") else []
        if not raw:
            return self._json({"ok": False, "error": "没有收到文件", "code": "no_file"}, 400)
        if len(raw) > _MAX_EVIDENCE_FILES:
            return self._json(
                {"ok": False, "error": f"一次最多传 {_MAX_EVIDENCE_FILES} 份佐证，收到 {len(raw)} 份。"}, 400
            )

        actor = str(people.meta(scope["person"]).get("name") or scope["person"])
        done: list[dict] = []
        failed: list[dict] = []
        for it in raw[:_MAX_EVIDENCE_FILES]:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "未命名").strip()[:120] or "未命名"
            b64 = it.get("data")
            if not isinstance(b64, str) or not b64.strip():
                failed.append({"name": name, "error": "文件是空的"})
                continue
            # base64 比原始字节胖约 4/3：先按编码长度挡掉，省一次大内存分配
            if len(b64) > _MAX_UPLOAD_FILE * 4 // 3 + 4096:
                failed.append({"name": name, "error": "文件超过 9MB"})
                continue
            try:
                blob = base64.b64decode(b64, validate=False)
            except (ValueError, TypeError):
                failed.append({"name": name, "error": "base64 解不开，文件可能在传输中损坏"})
                continue
            res = ov.add_evidence(iid, name, blob, actor=actor)
            if res.get("ok"):
                f = res["file"]
                audit.user_event(
                    scope["person"], authz.OVERSIGHT_EVIDENCE, target=iid,
                    payload={
                        "evidence": f["id"], "name": f["name"], "size": f["size"],
                        # 同一份文件重复上传时返回的是已有那条，记下来才看得懂审计
                        "dedup": bool(f.get("dedup")),
                    },
                )
                done.append(f)
            else:
                failed.append({"name": name, "error": res.get("error") or "上传失败"})

        detail = ov.detail(iid) or {}
        if not done and failed:
            # 全失败才判失败。混合成功时 ok=True + failed 列表：让用户看到
            # 「3 份进去了、1 份太大」，而不是一句话把 3 份也否掉。
            return self._json(
                {
                    "ok": False,
                    "error": failed[0]["error"],
                    "items": [],
                    "failed": failed,
                    "evidence_files": detail.get("evidence_files") or [],
                },
                409,
            )
        return self._json(
            {
                "ok": True,
                "items": done,
                "failed": failed,
                "evidence_files": detail.get("evidence_files") or [],
            }
        )

    def _delete_evidence(self, iid: str, eid: str) -> None:
        """删一份还没报送过的佐证。已随事件报送的不许删（理由见 `ov.remove_evidence`）。"""
        denied, scope = self._evidence_gate(iid)
        if denied is not None:
            return self._json(denied, 404 if denied.get("error") == "item_not_found" else 403)
        assert scope is not None
        res = ov.remove_evidence(iid, eid)
        if not res.get("ok"):
            return self._json(res, 404 if res.get("code") == "not_found" else 409)
        audit.user_event(scope["person"], authz.OVERSIGHT_EVIDENCE, target=iid,
                         payload={"remove": eid})
        return self._json(res)

    def _backfill_evidence(self, iid: str, body: dict) -> None:
        """把一份已上传的原件挂到某条历史事件的「仅备注」上。

        这是唯一会改动**已发生记录**的接口，所以三道门都要过：登录（路由闸门）、
        行级授权（按事项状态分档）、核心层再兜一道「待审核不许动」。
        补完不改状态，但会追加一条「补录佐证」事件 —— 补了什么、谁补的、什么时候，
        都留在台账上。
        """
        item = ov.get(iid)
        if item is None:
            return self._json({"ok": False, "error": "item_not_found", "item_id": iid}, 404)
        units = tuple([item.assignee] + list(item.co_assignees))
        scope, allowed, why = self._require(
            authz.OVERSIGHT_BACKFILL, {"units": units, "status": item.status}
        )
        if not allowed:
            audit.user_event(
                scope.get("person") if scope else None, "access.denied",
                target=authz.OVERSIGHT_BACKFILL,
                payload={"item_id": iid, "status": item.status, "reason": why},
            )
            return self._json({"ok": False, "error": why}, 401 if scope is None else 403)
        assert scope is not None

        try:
            index = int(body.get("index"))
        except (TypeError, ValueError):
            return self._json({"ok": False, "error": "没有指明要补哪条事件（index 无效）。"}, 400)
        note = str(body.get("note") or "").strip()
        eid = str(body.get("eid") or "").strip()
        raw = body.get("file") if isinstance(body.get("file"), dict) else None
        if not eid and not (raw and raw.get("data")):
            return self._json({"ok": False, "error": "没有选中要挂上去的原件，也没有收到文件。"}, 400)

        fname = ""
        blob = b""
        if not eid:
            assert raw is not None  # 上面已经判过
            fname = str(raw.get("name") or note or "佐证材料").strip()
            try:
                blob = base64.b64decode(str(raw.get("data") or ""), validate=False)
            except Exception:  # noqa: BLE001  —— base64 坏掉就是坏掉，不需要分类型
                return self._json({"ok": False, "error": "文件内容不是合法的 base64。"}, 400)
            if not blob:
                return self._json({"ok": False, "error": "收到的是空文件。"}, 400)
            if len(blob) > _MAX_UPLOAD_FILE:
                return self._json(
                    {"ok": False, "error": f"单个文件不能超过 {_MAX_UPLOAD_FILE // (1024 * 1024)}MB。"}, 413
                )

        actor = str(people.meta(scope["person"]).get("name") or scope["person"])
        res = ov.backfill_evidence(
            iid, index, note, eid, filename=fname, content=blob, actor=actor
        )
        if not res.get("ok"):
            code = 404 if res.get("code") in ("not_found",) else 409
            return self._json(res, code)
        audit.user_event(
            scope["person"], "oversight.backfill", target=iid,
            payload={"index": index, "note": note, "eid": eid, "event_ts": res.get("event_ts")},
        )
        return self._json(
            {
                **res,
                "item": self._with_backfill(ov.detail(iid, scope=None), scope),
                "stats": ov.stats(),
            }
        )

    def _with_backfill(self, one: dict | None, scope: dict) -> dict | None:
        """详情里补一个 `backfill`：这个人现在能不能给这条事项补历史凭证。

        为什么由后端算而不是前端按角色猜：判定要同时看角色和**事项状态**
        （已办结只给市级），这套规则只在 `authz.can` 里有一份。前端再抄一遍，
        迟早出现「按钮亮着、点下去 403」。
        """
        if one is None:
            return None
        # 补挂的也是主报材料的一部分，同样只认主办单位；`units` 仍按主办 ∪ 协办给，
        # 但 authz 在补挂这条上只读 `host`。
        units = tuple([one["assignee"]] + list(one.get("co_assignees") or []))
        allowed, why = authz.can(
            scope,
            authz.OVERSIGHT_BACKFILL,
            {"host": one["assignee"], "units": units, "status": one.get("status")},
        )
        one["backfill"] = {"allowed": bool(allowed), "why": "" if allowed else why}
        return one

    def _download_evidence(self, iid: str, eid: str) -> None:
        """取原件。

        可见性按台账的行级口径（`ov.detail(scope=...)`）判：看不到这条事项的人，
        也不该能下载它的材料。

        和台账其他读口有一处**故意不同**：这里必须登录，未登录一律 401。
        台账那边「未登录看全量」是演示需要，但原件不是摘要 —— 扫描件、现场照片、
        回执上常常带着经办人姓名和电话。而且「id 猜不到」这层保护等于零：
        id 就写在事件 JSON 里，而台账匿名可读，拿到 id 就能直接拉原件。
        """
        _pid, scope = self._read_scope()
        # 原件一律要登录：演示模式也不开口子（只看 scope 会在锁死模式下
        # 变成 404，语义不对——用户该看到的是「请先登录」）。
        if self._session_scope() is None:
            return self._json(
                {"ok": False, "error": "佐证原件需要登录后才能下载。", "need_login": True},
                401,
            )
        if ov.detail(iid, scope=scope) is None:
            return self._json({"ok": False, "error": "item_not_found", "item_id": iid}, 404)
        got = ov_attach.get(iid, eid)
        if got is None:
            return self._json(
                {"ok": False, "code": "file_missing", "error": "这份佐证的原件不在了（可能已被删掉）。"},
                404,
            )
        meta, path = got
        try:
            data = path.read_bytes()
        except OSError as exc:
            return self._json({"ok": False, "error": f"读取失败：{exc}"}, 500)
        self._send_file(data, str(meta.get("type") or "application/octet-stream"), str(meta.get("name") or "文件"))

    def _send_file(self, data: bytes, content_type: str, filename: str) -> None:
        """附件响应。一律 `attachment`，不在站内内联渲染。

        理由不是洁癖：这些是别人报上来的文件，内联渲染等于让上传者决定在本站
        执行什么（一张「照片.svg」里就能塞脚本）。`nosniff` 再挡一层。
        """
        suffix = Path(filename).suffix.lower()
        ctype = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        # ASCII 兜底名：老客户端不认 filename*，但也不能让它拿到一串乱码
        stem = Path(filename).stem.encode("ascii", "ignore").decode().strip() or "evidence"
        fallback = f"{stem}{suffix}" if all(ord(c) < 128 for c in suffix) else stem
        disp = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", disp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        self.wfile.write(data)

    def _urge(self, body: dict) -> None:
        """批量催办。

        和会议 commit 相反，这里**不整体回滚**：催办只是往事件流里记一条提醒，
        部分成功没有副作用；硬要原子性反而会让能催的也催不出去。逐条报结果，
        失败的写清原因，由调用方决定要不要重试。

        鉴权：催办是写操作，需登录；逐条按「涉及单位」判，非分管单位的不催。
        """
        scope = self._session_scope()
        if scope is None:
            return self._json({"ok": False, "error": "未登录：请先在右上角登录身份。"}, 401)

        ids = [str(i) for i in (body.get("ids") or []) if str(i).strip()]
        if not ids:
            return self._json({"ok": False, "error": "没有选择要催办的事项。"}, 400)
        if len(ids) > 200:
            return self._json({"ok": False, "error": f"一次最多催办 200 条，收到 {len(ids)} 条。"}, 400)

        # 事件流写显示名（「市长秘书」），审计写 pid —— 前者是给责任单位看的，
        # 后者要能对上账号。两处都从登录身份派生，不取前端传的值。
        actor = str(people.meta(scope["person"]).get("name") or scope["person"])
        custom = str(body.get("text") or "").strip()
        done: list[dict] = []
        failed: list[dict] = []

        for iid in ids:
            one = ov.detail(iid)
            if one is None:
                failed.append({"item_id": iid, "error": "没有这件事项。"})
                continue
            # 先判授权，再判状态
            units = tuple([one.get("assignee") or ""] + [str(x) for x in (one.get("co_assignees") or [])])
            allowed, why = authz.can(scope, authz.OVERSIGHT_URGE, {"units": units})
            if not allowed:
                audit.user_event(scope["person"], "access.denied",
                                 target=authz.OVERSIGHT_URGE, payload={"item_id": iid, "reason": why})
                failed.append({"item_id": iid, "error": why})
                continue
            if "催办" not in (one.get("allowed_actions") or []):
                failed.append({"item_id": iid, "error": f"当前状态「{one.get('status')}」不能催办。"})
                continue
            # 默认文案带上 assess() 算出来的真实理由，不是套模板；这些字由代码拼，
            # 模型没有参与，所以不存在"催办内容里的数字被编造"的可能。
            reasons = one.get("risk_reasons") or []
            text = custom or (f"{'；'.join(reasons)}，请加快办理并反馈进展。" if reasons else "请反馈当前办理进展和下一步安排。")
            res = ov.advance(iid, "催办", actor=actor, text=text)
            if res.get("ok"):
                audit.user_event(scope["person"], "oversight.urge", target=iid, payload={"ok": True})
                done.append({
                    "item_id": iid,
                    "assignee": one.get("assignee"),
                    "co_assignees": [str(x) for x in (one.get("co_assignees") or [])],
                    "text": text,
                })
            else:
                failed.append({"item_id": iid, "error": res.get("error")})

        # 主送 = 主办单位，抄送 = 协办单位。批量催办最容易被误解成「群发所有人」，
        # 所以把两类分开报出去：收件方看到的是自己的关系，发起方也该知道催了几家主办。
        primary = {str(d.get("assignee") or "") for d in done} - {""}
        cc = {u for d in done for u in (d.get("co_assignees") or [])} - primary
        return self._json(
            {
                "ok": True,
                "urged": done,
                "failed": failed,
                "count": len(done),
                "primary_units": len(primary),
                "cc_units": len(cc),
                "stats": ov.stats(),
                "scan": ov.scan(),
            }
        )

    # ---------------- 对话层生成的待确认动作 ----------------
    def _confirm_proposal(self, body: dict) -> None:
        """确认一条待确认动作：用**点确认这个人**的身份去执行。

        顺序是「看提议 → 取事项 → 判授权 → 占用 → 执行」，每一步都排在
        `ov.advance` 之前。两个理由：

        - 越权要回 403 而不是「已失效」。先 claim 再判授权的话，越权点一次
          就把提议烧掉了，用户看到的是「按钮坏了」，不是「你没这个权限」。
        - `ov.advance` 自己有状态机守卫，被拒时不落任何数据。所以这里只要保证
          「授权过了、提议还在」，剩下那层不用复述。

        audit 里记 `via: agent` + `proposal` 编号：事后要能分清这条是模型提议、
        人确认的，还是人在页面上直接点的。
        """
        scope = self._session_scope()
        if scope is None:
            return self._json({"ok": False, "error": "未登录：请先在右上角登录身份。"}, 401)
        pid = str(body.get("proposal_id") or "").strip()
        if not pid:
            return self._json({"ok": False, "error": "没有给 proposal_id。"}, 400)

        person = scope["person"]
        peek = proposals_mod.get(pid, person)
        if peek is None:
            return self._json(
                {"ok": False, "error": "这条操作已经失效或已经被确认过了。"}, 409
            )
        one = ov.detail(str(peek.get("item_id") or ""))
        if one is None:
            return self._json({"ok": False, "error": "要操作的这件事项已经不在了。"}, 404)

        action = str(peek.get("action") or "")
        az_action = authz.ACTION_FROM_ZH.get(action)
        if az_action is None:
            return self._json({"ok": False, "error": f"未注册的操作：{action}"}, 400)
        units = tuple(
            [one.get("assignee") or ""] + [str(x) for x in (one.get("co_assignees") or [])]
        )
        # 和 _advance 同一份资源口径：host 判签收/报送（只认主办），units 判催办/退回。
        allowed, why = authz.can(
            scope,
            az_action,
            {"host": one.get("assignee") or "", "units": units, "status": one.get("status")},
        )
        if not allowed:
            audit.user_event(
                person, "access.denied", target=az_action,
                payload={"item_id": one.get("id"), "reason": why, "proposal": pid},
            )
            return self._json({"ok": False, "error": why}, 403)
        if action not in (one.get("allowed_actions") or []):
            return self._json(
                {
                    "ok": False,
                    "error": f"当前状态「{one.get('status')}」不能{action}，这条草稿已经过期了。",
                },
                409,
            )

        prop, why2 = proposals_mod.claim(pid, person)
        if prop is None:
            return self._json({"ok": False, "error": why2}, 409)

        extra = prop.get("extra") or {}
        res = ov.advance(
            str(prop.get("item_id") or ""),
            action,
            # 和 _advance 同口径：事件流写显示名，审计写 pid
            actor=str(people.meta(person).get("name") or person),
            text=str(prop.get("text") or ""),
            # 佐证和完成度原样转交：确认的是「这条草稿」，不是「这一类动作」。
            # 状态机守卫会在 advance 里再判一次（提交办结必须有佐证和说明）。
            evidence=[str(x) for x in (extra.get("evidence") or [])],
            percent=extra.get("percent"),
        )
        audit.user_event(
            person, az_action, target=prop.get("item_id"),
            payload={"ok": res.get("ok"), "via": "agent", "proposal": pid},
        )
        if not res.get("ok"):
            return self._json(res, 409)
        return self._json(
            {
                **res,
                # 同 /action：确认一条模型提议后也是原地重绘，回包必须自带 backfill。
                "item": self._with_backfill(ov.detail(res.get("item_id") or ""), scope),
                "stats": ov.stats(),
            }
        )

    def _cancel_proposal(self, body: dict) -> None:
        """放弃一条待确认动作。什么都没写，所以不记审计。"""
        scope = self._session_scope()
        if scope is None:
            return self._json({"ok": False, "error": "未登录：请先在右上角登录身份。"}, 401)
        pid = str(body.get("proposal_id") or "").strip()
        ok = proposals_mod.cancel(pid, scope["person"]) if pid else False
        return self._json({"ok": True, "cancelled": ok})

    # ---------------- 指示：受令 → 拟办 → 分办 ----------------
    def _issue_directive(self, body: dict) -> None:
        """把一张拟办卡落成「令 + N 条督办事项」。

        三道关，顺序不能换：

        1. **登录 + 角色**：建档（交办）本来就是市级动作，未登录一律 401，局长 403。
        2. **逐条行级判定**：交给谁就要能管谁。常务副市长把事项派给教育局要被拒，
           而不是「整批建完再说」。一条不过就整批不办 —— 半份交办比不办更糟。
        3. **落库**：`directives.issue` 内部先全量校验再写，写台账失败会回滚已建条目。

        传进来的 tasks 是前端卡片上改过的，所以**不能信**：单位、时限、验收标准
        在 issue 里重校一遍，与页面上建档走同一套规则。
        """
        scope, allowed, why = self._require(authz.OVERSIGHT_CREATE, {"units": ()})
        if not allowed:
            audit.user_event(
                scope.get("person") if scope else None, "access.denied",
                target="directive.issue", payload={"reason": why},
            )
            return self._json({"ok": False, "error": why}, 401 if scope is None else 403)

        text = str(body.get("text") or "").strip()
        tasks = body.get("tasks")
        if not text:
            return self._json({"ok": False, "error": "指示原文不能为空。"}, 400)
        if not isinstance(tasks, list) or not tasks:
            return self._json({"ok": False, "error": "至少要有一条交办事项。"}, 400)

        # 派给个人（「让秘书 26 号前把材料整理好」）是另一道权限：不写台账、
        # 不走签收，等于把活直接放进某人的日程。只给市领导，单独判一次 ——
        # 混在 OVERSIGHT_CREATE 里判会漏（那是按单位判的行级授权）。
        wants_person = any(
            isinstance(t, dict)
            and not directory.normalize_unit(str(t.get("assignee") or ""))
            and (
                people.find_by_mention(str(t.get("assignee") or ""))
                or people.find(str(t.get("assignee_person") or ""))
            )
            for t in tasks
        )
        if wants_person:
            okp, whyp = authz.can(scope, authz.TASK_ASSIGN)
            if not okp:
                audit.user_event(scope.get("person"), "access.denied",
                                 target=authz.TASK_ASSIGN, payload={"reason": whyp})
                return self._json({"ok": False, "error": whyp}, 403)

        person = scope["person"]
        # 出生地：哪次对话的哪条消息。前端从卡片上带过来，只有前端知道自己在
        # 哪条气泡里点了按钮。拿不到就是空 —— 老消息、或从别的入口进来的下发，
        # 都允许没有来源，不能因为缺它就拒掉一次合法交办。
        origin = {
            "thread_id": str(body.get("thread_id") or "").strip(),
            "message_id": str(body.get("message_id") or "").strip(),
        }
        res = directives_mod.issue(
            text,
            tasks,
            person=person,
            from_name=str((people.find(person) or {}).get("name") or person),
            source=str(body.get("source") or "市长口述"),
            source_ref=str(body.get("source_ref") or ""),
            origin=origin,
            can_fn=lambda units: authz.can(scope, authz.OVERSIGHT_CREATE, {"units": units}),
            can_assign_fn=lambda: authz.can(scope, authz.TASK_ASSIGN),
        )
        audit.user_event(
            person, authz.OVERSIGHT_CREATE, target=res.get("id"),
            payload={
                "ok": res.get("ok"),
                "via": "directive",
                "items": res.get("item_ids") or [],
                "tasks": len(tasks),
                "denied": None if res.get("ok") else res.get("error"),
            },
        )
        if not res.get("ok"):
            return self._json(res, 403 if "不能交办" in str(res.get("error") or "") else 400)
        # 把令号钉回那条消息上。钉不上（消息被删、线程换了手机）不算失败 ——
        # 令已经建好了，回放时退回按原文匹配也就是了，不能因为回写没成功就报错。
        if origin["thread_id"] and origin["message_id"]:
            try:
                chat.set_message_meta(
                    origin["thread_id"],
                    origin["message_id"],
                    {"directive_id": res.get("id"), "directive_items": res.get("item_ids") or []},
                )
            except Exception:  # noqa: BLE001 回写是锦上添花，坏了不能影响已经落库的令
                pass
        return self._json({**res, "stats": ov.stats()})

    def _complete_assignment(self, body: dict) -> None:
        """把一条个人交办标成已办（或撤销）。

        只有两种人能操作：接办人本人（自己的待办自己清）、市领导（他派的活，
        他可以说不用办了）。别人替他把活标成办完，等于把待办从日程上抹掉 ——
        这比不让他操作危险得多。
        """
        scope, allowed, why = self._require(authz.GATE_SESSION)
        if not allowed:
            audit.user_event(scope.get("person") if scope else None, "access.denied",
                             target="assignment.done", payload={"reason": why})
            return self._json({"ok": False, "error": why}, 401 if scope is None else 403)

        did = str(body.get("directive_id") or "").strip()
        no = body.get("no")
        hit = directives_mod.person_task(did, no)
        if hit is None:
            return self._json({"ok": False, "error": "没找到这条个人交办。"}, 404)

        target = str(hit["task"].get("assignee_person") or "")
        if scope["person"] != target and not authz.can(scope, authz.TASK_ASSIGN)[0]:
            audit.user_event(scope["person"], "access.denied",
                             target="assignment.done", payload={"directive": did, "no": no})
            return self._json({"ok": False, "error": "只有接办人本人或市领导能标记这条。"}, 403)

        done = body.get("done") is not False
        res = directives_mod.complete_person_task(did, no, by=scope["person"], done=done)
        if res.get("ok"):
            audit.user_event(
                scope["person"], "assignment.done" if done else "assignment.reopen",
                target=f"{did}#{no}",
            )
        return self._json(res, 200 if res.get("ok") else 400)

    # ---------------- 认证 ----------------
    def _login(self, body: dict) -> None:
        """登录：白名单身份 + 正确口令才签发 session。

        body: {"person": "mayor", "password": "..."}。返回 {ok, session} 或
        {ok:false, error}。口令校验走 credentials.verify，空口令/错口令一律拒绝。
        返回的 session 含 person/role/units，前端存 sid，写操作和读收窄都凭它。
        """
        pid = str(body.get("person") or "").strip()
        password = str(body.get("password") or "")
        if not pid:
            return self._json({"ok": False, "error": "person_required"}, 400)
        if not password:
            return self._json({"ok": False, "error": "password_required"}, 400)
        s = auth.login(pid, password)
        if s is None:
            # 不区分「没有这个身份」和「口令错」，避免泄露身份是否存在。
            audit.user_event(pid if people.find(pid) else None, "auth.login_failed")
            return self._json({"ok": False, "error": "身份或口令不正确"}, 401)
        audit.user_event(pid, "auth.login", payload={"role": s.get("role")})
        return self._json({"ok": True, "session": s})

    def _whoami(self) -> None:
        """当前会话身份。前端用它判断是否已登录、显示谁。无 session 返回未登录。"""
        s = self._session_scope()
        if s is None:
            return self._json({"ok": True, "authed": False})
        return self._json(
            {
                "ok": True,
                "authed": True,
                "person": s.get("person"),
                "role": s.get("role"),
                "units": list(s.get("units") or ()),
            }
        )

    def _logout(self) -> None:
        """登出：吊销当前 session。"""
        sid = ""
        auth_h = str(self.headers.get("Authorization") or "").strip()
        if auth_h.lower().startswith("bearer "):
            sid = auth_h[7:].strip()
        if not sid:
            sid = str(self.headers.get("X-Session") or "").strip()
        if not sid:
            return self._json({"ok": False, "error": "no_session"}, 400)
        s = auth.resolve(sid)
        if s:
            audit.user_event(s.get("person") or "", "auth.logout")
        auth.revoke(sid)
        return self._json({"ok": True})

    # ---------------- 会议助手 ----------------
    def _parse_meeting(self, mid: str, body: dict) -> None:
        """抽取议定事项。

        模型不可用时**直接 503，不退规则**。这里和问数不一样：问数能用规则兜底是
        因为它只做指标匹配，错了最多答非所问；纪要抽取要产出"责任单位 + 时限"，
        规则猜出来的东西会直接变成督办台账里的硬约束，比没有更危险。
        """
        meeting = meetings.get(mid)
        if meeting is None:
            return self._json({"ok": False, "error": "meeting_not_found"}, 404)
        if not modelcfg.available():
            return self._json(
                {
                    "ok": False,
                    "error": "model_unavailable",
                    "detail": "没有可用的模型，无法抽取议定事项。请先在模型配置里添加服务。",
                },
                503,
            )
        try:
            parsed = meeting_extract.extract(
                meeting.get("text") or "",
                title=meeting.get("title") or "",
                held_at=meeting.get("held_at") or "",
                attendees=meeting.get("attendees") or [],
                model_ref=body.get("model_ref") or meeting.get("model_ref"),
            )
        except llmclient.ModelError as exc:
            return self._json({"ok": False, "error": "model_error", "detail": str(exc)}, 502)

        saved = meetings.save_parse(mid, parsed)
        if not saved.get("ok"):
            return self._json({"ok": False, "error": saved.get("error")}, 409)
        return self._json(
            {
                "ok": True,
                "meeting": meetings.get(mid),
                "warnings": parsed.get("warnings") or [],
                "usage": parsed.get("usage") or {},
            }
        )

    def _meeting_minutes(self, mid: str, body: dict) -> None:
        """会后补录纪要：落原文 → 就地解析，一次请求走完。

        为什么把两步并成一个出口：「解析 → 落督办」中间要人核对，那一步不能省；
        但「补录原文 → 解析」中间不产生任何判断，拆成两次点击只会让人以为没生效，
        然后回头再建一场会。所以这里合并，**但落督办依旧单独一步** —— 抽取是机器
        判断，落库是要签发进台账的事。

        模型不可用时**不能假装解析过**：原文照样保存，如实回「未解析」并在界面上
        留重试按钮。让保存直接失败更糟 —— 人会把纪要再粘一遍。
        """
        scope, allowed, why = self._require(authz.MEETING_COMMIT)
        if not allowed:
            audit.user_event(scope.get("person") if scope else None, "access.denied",
                             target="meeting.minutes", payload={"reason": why})
            return self._json({"ok": False, "error": why}, 403)

        saved = meetings.set_minutes(
            mid,
            str(body.get("text") or ""),
            held_at=str(body.get("held_at") or ""),
        )
        if not saved.get("ok"):
            err = str(saved.get("error") or "")
            audit.user_event(scope["person"], "meeting.minutes", target=mid,
                             payload={"ok": False, "error": err})
            return self._json({"ok": False, "error": err}, 404 if err == "meeting_not_found" else 409)

        one = meetings.get(mid) or {}
        out: dict = {"ok": True, "meeting": one, "parsed": False}

        if not modelcfg.available():
            out["parse_error"] = (
                "原文已保存，但本机还没有可用模型，暂时抽不出议定事项。"
                "配好模型后点「解析议定事项」就能补上。"
            )
            audit.user_event(scope["person"], "meeting.minutes", target=mid,
                             payload={"ok": True, "parsed": False, "error": "model_unavailable"})
            return self._json(out)

        try:
            parsed = meeting_extract.extract(
                one.get("text") or "",
                title=one.get("title") or "",
                held_at=one.get("held_at") or "",
                attendees=one.get("attendees") or [],
                model_ref=body.get("model_ref") or one.get("model_ref"),
            )
        except llmclient.ModelError as exc:
            out["parse_error"] = f"原文已保存，但模型调用失败：{exc}。可以点「解析议定事项」重试。"
            audit.user_event(scope["person"], "meeting.minutes", target=mid,
                             payload={"ok": True, "parsed": False, "error": "model_error"})
            return self._json(out)

        res = meetings.save_parse(mid, parsed)
        if not res.get("ok"):
            out["parse_error"] = str(res.get("error") or "解析结果没能落库")
            audit.user_event(scope["person"], "meeting.minutes", target=mid,
                             payload={"ok": True, "parsed": False, "error": "save_failed"})
            return self._json(out)

        final = meetings.get(mid) or {}
        out.update({
            "parsed": True,
            "meeting": final,
            "warnings": parsed.get("warnings") or [],
            "usage": parsed.get("usage") or {},
            "hint": "已按原文抽出议定事项。核对无误后再勾选落督办 —— 这一步仍要人来点。",
        })
        audit.user_event(scope["person"], "meeting.minutes", target=mid,
                         payload={"ok": True, "parsed": True,
                                  "items": len(final.get("items") or [])})
        return self._json(out)

    # ---------------- 腾讯会议 ----------------
    def _wemeet_test(self) -> None:
        """凭证自检。只读，不改任何数据，也不建会。"""
        scope, allowed, why = self._require(authz.MEETING_COMMIT)
        if not allowed:
            audit.user_event(scope.get("person") if scope else None, "access.denied",
                             target="meeting.wemeet_test", payload={"reason": why})
            return self._json({"ok": False, "error": why}, 403)

        res = wemeet_mod.probe()
        audit.user_event(scope["person"], "meeting.wemeet_test",
                         target="wemeet", payload={"ok": res.get("ok"), "error": res.get("error")})
        if res.get("ok"):
            return self._json(res)
        if res.get("error") == "not_configured":
            # 对外统一一个码：客户端级的 not_configured 只在 wemeet.py 内部用
            return self._json({**res, "error": "wemeet_not_configured"}, 503)
        return self._json(res, 502)

    def _wemeet_call(self, body: dict) -> None:
        """调一个腾讯会议 MCP 工具。**只回结果，不写任何本地数据。**

        为什么拆两步：服务端给什么工具、参数怎么填，我们事先并不知道（工具清单是
        运行时 list 出来的）。如果「调用」顺手把结果写进会议主档，等于让远端服务
        决定督办台账里出现什么字。所以这里只认一认结果里有没有会议号 / 会议原文，
        真正落库由人点「写进会议主档」「落成会议原文」。
        """
        scope, allowed, why = self._require(authz.MEETING_COMMIT)
        if not allowed:
            audit.user_event(scope.get("person") if scope else None, "access.denied",
                             target="meeting.wemeet_call", payload={"reason": why})
            return self._json({"ok": False, "error": why}, 403)

        name = str(body.get("tool") or body.get("name") or "").strip()
        raw_args = body.get("args")
        args = raw_args if isinstance(raw_args, dict) else {}
        if not name:
            return self._json({"ok": False, "error": "bad_param", "detail": "没给工具名。"}, 400)

        res = wemeet_mod.call_tool(name, args)
        audit.user_event(scope["person"], "meeting.wemeet_call",
                         target=name, payload={"ok": res.get("ok"), "error": res.get("error")})
        if not res.get("ok"):
            if res.get("error") == "not_configured":
                return self._json({**res, "error": "wemeet_not_configured"}, 503)
            return self._json(res, 502)

        text = res.get("text") or ""
        # 认结果只看剥过信封的业务对象：信封里有 headers 和 trace id，
        # 混进来会把「Date: Thu, 12 Nov 2026」当成会议原文。
        payload = res.get("payload")
        online = wemeet_mod.extract_online(payload) or {}
        transcript = wemeet_mod.extract_text(payload) or ""
        # 有些工具只把整段东西塞在 content[].text 里（比如智能纪要的 markdown）
        if not transcript and len(text) >= 40:
            transcript = text
        return self._json({
            "ok": True,
            "is_error": res.get("is_error"),
            "tool": name,
            "text": transcript or _wemeet_display(payload, text),
            "raw": res.get("raw"),
            "found": {
                "online": online,
                # 全文一并回给界面：落库时前端要原样送回来，不自己拼文本
                "text": transcript,
                "text_chars": len(transcript),
                "text_preview": transcript[:160],
            },
            "hint": "结果没有写进任何地方。要落库请分别点「写进会议主档」「落成会议原文」。",
        })

    def _wemeet_preset(self, body: dict) -> None:
        """中文预设动作：订会议 / 取纪要 / 查最近的会 / 看参会人。

        这四个动作把「调哪个工具、参数怎么拼」都收在服务端（`wemeet.preset_*`）：
        时间是 ISO 8601、转写要先查 record_file_id、详情还要 pid —— 这些不该让
        用户看见。界面只给中文按钮，工具名和 schema 收进「高级」。

        结果形状仍分两类：写操作（订会）回会议号，读操作（查会/参会人）回列表，
        取纪要回文本。**都不落库**，落库仍要人再点一次。
        """
        scope, allowed, why = self._require(authz.MEETING_COMMIT)
        if not allowed:
            audit.user_event(scope.get("person") if scope else None, "access.denied",
                             target="meeting.wemeet_preset", payload={"reason": why})
            return self._json({"ok": False, "error": why}, 403)

        action = str(body.get("action") or "").strip().lower()
        if action not in ("schedule", "transcript", "recent", "participants"):
            return self._json({"ok": False, "error": "bad_action",
                               "detail": f"不认识的动作：{action}"
                                         "（只认 schedule / transcript / recent / participants）"}, 400)

        # ---- 只读：查最近的会 ----
        if action == "recent":
            raw_days = body.get("days")
            try:
                days = int(raw_days) if raw_days not in (None, "") else 30
            except (TypeError, ValueError):
                days = 30
            res = wemeet_mod.preset_recent(days)
            audit.user_event(scope["person"], "meeting.wemeet_preset",
                             target="wemeet", payload={"action": action, "ok": res.get("ok")})
            if not res.get("ok"):
                return self._preset_error(res)
            # 变量名别用 meetings：那是模块级的 ledger 导入，函数里一赋值就变成
            # 局部变量，后面 meetings.get(mid) 直接 UnboundLocalError。
            rows = res.get("meetings") or []
            return self._json({
                "ok": True,
                "preset": "recent",
                "meetings": rows,
                "raw": res.get("raw"),
                "summary": f"最近 {days} 天有 {len(rows)} 场会",
            })

        # ---- 只读：看参会人 ----
        if action == "participants":
            wid = str(body.get("wemeet_meeting_id") or "").strip()
            if not wid:
                return self._json({"ok": False, "error": "bad_param",
                                   "detail": "要看到参会人，得先给一场腾讯会议的会议 ID。"}, 400)
            res = wemeet_mod.preset_participants(wid)
            audit.user_event(scope["person"], "meeting.wemeet_preset",
                             target="wemeet", payload={"action": action, "ok": res.get("ok")})
            if not res.get("ok"):
                return self._preset_error(res)
            people = res.get("people") or []
            return self._json({
                "ok": True,
                "preset": "participants",
                "people": people,
                "raw": res.get("raw"),
                "summary": f"这场会查到 {len(people)} 位参会人",
            })

        # ---- 写/取：都需要一场本地会议做上下文 ----
        mid = str(body.get("meeting_id") or "").strip()
        one = meetings.get(mid) if mid else None
        if one is None:
            return self._json({"ok": False, "error": "meeting_not_found"}, 404)

        if action == "schedule":
            raw_minutes = body.get("minutes")
            try:
                minutes = int(raw_minutes) if raw_minutes not in (None, "") else 60
            except (TypeError, ValueError):
                minutes = 60
            res = wemeet_mod.preset_schedule(one, minutes=minutes)
        else:
            res = wemeet_mod.preset_transcript(one)

        audit.user_event(scope["person"], "meeting.wemeet_preset",
                         target=mid, payload={"action": action, "ok": res.get("ok")})
        if not res.get("ok"):
            return self._preset_error(res)

        online = res.get("online") if action == "schedule" else (wemeet_mod.extract_online(res.get("payload")) or {})
        transcript = res.get("transcript") if action == "transcript" else ""
        transcript = transcript or wemeet_mod.extract_text(res.get("payload")) or ""
        source = res.get("source") or ("transcript" if action == "transcript" else "")
        if action == "schedule":
            code = (online or {}).get("meeting_code") or ""
            summary = f"已订会，会议号 {code}" if code else "已订会"
        else:
            summary = f"取到 {len(transcript)} 字"
            if source == "minutes":
                summary += "（智能纪要摘要，不是逐字转写）"
        return self._json({
            "ok": True,
            "is_error": res.get("is_error"),
            "preset": action,
            "tool": res.get("tool"),
            "text": transcript or _wemeet_display(res.get("payload"), res.get("text") or ""),
            "raw": res.get("raw"),
            "found": {
                "online": online or {},
                "text": transcript,
                "text_chars": len(transcript),
                "text_preview": transcript[:160],
                "record_file_id": res.get("record_file_id") or "",
                "source": source,
            },
            "sent": res.get("sent") or None,
            "summary": summary,
            "hint": "结果没有写进任何地方。要落库请分别点「写进会议主档」「落成会议原文」。",
        })

    def _preset_error(self, res: dict) -> None:
        """预设动作的错映射。码不同，用户该做的事也不同。"""
        err = res.get("error")
        if err == "not_configured":
            return self._json({**res, "error": "wemeet_not_configured"}, 503)
        if err in ("bad_time", "tool_missing", "bad_param"):
            return self._json(res, 400)
        if err in ("no_recording", "no_transcript"):
            return self._json(res, 404)
        return self._json(res, 502)

    def _wemeet_apply(self, mid: str, body: dict) -> None:
        """把工具结果落到会议主档：写会议号 / 把文本落成会议原文。

        两个落点各自有边界，都由 ledger 判：会议号可以重复写（重新预约就覆盖）；
        原文只在「原本就是腾讯会议转写」时允许重拉，手工粘的原文、已落督办的事项
        一律拒绝 —— 前者会让两版原文并存，后者会让已通过的引文悬空。
        """
        scope, allowed, why = self._require(authz.MEETING_COMMIT)
        if not allowed:
            audit.user_event(scope.get("person") if scope else None, "access.denied",
                             target="meeting.wemeet_apply", payload={"reason": why})
            return self._json({"ok": False, "error": why}, 403)

        one = meetings.get(mid)
        if one is None:
            return self._json({"ok": False, "error": "meeting_not_found"}, 404)

        online = body.get("online")
        text = body.get("text")
        applied: list[str] = []
        replaced = 0

        if isinstance(online, dict) and online:
            saved = meetings.set_online(mid, online)
            if not saved.get("ok"):
                return self._json({"ok": False, "error": saved.get("error")}, 409)
            applied.append("online")

        if isinstance(text, str) and text.strip():
            saved = meetings.set_transcript(
                mid, text, record_file_id=str(body.get("record_file_id") or "")
            )
            if not saved.get("ok"):
                return self._json({"ok": False, "error": saved.get("error")}, 409)
            applied.append("text")
            replaced = saved.get("replaced_items") or 0

        if not applied:
            return self._json({
                "ok": False,
                "error": "nothing_to_apply",
                "detail": "既没给会议号也没给原文，没有可落库的东西。",
            }, 400)

        audit.user_event(scope["person"], "meeting.wemeet_apply", target=mid,
                         payload={"applied": applied})
        out: dict = {"ok": True, "meeting": meetings.get(mid), "applied": applied}
        if "text" in applied:
            out["replaced_items"] = replaced
            out["hint"] = "原文已落库，接着点「解析议定事项」—— 三道闸照旧。"
        else:
            out["hint"] = "会议号已写进主档，生成会议通知时会自动带上入会链接。"
        return self._json(out)

    # ---------------- 问数 ----------------
    def _prepare(self, body: dict) -> tuple[dict, list, str, dict, list, str | None, list]:
        """建/取会话、取历史、落用户消息。

        返回 `(thread, history, question, ctx, atts, reply_to, recall)`。

        `ctx` 是本轮上下文的裁剪统计（总几轮、带了几轮、裁掉几轮）。它会一路
        传到回答的 meta 里 —— 界面必须把「哪几轮已经不在上下文」说出来。
        `atts` 是本轮随问题带上来的参考材料 + 本会话此前挂着的那几份（后者标
        `archived`）。正文一律从材料库按 id 取，会话记录里只留 id 和清单。
        `reply_to` 是这一版答案要挂到哪条问句上：新问句就是刚落的这条，重答
        则是原来那条 —— 答案落库时带上它，同一问的几版才认得出来是一家。
        `recall` 是给参谋用的最近几轮摘要（`chat.recall`），与 `history` 分开：
        参谋卡和指标代码不进模型上下文，这是既有边界。
        """
        question = str(body.get("question") or "").strip()
        if not question:
            raise ValueError("empty_question")
        owner = self._person(body)
        atts = _attachments(body, owner=owner)

        thread = chat.ensure(
            body.get("thread_id"), model_ref=body.get("model_ref"), owner=owner
        )

        # 会话粘性：新会话先钉住当前默认模型，后续轮次沿用（对应 octop 的
        # threads.model_ref）。这样用户之后改了全局默认，老会话不会被悄悄换掉。
        pinned = body.get("model_ref") or thread.get("model_ref")
        if not pinned:
            pinned = modelcfg.active_ref()
        if pinned and pinned != thread.get("model_ref"):
            chat.set_model_ref(thread["id"], pinned)
            thread = chat.get(thread["id"]) or thread

        # 先取历史再落本条，否则当前问题会在 history 和 messages 里各出现一次。
        # 预算按会话钉住那个模型的窗口算（chat.history_budget），系统段用量把本轮
        # system 文本一起递进去 —— 界面要能显示「系统占 1100、历史占 850」，
        # 只报一个总数看不出大头其实是固定的系统提示。
        ctx: dict = {}
        conn = modelcfg.resolve(pinned)
        window = (conn or {}).get("context_window")
        system_text = llm.system_prompt_text()

        # ── 材料：本轮新传的记进会话，往轮留下的跟着这一轮一起带上 ──
        #
        # 以前材料只活一轮：前端每轮把正文塞进请求体，落库只留文件名。用户传了
        # 月报问「三季度累计」，答完；再问「表里第 7 行怎么算的」，这一轮手里
        # 什么都没有，只能拒答。现在正文在材料库（core/materials.py）里按 id 取。
        #
        # 往轮材料标 `archived`：它要进模型上下文（不然追问翻不到原文），但它
        # **不是本轮用户新给的材料** —— 不标出来，外部数据对照（extdata）会把
        # 同一份表每轮重对一遍，问「固投」也给你贴一张工业增加值的对照表。
        fresh = [a["id"] for a in atts if a.get("id")]
        drops = _drop_materials(body)
        # 只在真的变了才写：`chat.attach_materials` 是一次「读整份 chats.json →
        # 改 → 整份写回」，每轮白跑一遍等于把会话文件多写一倍。绝大多数轮次
        # 既没新材料也没摘除，直接读现成的清单。
        if fresh or drops:
            kept_ids = chat.attach_materials(thread["id"], add=fresh, drop=drops)
        else:
            kept_ids = [str(x) for x in (thread.get("material_ids") or [])]
        if kept_ids:
            materials_mod.touch(kept_ids, owner=owner)
        fresh_set = set(fresh)
        older = materials_mod.get_many(
            [x for x in kept_ids if x not in fresh_set], owner=owner
        )
        for item in older:
            item["archived"] = True
        atts = atts + older

        # 材料要按窗口再裁一遍：_attachments 那层「合计 3 万字」是请求体安全线，
        # 跟模型是谁无关。8k 的内网模型上，3 万字中文约 1.9 万 token，一份就能
        # 把窗口撑爆，而失败会被当成普通模型故障最终退回规则解析 —— 用户只看到
        # 答案突然变糙，不知道是自己传的文件太大。裁完的占用要从历史里扣，
        # 两者抢的是同一个窗口。顺序也有意义：本轮新传的排在前面，预算不够时
        # 先保住这一轮的材料，往轮的先被裁掉。
        atts, att_tokens = chat.clip_materials(atts, window)

        def _read_history(drop_tail: int = 0) -> list[dict[str, str]]:
            # 出参是同一个 dict，重取前先清空，否则上一次的 dropped/tokens 会残留
            ctx.clear()
            return chat.context(
                thread["id"],
                out=ctx,
                window=window,
                system_text=system_text,
                reserved=att_tokens,
                drop_tail=drop_tail,
            )

        # ── 重答 / 重试：同一问再要一版，而不是把上一版删掉 ──
        #
        # 两种入口共用一条路，因为要判断的是同一件事：「这次问的还是不是上一轮
        # 那句话」。分开写两套的话，「停止后重试」那条迟早和「换一版」走偏。
        #
        # 落库时挂到**同一条**问句上（reply_to）：这一问下面于是有了两版答案，
        # 会话里仍然只有一条问句 —— 问句不重复记，也没有任何东西被删掉。以前
        # 这里调 `chat.drop_last()` 删上一条，删掉的是「这一轮试过什么」的记录，
        # 而用户想比较的正是上一版和这一版。
        #
        # 判断必须在取历史**之前**做：要把这一轮从上下文里摘掉（模型看到自己
        # 上一版的答案会顺着它复述，连数字一起），而取历史又必须赶在落新问句
        # 之前（否则同一句话在 history 和 question 里各出现一次）。
        redo = bool(body.get("retry") or body.get("regen"))
        turn = chat.last_turn(thread) if redo else None
        same_q = lambda m: (m.get("content") or "").strip() == question if m else False
        redoing = bool(turn and same_q(turn.get("user")))
        # 这一轮在上下文里占几条：问句一条；上一轮已经有答案（也就是正在重答）
        # 再加一条。固定写 2 会在"上一轮失败、只落了问句"时多摘一条 —— 把
        # **再上一轮**的问句摘成孤儿，模型会看到一句没有回答的提问。
        drop = (1 + (1 if (turn or {}).get("pick") else 0)) if redoing else 0
        history = _read_history(drop_tail=drop)
        # 参谋的「上一轮」单独取一份：参谋要接住「那第二件呢」，需要 meta 里的
        # 指标代码和自己上次说过的话，而那两样刻意不进模型上下文（见 _save_turn）。
        # 放在 append 之前，取到的才是上一轮，不是刚落的这句问话。
        recall = chat.recall(thread["id"], drop_tail=drop)

        if redoing:
            reply_to = str((turn["user"] or {}).get("id") or "") or None
        else:
            # 新的一问（也可能是不带 retry 的普通提问）。append 的返回值里带 id，
            # 这一版答案后面靠它挂上去。
            reply_to = (chat.append(thread["id"], "user", question) or {}).get("id")

        # 跨会话记忆：新会话（或隔了很久）开问时，把长期关注背景拼在历史前面，
        # 让模型规划查询时知道领导平时盯哪些指标/维度/主题。只含名称不含数值，
        # 与 chat.context 的边界一致；没装记忆库时返回空列表，不改变原行为。
        # 放在 retry/append 之后拼，是为了不干扰上面的重试裁剪逻辑。
        mem_bg = memory_mod.background(question)
        if mem_bg:
            history = mem_bg + history

        return thread, history, question, ctx, atts, reply_to, recall

    def _persist_answer(
        self,
        thread_id: str,
        result: dict,
        reply_to: str | None = None,
        question: str = "",
    ) -> dict | None:
        """落一轮回答。

        meta 里存 sources/notes/facts 是为了**历史消息能重新渲染成同样的样式**；
        不存 trace 是因为回看历史不需要调用链路，省一半体积。给模型用的上下文
        只取 metric_names/intent（见 core/chat.py），这些字段不会进模型。

        唯一的例外是 usage：它不在 trace 里另存，而是单独算一份放 meta。trace
        可以不看，账不能不算 —— 不存的话，这一轮花掉多少 token 就永久丢了。

        `reply_to` 是这一版答案挂在哪条问句上。重答时它不是刚刚落的那条问句，
        而是原来那条 —— 同一问下于是有了两版答案，界面上给「‹ 2/3 ›」切换。
        不传就由 chat.append 自己取最近一条 user，老调用方不受影响。
        """
        info = result.get("planner_info") or {}
        # 简单问答（没特意问参谋意见）时，总参谋卡默认收在回复最下面。
        # 判据在 experts.fold_for_question；结果同时写回 result（流式 done 里要带）
        # 和 meta（历史回放要带），否则刷新一次同一轮版式就变了。
        folded = expert_mod.fold_for_question(question, result.get("expert_views"))
        result["expert_folded"] = folded
        # 专家解读要跟着落库，否则回看历史时那段凭空消失 —— 现在专家是「对话中」
        # 的常驻角色，缺失比以前的临时勾选更刺眼。裁剪规则见 experts.to_meta：
        # 只留回放字段。模型上下文回灌的是 headline 原文（core/chat.py），
        # 所以这些回放字段只要不混进 content，就不会进模型。
        views = expert_mod.to_meta(result.get("expert_views"))
        return chat.append(
            thread_id,
            "assistant",
            str(result.get("headline") or ""),
            meta={
                "refused": bool(result.get("refused")),
                "planner": result.get("planner"),
                # 这一轮是不是降级出来的（换模型 / 退回规则）。不落库的话，
                # 刷新之后答案还在、提示没了 —— 用户会以为这就是模型给的结论。
                "degraded": result.get("degraded"),
                "intent": result.get("intent"),
                # detail 是「为什么没答 / 这个数怎么读」的补充说明。不落库的话，
                # 实时看有、刷新就没 —— 拒答那条尤其明显：只剩一句干巴巴的"没有对应指标"
                "detail": result.get("detail"),
                "model": info.get("model"),
                "metric_codes": result.get("metric_codes") or [],
                "metric_names": result.get("metric_names") or [],
                # 期次要落：会话标题靠「期次 + 指标名」区分（core/chat.derive_title），
                # 只留指标名的话，十个会话问同一个指标，标题全长一样
                "period_label": result.get("period_label"),
                "sources": result.get("sources") or [],
                "notes": result.get("notes") or [],
                "facts": result.get("facts") or [],
                # 走势图要跟着落库：回看历史时图突然消失、只剩一行字，
                # 是比"从来没有图"更奇怪的体验。序列最多 24 期，体积可接受。
                "series": result.get("series") or [],
                "series_title": result.get("series_title"),
                # 分解表同理：问「哪个镇街最慢」的那一轮，回看时只剩一句
                # 「上黄镇最低」，其余 11 个镇街差多少就没了。行数是一二十行，可控。
                "breakdown": result.get("breakdown") or None,
                # 拒答时给的可问清单也要落：刷新之后那 11 个胶囊凭空消失，
                # 用户会以为系统"这次答不上就说没了"。每条约 40 字，可控。
                "suggestions": (result.get("suggestions") or [])[:12],
                # 近似命中的候选（「民生十事」→ 民生实事）。刷新后这几个胶囊
                # 要是没了，用户就只剩「没有对应指标」一句——他已经写错一次了，
                # 再让他自己想怎么改，这个提示就等于没给。
                "did_you_mean": (result.get("did_you_mean") or [])[:3],
                # 按近似匹配答的那一轮：答案讲的是「民生实事」，提问栏里写的是
                # 「民生十事」。不把「按什么理解的」一起落库，回看时就像答错了题。
                "interpreted_as": result.get("interpreted_as"),
                # 自动改写的那一轮：原文和改写后的问句都要留。「问题改过」这件事
                # 只要不落库，回看时答案就变成了「答非所问」——用户记得自己问的
                # 是什么，界面上却只剩答案。
                "rewrite": result.get("rewrite"),
                "knowledge": knowledge_mod.to_meta(result.get("knowledge")),
                "rag": result.get("rag") or [],
                "harness": result.get("harness") or {},
                "expert_views": views,
                # 简单问答里总参谋卡默认折叠并挪到回复最下面（见 experts.fold_for_question）。
                # 落库是为了历史回放和实时那一轮长得一样。
                "expert_folded": folded,
                # 建会草稿要跟着落库：回放时要能重新画出那张卡（含当时的假设与缺项），
                # 只留一句 headline 的话，用户回看时不知道自己当时确认了什么
                "meet_draft": meetplan_mod.to_meta(result.get("meet_draft")),
                # 指示拟办卡要跟着落库：回放时得能重新画出那张卡（含当时的拆解、
                # 标红的缺项）。不存的话刷新之后卡没了，正文字还写着「点下发才进台账」。
                # 已经下发过的，卡片回放会从 /api/directive 拿到令号，不靠这里。
                "directive_draft": result.get("directive_draft") or None,
                "directive_rows": result.get("directive_rows") or [],
                # 待确认动作与公文草稿也要跟着落库。不落的话，刷新之后卡片凭空消失，
                # 而正文里还留着「点『确认催办』才生效」——按钮没了，指示还在，
                # 这就是界面在说谎。回放时按「已失效」渲染，不假装还能点。
                "proposals": [
                    {k: p.get(k) for k in
                     ("id", "kind", "action", "item_id", "title", "text", "expires_at")}
                    for p in (result.get("proposals") or [])[:3]
                ],
                # 公文草稿带 meta/doc 一起存：回放时「导出 Word」仍然要导出当时那一份，
                # 不能重新装配（重新装配会和屏幕上看到的措辞对不上）。几 KB，值。
                "doc_draft": (
                    {k: v for k, v in (result.get("doc_draft") or {}).items() if k != "issues"}
                    if result.get("doc_draft") else None
                ),
                # 用量：调用链（trace）不落库，如果这里也不存，本轮花掉多少 token
                # 就永久丢失了 —— 回看历史、做预算都无从统计。几十字节，值得存。
                # 上下文统计跟着落库：刷新后用量行还在，说明也该还在
                "context": result.get("context") or {},
                # 附件清单（只有名字和字数，正文不进历史）：回看时说得清
                # "这条结论当时参考了什么"，而不用把一万字材料存两遍
                "attachments": result.get("attachments") or [],
                # 沿用了本会话早前的材料（这一轮没有新传）。不落库的话，回看时
                # 「这轮没附件，怎么答得出表里第 7 行」就永远解释不清
                "materials_reused": result.get("materials_reused") or 0,
                # 材料值 × 库值的对照（B 档）。必须落库：用户拿材料来核对的
                # 那次，往往就是他最想回头再看一眼的一次
                "material_compare": result.get("material_compare") or [],
                # 外部数据整合结果同理：这是「拿自己的表来核系统」的那一轮，
                # 刷新后对照表消失，等于让他重新传一次文件
                "external": result.get("external") or {},
                # 阶段流水（见 StepLog）：这一轮做过的每一步、各花多久。以前它只
                # 活在 socket 里，刷新即失 —— 而回看时最想知道的常常正是「它到底
                # 查了没有」，不是「它说了什么」。只存事件字段不存文案，中文由前端
                # stepText() 生成，实时和回放共用一份措辞。
                "steps": result.get("steps") or [],
                "usage": result.get("usage") or {},
            },
            reply_to=reply_to,
        )

    def _ask_polish(self, body: dict) -> None:
        """把一句口语提问整理成指标字典认得的问法。只改文本，不落库、不取数。

        为什么不复用 /api/ask：那一问会落会话、调模型、取数、叫参谋，
        副作用一串。而这里的语义是「先别发，看看这句话能不能被听懂」——
        用户可能连着点三次才满意，每次都落一轮会话的话，历史会被草稿淹没。
        """
        text = str(body.get("text") or "").strip()
        if not text:
            return self._json({"ok": False, "error": "text_required"}, 400)

        try:
            result = polish_mod.polish(text, model_ref=body.get("model") or None)
        except ValueError as exc:
            # empty_question / too_long：都是入参问题，不该 500
            return self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001 改写失败也不该影响下一步提问
            return self._json(
                {"ok": False, "error": "polish_failed", "message": str(exc)[:200]}, 500
            )

        return self._json(
            {
                "ok": True,
                "text": result["text"],
                "changed": result["changed"],
                "method": result["method"],
                "applied": result["applied"],
                "candidates": result["candidates"],
                "matched": result["matched"],
                "degraded": result["degraded"],
                "model": result["model"],
            }
        )

    def _converse(
        self,
        question: str,
        thread: dict,
        history: list,
        body: dict,
        atts: list,
        on_step: Any = None,
        should_stop: Any = None,
        recall: list | None = None,
    ) -> dict | None:
        """先走对话层（core/agent.py），由模型自己决定查什么、要不要澄清。

        返回 None 表示这条路没走通，调用方走回原来的问数链路：

        - 没配模型：对话层的前提就是模型，规则链路照旧；
        - 模型一次都没调通、也没查到任何东西：没有可交付的结果，不如交回去。

        带材料也走这里：材料作为数据块进上下文，要核对就拿 `compare_material`
        把材料里的数和库值并列 —— 以前那道「按关键词猜他要不要对照」的分流已经删了。

        这里刻意不吞「已停止」：那是用户主动的操作，得让上层落一条「已停止生成」。
        """
        if not atts and rag_mod.summary_document(question):
            return None  # 按命中文档原文生成摘要，交给 ask() 统一落用量与出处。
        if not agent_mod.available():
            return None
        try:
            res = agent_mod.run(
                question,
                history=history,
                recall=recall,
                model_ref=thread.get("model_ref"),
                person_id=self._person(body),
                expert_ids=_expert_ids(body),
                team=_is_team(body),
                on_step=on_step,
                should_stop=should_stop,
                attachments=atts,
            )
        except ask_mod.TurnCancelled:
            raise
        except Exception:  # noqa: BLE001 对话层是加分项，不能成为单点故障
            traceback.print_exc()
            return None
        # 约会议现在也走对话层（工具面有 draft_meeting，能接着上一轮改）。
        # 但**没解析出草稿就交回老链路**：那句「帮我约个会」在原链路里是确定性的
        # 规则解析，而让模型用一段话回答它，最好的结果是它说办不到，最坏的是它
        # 编一个会议安排。草稿没出来时，宁可用那条更笨但不会编的路。
        if res is not None and meetplan_mod.wants(question) and not res.get("meet_draft"):
            return None
        return res

    def _ask(self, body: dict) -> None:
        try:
            thread, history, question, ctx, atts, reply_to, recall = self._prepare(body)
        except ValueError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)

        # 非流式这条路也要收阶段流水：界面上虽然看不到过程，但落库的 meta.steps
        # 必须和流式一致 —— 同一轮会话，换个入口问就少了「处理过程」，回看起来
        # 像是这一轮系统没做任何事。核心链路一个参数就够（见 _step_pusher）。
        log = StepLog()

        # 「/插件名 参数」：显式调用插件，优先于问数/知识库/资料库链路。
        # known_metrics 带 owner：跨会话记忆按身份取（昨天问过的指标今天接着问），
        # 见 chat.known_metrics —— 只传 thread_id 时退回本会话。
        plugin_cmd = _plugin_command(question)
        if plugin_cmd is not None:
            plugin_id, arg = plugin_cmd
            result = _run_plugin_command(plugin_id, arg, question)
            if result is None:
                # 引擎不可用或调用失败：回落到主链路，别把这条命令静默吞掉
                result = ask_mod.ask(
                    question,
                    history=history,
                    model_ref=thread.get("model_ref"),
                    expert_ids=_expert_ids(body),
                    team=_is_team(body),
                    person_id=self._person(body),
                    known_metrics=chat.known_metrics(
                        thread["id"], owner=self._person(body)
                    ),
                    attachments=atts,
                    on_step=_step_pusher(log),
                    recall=recall,
                )
                result = _harness_fallback(question, result, atts) or result
        else:
            # 先走对话层：模型自己决定查指标、扫台账、翻记录，还是反问一句澄清。
            # 它返回 None（没模型 / 没查通 / 带附件）时才落到原来的单向链路。
            result = self._converse(question, thread, history, body, atts, on_step=_step_pusher(log), recall=recall)
            if result is None:
                result = ask_mod.ask(
                    question,
                    web_fallback=True,
                    history=history,
                    model_ref=thread.get("model_ref"),
                    expert_ids=_expert_ids(body),
                    team=_is_team(body),
                    person_id=self._person(body),
                    known_metrics=chat.known_metrics(
                        thread["id"], owner=self._person(body)
                    ),
                    attachments=atts,
                    on_step=_step_pusher(log),
                    recall=recall,
                )
                # 问数/知识库/资料库都没命中时，用 octop_harness 引擎（含插件工具）兜底。
                # 只在装了 harness 且结果 refused 时才走，否则保持原结果不变。
                fb = _harness_fallback(question, result, atts)
                if fb is not None:
                    result = fb
        # 对话层答了也补一张逐期对照表（走 ask() 时它已经自己带上了）。
        _attach_external(result, atts)
        result["planner_info"] = llm.llm_info()
        # 本轮上下文的裁剪统计。前端在用量行里写出来，让「它怎么把刚才的忘了」
        # 有一个可核对的解释，而不是让人怀疑系统不稳定。
        result["context"] = ctx
        # 落库只留清单，不留全文：材料正文进 prompt 就够，进历史是纯占地
        result["attachments"] = [_att_meta(a) for a in atts if not a.get("archived")]
        result["materials_reused"] = len([a for a in atts if a.get("archived")])
        # 与 /api/ask/stream 同一条约定：处理过程跟着结果走、跟着落库
        log.close_open()
        result["steps"] = log.items
        msg = self._persist_answer(thread["id"], result, reply_to, question)
        # 跨会话记忆：一轮结束就把「关注了什么」沉淀进去（指标/维度/主题），
        # 只记名称不记数值。失败静默，绝不影响这轮回答的返回。
        memory_mod.record(thread["id"], question, result)
        self._json(
            {
                "ok": True,
                "thread_id": thread["id"],
                "message_id": (msg or {}).get("id"),
                "seq": (msg or {}).get("seq"),
                **result,
            }
        )

    def _ask_stream(self, body: dict) -> None:
        try:
            thread, history, question, ctx, atts, reply_to, recall = self._prepare(body)
        except ValueError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)

        # 这一轮的身份证。前端点「停止」时带着它来取消 —— 只认这个，
        # 不认 socket 断没断（关页面和点停止在传输层长得一样，见 _CANCELS 的说明）。
        # 同时它也是续流的句柄：断线后前端拿它回放已经产生的事件。
        # 必须在发响应头之前就建好，下面 X-Turn-Id 要用。
        turn_id = turn_open(thread["id"], self._person(body))

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        # 也放在响应头里：万一第一个事件块就丢了，前端仍然知道该拿哪个 id 去续流。
        # 只靠事件里的 start，断在最前面那一瞬间就彻底接不上了。
        self.send_header("X-Turn-Id", turn_id)
        self.end_headers()
        self.close_connection = True

        # 阶段流水。必须在第一个事件之前建 —— t 的零点是「这一轮开始」，晚建
        # 的话第一段的耗时会偏小，而第一段（解析意图）恰恰是最长的那一段之一。
        log = StepLog()

        # 分管参谋是并发跑的，事件从几个线程同时进来。这一手做三件事：收流水、
        # 落 turn、写 socket —— 三件都不接受交错。写 socket 尤其要紧：两帧同时
        # 往同一个 wfile 里塞，客户端会收到半截 JSON，那一整条流就断了。
        push_lock = threading.Lock()

        def push(payload: dict) -> None:
            with push_lock:
                # 顺手收一条阶段流水（见 StepLog）。放在落日志之前：断线时这一轮仍然
                # 会跑完并落库，流水要跟着一起留下，不能只留给还在接的那个页面。
                log.feed(payload)
                # 先记日志再写 socket：断线时这一步就是唯一能把结果留下的地方。
                # 没有它，重连只能靠「再问一遍」，而那一遍又要重新烧 token。
                seq = turn_push(turn_id, payload)
                frame = f"id: {turn_id}-{seq}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                try:
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    # 客户端中途关页面时 wfile 会抛 BrokenPipe。这一轮仍然跑完并落库
                    # （对应 octop 的「断开不杀 turn」语义），只是没人接了，不该因此报错。
                    pass

        push(
            {
                "type": "start",
                "turn_id": turn_id,
                "thread_id": thread["id"],
                "model_ref": thread.get("model_ref"),
                "turns": len(history) // 2,
            }
        )

        def step(name: str, data: dict) -> None:
            push({"type": name, **data})

        try:
            # 对话层优先（同 /api/ask）：模型自己决定查什么、要不要澄清。
            result = self._converse(
                question,
                thread,
                history,
                body,
                atts,
                on_step=step,
                should_stop=lambda: cancel_requested(turn_id),
                recall=recall,
            )
            if result is None:
                result = ask_mod.ask(
                    question,
                    web_fallback=True,
                    history=history,
                    model_ref=thread.get("model_ref"),
                    on_step=step,
                    expert_ids=_expert_ids(body),
                    team=_is_team(body),
                    person_id=self._person(body),
                    known_metrics=chat.known_metrics(thread["id"], owner=self._person(body)),
                    attachments=atts,
                    should_stop=lambda: cancel_requested(turn_id),
                    recall=recall,
                )
                # 问数/知识库/资料库都没命中时，用 octop_harness 引擎兜底（同 _ask）
                fb = _harness_fallback(question, result, atts)
                if fb is not None:
                    result = fb
            # 同 /api/ask：对话层答了也要有那张逐期对照表。
            _attach_external(result, atts)
            result["planner_info"] = llm.llm_info()
            # 本轮上下文的裁剪统计。前端在用量行里写出来，让「它怎么把刚才的忘了」
            # 有一个可核对的解释，而不是让人怀疑系统不稳定。
            result["context"] = ctx
            # 落库只留清单，不留全文：材料正文进 prompt 就够，进历史是纯占地。
            # 只算**本轮新传**的那几份 —— 会话早前挂着的也进了 prompt，但它们
            # 不是这一轮参考的材料，算进来会让每轮都显示「参考 2 个附件」。
            result["attachments"] = [_att_meta(a) for a in atts if not a.get("archived")]
            # 沿用了早前的材料就单独记一笔：这一轮的答案确实看了那几份，
            # 界面要说出来，否则回看时「这轮没传附件，怎么答得出表里的数」
            result["materials_reused"] = len([a for a in atts if a.get("archived")])
            # 阶段流水跟着这一轮一起回去、一起落库：界面上的「处理过程」那一折
            # 就是它。放 result 里而不是单独推一个事件，是为了让 done / 落库 /
            # 离线快照三条路径拿到的是同一份东西。
            log.close_open()   # 兜底：异常路径上可能还有没发 end 的步骤
            result["steps"] = log.items
            msg = self._persist_answer(thread["id"], result, reply_to, question)
            memory_mod.record(thread["id"], question, result)
            push(
                {
                    "type": "done",
                    "thread_id": thread["id"],
                    "message_id": (msg or {}).get("id"),
                    "seq": (msg or {}).get("seq"),
                    "result": result,
                }
            )
        except ask_mod.TurnCancelled as exc:
            # 停止也要留痕：只落一条 user 提问、没有任何回答，刷新后像是"卡住了"。
            # 落一句明确的「已停止」，并把已经花掉的 token 记上（模型那一步是计费的）。
            #
            # 停在哪一步也要留痕：只写「已停止」的话，回看时分不清是模型没起来就
            # 停了，还是查了五步、答案都快好了才停的。cut=True 让前端把那一步写成
            # 「已中断」而不是「进行中」。
            log.close_open(cut=True)
            msg = chat.append(
                thread["id"],
                "assistant",
                "已停止生成，这一轮没有产出答案。",
                meta={"cancelled": True, "usage": exc.usage or {}, "steps": log.items},
                # 挂到这一轮的问句上：它是这一问的一版"答案"（内容是没有答案），
                # 重答之后它退成候选之一，随时能切回来看当时停在哪一步
                reply_to=reply_to,
            )
            push(
                {
                    "type": "cancelled",
                    "turn_id": turn_id,
                    "thread_id": thread["id"],
                    "message_id": (msg or {}).get("id"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            push({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        finally:
            # 记下「这一轮结束了」。续流的一端靠这个字段决定还要不要继续追问 ——
            # 只按「有没有新事件」判断的话，跑完那一刻会多等一个轮询周期。
            turn_close(turn_id)
            # 这一轮结束了，取消标记留着没有意义；不清的话下次同 key 的请求
            # （虽然 turn_id 是随机的）会白查一次表
            clear_cancel(turn_id)


def main() -> None:
    # 监听地址/端口：命令行 > 环境变量 > 默认。
    # 默认仍然只有 127.0.0.1 —— 单进程、JSON 落盘的架构不适合直接暴露在公网，
    # 对外一律走 Nginx 反代（见 deploy/）。只有确认过网络边界时才用 OCGOV_HOST=0.0.0.0。
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("OCGOV_PORT") or 8090)
    host = os.environ.get("OCGOV_HOST") or "127.0.0.1"

    # 口令引导：代码里没有内置口令（仓库公开，写死的默认口令等于没有口令）。
    # 环境变量 > 已有记录 > 全新安装随机生成一个、只在这里打印一次。
    # 新加身份时这里只会打印新增的那几条（老身份的口令不动）。
    generated = credentials.bootstrap([p["id"] for p in people.all_people()])
    if generated:
        fresh = "首次启动" if len(generated) == len(people.all_people()) else "新身份补口令"
        for pid, pwd in generated.items():
            label = (people.find(pid) or {}).get("name") or pid
            print(f"{fresh}：已生成登录口令 {label}（{pid}） {pwd}", flush=True)
        print(
            "  请记下它。忘了可删除 data/credentials.json 重新生成，"
            "或设置环境变量 OCGOV_PASSWORD 覆盖（后者会重新派生全部口令）。",
            flush=True,
        )
    elif not credentials.has_records():
        print("警告：尚无口令记录，登录会被拒绝。请检查 data/ 目录是否可写。", flush=True)

    # 老会话没有 owner 字段（隔离是后加的）。一次性划给默认身份，而不是当成
    # "所有人可见"——那等于隔离没做；也不是直接丢弃——用户的会话不该莫名消失。
    # 只认「字段缺失」，重复启动不会反复改写。
    claimed = chat.own_orphans(people.resolve(None))

    # 材料库顺手清一遍过期件（120 天没被引用）。放在启动时做而不是每个请求：
    # 这是几毫秒的目录扫描，但每轮都扫一遍没有意义 —— 材料是按天变的。
    dropped = materials_mod.prune()
    if dropped:
        print(f"材料库：清掉 {dropped} 份过期材料", flush=True)

    httpd = ThreadingHTTPServer((host, port), Handler)
    info = modelcfg.llm_info()
    print(f"AI 市长工作台已启动： http://{host}:{port}", flush=True)
    if claimed:
        print(f"会话归属：{claimed} 条历史会话已归入默认身份（{people.resolve(None)}）", flush=True)
    print(f"数据期次 {wb.md.latest_available()}；待披露 {wb.md.pending_periods() or '无'}", flush=True)
    print(
        f"模型 {info['ref'] or '未配置'}（{'可用' if info['available'] else '不可用，问数将退回规则解析'}）",
        flush=True,
    )
    # 提醒巡检：服务在跑才有人替你看表。没配外发通道时它什么都不做（也不会报错），
    # 配了之后每 5 分钟看一眼该发的发了没有。OCGOV_NOTIFY_TICK=0 可关。
    chan = notify_mod.channels_status()
    worker = notify_mod.start_worker()
    print(
        f"提醒巡检 {'已启动（每 5 分钟）' if worker else '已关闭（OCGOV_NOTIFY_TICK=0）'}；"
        f"外发通道：{chan['mode']}",
        flush=True,
    )
    # 项目内置采集调度：服务跑着就按周期抓地方 + 上级，不依赖系统计划任务。
    # 首次启动只记时间，下个周期开始；要马上抓点知识库里的「采集更新」。
    auto_worker = autocrawl_mod.start_worker()
    print(
        "自动采集 "
        + (
            f"已启动（每 {autocrawl_mod.HOURS:g} 小时：地方 → 上级）"
            if auto_worker
            else "已关闭（OCGOV_AUTOCRAWL=0）"
        ),
        flush=True,
    )

    # 检索预热：知识库/法条/资料库的第一问要先算向量与二字组池，实测 1.3 秒；
    # 放到后台线程先做掉，人坐到屏幕前问第一句时就不用等。读的是本地缓存和
    # 派生数据，不写任何东西；失败也不影响服务（那只是「首问慢一点」）。
    def _warm_search() -> None:
        try:
            knowledge_mod.warm()
            law_mod.warm()
            rag_mod.warm()
        except Exception:  # noqa: BLE001 —— 预热不承担可用性
            pass

    threading.Thread(target=_warm_search, name="search-warm", daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)


if __name__ == "__main__":
    main()
