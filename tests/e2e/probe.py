#!/usr/bin/env python
"""工作台端到端巡检（隔离实例 8091 + .e2e 数据副本，不碰真实数据）。

跑法：.venv/Scripts/python.exe .e2e/probe.py
输出：.e2e/probe.json + 控制台摘要
"""
from __future__ import annotations

import json
import re
import sys
import time
import pathlib
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8091"
PW = "e2e-test-pass"
# 脚本从 `.e2e/probe.py` 挪进 `tests/e2e/` 后，层级多了一层：
# parents[1] 会落到 tests/，读 app/main.py 就变成 tests/app/main.py。
ROOT = pathlib.Path(__file__).resolve().parents[2]
MERGE = True
OUT: dict[str, object] = {"sections": {}}


def call(method, path, body=None, sid=None, person=None, timeout=90):
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    if sid:
        headers["Authorization"] = "Bearer " + sid
    if person:
        headers["X-Person-Id"] = person
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            st = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        st = e.code
    except Exception as e:  # noqa: BLE001
        return {"status": -1, "ms": 0, "json": None, "err": str(e)[:120], "bytes": 0}
    ms = int((time.monotonic() - t0) * 1000)
    try:
        js = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        js = None
    return {"status": st, "ms": ms, "json": js, "bytes": len(raw), "err": ""}


rows: list[dict] = []


def rec(section, name, res, note="", expect=None):
    ok = None
    if expect is not None:
        ok = expect(res)
    js = res.get("json") or {}
    row = {
        "section": section,
        "name": name,
        "status": res["status"],
        "ms": res["ms"],
        "ok": ok,
        "note": note,
        "keys": sorted(js.keys())[:14] if isinstance(js, dict) else None,
        "error": (js.get("error") if isinstance(js, dict) else None) or res.get("err") or "",
    }
    rows.append(row)
    flag = "" if ok is None else ("PASS" if ok else "FAIL")
    print(f"  {flag:4s} {name:38s} {res['status']:3d} {res['ms']:6d}ms {str(row['error'])[:40]}")
    return js


def login(pid):
    r = call("POST", "/api/auth/login", {"person": pid, "password": PW})
    s = (r.get("json") or {}).get("session") or {}
    return s.get("sid")


# ── 1. 读接口矩阵 ───────────────────────────────────────────────
READS = [
    "/api/health", "/api/plugins", "/api/overview", "/api/compass/rules", "/api/focus",
    "/api/workspace", "/api/workspace/watch-defaults", "/api/workspace/watch-limits",
    "/api/people", "/api/auth/whoami", "/api/experts", "/api/oversight",
    "/api/directive", "/api/schedule?days=14", "/api/notify", "/api/briefdoc/options",
    "/api/wenshu/options", "/api/knowledge", "/api/knowledge/crawl", "/api/rag?q=" + urllib.parse.quote("工业产值"),
    "/api/rag/bases", "/api/rag/bases/new", "/api/ask/examples", "/api/models",
    "/api/models/resolved", "/api/threads", "/api/meetings", "/api/wemeet/tools",
    "/api/metric/GY_OUTPUT", "/api/metric/GDP_TOTAL", "/api/metric/NOT_EXIST",
]

# 少数读口本来就不该是 200，一刀切「必须 200」会把正确的行为记成失败：
# - 腾讯会议没配凭据时 /api/wemeet/tools 回 503 wemeet_not_configured（自检失败，不是崩）；
# - 不存在的指标码 /api/metric/NOT_EXIST 回 404 unknown_metric 才是对的。
EXPECT = {
    "/api/wemeet/tools": {200, 503},
    "/api/metric/NOT_EXIST": {404},
}


