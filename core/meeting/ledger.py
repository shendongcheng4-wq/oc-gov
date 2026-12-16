"""会议台账：会议主档 + 议定事项 + 落督办。

数据形状（`data/meetings.json`）：

    {"version": 1, "seq": 3, "meetings": [
        {"id": "MT2026-0001", "title": "...", "held_at": "2026-11-02 09:00",
         "host": "市长", "attendees": ["市发改委", ...], "source": "manual",
         "text": "会议记录原文", "status": "parsed", "items": [
            {"id": "MI-01", "title": "...", "assignee": "...", "deadline": "...",
             "standard": "...", "quote": "...", "verify": {...}, "oversight_id": null}
         ]}
    ]}

三个约束，都是有意的：

1. **原文不可变**。解析后改原文等于换了核对基准，已通过校验的引文会全部失效。
   要改就得重新解析，这里直接拒绝。
2. **已落库的事项不可重新抽取**。督办台账里已经有的事件链不能被一次重新解析抹掉。
3. **落库是显式动作**，不在解析时自动发生。`verify.status == "ok"` 只是"可以落"，
   不是"已经落"——人工勾选这一步不能省。

存储走 `core/store.py`（全量替换 + 文件锁），和其他运行时数据保持一致。
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Any

import people
import store
from extract import known_units, verify_item

import oversight as ov

FILE = "meetings"
VERSION = 1


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _issued_at(m: dict[str, Any]) -> str:
    """落督办时的「交办时间」：能取到会期就用会期，否则返回空串（由督办侧取现在）。

    补录历史纪要时不能拿今天当交办时间 —— 那会生成"12 月 8 日交办、要求 11 月
    22 日前完成"这种自相矛盾的账，而这件事本来 11 月 1 日就交办了。会期取不到、
    解析不了、或者还在未来（计划会还没开就落库），都退回现在：宁可时间不准，
    也不要一条未来的交办时间。
    """
    held = str(m.get("held_at") or "").strip()
    if not held:
        return ""
    try:
        dt = datetime.fromisoformat(held)
    except ValueError:
        return ""
    return held if dt <= datetime.now() else ""


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "seq": 0, "meetings": []}


def _doc() -> dict[str, Any]:
    d = store.read_strict(FILE, _empty())
    if not isinstance(d, dict) or not isinstance(d.get("meetings"), list):
        raise ValueError("会议存档结构异常")
    d.setdefault("version", VERSION)
    d.setdefault("seq", len(d["meetings"]))
    return d


def _find(doc: dict, mid: str) -> dict | None:
    return next((m for m in doc["meetings"] if m.get("id") == mid), None)


def _counts(m: dict) -> dict[str, int]:
    items = m.get("items") or []
    return {
        "items": len(items),
        "committed": sum(1 for i in items if i.get("oversight_id")),
        "needs_review": sum(1 for i in items if (i.get("verify") or {}).get("status") == "needs_review"),
    }


def brief(m: dict) -> dict[str, Any]:
    c = _counts(m)
    return {
        "id": m["id"],
        "title": m.get("title") or "",
        "kind": m.get("kind") or "record",
        "held_at": m.get("held_at") or "",
        "host": m.get("host") or "",
        "attendees": m.get("attendees") or [],
        "place": m.get("place") or "",
        "topics": m.get("topics") or [],
        "source": m.get("source") or "manual",
        "status": m.get("status") or "draft",
        # 线上会议（腾讯会议）的绑定信息。没有就是 None，不编一个空对象 ——
        # 界面靠「有没有这个键」区分「没接」和「接了但没建成功」。
        "online": m.get("online") or None,
        # 原文从哪来：manual（人写的）/ wemeet（转写拉下来的）。
        # 这个字段决定「能不能被下一次转写覆盖」——见 set_transcript()。
        "text_source": m.get("text_source") or "manual",
        # 哪一条问答产出这场会（幂等键，也用来在会话回放里标「已建会」）
        "from_message": m.get("from_message") or "",
        "created_at": m.get("created_at"),
        "parsed_at": m.get("parsed_at"),
        "item_count": c["items"],
        "committed_count": c["committed"],
        "needs_review_count": c["needs_review"],
    }


def list_meetings() -> list[dict[str, Any]]:
    doc = _doc()
    # 新会议在前：开会的人关心的是"最近这次会"，不是"第一次会"。
    # created_at 只精确到分钟，同一分钟连建两场会时排序键会相等，而 sorted 是稳定排序
    # —— 相等就保持原顺序，结果「最近一场」反而选到旧的那场。补个 id 作次级键兜住。
    return [
        brief(m)
        for m in sorted(
            doc["meetings"],
            key=lambda x: (x.get("created_at") or "", x.get("id") or ""),
            reverse=True,
        )
    ]


def get(mid: str) -> dict[str, Any] | None:
    """取一条完整会议。

    `online` / `text_source` 是后加的字段，老数据里没有。这里补默认值而不是让
    调用方各自 `m.get(...) or ...`：接口返回的形状要稳定，前端才敢直接读。
    """
    m = _find(_doc(), mid)
    if m is None:
        return None
    out = dict(m)
    out.setdefault("online", None)
    out.setdefault("text_source", "manual")
    return out


def create(
    title: str,
    text: str,
    *,
    held_at: str = "",
    host: str = "",
    attendees: list[str] | None = None,
    source: str = "manual",
    kind: str = "record",
    place: str = "",
    topics: list[str] | None = None,
    from_message: str = "",
    planned_by: str = "",
) -> dict[str, Any]:
    """建一场会。

    两种 kind，语义完全不同，不能混：

    - `record`（会后记录）：正文是纪要原文，必填。没有原文就无从核对引文，
      后面「解析议定事项 → 落督办」整条链都挂在原文上。
    - `plan`（待召开的会）：正文允许为空（还没开，哪来的纪要），但**必须有时间**
      —— 没有时间的会议进不了日程，也提醒不了谁。

    把预约的会也放这个文件里，是刻意的：日程、会前提醒读的都是 `list_meetings()`
    的 `held_at`，只要进同一张表，那两处一行都不用改就能用。另起一个实体，
    就得让日程和提醒各吃两套数据源，迟早对不上。
    """
    title = (title or "").strip()
    text = (text or "").strip()
    if kind not in ("record", "plan"):
        raise ValueError(f"未知的会议类型：{kind}")
    if not title:
        raise ValueError("会议标题不能为空。")
    if kind == "record":
        if not text:
            raise ValueError("会议记录正文不能为空——没有原文就无从核对引文。")
    else:
        if not (held_at or "").strip():
            raise ValueError("预约会议必须写明时间——没有时间进不了日程，也没法提醒。")

    box: dict[str, Any] = {}

    def _do(doc: dict) -> dict:
        if not isinstance(doc.get("meetings"), list):
            raise ValueError("会议存档结构异常，保留原文件")
        year = date.today().year
        used = [
            int(m["id"].split("-")[1])
            for m in doc["meetings"]
            if str(m.get("id", "")).startswith(f"MT{year}-") and m["id"].split("-")[1].isdigit()
        ]
        # 保留历史最大值，删除最后一场会议也不回收编号。
        doc["seq"] = max(int(doc.get("seq", 0)), max(used, default=0)) + 1
        meeting = {
            "id": f"MT{year}-{doc['seq']:04d}",
            "title": title,
            "kind": kind,
            "held_at": (held_at or _now()).strip(),
            "host": (host or "").strip(),
            "attendees": [a.strip() for a in (attendees or []) if str(a).strip()],
            "place": (place or "").strip(),
            "topics": [t.strip() for t in (topics or []) if str(t).strip()],
            "source": source,
            "text": text,
            # 原文从哪来（人写的 / 腾讯会议转写）。set_transcript() 靠它决定能不能覆盖
            "text_source": "manual",
            # 线上会议绑定信息，没接腾讯会议时是 None
            "online": None,
            # 待召开的会不该有「待解析」这个状态：还没开，没有东西可解析
            "status": "planned" if kind == "plan" else "draft",
            "created_at": _now(),
            "parsed_at": None,
            "model_ref": None,
            "warnings": [],
            "items": [],
            # 幂等键：同一条问答里的同一张草稿卡，只能变成一场会
            "from_message": from_message,
            "planned_by": planned_by,
        }
        doc["meetings"].append(meeting)
        box["meeting"] = meeting
        return doc

    store.update(FILE, _do, default=_empty())
    return dict(box["meeting"])


def delete(mid: str) -> bool:
    box = {"ok": False}

    def _do(doc: dict) -> dict:
        # 迁移缺少序号字段的旧存档，删除前先保留最高编号。
        doc["seq"] = max([int(doc.get("seq", 0))] + [
            int(m["id"].split("-")[-1]) for m in doc["meetings"]
            if str(m.get("id", "")).split("-")[-1].isdigit()
        ])
        doc["notice_seq"] = max([int(doc.get("notice_seq", 0))] + [
            int(n["id"].split("-")[-1]) for m in doc["meetings"]
            for n in m.get("notices", []) if str(n.get("id", "")).split("-")[-1].isdigit()
        ])
        before = len(doc["meetings"])
        doc["meetings"] = [m for m in doc["meetings"] if m.get("id") != mid]
        box["ok"] = len(doc["meetings"]) < before
        return doc

    store.update(FILE, _do, default=_empty())
    return box["ok"]


def save_parse(mid: str, parsed: dict[str, Any]) -> dict[str, Any]:
    """把抽取结果落到会议记录上。items 整体替换。"""
    box: dict[str, Any] = {"ok": False}

    def _do(doc: dict) -> dict:
        m = _find(doc, mid)
        if m is None:
            box["error"] = "meeting_not_found"
            return doc
        if (m.get("kind") or "record") == "plan":
            # 待召开的会没有纪要原文 —— 这时候「解析」只能解析出模型编的东西
            box["error"] = "这是一场还没召开的会，没有原文可解析。开完把纪要粘进正文再来解析。"
            return doc
        if any(i.get("oversight_id") for i in (m.get("items") or [])):
            box["error"] = "已经落过督办，不能重新抽取——督办台账里的事件链会被打乱。"
            return doc
        m["items"] = [
            {
                "id": f"MI-{i:02d}",
                "title": it["title"],
                "assignee": it.get("assignee"),
                "deadline": it.get("deadline"),
                "standard": it.get("standard"),
                "quote": it.get("quote"),
                "confidence": it.get("confidence") or "low",
                "verify": it.get("verify") or {"status": "needs_review", "issues": []},
                "oversight_id": None,
            }
            for i, it in enumerate(parsed.get("items") or [], 1)
        ]
        for it in m["items"]:
            it["manual"] = []
        m["status"] = "parsed"
        m["parsed_at"] = _now()
        m["model_ref"] = parsed.get("model_ref")
        m["warnings"] = parsed.get("warnings") or []
        box["ok"] = True
        box["meeting"] = m
        return doc

    store.update(FILE, _do, default=_empty())
    return box


ALLOWED_PATCH = ("title", "assignee", "deadline", "standard")


# --------------------------------------------------------------------------
# 腾讯会议：绑定会议号 / 把转写落成原文
# --------------------------------------------------------------------------
def set_online(mid: str, online: dict[str, Any]) -> dict[str, Any]:
    """把腾讯会议的会议号与入会链接挂到这场会上。

    可以重复调用：重新预约就覆盖上一次（旧会议号在腾讯会议那边仍然有效，我们
    这边只记最新一次 —— 记两场会反而让人不知道该进哪一个）。
    """
    box: dict[str, Any] = {"ok": False}

    def _do(doc: dict) -> dict:
        m = _find(doc, mid)
        if m is None:
            box["error"] = "meeting_not_found"
            return doc
        old = m.get("online") or {}
        m["online"] = {
            "platform": "wemeet",
            "meeting_id": str(online.get("meeting_id") or ""),
            "meeting_code": str(online.get("meeting_code") or ""),
            "join_url": str(online.get("join_url") or ""),
            "password": str(online.get("password") or ""),
            "subject": str(online.get("subject") or m.get("title") or ""),
            "start_time": str(online.get("start_time") or ""),
            "end_time": str(online.get("end_time") or ""),
            "bound_at": _now(),
            # 重新预约时，上一场的录制信息就作废了
            "record_file_id": old.get("record_file_id") if old.get("meeting_id") == str(online.get("meeting_id") or "") else "",
            "transcript_at": old.get("transcript_at") if old.get("meeting_id") == str(online.get("meeting_id") or "") else None,
        }
        box["ok"] = True
        box["meeting"] = m
        return doc

    store.update(FILE, _do, default=_empty())
    return box


def set_transcript(mid: str, text: str, *, record_file_id: str = "",
                   truncated: bool = False) -> dict[str, Any]:
    """把腾讯会议的录制转写落成会议原文。

    「原文不可变」这条规则在这里照样有效，只开一个**窄口子**：如果原文本身就是
    转写拉下来的（`text_source == "wemeet"`），允许重拉覆盖 —— 转写可能分页、
    可能第一次没生成完。但：

    - 已经有人工粘贴的原文（`text_source != "wemeet"`）→ 拒绝。人和接口各写一版，
      下一轮解析到底以哪版为准就说不清了。
    - 已经有事项落了督办 → 拒绝。原文一换，那些引文就悬空了。
    - 已解析出的事项可以重来（它们是同一份转写的产物），但要如实告诉调用方
      「重置了几条」，别让人以为还在。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "空转写不能当原文。"}
    box: dict[str, Any] = {"ok": False, "replaced_items": 0}

    def _do(doc: dict) -> dict:
        m = _find(doc, mid)
        if m is None:
            box["error"] = "meeting_not_found"
            return doc
        committed = [i for i in (m.get("items") or []) if i.get("oversight_id")]
        if committed:
            box["error"] = (
                f"这场会已经有 {len(committed)} 条事项落了督办，换原文会让那些引文悬空。"
                "要重来请新建一场会议。"
            )
            return doc
        existing = (m.get("text") or "").strip()
        if existing and (m.get("text_source") or "manual") != "wemeet":
            box["error"] = (
                "这场会已经有手工填写的原文，不能被转写覆盖。"
                "要改用转写，请新建一场会再拉。"
            )
            return doc

        dropped = len(m.get("items") or [])
        if dropped:
            m["items"] = []
            box["replaced_items"] = dropped
        m["text"] = text
        m["text_source"] = "wemeet"
        # 开了会、有了原文，它就不再是「待召开」了
        m["kind"] = "record"
        m["status"] = "draft"
        m["parsed_at"] = None
        online = dict(m.get("online") or {})
        online.update({
            "platform": "wemeet",
            "record_file_id": str(record_file_id or ""),
            "transcript_at": _now(),
            "transcript_chars": len(text),
            "transcript_truncated": bool(truncated),
        })
        m["online"] = online
        # 旧提醒（比如上一次截断）不能留着让人以为这次也截断了
        m["warnings"] = [w for w in (m.get("warnings") or []) if "截断" not in str(w)]
        if truncated:
            m["warnings"].append(
                f"转写过长，落库时截到 {len(text)} 字；解析只读前 12000 字，完整内容请回腾讯会议查。"
            )
        box["ok"] = True
        box["meeting"] = m
        return doc

    store.update(FILE, _do, default=_empty())
    return box


