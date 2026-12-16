#!/usr/bin/env python
"""离线快照导出：把工作台此刻的数据烤进一个自包含 html，双击就能看。

    python tools/export_offline.py --person mayor --no-threads
    python tools/export_offline.py --demo --out dist/demo.html

做法不是另写一套页面 —— 那等于分叉出一份会过时的界面。这里拿正在用的
`app/web/index.html` 原文，在它前面插一段「接口垫片」：所有 /api/* 请求
改从内联快照里答。界面代码一行不改，改一处不会漏另一处。

由此定下三条边界，写在这里免得以后当成 bug 修：

1. **只读**。写接口（POST/PATCH/DELETE）一律回 501 并附一句中文原因。
   回 ok 更"顺"，但那是骗人 —— 快照里的台账不会因为点了「签收」而变，
   下一次刷新还是原样，用户会以为操作丢了。
2. **不含模型**。问答入口拦在 `ask()` 上，直接说清楚不能问。
   不能让请求打到「未收录接口」，那会显示成「服务端出错了」。
3. **不联网**。垫片拦的是 `window.fetch`，命中即返回本地快照，未命中也不外发。

**按身份各存一份**：四个身份的可见范围不一样（市长的全市、局长的本单位、
秘书的交办），只烤一个人的数据，切过去看到的就是别人的屏幕 —— 这份快照
最容易骗人的地方就在这里。所以 `people` 段按 X-Person-Id 分人存，
四份完全一样的（罗盘、指标、督办这些全市口径）抽到 `common` 里只存一遍。

导出物照样要带**生成合成内容标识**（GB 45438—2025，强制性国标）：界面里
那些回答是 AI 生成的，换成单文件 html 之后一样是。显式标识写在页脚，
隐式标识写进 `<meta>`；和 docx / Markdown 出口用同一句话。
"""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import tempfile
from contextlib import contextmanager
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"

DEMO_PEOPLE = ["mayor", "vmayor", "bureau", "secretary"]
WEB_INDEX = APP / "web" / "index.html"