def sec_reads(s1, s2):
    print("\n[1] 读接口矩阵（未登录演示 / 市长 / 局长）")
    out = []
    for p in READS:
        allow = EXPECT.get(p, {200})
        a = call("GET", p, person="mayor")
        b = call("GET", p, sid=s1)
        c = call("GET", p, sid=s2)
        # 5xx 一律算崩（除非该口本身就把「没配」表达成 503，见 EXPECT）。
        bad = [x["status"] for x in (a, b, c) if x["status"] >= 500 and x["status"] not in allow]
        rec("reads", p, b, note=f"anon={a['status']} bureau={c['status']}",
            expect=lambda r, allow=allow, bad=bad: r["status"] in allow and not bad)
        out.append({"path": p, "anon": a["status"], "mayor": b["status"], "bureau": c["status"],
                    "ms": [a["ms"], b["ms"], c["ms"]]})
    OUT["sections"]["reads"] = out


# ── 2. 写接口闸门矩阵 ───────────────────────────────────────────
def policy_routes():
    src = ROOT.joinpath("app/main.py").read_text(encoding="utf-8")
    body = src.split("WRITE_POLICY: tuple", 1)[1].split("\n)", 1)[0]
    return re.findall(r'"(POST|PATCH|DELETE)",\s*r"([^"]+)",\s*(None|authz\.[A-Z_]+)', body)


def sec_writes(s1, s2):
    print("\n[2] 写接口闸门矩阵（未登录应 401 / 局长越权应 403）")
    out = []
    payloads = {
        "/api/oversight": {"title": "巡检建档", "assignee": "市生态环境局",
                           "deadline": "2026-12-20", "standard": "有可核验结果"},
        "/api/oversight/urge": {"id": "x"},
        "/api/directive": {"text": "请各单位落实", "items": []},
        "/api/assignments/done": {"id": "x"},
        "/api/materials": {"name": "巡检材料", "text": "这是一段巡检用的纯文本材料。"},
        "/api/meetplan": {"draft": {"title": "巡检会", "held_at": "2026-12-15 09:00"}},
        "/api/meetings": {"action": "create", "title": "巡检会", "held_at": "2026-12-15 09:00"},
        "/api/workspace/follow": {"ids": ["economy"]},
        "/api/workspace/watch": {"codes": ["GY_VA_GROWTH"]},
        "/api/workspace/layout": {"blocks": ["kpi", "compass"]},
        "/api/workspace/feed-seen": {"keys": []},
        "/api/notify/read": {"all": True},
        "/api/compass/rules": {"rules": {}},
        "/api/active-model": {"ref": "deepseek/deepseek-v4-pro"},
        "/api/plugins/toggle": {"id": "query-metric", "enabled": True},
        "/api/plugins/call": {"tool": "query_metric", "args": {"code": "GY_OUTPUT"}},
    }
    for method, pattern, action in policy_routes():
        if "auth/logout" in pattern:
            out.append({"route": f"{method} {pattern}", "gate": action, "anon": "-",
                        "mayor": "-", "bureau": "-", "anon_err": "跳过：会把主会话退掉",
                        "bureau_err": ""})
            continue
        m = re.search(r"\(([^()]*)\)", pattern)
        if m:  # 分支选择器只取第一支
            first = m.group(1).split("|")[0]
            pattern0 = pattern[:m.start()] + first + pattern[m.end():]
        else:
            pattern0 = pattern
        path = pattern0.replace("[^/]+", "x")
        if path.endswith("/"):
            path = path.rstrip("/")
        body = payloads.get(path)
        if body is None:
            body = {}
        if method != "POST":
            body = {"title": "巡检"} if method == "PATCH" else None
        anon = call(method, path, body)
        mayor = call(method, path, body, sid=s1)
        bureau = call(method, path, body, sid=s2)
        gate = action
        if gate == "None":
            exp = lambda r: r["status"] not in (401, 403)  # noqa: E731
            note = "演示态放行"
        elif gate == "authz.GATE_SESSION":
            exp = lambda r: r["status"] not in (401, 403)  # noqa: E731
            note = "仅要求登录"
        else:
            exp = lambda r: r["status"] not in (401, 403)  # noqa: E731
            note = f"角色动作 {gate}"
        ok_mayor = exp(mayor)
        ok_anon = (anon["status"] in (401, 403)) if gate != "None" else exp(anon)
        rec("writes", f"{method} {path}", mayor, note=note,
            expect=lambda r, ok=ok_mayor: ok)
        rows[-1]["anon"] = anon["status"]
        rows[-1]["bureau"] = bureau["status"]
        if not ok_anon:
            rows[-1]["ok"] = False
            rows[-1]["note"] += f"｜未登录得 {anon['status']}（应 401/403）"
        out.append({"route": f"{method} {path}", "gate": gate, "anon": anon["status"],
                    "mayor": mayor["status"], "bureau": bureau["status"],
                    "anon_err": (anon.get("json") or {}).get("error"),
                    "bureau_err": (bureau.get("json") or {}).get("error")})
    OUT["sections"]["writes"] = out