def set_minutes(mid: str, text: str, *, held_at: str = "") -> dict[str, Any]:
    """会后补录纪要：把一场「待召开」的会补成会议记录。

    为什么需要这个口子：会是在系统里约的（`kind == "plan"`），开完人手里有纪要，
    却没有地方可粘 —— 之前那句「开完把纪要粘进正文」在界面上是句空话，只能
    绕回「新建会议记录」再建一场，于是同一场会出现两条记录，日程和督办各挂一边。

    **「原文不可变」说的是写完不能改，不是不能写。** 一场还空着原文的会，
    补录一次不算改，所以这里只开这一个窄口子：

    - 原文已经有字（人写的或转写拉的）→ 拒绝。两版原文并存，下一轮解析以哪版
      为准就说不清了；要换版本请新建一场会。
    - 已经有事项落了督办 → 拒绝。原文一换，那些已通过的引文就悬空了。
    - 补完之后 `kind` 变 `record`、`status` 变 `draft`，`parsed_at` 归零：
      原文是新的，解析结果也必须是新的（`items` 一并清空，虽然计划会本来也没有）。

    `held_at` 传了才会改 —— 预约的 9:00 和实际开会的时间经常不是一回事，
    补录的时候顺带把它改对，日程和会前提醒读的才是实际时间。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "会议记录正文不能为空——没有原文就无从核对引文。"}
    box: dict[str, Any] = {"ok": False}

    def _do(doc: dict) -> dict:
        m = _find(doc, mid)
        if m is None:
            box["error"] = "meeting_not_found"
            return doc
        committed = [i for i in (m.get("items") or []) if i.get("oversight_id")]
        if committed:
            box["error"] = (
                f"这场会已经有 {len(committed)} 条事项落了督办，换原文会让那些引文悬空。"
                "要重来请新建一场会议。"
            )
            return doc
        if (m.get("text") or "").strip():
            box["error"] = (
                "这场会已经有纪要原文，不能再补录一次。"
                "原文是按核对基准用的，改它等于把已通过的校验作废；要换版本请新建一场会。"
            )
            return doc

        m["text"] = text
        m["text_source"] = "manual"
        # 开了会、有了原文，它就不再是「待召开」了
        m["kind"] = "record"
        m["status"] = "draft"
        m["parsed_at"] = None
        m["items"] = []
        if (held_at or "").strip():
            m["held_at"] = held_at.strip()
        box["ok"] = True
        box["meeting"] = m
        return doc

    store.update(FILE, _do, default=_empty())
    return box


def update_item(mid: str, iid: str, patch: dict[str, Any]) -> dict[str, Any]:
    """人工修正一条事项，改完**原地重新校验**。

    只允许改 title / assignee / deadline / standard，不允许改 quote —— 引文是
    核对基准，人能改引文就等于人能把校验关掉。要换引文就重新解析。
    """
    box: dict[str, Any] = {"ok": False}

    def _do(doc: dict) -> dict:
        m = _find(doc, mid)
        if m is None:
            box["error"] = "meeting_not_found"
            return doc
        item = next((i for i in (m.get("items") or []) if i.get("id") == iid), None)
        if item is None:
            box["error"] = "item_not_found"
            return doc
        if item.get("oversight_id"):
            box["error"] = "已落督办的事项不能再改，请到督办台账里操作。"
            return doc
        for key in ALLOWED_PATCH:
            if key in patch:
                value = patch[key]
                item[key] = (str(value).strip() or None) if key in ("assignee", "deadline") else str(value or "").strip()
                if key not in item.setdefault("manual", []):
                    item["manual"].append(key)
        item["verify"] = verify_item(
            item,
            m.get("text") or "",
            units=known_units(),
            manual=set(item.get("manual") or []),
        )
        box["ok"] = True
        box["item"] = item
        return doc

    store.update(FILE, _do, default=_empty())
    return box


def commit(mid: str, item_ids: list[str], actor: str = "市政府办") -> dict[str, Any]:
    """把选中的事项写进督办台账。

    先全量校验再动手：任何一条不满足条件就整体拒绝，避免"写进去一半"——
    督办台账是有人真的要去办的东西，半截写入比不写更难收拾。
    """
    with ov.creation_batch(FILE) as publish:
        return _commit_items(mid, item_ids, actor, publish)


def _commit_items(mid: str, item_ids: list[str], actor: str, publish) -> dict[str, Any]:
    doc = _doc()
    m = _find(doc, mid)
    if m is None:
        return {"ok": False, "error": "meeting_not_found"}

    wanted = list(dict.fromkeys(str(i) for i in (item_ids or [])))
    if not wanted:
        return {"ok": False, "error": "没有选择要落库的事项。"}

    by_id = {i["id"]: i for i in (m.get("items") or [])}
    chosen: list[dict] = []
    problems: list[dict[str, str]] = []
    already: list[str] = []

    for iid in wanted:
        item = by_id.get(iid)
        if item is None:
            problems.append({"id": iid, "error": "这条事项不存在。"})
            continue
        if item.get("oversight_id"):
            already.append(item["oversight_id"])
            continue
        status = (item.get("verify") or {}).get("status")
        if status != "ok":
            reasons = "；".join(i.get("detail", "") for i in (item.get("verify") or {}).get("issues") or [])
            problems.append({"id": iid, "error": reasons or "未通过校验。"})
            continue
        chosen.append(item)

    if problems:
        return {"ok": False, "error": "有事项未通过校验，一条都没写入。", "problems": problems}
    if not chosen:
        return {"ok": True, "created": [], "skipped": already, "note": "选中的事项都已落过督办。"}

    created: list[dict[str, str]] = []
    held = _issued_at(m)
    for item in chosen:
        # 时限已过 = 事后补录历史纪要（原文就这么写的，校验只给了 warn）。
        # 这种事项按原时限落库、按会期算交办时间，台账上如实显示为逾期；
        # 具体理由见 oversight.create_item 的 allow_past。
        try:
            past = date.fromisoformat(str(item.get("deadline") or "")) < ov.today()
        except ValueError:
            past = False
        res = ov.create_item(
            title=item["title"],
            assignee=item["assignee"],
            deadline=item["deadline"],
            standard=item["standard"],
            source=f"会议：{m.get('title') or m['id']}",
            source_ref=m["id"],
            priority="一般",
            actor=actor,
            issued_at=held,
            allow_past=past,
        )
        if not res.get("ok"):
            return {
                "ok": False,
                "error": f"写督办时被拒绝：{res.get('error')}",
                "created": [],
                "problems": [{"id": item["id"], "error": str(res.get("error"))}],
            }
        created.append({"item_id": item["id"], "oversight_id": res["item_id"], "title": item["title"]})

    # 回填督办号
    lookup = {c["item_id"]: c["oversight_id"] for c in created}

    for it in m["items"]:
        if it["id"] in lookup:
            it["oversight_id"] = lookup[it["id"]]
    if all(i.get("oversight_id") for i in m["items"]):
        m["status"] = "committed"
    publish(doc)
    return {
        "ok": True,
        "created": created,
        "skipped": already,
        "status": m.get("status"),
        "counts": _counts(m),
    }


# --------------------------------------------------------------------------
# 会议通知：发给参会单位（站内信）
# --------------------------------------------------------------------------
# 和提醒的区别（这条边界改之前先想清楚）：
#
# - 提醒是**派生**的：今天算出来有就有，明天没催了就没，正文跟着台账走。
# - 通知是**发出**的：正文在发出那一刻冻结（`text` + `sha`），此后会议怎么改都
#   不改已发出去的那一版 —— 收件人手上拿着的是凭证，不是实时视图。
#
# 所以通知落进 `meetings.json`，而不是塞进 notify.RULES 的派生列表。


def _clean(values: Any) -> list[str]:
    out: list[str] = []
    for v in values or []:
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return out


def recipients(m: dict[str, Any]) -> dict[str, Any]:
    """这场会的通知该发给谁。

    参会单位 = 单位名（"市发改委"），而能收消息的是**账号**。两边的对应关系不在
    这里另建一张表：`people.PEOPLE` 里每个账号本来就挂着 `units`，单位账号只有
    自己那一格，分管领导挂着分管的几格。用同一份数据判，才不会出现「日程里有
    这场会、通知却收不到」。

    另外两处必须如实说：
    - 主持人按职务认（"常务副市长"），他可能不挂在任何参会单位上；
    - 参会单位里没有账号的（如市委宣传部），站内信发不到，写进 `uncovered`
      让发文的人自己补，不假装都发了。
    """
    attendees = _clean(m.get("attendees"))
    host = str(m.get("host") or "").strip()
    squad = getattr(people, "PEOPLE", ())

    targets: list[dict[str, str]] = []
    for p in squad:
        pid = str(p.get("id") or "").strip()
        if not pid:
            continue
        units = _clean(p.get("units"))
        hit = [u for u in units if u in attendees]
        if hit:
            targets.append({"person": pid, "name": str(p.get("name") or pid), "unit": hit[0], "why": "参会单位"})
        elif host and host == str(p.get("post") or "").strip():
            targets.append({"person": pid, "name": str(p.get("name") or pid), "unit": "", "why": "主持会议"})

    covered = {u for p in squad for u in _clean(p.get("units"))}
    uncovered = [a for a in attendees if a not in covered]

    warnings: list[str] = []
    if not attendees:
        warnings.append("没有填参会单位：通知只留档，没有投递对象。")
    if uncovered:
        warnings.append("、".join(uncovered) + " 没有系统账号，站内信发不到，需要另行通知。")

    return {
        "people": targets,
        # 单位去重：分管领导和单位账号可能命中同一个参会单位，写两遍会让回执
        # 看起来像发了两份给同一家。
        "units": _clean([t["unit"] for t in targets if t["unit"]]),
        "uncovered": uncovered,
        "warnings": warnings,
    }


def _notice_brief(n: dict[str, Any], *, with_text: bool = False) -> dict[str, Any]:
    reads = [r for r in (n.get("reads") or []) if r.get("person")]
    out = {
        "id": n["id"],
        "title": n.get("title") or "",
        "sent_at": n.get("sent_at") or "",
        "sent_by": n.get("sent_by") or "",
        "sent_by_name": n.get("sent_by_name") or n.get("sent_by") or "",
        "issuer": n.get("issuer") or "",
        "held_at": n.get("held_at") or "",
        "place": n.get("place") or "",
        "to_people": list(n.get("to_people") or []),
        "to_units": list(n.get("to_units") or []),
        "uncovered": list(n.get("uncovered") or []),
        "warnings": list(n.get("warnings") or []),
        "read_count": len(reads),
        "total": len(n.get("to_people") or []),
        "reads": [{"person": r["person"], "at": r.get("at") or ""} for r in reads],
        "sha": n.get("sha") or "",
    }
    if with_text:
        out["text"] = n.get("text") or ""
    return out


@store.serialized(FILE)
def send_notice(
    mid: str,
    *,
    text: str,
    title: str = "",
    issuer: str = "",
    held_at: str = "",
    place: str = "",
    by: str = "",
    by_name: str = "",
) -> dict[str, Any]:
    """把一版通知正文发给参会单位，落一条不会变的记录。

    同一天、同一版正文、同一批收件人再点一次「发送」不会堆第二条 —— 手抖点两下
    不该让单位收件箱里出现两封一模一样的通知。换了正文或改了参会单位就是新的一条
    （那确实是一次新的通知）。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "通知正文是空的，没什么可发的。"}

    doc = _doc()
    m = _find(doc, mid)
    if m is None:
        return {"ok": False, "error": "meeting_not_found"}

    rc = recipients(m)
    targets = [t["person"] for t in rc["people"]]
    sha = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    today = date.today().isoformat()

    prev = next(
        (
            n
            for n in (m.get("notices") or [])
            if n.get("sha") == sha
            and sorted(n.get("to_people") or []) == sorted(targets)
            and str(n.get("sent_at") or "").startswith(today)
        ),
        None,
    )
    if prev is not None:
        return {
            "ok": True,
            "repeated": True,
            "notice": _notice_brief(prev, with_text=True),
            "message": "今天已经给同一批单位发过这一版正文，没有重复发送。",
        }

    box: dict[str, Any] = {"ok": False}

    def _do(d: dict) -> dict:
        mm = _find(d, mid)
        if mm is None:
            box["error"] = "meeting_not_found"
            return d
        year = date.today().year
        used = [
            int(str(n.get("id", "")).split("-")[1])
            for mm2 in d["meetings"]
            for n in (mm2.get("notices") or [])
            if str(n.get("id", "")).startswith(f"MN{year}-") and str(n.get("id", "")).split("-")[1].isdigit()
        ]
        seq = max(int(d.get("notice_seq", 0)), max(used, default=0)) + 1
        d["notice_seq"] = seq
        record = {
            "id": f"MN{year}-{seq:04d}",
            "meeting_id": mid,
            "title": title or (mm.get("title") or ""),
            # 正文与指纹：发出即冻结。后来改了会议时间地点，已发的这一版不变。
            "text": text,
            "sha": sha,
            "issuer": issuer,
            "held_at": held_at or (mm.get("held_at") or ""),
            "place": place or (mm.get("place") or ""),
            "to_people": targets,
            "to_units": rc["units"],
            "uncovered": rc["uncovered"],
            "warnings": rc["warnings"],
            "sent_at": _now(),
            "sent_by": by,
            "sent_by_name": by_name or by,
            "reads": [],
        }
        mm.setdefault("notices", []).append(record)
        box["ok"] = True
        box["notice"] = record
        return d

    store.update(FILE, _do, default=_empty())
    if not box.get("ok"):
        return {"ok": False, "error": box.get("error") or "send_failed"}
    return {"ok": True, "repeated": False, "notice": _notice_brief(box["notice"], with_text=True)}


