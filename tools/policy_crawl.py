#!/usr/bin/env python
"""上级政策文件采集：江苏省政府 + 国务院政策文件库。

和 `gov_crawl.py` 分开，是因为两件事的“列表形态”完全不同：

- 溧阳/常州：栏目页 + iframe + 解读↔原文配对，正文可能是解读也可能是原文；
- 省级/国家级：标准列表页（江苏走 dataproxy.jsp，国务院走 home_N.htm），
  正文是政策文件本身，没有“相关文件”配对。

入库仍走同一条链路：落 `data/doc_src/rule` → `doc_import` 按标题判域 →
各参谋域库。**不写 `law_src`**：这些是政策文件，不是法规；即使正文有条款，
也不该冒充“行政规范性文件”或法规，法规库是人工核过的另一条线。

    python tools/policy_crawl.py                     # 只列新条目
    python tools/policy_crawl.py --fetch             # 抓正文落盘
    python tools/policy_crawl.py --fetch --import    # 抓完直接入库
    python tools/policy_crawl.py --due 24 --fetch --import   # 定时任务用

已知边界：
- 江苏列表走 `dataproxy.jsp?page=N`，每页 20 条；国务院 `home_N.htm` 每页 20 条。
- 只抓正文，不抓附件；附件里的表格/清单不在正文里。
- 国务院文件里如果是“条例/规定”，可能和法规库重名：入库前按书名查一遍，
  已在法规库的跳过，避免同一份文件出现两遍。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "tools"))

import gov_crawl as gc  # noqa: E402

STATE_FILE = ROOT / "data" / "crawl" / "policy_state.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# 江苏省政府「省政府及办公厅文件」：大汉版通，列表由 dataproxy.jsp 分页返回
JS_PROXY = (
    "https://www.jiangsu.gov.cn/module/web/jpage/dataproxy.jsp"
    "?page={page}&appid=1&webid=1&path=/&columnid=76841&unitid=297589"
    "&webname=%25E6%25B1%259F%25E8%258B%258F%25E7%259C%2581%25E4%25BA%25BA"
    "%25E6%25B0%2591%25E6%2594%25BF%25E5%25BA%259C&permissiontype=0"
)

SOURCES: dict[str, dict] = {
    "js": {
        "name": "江苏省人民政府",
        "referer": "https://www.jiangsu.gov.cn/",
        "content": [("class", "article_content")],
        "cats": [{"name": "省政府文件", "pages": 3}],
        "delay": 1.5,
        "parser": "js",
    },
    "gov": {
        "name": "中国政府网",
        "referer": "https://www.gov.cn/",
        "content": [("class", "pages_content")],
        "cats": [
            {
                "name": "国务院文件",
                "pages": 3,
                "list": "https://www.gov.cn/zhengce/zhengceku/gwywj/home{page}.htm",
            },
            {
                "name": "国务院部门文件",
                "pages": 2,
                "list": "https://www.gov.cn/zhengce/zhengceku/bmwj/home{page}.htm",
            },
        ],
        "delay": 0.8,
        "parser": "gov",
    },
}

_META_RE = re.compile(
    r"^（?[\u4e00-\u9fa5]{1,8}〔\d{4}〕\d+号）?$"
    r"|^\d{4}年\d{1,2}月\d{1,2}日$"
    r"|^（此件公开发布）$"
)

_JS_ITEM = re.compile(
    r'<a[^>]*href="([^"]*art/\d{4}/\d{1,2}/\d{1,2}/art_\d+_\d+\.html)"[^>]*>(.*?)</a>'
    r"\s*<b>(\d{4}-\d{2}-\d{2})</b>",
    re.S,
)
_GOV_ITEM = re.compile(
    r'<a[^>]*href="(\.\./\d{6}/content_\d+\.htm)"[^>]*>\s*(.*?)\s*</a>'
    r'\s*<span class="date">\s*(\d{4}-\d{2}-\d{2})',
    re.S,
)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            got = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(got, dict) and isinstance(got.get("items"), dict):
                got.setdefault("last_run", 0)
                return got
        except json.JSONDecodeError:
            pass
    return {"version": 1, "last_run": 0, "items": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _title_of(inner: str, whole: str) -> str:
    t = re.search(r'title=["\']([^"\']+)', whole)
    raw = t.group(1) if t else re.sub(r"<[^>]+>", "", inner)
    # 列表里偶发零宽空格/ BOM，进文件名和引用都会变成看不见的脏字符
    return gc.html_mod.unescape(raw).replace("\u200b", "").replace("\ufeff", "").strip()


def parse_js(html: str) -> list[dict[str, str]]:
    out = []
    for m in _JS_ITEM.finditer(html):
        out.append(
            {
                "url": gc.html_mod.unescape(m.group(1)).strip(),
                "title": _title_of(m.group(2), m.group(0)),
                "date": m.group(3),
            }
        )
    return out


def parse_gov(html: str, base: str) -> list[dict[str, str]]:
    out = []
    for m in _GOV_ITEM.finditer(html):
        out.append(
            {
                "url": urllib.parse.urljoin(base, gc.html_mod.unescape(m.group(1))),
                "title": _title_of(m.group(2), m.group(0)),
                "date": m.group(3),
            }
        )
    return out


def list_page(parser: str, page: int, cat: dict) -> str:
    if parser == "js":
        return JS_PROXY.format(page=page)
    return str(cat["list"]).format(page="" if page == 1 else page - 1)


def collect(source: str, state: dict, limit: int) -> list[dict]:
    cfg = SOURCES[source]
    parser = cfg["parser"]
    known = state["items"]
    found: list[dict] = []
    seen: set[str] = set()
    fetcher = gc.Fetcher(delay=cfg["delay"], retry=1)
    for cat in cfg["cats"]:
        for page in range(1, int(cat["pages"]) + 1):
            url = list_page(parser, page, cat)
            html, err = fetcher.get(url, cfg["referer"])
            if not html:
                print(f"[policy] ! {cfg['name']} / {cat['name']} 第 {page} 页抓不到：{err}")
                break
            items = parse_js(html) if parser == "js" else parse_gov(html, url)
            new = [it for it in items if it["url"] not in known and it["url"] not in seen]
            for it in new:
                it.update(site=source, site_name=cfg["name"], cat=cat["name"])
                seen.add(it["url"])
                found.append(it)
            print(f"[policy] {cfg['name']} / {cat['name']} 第 {page} 页：{len(items)} 条，新 {len(new)} 条")
            if len(found) >= limit:
                return found[:limit]
            if not items:
                break
    return found[:limit]


def _trim_head(body: str, title: str) -> str:
    """去掉正文开头的标题、文号、日期 —— 标题在清单里已经有，正文里再来一遍
    会让预览出现「标题 / 标题 / 文号 / 日期 / 各市…」四行噪音。"""
    lines = [ln for ln in body.split("\n") if ln.strip()]
    while lines:
        head = lines[0].strip()
        if (
            title.startswith(head)
            or head in title
            or _META_RE.match(head)
            or (len(head) < 12 and title.startswith(head))
        ):
            lines.pop(0)
            continue
        break
    return "\n".join(lines)


def fetch(items: list[dict], dry_run: bool = False) -> list[dict]:
    out = []
    by_site: dict[str, list[dict]] = {}
    for it in items:
        by_site.setdefault(it["site"], []).append(it)
    for site, group in by_site.items():
        cfg = SOURCES[site]
        fetcher = gc.Fetcher(delay=cfg["delay"], retry=1)
        for it in group:
            if dry_run:
                print(f"[policy] + {it['site_name']} / {it['cat']}｜{it['title'][:60]}")
                continue
            html, err = fetcher.get(it["url"], cfg["referer"])
            if not html:
                print(f"[policy] ! 《{it['title'][:30]}》抓不到：{err}")
                continue
            body = gc.html_to_lines(gc._slice_container(html, cfg["content"]))
            body = _trim_head(body, it["title"])
            if len(body) < 120:
                print(f"[policy] ! 《{it['title'][:30]}》正文太短（{len(body)} 字），跳过")
                continue
            it["body"] = body
            out.append(it)
            print(f"[policy] ↳ {it['site_name']}｜{it['title'][:40]}｜{len(body)} 字")
    return out


def materialize(items: list[dict]) -> int:
    """全部进 `doc_src/rule`：政策文件不是法规，不能进 law_src。"""
    import lawbook

    n = 0
    for it in items:
        title = it["title"].strip()
        if not title or not it.get("body"):
            continue
        if lawbook.find_by_title(title) is not None:
            print(f"[policy] = 法规库已有《{title[:40]}》，跳过")
            continue
        path = ROOT / "data" / "doc_src" / "rule" / f"{gc.slug(title, it['url'])}.txt"
        gc._write_material(
            path,
            title,
            it["body"],
            {
                "source_url": it["url"],
                "issuer": it["site_name"],
                "level": "政策文件",
            },
        )
        n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="上级政策文件采集（江苏省政府 + 国务院）")
    ap.add_argument("--site", default="all", help="js / gov / all")
    ap.add_argument("--limit", type=int, default=20, help="每个站点最多抓几条新条目")
    ap.add_argument("--fetch", action="store_true", help="抓正文并落盘")
    ap.add_argument("--import", dest="do_import", action="store_true", help="落盘后直接入库")
    ap.add_argument("--dry-run", action="store_true", help="只列出新条目，不抓正文")
    ap.add_argument("--due", type=float, default=0, help="距上次成功不足 N 小时就跳过")
    args = ap.parse_args(argv)

    sites = list(SOURCES) if args.site == "all" else [args.site]
    for s in sites:
        if s not in SOURCES:
            print(f"[policy] 未知站点：{s}（可选 js / gov / all）")
            return 2

    state = load_state()
    if args.due and state.get("last_run"):
        gap = time.time() - float(state["last_run"])
        if gap < args.due * 3600:
            print(f"[policy] 距上次不足 {args.due} 小时，跳过")
            return 0

    items: list[dict] = []
    for s in sites:
        items += collect(s, state, args.limit)

    if not items:
        print("[policy] 没有新条目")
        return 0

    if not args.fetch and not args.dry_run:
        for it in items:
            print(f"[policy] + {it['site_name']} / {it['cat']}｜{it['date']}｜{it['title'][:70]}")
        print(f"\n[policy] 共 {len(items)} 条新条目。加 --fetch 抓正文，--fetch --import 直接入库。")
        return 0

    got = fetch(items, dry_run=args.dry_run)
    if args.dry_run:
        return 0
    if not got:
        print("[policy] 没有抓到可用正文")
        return 1

    n = materialize(got)
    for it in got:
        state["items"][it["url"]] = {
            "title": it["title"],
            "date": it.get("date") or "",
            "site": it["site"],
            "cat": it["cat"],
        }
    state["last_run"] = int(time.time())
    save_state(state)

    print(f"\n[policy] 落盘 {n} 篇（共抓到 {len(got)} 篇，跳过重复/法规库已有 {len(got) - n} 篇）")
    if args.do_import and n:
        rc = gc.run_import({"news": 0, "law": 0, "rule": n})
        print(f"[policy] 入库完成，rc={rc}")
        return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