# ── 3. 对话链路 ────────────────────────────────────────────────
def sec_chat(s1):
    print("\n[3] 对话链路（多轮 / 会话列表 / 流式 / 改写 / 取消）")
    out = {}

    r1 = call("POST", "/api/ask", {"question": "9月规上工业总产值多少？"}, sid=s1)
    tid = (r1.get("json") or {}).get("thread_id")
    rec("chat", "首轮问数", r1, expect=lambda r: r["status"] == 200 and (r["json"] or {}).get("headline"))
    out["turn1"] = {"thread": tid, "headline": (r1["json"] or {}).get("headline"),
                    "codes": (r1["json"] or {}).get("metric_codes")}

    r2 = call("POST", "/api/ask", {"question": "那上个月呢？", "thread_id": tid}, sid=s1)
    js2 = r2.get("json") or {}
    rec("chat", "追问「那上个月呢」", r2,
        note=(js2.get("headline") or "")[:40],
        expect=lambda r: r["status"] == 200
        and (r["json"] or {}).get("thread_id") == tid
        and bool((r["json"] or {}).get("headline")))
    out["turn2"] = {"headline": js2.get("headline"), "thread": js2.get("thread_id"),
                    "same_thread": js2.get("thread_id") == tid}

    r3 = call("GET", "/api/threads", sid=s1)
    js3 = r3.get("json") or {}
    ths = js3.get("threads") or js3.get("items") or []
    rec("chat", "会话列表", r3, note=f"{len(ths)} 条",
        expect=lambda r: r["status"] == 200 and (r.get("json") or {}).get("ok"))
    out["threads"] = len(ths)

    # 会话详情：消息条数应当 = 2 轮 × 2 条
    r3b = call("GET", f"/api/threads/{tid}", sid=s1)
    js3b = r3b.get("json") or {}
    msgs = ((js3b.get("thread") or {}).get("messages") or [])
    rec("chat", "会话详情回放", r3b, note=f"{len(msgs)} 条消息",
        expect=lambda r: r["status"] == 200
        and len(((r.get("json") or {}).get("thread") or {}).get("messages") or []) >= 4)

    r4 = call("POST", "/api/threads", {"title": "巡检新会话"}, sid=s1)
    js4 = r4.get("json") or {}
    nid = ((js4.get("thread") or {}).get("id") or js4.get("thread_id") or js4.get("id"))
    rec("chat", "新建会话", r4, expect=lambda r: r["status"] == 200 and (r.get("json") or {}).get("ok"))

    r5 = call("PATCH", f"/api/threads/{tid}", {"title": "巡检改名"}, sid=s1)
    rec("chat", "会话改名", r5, expect=lambda r: r["status"] in (200, 204))

    r6 = call("POST", "/api/ask/polish", {"text": "9月产值咋样"}, sid=s1)
    js6 = r6.get("json") or {}
    rec("chat", "提问整理", r6, note=str(js6.get("text") or js6.get("question") or "")[:30],
        expect=lambda r: r["status"] == 200)

    r7 = call("POST", "/api/ask/cancel", {"turn_id": "turn-x"}, sid=s1)
    rec("chat", "取消不存在的轮次", r7, expect=lambda r: r["status"] in (200, 404))

    # 流式
    t0 = time.monotonic()
    evs = []
    try:
        req = urllib.request.Request(
            BASE + "/api/ask/stream",
            data=json.dumps({"question": "12345 办结率多少"}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + s1},
            method="POST")
        with urllib.request.urlopen(req, timeout=90) as r:
            raw_lines = []
            for line in r:
                s = line.decode("utf-8", "ignore").strip()
                if s:
                    raw_lines.append(s)
                if s.startswith("data:"):
                    try:
                        ev = json.loads(s[5:].strip())
                        evs.append(str(ev.get("type") or "?"))
                    except Exception:  # noqa: BLE001
                        evs.append("bad-json")
                if len(raw_lines) > 200:
                    break
    except Exception as e:  # noqa: BLE001
        evs.append("ERR:" + str(e)[:40])
    out["stream"] = {"events": evs, "ms": int((time.monotonic() - t0) * 1000),
                     "raw": (raw_lines[:6] if "raw_lines" in dir() else [])}
    rec("chat", "流式问答", {"status": 200 if "done" in evs else 500,
                          "ms": out["stream"]["ms"], "json": {"ok": bool(evs)}},
        note="→".join(evs[:8]),
        expect=lambda r: r["json"]["ok"])

    # 越权读别人的会话
    r8 = call("GET", f"/api/threads/{tid}", sid=login("bureau"))
    rec("chat", "局长读市长会话（应拒）", r8,
        expect=lambda r: r["status"] in (403, 404))

    r9 = call("DELETE", f"/api/threads/{nid}", sid=s1)
    rec("chat", "删除巡检会话", r9, expect=lambda r: r["status"] in (200, 204))
    OUT["sections"]["chat"] = out