# ---------------------------------------------------------------- 起服务
def _boot(srv) -> ThreadingHTTPServer:
    """在随机端口起一个真服务，靠它取数。

    不直接调 workbench.xxx()：那样只能拿到函数返回值，拿不到 handler 层的
    组装（口径字段、权限过滤、演示身份回落）。快照要和线上看到的一致，
    就得走同一个入口。端口用 0 让系统分配，不占用户正在用的 8090。
    """
    srv.Handler.log_message = lambda *a, **k: None  # noqa: ARG005  别刷屏
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@contextmanager
def _signed_in(port: int, person: str, password: str):
    """只在采集该身份期间使用登录结果，登录和退出响应不写入快照。"""
    base = f"http://127.0.0.1:{port}/api/auth"
    req = urllib.request.Request(
        base + "/login", data=json.dumps({"person": person, "password": password}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            sid = (json.load(response).get("session") or {}).get("sid")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{person} 登录失败（HTTP {exc.code}），未导出。") from None
    if not sid:
        raise SystemExit(f"{person} 登录未成功，未导出。")
    try:
        yield sid
    finally:
        logout = urllib.request.Request(base + "/logout", data=b"{}", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {sid}"})
        with urllib.request.urlopen(logout, timeout=20):
            pass


def _fetch(port: int, path: str, sid: str = "", method: str = "GET") -> tuple[int, str, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    if sid:
        req.add_header("Authorization", f"Bearer {sid}")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001  单个接口失败不该毁掉整次导出
        return 0, "", json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


def _items(doc) -> list:
    """列表接口的字段名不统一（会话/会议/督办现在都叫 items，老代码里还有
    threads / meetings），统一在这里兜一下 —— 按错名字取会安静地拿到空列表，
    表现是"会话面板空白"，不报错，最难查。"""
    if not isinstance(doc, dict):
        return []
    for key in ("items", "threads", "meetings", "people", "list", "rows"):
        val = doc.get(key)
        if isinstance(val, list):
            return val
    return []


# ---------------------------------------------------------------- 垫片
SHIM = r"""<script>
/* ── 离线快照垫片 ───────────────────────────────────────────────
   这份文件里的界面代码与 app/web/index.html 完全一致，区别只在下面这一段：
   /api/* 不再发请求，改从内联快照里答。因此不联网、不需要服务、不需要模型。
   快照生成于 @@TS@@，数据期次 @@PERIOD@@。
   未收录的接口回 501 并在控制台记一笔，不做"假装成功"的处理。 */
(function () {
  var SNAP = @@SNAP@@;
  var META = SNAP.__meta__;
  window.__OFFLINE__ = META;
  var MISS = (window.__offlineMiss = []);
  /* 快照分两层：common 是四个身份看到完全一样的那些（罗盘、指标、督办），
     people 是各人一份的（日程、工作台、会话、指示）。取的时候先看本人那份，
     没有再落 common —— 反过来会让市长的数据盖住秘书的。 */
  var COMMON = SNAP.common || {};
  var BYPERSON = SNAP.people || {};

  /* 前端把身份放在 X-Person-Id 头里（authHeaders / 裸 fetch 两种写法都有），
     偶发还会塞进 Request 对象。三种都认，认不出就退回快照导出的那个身份。 */
  function headerOf(raw, init, name) {
    var h = (init && init.headers) || null;
    if (h) {
      if (typeof h.get === "function") { var v = h.get(name); if (v) return String(v); }
      for (var k in h) { if (String(k).toLowerCase() === name.toLowerCase()) return String(h[k]); }
    }
    if (raw && typeof raw === "object" && raw.headers && typeof raw.headers.get === "function") {
      var rv = raw.headers.get(name);
      if (rv) return String(rv);
    }
    return "";
  }
  function personOf(raw, init) {
    var pid = headerOf(raw, init, "X-Person-Id");
    if (!pid) {
      /* 离线身份选择器将当前身份保存在本地。 */
      try { pid = localStorage.getItem("ocgov.person") || ""; } catch (e) { pid = ""; }
    }
    if (pid && Object.prototype.hasOwnProperty.call(BYPERSON, pid)) return pid;
    return META.person;
  }
  function pick(pid, key) {
    var mine = BYPERSON[pid] || {};
    return mine[key] || COMMON[key];
  }

  /* 这几条路径的查询串只是"筛一下"或"默认值"，拿不带查询串的版本答不会
     变成假数据；/api/knowledge 的 q= 是真的检索，不在名单里 —— 拿全量清单
     冒充检索结果，比直接说没有更糟。 */
  var QUERY_OK = {
    "/api/oversight": 1, "/api/schedule": 1, "/api/threads": 1,
    "/api/notify": 1, "/api/workspace": 1, "/api/experts": 1
  };

  function body(rec) {
    return new Response(rec.b, {
      status: rec.s || 200,
      headers: { "Content-Type": rec.ct || "application/json; charset=utf-8" }
    });
  }
  function apiPath(raw) {
    var s = String(raw || ""), at = s.indexOf("/api/");
    if (at < 0) return "";
    s = s.slice(at);
    var cut = s.length;
    var q = s.indexOf("?"), h = s.indexOf("#");
    if (q >= 0 && q < cut) cut = q;
    if (h >= 0 && h < cut) cut = h;
    return s.slice(0, cut);
  }
  function query(raw) {
    var s = String(raw || ""), at = s.indexOf("?");
    if (at < 0 || s.indexOf("/api/") < 0) return "";
    var q = s.slice(at);
    var h = q.indexOf("#");
    if (h >= 0) q = q.slice(0, h);
    return q === "?" ? "" : q;   // /api/knowledge? 这种空查询串要按不带参数算
  }
  function plain(msg) {
    return body({ s: 501, ct: "application/json; charset=utf-8",
                  b: JSON.stringify({ ok: false, error: msg }) });
  }

  /* 未收录时要能看懂：只说"没有这个接口"等于把内部路径甩给用户。
     /api/knowledge 的 q= 是真的语义检索，本地复现不了 —— 与其用关键词筛一遍
     冒充检索结果，不如说清楚这份文件里没有。 */
  var MISS_MSG = {
    "/api/knowledge": "离线快照不含检索：这是一份固定时刻的数据快照，搜不了；翻目录可以看全量，要搜请回工作台。"
  };

  window.fetch = function (input, init) {
    var raw = typeof input === "string" ? input : (input && input.url) || "";
    var method = String((init && init.method) || (input && input.method) || "GET").toUpperCase();
    var path = apiPath(raw);
    if (!path) return Promise.resolve(new Response("", { status: 204 }));

    var pid = personOf(input, init);
    var rec = pick(pid, method + " " + path + query(raw));
    if (!rec && QUERY_OK[path]) rec = pick(pid, method + " " + path);
    if (rec) return Promise.resolve(body(rec));

    if (method !== "GET") {
      return Promise.resolve(plain("离线快照只读：这份文件不能提交修改，要改请回工作台。"));
    }
    MISS.push(pid + " " + method + " " + path + query(raw));
    if (window.console) console.warn("[offline] 快照未收录：", pid, method, path, query(raw));
    return Promise.resolve(plain(MISS_MSG[path] || ("离线快照没有收录这个接口：" + path)));
  };

  /* 问答不走 fetch 垫片：让请求落到"未收录"会显示成「服务端出错了」，
     那是假故障。直接把入口拦住，说清楚这是快照、问不了。 */
  window.__offlineAskGuard = function () {
    var orig = window.ask;
    if (typeof orig !== "function") return;
    window.ask = function (q, opts) {
      var box = document.getElementById("q");
      var text = (q != null ? String(q) : (box && box.value) || "").trim();
      if (!text) return orig.call(this, q, opts);   // 空问题照旧：原来会提示先输入
      if (window.toast) {
        window.toast("这是离线快照：不含模型，问不了数。点看板上任意数字，可查口径与走势。");
      } else {
        alert("这是离线快照：不含模型，问不了数。");
      }
    };
  };

  window.__offlineBadge = function () {
    var bar = document.querySelector(".topbar");
    if (!bar) return;
    var s = document.createElement("span");
    s.className = "offline-badge";
    s.textContent = META.demo ? "离线演示" : "离线快照";
    s.title = "数据截至 " + META.generated + "（指标期次 " + META.period + "）。"
            + "已收录 " + META.people.length + " 个身份。"
            + "不含模型，不能问数；写操作不可用。";
    bar.appendChild(s);
    if (META.people.length > 1) {
      var menu = document.createElement("select");
      menu.id = "offlinePerson";
      menu.setAttribute("aria-label", "切换快照身份");
      var current = personOf(null, null);
      var directory = JSON.parse(pick(current, "GET /api/people").b).people || [];
      META.people.forEach(function (id) {
        var p = directory.find(function (item) { return item.id === id; });
        menu.add(new Option(p ? p.name : id, id, false, id === current));
      });
      menu.onchange = function () {
        localStorage.setItem("ocgov.person", menu.value);
        location.reload();
      };
      bar.appendChild(menu);
    }
  };

  var css = document.createElement("style");
  css.textContent = ".offline-badge{margin-left:auto;display:inline-flex;align-items:center;gap:6px;"
    + "height:20px;padding:0 9px;border-radius:999px;background:rgba(255,255,255,.16);"
    + "border:1px solid rgba(255,255,255,.3);color:#fff;font-size:11.5px;letter-spacing:.4px;"
    + "white-space:nowrap;cursor:help}"
    + ".offline-badge::before{content:'';width:6px;height:6px;border-radius:50%;background:#ffd66b}";
  document.head.appendChild(css);
})();
</script>
"""

TAIL = r"""<script>
/* 快照收尾：挂角标、拦问数入口。放在正文脚本之后 —— ask/toast 已经定义好了。 */
(function () {
  if (!window.__OFFLINE__) return;
  if (window.__offlineBadge) window.__offlineBadge();
  if (window.__offlineAskGuard) window.__offlineAskGuard();
})();
</script>
"""


# ---------------------------------------------------------------- 取数
def _collect_one(
    port: int, person: str, with_threads: bool, max_threads: int, sid: str
) -> tuple[dict, dict]:
    """按某一个身份把该取的接口全取一遍。"""
    import main as srv

    records: dict[str, dict] = {}
    stats: dict[str, int] = {}

    def take(path: str, label: str, method: str = "GET") -> dict | None:
        status, _, text = _fetch(port, path, sid, method)
        if status != 200:
            print(f"  ! [{person}] {label:<28} HTTP {status}")
            return None
        key = f"{method} {path}"
        if key in records:
            return None
        records[key] = {"s": status, "b": text, "ct": "application/json; charset=utf-8"}
        stats[label] = stats.get(label, 0) + 1
        try:
            return json.loads(text)
        except ValueError:
            return None

    def required_personal(path: str, label: str):
        result = take(path, label) or {}
        if not result.get("ok") or (result.get("person") or {}).get("id") != person:
            raise SystemExit(f"{person} 的{label}缺失或身份不匹配，未导出。")
        return result

    # 首屏一次性要的
    ov = take("/api/overview", "城市罗盘")
    take("/api/health", "健康检查")
    take("/api/focus", "民情焦点")
    required_personal("/api/workspace", "个人工作台")
    directory = take("/api/people", "身份名录") or {}
    identity = take("/api/auth/whoami", "当前身份") or {}
    if not directory.get("people") or not identity.get("authed") or identity.get("person") != person:
        raise SystemExit(f"{person} 的身份信息不完整，未导出。")
    take("/api/experts", "参谋名单")
    # 离线页只需要“未配置模型”的显示状态，不携带在线配置。
    records["GET /api/models"] = {"s": 200, "b": '{"ready":false}', "ct": "application/json"}
    take("/api/plugins", "插件清单")
    take("/api/ask/examples", "首屏示例")
    take("/api/notify", "站内提醒")

    # 指标：罗盘 4 张 + 板块 5 块，但点开要的是全量 11 个，所以按字典走
    codes: list[str] = []
    for src in ((ov or {}).get("kpis") or []) + ((ov or {}).get("boards") or []):
        c = src.get("code")
        if c and c not in codes:
            codes.append(c)
    for c in getattr(srv.wb.md, "METRICS", {}) or {}:
        if c not in codes:
            codes.append(c)
    for c in codes:
        take(f"/api/metric/{c}", "指标明细")

    # 督办：列表 + 每一条详情（点开预警条要）
    # 两个都存：预警条读不带参数的 /api/oversight，台账弹窗读 ?window=N。
    # 只存带参数的版本，预警条会显示「台账暂无数据」—— 少了数据不报错，最难查。
    od = take("/api/oversight", "督办台账")
    take("/api/oversight?window=5", "督办扫描")
    for it in _items(od):
        iid = it.get("id")
        if iid:
            take(f"/api/oversight/{iid}", "督办详情")

    # 指示 / 知识库 / 公文 / 日程
    take("/api/directive", "领导指示")
    take("/api/knowledge", "知识库目录")
    take("/api/knowledge?kind=doc", "知识库·文档")
    take("/api/rag/bases", "政策库清单")
    take("/api/briefdoc/options", "材料助手选项")
    take("/api/wenshu/options", "公文选项")
    agenda = required_personal("/api/schedule?days=14", "AI 日程")
    if not isinstance(agenda.get("summary"), dict):
        raise SystemExit(f"{person} 日程缺少摘要，未导出。")

    # 会议
    mt = take("/api/meetings", "会议清单")
    for m in _items(mt):
        mid = m.get("id")
        if not mid:
            continue
        take(f"/api/meetings/{mid}", "会议详情")
        take(f"/api/meetings/{mid}/notice", "会议通知")

    # 会话：脱不脱敏由 --no-threads 决定；默认带上，快照才不像空壳
    if with_threads:
        th = take("/api/threads", "历史会话")
        for t in _items(th)[:max_threads]:
            tid = t.get("id")
            if tid:
                take(f"/api/threads/{tid}", "会话正文")
    else:
        records["GET /api/threads"] = {"s": 200, "b": '{"ok":true,"items":[]}', "ct": "application/json"}

    return records, {"ov": ov or {}, "stats": stats}


def collect(
    port: int, people: list[str], with_threads: bool, max_threads: int, password_for
) -> tuple[dict, dict, dict]:
    """四个人各取一份，再把四份完全一样的抽出来只存一遍。

    为什么要分人：日程、工作台、会话、指示都是按身份算的。只烤一个人，
    切到秘书看到的还是市长的日历 —— 这种"看起来对、其实是别人"的错，
    在这份文件里没法自查。
    """
    raw: dict[str, dict] = {}
    ov: dict = {}
    stats: dict[str, int] = {}
    for i, person in enumerate(people):
        print(f"  取数：{person}")
        with _signed_in(port, person, password_for(person)) as sid:
            raw[person], info = _collect_one(port, person, with_threads, max_threads, sid)
        if i == 0:
            ov = info["ov"]
        for k, v in info["stats"].items():
            stats[k] = stats.get(k, 0) + v

    keys: set[str] = set()
    for recs in raw.values():
        keys |= set(recs)

    common: dict[str, dict] = {}
    by_person: dict[str, dict] = {p: {} for p in people}
    for key in sorted(keys):
        bodies = [raw[p].get(key) for p in people]
        present = [b for b in bodies if b]
        same = len(present) == len(people) and len({b["b"] for b in present}) == 1
        if same:
            common[key] = present[0]
        else:
            for p in people:
                if raw[p].get(key):
                    by_person[p][key] = raw[p][key]

    meta = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "period": ov.get("period") or "—",
        "disclosed_on": ov.get("disclosed_on") or "",
        "city": ov.get("city") or "",
        "person": people[0],
        "people": people,
        "threads": with_threads,
        "endpoints": len(keys),
        "common_endpoints": len(common),
    }
    return common, by_person, meta


# ---------------------------------------------------------------- 拼装
# GB 45438—2025 的显式标识。和 core/docxgen.AIGC_TEXT、前端 AIGC_TEXT 同一句话，
# 改一处就得改三处 —— 三种出口说的是同一件事，措辞不一致会让人以为其中一份没标。
AIGC_TEXT = "本内容由人工智能生成，请核对后使用。"
AIGC_META = (
    '<meta name="AIGC" content="1">'
    '<meta name="AIGC-Provider" content="oc-gov">'
    f'<meta name="AIGC-Label" content="{AIGC_TEXT}">'
)
AIGC_FOOT = (
    '<div style="max-width:820px;margin:18px auto 26px;padding:0 16px;'
    'font:12px/1.6 system-ui,-apple-system,\'Microsoft YaHei\',sans-serif;color:#8a8f98;">'
    f'{AIGC_TEXT}</div>'
)


def build_html(common: dict, by_person: dict, meta: dict) -> str:
    snap = {"__meta__": meta, "common": common, "people": by_person}
    blob = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))
    # 内联进 <script> 的两个致命序列：`</script>` 提前闭合、行分隔符当换行
    blob = blob.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

    page = WEB_INDEX.read_text(encoding="utf-8")
    shim = (SHIM.replace("@@SNAP@@", blob)
                .replace("@@TS@@", meta["generated"])
                .replace("@@PERIOD@@", meta["period"]))

    # 垫片必须早于正文脚本，但 charset 得留在最前面 —— 放到 <head> 之后第一行
    anchor = re.search(r'<meta charset="[^"]*">', page)
    if not anchor:
        raise SystemExit("index.html 里找不到 <meta charset>，结构变了，导出中止")
    page = page[: anchor.end()] + "\n" + AIGC_META + shim + page[anchor.end():]

    if "</body>" not in page:
        raise SystemExit("index.html 里找不到 </body>，结构变了，导出中止")
    page = page.replace("</body>", TAIL + AIGC_FOOT + "</body>", 1)
    return page


def main() -> None:
    ap = argparse.ArgumentParser(description="导出离线的单文件 AI 市长工作台（不含模型）")
    ap.add_argument("--out", default="", help="输出路径，默认 dist/ai-mayor-offline-<时间>.html")
    ap.add_argument("--demo", action="store_true", help="使用隔离的示例数据，秘书含一件交办")
    ap.add_argument("--person", default="", help="只导出这个身份（未指定时逐个登录名录中的身份）")
    ap.add_argument("--people", default="", help="逗号分隔的身份 id，如 mayor,secretary")
    ap.add_argument("--no-threads", action="store_true", help="不导出历史会话（外发前建议加）")
    ap.add_argument("--max-threads", type=int, default=12, help="最多带几条会话正文")
    args = ap.parse_args()

    if args.person and args.people:
        ap.error("--person 和 --people 只能指定一个")
    if args.demo:
        # 一些输入是相对项目根目录的路径。演示只复制程序文件，在空目录中运行。
        with tempfile.TemporaryDirectory(prefix="oc-gov-offline-") as temp:
            root = Path(temp)
            for folder in ("app", "core"):
                for src in (ROOT / folder).rglob("*.py"):
                    dest = root / src.relative_to(ROOT)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
            os.environ["OCGOV_DATA"] = str(root / "data")
            os.environ.pop("OCGOV_PASSWORD", None)
            args.no_threads = True
            export(args, root)
    else:
        export(args, ROOT)


def export(args, root: Path) -> None:
    sys.path.insert(0, str(root / "app"))
    import main as srv

    demo_passwords = {}
    if args.demo:
        import store
        if store.DATA_DIR.resolve() != (root / "data").resolve() or root == ROOT:
            raise SystemExit("演示数据目录未隔离，已停止。")
        demo_passwords = srv.credentials.bootstrap(DEMO_PEOPLE)
        dr = srv.directives_mod
        task = dict(title="整理会议材料", assignee_person="secretary",
                    deadline=(dr.today() + timedelta(days=2)).isoformat(), standard="提交一份会议材料清单")
        if not dr.issue("请秘书整理会议材料", [task], person="mayor")["ok"]:
            raise SystemExit("无法初始化示例交办。")
    elif not srv.credentials.has_records():
        raise SystemExit("尚未初始化工作台账号。请先启动工作台，或使用 --demo 导出演示数据。")

    def password_for(person):
        if args.demo:
            return demo_passwords[person]
        return getpass.getpass(f"请输入 {person} 的工作台口令：")

    with _boot(srv) as httpd:
        port = httpd.server_address[1]
        try:
            status, _, txt = _fetch(port, "/api/people")
            ids = [p["id"] for p in _items(json.loads(txt))] if status == 200 else []
            available = DEMO_PEOPLE if args.demo else ids
            selected = args.people or args.person
            people = available
            if selected:
                people = list(dict.fromkeys(x.strip() for x in selected.split(",") if x.strip()))
            if not people or any(p not in available or p not in ids for p in people):
                raise SystemExit(f"请从可用身份中选择：{available}")
            print(f"取数中（身份 {','.join(people)}，端口 {port}）…")
            common, by_person, meta = collect(port, people, not args.no_threads, args.max_threads, password_for)
            meta["demo"] = args.demo
        finally:
            httpd.shutdown()

    page = build_html(common, by_person, meta)

    out = Path(args.out) if args.out else (ROOT / "dist" / f"ai-mayor-offline-{datetime.now():%Y%m%d-%H%M}.html")
    if not out.is_absolute():
        out = (ROOT / out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")

    size = out.stat().st_size / 1024
    print(f"\n已导出 {out}")
    print(f"  {size:,.0f} KB · {meta['endpoints']} 个接口（{meta['common_endpoints']} 个所选身份共用）"
          f" · 指标期次 {meta['period']} · 数据截至 {meta['generated']}")
    if args.demo:
        print("  这份快照使用临时示例数据，不含真实业务记录。")
    print(f"  身份：{'、'.join(people)}　各存一份，切身份看到的是那个人自己的日程与工作台。")
    if not args.no_threads:
        print("  含历史会话正文：外发前请过一眼，或加 --no-threads 重导。")
    print("  双击打开即可，持有文件的人可以查看其中所有身份的内容。")
    print("  能做的：看罗盘与看板、点开指标查口径/走势/来源、翻督办台账与知识库、切身份看各自日程、切主题。")
    print("  不能做的：问数（不含模型）、任何写入（签收/催办/下发交办/保存）。")


if __name__ == "__main__":
    main()