def mark_notice_read(nid: str, person_id: str) -> dict[str, Any]:
    """收件人点开了通知。同一个人重复打开只记第一次。

    只认 `to_people` 里的人：不是发给他的通知，读了也不该进回执 —— 否则
    发文的人会看到一个没被通知到的单位「已读」。
    """
    pid = str(person_id or "").strip()
    box: dict[str, Any] = {"ok": False}

    def _do(doc: dict) -> dict:
        for m in doc.get("meetings") or []:
            for n in m.get("notices") or []:
                if n.get("id") != nid:
                    continue
                box["found"] = True
                if pid not in (n.get("to_people") or []):
                    box["error"] = "not_recipient"
                    return doc
                reads = n.setdefault("reads", [])
                if not any(str(r.get("person")) == pid for r in reads):
                    reads.append({"person": pid, "at": _now()})
                box["ok"] = True
                box["notice"] = n
                return doc
        return doc

    store.update(FILE, _do, default=_empty())
    if not box.get("ok"):
        if box.get("error") == "not_recipient":
            return {"ok": False, "error": "这条通知不是发给你的。"}
        return {"ok": False, "error": "notice_not_found"}
    return {"ok": True, "notice": _notice_brief(box["notice"])}


def notices_for_person(person_id: str) -> list[dict[str, Any]]:
    """发给这个人的通知（新的在前）。通知不按天消失，读没读由 `reads` 说了算。"""
    pid = str(person_id or "").strip()
    if not pid:
        return []
    out: list[dict[str, Any]] = []
    for m in _doc()["meetings"]:
        for n in m.get("notices") or []:
            if pid not in (n.get("to_people") or []):
                continue
            one = _notice_brief(n, with_text=True)
            one["meeting_id"] = m.get("id") or ""
            one["meeting_title"] = m.get("title") or ""
            one["read_at"] = next(
                (str(r.get("at") or "") for r in (n.get("reads") or []) if str(r.get("person")) == pid),
                "",
            )
            out.append(one)
    out.sort(key=lambda x: (x.get("sent_at") or "", x.get("id") or ""), reverse=True)
    return out


def notices_for_meeting(mid: str) -> list[dict[str, Any]]:
    """这场会发过哪几版通知、谁读了。给发文的人看回执用。"""
    m = _find(_doc(), mid)
    if m is None:
        return []
    out: list[dict[str, Any]] = []
    for n in m.get("notices") or []:
        one = _notice_brief(n, with_text=True)
        one["meeting_id"] = mid
        out.append(one)
    out.sort(key=lambda x: (x.get("sent_at") or "", x.get("id") or ""), reverse=True)
    return out


def stats() -> dict[str, int]:
    doc = _doc()
    meetings = doc["meetings"]
    return {
        "meetings": len(meetings),
        "parsed": sum(1 for m in meetings if m.get("status") in ("parsed", "committed")),
        "items": sum(len(m.get("items") or []) for m in meetings),
        "committed": sum(1 for m in meetings for i in (m.get("items") or []) if i.get("oversight_id")),
    }