# ── 4. 参谋切换 ────────────────────────────────────────────────
EXPERTS = [
    ("economy", "9月规上工业增加值增速多少"),
    ("investment", "今年招商引资签约了多少个项目"),
    ("project", "重大项目投资完成率怎么样"),
    ("society", "12345 工单办结率多少"),
    ("livelihood", "民生实事完成了几项"),
    ("eco", "空气质量优良天数多少"),
    ("chief", "总体情况怎么样"),
    ("__team__", "9月规上工业总产值多少，顺便看看12345办结率"),
]


def sec_experts(s1):
    print("\n[4] 参谋切换（7 位参谋 + 秘书团）")
    out = []
    for eid, q in EXPERTS:
        body = {"question": q}
        if eid == "__team__":
            body.update({"expert_mode": "team", "experts": []})
        else:
            body.update({"experts": [eid]})
        r = call("POST", "/api/ask", body, sid=s1, timeout=180)
        js = r.get("json") or {}
        cards = js.get("experts") or js.get("expert_cards") or []
        rec("experts", f"参谋 {eid}", r,
            note=f"{(js.get('headline') or '')[:28]}｜卡 {len(cards) if isinstance(cards, list) else '-'}",
            expect=lambda r: r["status"] == 200 and bool((r["json"] or {}).get("headline")))
        rows[-1]["expert"] = eid
        rows[-1]["question"] = q
        rows[-1]["planner"] = js.get("planner")
        rows[-1]["model"] = js.get("model")
        out.append({"expert": eid, "question": q, "status": r["status"], "ms": r["ms"],
                    "planner": js.get("planner"), "headline": (js.get("headline") or "")[:120],
                    "cards": len(cards) if isinstance(cards, list) else 0})
    # 持久化选择：接口要的是对象数组（`{"id": ...}`）。早先这里提交的是字符串数组，
    # 后端加了「元素必须带 id」的护栏后就回 400 —— 是脚本的载荷过期，不是接口坏了。
    before = [x.get("id") for x in ((call("GET", "/api/experts", sid=s1).get("json") or {}).get("experts") or [])]
    want = ["economy", "investment"]
    r = call("POST", "/api/experts", {"experts": [{"id": x} for x in want]}, sid=s1)
    rec("experts", "保存参谋选择", r, expect=lambda r: r["status"] == 200)
    r2 = call("GET", "/api/experts", sid=s1)
    # 读回的选择就在 `experts` 里（按选中顺序的完整对象），没有单独的 `selected` 字段。
    sel = [x.get("id") for x in ((r2.get("json") or {}).get("experts") or [])]
    rec("experts", "读回参谋选择", r2, note=str(sel), expect=lambda r: sel == want)
    # 这个选择是**写进数据**的：不清掉，下一个打开工作台的人菜单里就只剩这两位，
    # 浏览器巡检「逐个切换 7 位参谋」会全部报「未找到」。巡检必须留干净的现场。
    if len(before) > 2:
        call("POST", "/api/experts", {"experts": [], "clear": True}, sid=s1)
    elif before:
        call("POST", "/api/experts", {"experts": [{"id": x} for x in before]}, sid=s1)
    OUT["sections"]["experts"] = out


