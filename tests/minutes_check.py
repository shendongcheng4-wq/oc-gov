"""会后补录纪要：只给「原文还空着」的会开一次口子，且只开一次。

断言七件事：

1. 待召开的会（kind=plan）可以补录；补完 kind 变 record、status 变 draft；
2. 补录时给的实际召开时间会覆盖预约时间（日程和提醒读的是这个）；
3. 同一场会不能补第二次 —— 原文是核对基准，不是可编辑字段；
4. 已有纪要的记录不能补录（同上，走的是另一条分支）；
5. 已经有事项落了督办的会，补录被拒并说清原因（引文会悬空）；
6. 空正文、不存在的会议各回各的错，不落任何数据；
7. 补录把 parsed_at 归零、items 清空 —— 原文是新的，解析结果也必须是新的。

跑法::

    python tests\\minutes_check.py

用临时 OCGOV_DATA（仓库下的 .tmp_minutes_check，跑完删掉），不碰 data/、不联网。
失败退出码非 0。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".tmp_minutes_check"
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True, exist_ok=True)
os.environ["OCGOV_DATA"] = str(TMP)

for _p in (ROOT / "core", ROOT / "core" / "metrics", ROOT / "core" / "meeting", ROOT / "core" / "oversight"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ledger as meetings  # noqa: E402
import store  # noqa: E402

FAILS: list[str] = []

MINUTES = (
    "12月8日上午，市政府召开第14次常务会议，研究入河排污口整治工作。\n\n"
    "会议明确，由市生态环境局负责，12月20日前完成全市入河排污口排查，报送整治清单。\n"
)


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'OK  ' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def main() -> int:
    meet = meetings.create(
        "市政府第14次常务会议",
        "",
        held_at="2026-12-08 09:00",
        place="市政府三楼会议室",
        host="常务副市长",
        attendees=["市生态环境局", "市水利局"],
        topics=["研究入河排污口整治"],
        kind="plan",
    )
    mid = meet["id"]
    check("计划会建得出来（正文为空）", meet["kind"] == "plan" and not meet["text"], meet["kind"])

    print("[1] 补录：计划会 → 会议记录")
    res = meetings.set_minutes(mid, MINUTES, held_at="2026-12-08 09:30")
    check("补录成功", bool(res.get("ok")), str(res.get("error") or ""))
    one = meetings.get(mid) or {}
    check("正文落库", (one.get("text") or "").startswith("12月8日上午"), (one.get("text") or "")[:12])
    check("kind 变 record", one.get("kind") == "record", str(one.get("kind")))
    check("status 变 draft（待解析）", one.get("status") == "draft", str(one.get("status")))
    check("原文来源记成 manual", one.get("text_source") == "manual", str(one.get("text_source")))
    check("实际时间覆盖预约时间", one.get("held_at") == "2026-12-08 09:30", str(one.get("held_at")))
    check("补录不动参会单位", one.get("attendees") == ["市生态环境局", "市水利局"], str(one.get("attendees")))

    print("[2] 只开一次")
    again = meetings.set_minutes(mid, "另一版纪要")
    check("同一场会不能补第二次", not again.get("ok"), str(again.get("error") or ""))
    check("拒绝原因说清是原文已有", "已经有纪要原文" in str(again.get("error") or ""), str(again.get("error") or ""))
    check("正文没被第二版覆盖", (meetings.get(mid) or {}).get("text") == one.get("text"), "")

    print("[3] 已有纪要的记录同样拒绝")
    rec = meetings.create("另一场会", "原来就有的纪要正文。", held_at="2026-12-09 09:00")
    r2 = meetings.set_minutes(rec["id"], "想换一版")
    check("记录不能补录", not r2.get("ok"), str(r2.get("error") or ""))
    check("正文保持原样", (meetings.get(rec["id"]) or {}).get("text") == "原来就有的纪要正文。", "")

    print("[4] 已落督办的会不给补")
    parsed = {
        "items": [
            {
                "title": "完成入河排污口排查",
                "assignee": "市生态环境局",
                "deadline": "2026-12-20",
                "standard": "报送整治清单",
                "quote": "由市生态环境局负责，12月20日前完成全市入河排污口排查",
                "confidence": "high",
                "verify": {"status": "ok", "issues": []},
            }
        ]
    }
    saved = meetings.save_parse(mid, parsed)
    check("解析结果落库", bool(saved.get("ok")), str(saved.get("error") or ""))

    def _commit_one(doc: dict) -> dict:
        # 不跑真实落库（那要建督办事件链），只把引文变成「已落督办」的状态，
        # 验的是补录这一侧认不认这个状态。
        for m in doc["meetings"]:
            if m["id"] == mid:
                m["items"][0]["oversight_id"] = "DB2026-9999"
        return doc

    store.update("meetings", _commit_one, default={"version": 1, "seq": 0, "meetings": []})

    def _clear_text(doc: dict) -> dict:
        # 造一个「已落督办但正文被清空」的极端状态：真实流程到不了这儿，
        # 但守卫要按顺序判 —— 先看已落督办，再看有没有原文。
        for m in doc["meetings"]:
            if m["id"] == mid:
                m["text"] = ""
        return doc

    store.update("meetings", _clear_text, default={"version": 1, "seq": 0, "meetings": []})
    r3 = meetings.set_minutes(mid, MINUTES)
    check("已落督办的会拒绝补录", not r3.get("ok"), str(r3.get("error") or ""))
    check("拒绝原因说清引文会悬空", "引文" in str(r3.get("error") or ""), str(r3.get("error") or ""))

    print("[5] 空正文与不存在的会")
    plan2 = meetings.create("第三次会", "", held_at="2026-12-10 09:00", kind="plan")
    r4 = meetings.set_minutes(plan2["id"], "   ")
    check("空正文被拒", not r4.get("ok"), str(r4.get("error") or ""))
    check("空正文不改变 kind", (meetings.get(plan2["id"]) or {}).get("kind") == "plan", "")
    r5 = meetings.set_minutes("MT1999-0001", MINUTES)
    check("不存在的会回 meeting_not_found", r5.get("error") == "meeting_not_found", str(r5.get("error") or ""))

    print("[6] 补录后解析状态归零")
    plan3 = meetings.create("第四次会", "", held_at="2026-12-11 09:00", kind="plan")
    meetings.set_minutes(plan3["id"], MINUTES)
    m3 = meetings.get(plan3["id"]) or {}
    check("parsed_at 为空", not m3.get("parsed_at"), str(m3.get("parsed_at")))
    check("items 清空", (m3.get("items") or []) == [], str(len(m3.get("items") or [])))
    check("brief 里 item_count 为 0", meetings.brief(m3).get("item_count") == 0, "")

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: " + " / ".join(FAILS))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    code = main()
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