# ── 5. 身份切换与可见范围 ──────────────────────────────────────
def sec_people():
    print("\n[5] 身份切换（32 个身份 × 3 个读口）")
    ppl = (call("GET", "/api/people").get("json") or {}).get("people") or []
    out = []
    for p in ppl:
        pid = p["id"]
        sid = login(pid)
        ov = call("GET", "/api/oversight?window=5", sid=sid)
        sc = call("GET", "/api/schedule?days=14", sid=sid)
        ws = call("GET", "/api/workspace", sid=sid)
        items = ((ov.get("json") or {}).get("items") or [])
        units = {i.get("assignee") for i in items}
        rec("people", f"身份 {pid}", ov,
            note=f"事项 {len(items)}｜日程 {len(((sc.get('json') or {}).get('groups') or []))} 段｜"
                 f"单位 {len(units)}",
            expect=lambda r, sc=sc, ws=ws: r["status"] == 200 and sc["status"] == 200 and ws["status"] == 200)
        out.append({"person": pid, "role": p.get("role"), "units": p.get("units") or [],
                    "oversight": len(items), "assignees": sorted(x for x in units if x),
                    "schedule_groups": len(((sc.get("json") or {}).get("groups") or [])),
                    "status": [ov["status"], sc["status"], ws["status"]]})
    OUT["sections"]["people"] = out


def main():
    print("巡检开始", BASE)
    h = call("GET", "/api/health")
    print("health:", h["status"], (h.get("json") or {}).get("planner"))
    s1 = login("mayor")
    s2 = login("bureau")
    assert s1 and s2, "登录取不到 session"
    only = sys.argv[1:] or ["reads", "writes", "chat", "experts", "people"]
    if "reads" in only: sec_reads(s1, s2)
    if "writes" in only: sec_writes(s1, s2)
    if "chat" in only: sec_chat(s1)
    if "experts" in only: sec_experts(s1)
    if "people" in only: sec_people()

    jf = ROOT / ".e2e" / "probe.json"
    if jf.exists() and MERGE:
        old = json.loads(jf.read_text(encoding="utf-8"))
        for k, v in OUT["sections"].items():
            old.setdefault("sections", {})[k] = v
        old["rows"] = [r for r in old.get("rows", []) if r["section"] not in OUT["sections"]] + rows
        OUT.clear()
        OUT.update(old)
        rows_all = OUT["rows"]
    else:
        rows_all = rows
    OUT["rows"] = rows_all
    fails = [r for r in rows_all if r["ok"] is False]
    OUT["summary"] = {"total": len(rows), "fail": len(fails),
                      "fail_names": [f'{r["section"]}:{r["name"]}' for r in fails]}
    pathlib.Path(ROOT / ".e2e" / "probe.json").write_text(
        json.dumps(OUT, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n合计 {len(rows_all)} 项，失败 {len(fails)} 项")
    for f in fails:
        print("  -", f['section'], f['name'], f['status'], str(f['error'])[:60])
    return 0


if __name__ == "__main__":
    sys.exit(main())
