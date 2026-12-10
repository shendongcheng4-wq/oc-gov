#!/usr/bin/env python
"""把现有分类库里的文件，按参谋域重新分家（干跑 / 落地）。

    python tools/reclassify_domains.py                    # 干跑：只打印每份文件归哪、为什么
    python tools/reclassify_domains.py --json out.json    # 干跑，同时把映射写成 JSON
    python tools/reclassify_domains.py --override fix.json --apply
    python tools/reclassify_domains.py --apply            # 真改数据

干跑和落地区别只在最后一步：判定逻辑共用 `core/domain_router.classify`，
所以人在干跑表上看到的归属，就是落地时会写进去的归属 —— 不允许两套规则。

`--override` 收一份 `{"文件名": "域 id 或中文名"}`：干跑表总有几条判得不对，
让人逐条改词表不如给一张例外表 —— 词表是给下一次采集用的，例外是这一批文件的
人工裁决。

## 落地做了什么

1. 六个参谋域各建一个分类库（域中文名做库名，域 id 做 `kind`）；有文件落到
   综合的，再建一个「综合政策」。已有的同名库直接复用。
2. 每份文件按**原文字节**重新入库到目标域库：重新解析、重新切块、重新向量化。
   不搬 sqlite 索引是有意的 —— 重跑一遍才是「同一份文件在新家里长得和在旧家
   一样」，也顺手修掉历史遗留的 `embedded: false`。元数据（role / chunk_mode /
   时效四栏 / 来源网址）逐项带过去。
3. 法规全文的 `kb_id/doc_id` 跟着改指向：法条条目上的「读原文」按钮靠它跳转，
   不改就会跳到已经删掉的旧库。
4. 旧库只有**搬迁全部成功**才删；任何一份失败都留着旧库并报错 —— 宁可多一个
   旧库，也不能出现「文件在两边都没有」。

## 为什么不是原地改 kind

归类挂在库上，不是挂在文件上（见 `core/rag.create_base`）。要按域分，就必须
按域建库、按域搬文件；只把旧库的 `kind` 改成某个域，等于宣称整个「制度规范」
库都是同一个域的。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import domain_kb  # noqa: E402
import domain_router  # noqa: E402
import lawbook  # noqa: E402
import rag  # noqa: E402


def _body(kb_id: str, doc_id: str) -> str:
    """取正文开头几块当判据。不重解析原文：索引里就是切好的原文。"""
    return "\n".join(rag.preview_chunks(kb_id, doc_id, 4))


def scan(bases: list[dict], overrides: dict[str, str] | None = None) -> list[dict]:
    """逐库逐文件跑判定，返回一行一份的明细。"""
    overrides = overrides or {}
    rows: list[dict] = []
    for base in bases:
        for doc in rag.list_documents(base["id"]):
            title = domain_router.display_title(doc["name"])
            forced = str(overrides.get(doc["name"]) or "")
            got = domain_router.classify(title, _body(base["id"], doc["id"]), forced=forced)
            rows.append(
                {
                    "from_base": base["name"],
                    "from_kb": base["id"],
                    "doc_id": doc["id"],
                    "name": doc["name"],
                    "title": title,
                    "role": str(doc.get("role") or ""),
                    "chunk_mode": str(doc.get("chunk_mode") or ""),
                    "domain": got["id"],
                    "domain_label": got["label"],
                    "score": got["score"],
                    "why": got["why"],
                }
            )
    return rows


def report(rows: list[dict]) -> None:
    order = [d["id"] for d in domain_router.DOMAINS] + [domain_router.GENERAL["id"]]
    labels = {d["id"]: d["label"] for d in domain_router.DOMAINS}
    labels[domain_router.GENERAL["id"]] = domain_router.GENERAL["label"]
    print(f"按参谋域分家 · 干跑 · {time.strftime('%Y-%m-%d %H:%M')}")
    print(f"共 {len({r['from_kb'] for r in rows})} 个库 / {len(rows)} 份文件\n")
    for did in order:
        group = [r for r in rows if r["domain"] == did]
        if not group:
            continue
        print(f"■ {labels[did]}（{did}） {len(group)} 份")
        for r in sorted(group, key=lambda x: x["name"]):
            why = "、".join(r["why"][:4]) or "—"
            print(f"   {r['name']}")
            print(f"      → {r['score']:.1f} 分 · {why}")
        print()
    tally = {labels[d]: sum(1 for r in rows if r["domain"] == d) for d in order}
    print("、".join(f"{k} {v}" for k, v in tally.items() if v))


def _target_bases(rows: list[dict]) -> dict[str, dict]:
    """六个参谋域都建库（空域也建：域存在，参谋的 bases 才有处可绑），
    综合只有真要落文件时才建。返回 `{域 id: 库}`。"""
    out = {d["id"]: domain_kb.base_for(d["id"]) for d in domain_router.DOMAINS}
    if any(r["domain"] == domain_router.GENERAL["id"] for r in rows):
        out[domain_router.GENERAL["id"]] = domain_kb.base_for(domain_router.GENERAL["id"])
    for did, base in out.items():
        print(f"[=] 域库就绪：{base['name']}（{did}）")
    return out


def apply(rows: list[dict]) -> int:
    """真搬。返回非零表示有文件没搬成功（旧库会留着）。"""
    targets = _target_bases(rows)
    moved: list[dict] = []
    failed: list[dict] = []
    for i, r in enumerate(rows, 1):
        src = rag._doc_path(r["from_kb"], r["doc_id"], r["name"])
        if not src.exists():
            failed.append({**r, "error": f"原件不存在：{src.name}"})
            print(f"[!] {i}/{len(rows)} 原件缺失：{r['name']}")
            continue
        doc = next((d for d in rag.list_documents(r["from_kb"]) if d["id"] == r["doc_id"]), {})
        try:
            new = rag.upload_document(
                targets[r["domain"]]["id"],
                r["name"],
                src.read_bytes(),
                content_type=str(doc.get("content_type") or ""),
                doc_no=str(doc.get("doc_no") or ""),
                effective_from=str(doc.get("effective_from") or ""),
                effective_to=str(doc.get("effective_to") or ""),
                superseded_by=str(doc.get("superseded_by") or ""),
                chunk_mode=str(doc.get("chunk_mode") or ""),
                role=str(doc.get("role") or ""),
                source_url=str(doc.get("source_url") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            failed.append({**r, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[!] {i}/{len(rows)} 入库失败：{r['name']} —— {exc}")
            continue
        moved.append({**r, "to_kb": targets[r["domain"]]["id"], "new_doc": new["id"]})
        print(f"[+] {i}/{len(rows)} {r['domain_label']} ← {r['name']}")

    if failed:
        print(f"\n[!] {len(failed)} 份没搬成，旧库一个都不删。先处理失败项再重跑。")
        return 1

    _repoint_lawbooks(moved)

    olds = {r["from_kb"]: r["from_base"] for r in rows}
    targets_ids = {b["id"] for b in targets.values()}
    for kb_id, name in olds.items():
        if kb_id in targets_ids:
            continue  # 复用同名域库时，旧库就是目标库，不能删
        if rag.delete_base(kb_id):
            print(f"[-] 删除旧库「{name}」")
    return 0


def _repoint_lawbooks(moved: list[dict]) -> None:
    """把法条条目上的 kb_id / doc_id 指到新库里的那一份。

    按 **(旧库, 旧文档 id)** 精确对照，不按书名或网址猜：法规全文的文件名带
    年份（`优化营商环境条例-2019.txt`）、书名不带「中华人民共和国」前缀，靠
    字符串比对必然漏一半；而旧库 id + 旧文档 id 就在迁移表里，是确定的。
    """
    by_old = {(m["from_kb"], m["doc_id"]): m for m in moved}
    repointed, missing = 0, 0
    for book in lawbook.list_books():
        key = (str(book.get("kb_id") or ""), str(book.get("doc_id") or ""))
        hit = by_old.get(key)
        if hit is None:
            missing += 1
            continue
        lawbook.repoint(book["id"], hit["to_kb"], hit["new_doc"])
        repointed += 1
    tail = f"，{missing} 部没挂全文（无 kb/doc）" if missing else ""
    print(f"[~] 法条互指已更新 {repointed} 部{tail}")


def move_doc(name: str, domain: str) -> int:
    """把已经入库的一篇文件改到另一个域。

    迁移是一次性的，判错却是长期的：词表改了、人改主意了，都要能只动一条。
    按文件名精确找（同一份文件在库里只有一个家），找到就原字节重传、删旧份；
    法条条目如果指着这一份，一并改指向。
    """
    did = domain_router.resolve(domain)
    if not did:
        print(f"[!] 认不出参谋域：{domain}")
        return 2
    hit = None
    for b in rag.list_bases():
        for d in rag.list_documents(b["id"]):
            if d["name"] == name:
                hit = (b, d)
                break
        if hit:
            break
    if hit is None:
        print(f"[!] 库里找不到文件：{name}")
        return 2
    src_base, doc = hit
    target = domain_kb.base_for(did)
    if src_base["id"] == target["id"]:
        print(f"[=] 已经在「{target['name']}」，不动")
        return 0
    src = rag._doc_path(src_base["id"], doc["id"], doc["name"])
    if not src.exists():
        print(f"[!] 原件不存在：{src}")
        return 2
    new = rag.upload_document(
        target["id"],
        doc["name"],
        src.read_bytes(),
        content_type=str(doc.get("content_type") or ""),
        doc_no=str(doc.get("doc_no") or ""),
        effective_from=str(doc.get("effective_from") or ""),
        effective_to=str(doc.get("effective_to") or ""),
        superseded_by=str(doc.get("superseded_by") or ""),
        chunk_mode=str(doc.get("chunk_mode") or ""),
        role=str(doc.get("role") or ""),
        source_url=str(doc.get("source_url") or ""),
    )
    rag.delete_document(src_base["id"], doc["id"])
    for book in lawbook.list_books():
        if str(book.get("kb_id") or "") == src_base["id"] and str(book.get("doc_id") or "") == doc["id"]:
            lawbook.repoint(book["id"], target["id"], new["id"])
            print(f"[~] 法条互指跟着改：《{book['title']}》")
    print(f"[+] {src_base['name']} → {target['name']}：{name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按参谋域重新分家（干跑默认）")
    ap.add_argument("--base", action="append", default=[], help="只处理这些库（可多次），默认全部")
    ap.add_argument("--override", default="", help="例外表 JSON：{文件名: 域 id 或中文名}")
    ap.add_argument("--move", default="", help="只把这一篇文件改到 --to 指定的域")
    ap.add_argument("--to", default="", help="配合 --move：目标域 id 或中文名")
    ap.add_argument("--apply", action="store_true", help="真改数据")
    ap.add_argument("--json", default="", help="把映射写到这个 JSON 文件")
    args = ap.parse_args(argv)

    if args.move:
        if not args.to:
            print("[!] --move 要配 --to")
            return 2
        return move_doc(args.move, args.to)

    overrides: dict[str, str] = {}
    if args.override:
        try:
            got = json.loads(Path(args.override).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[!] 例外表读不了：{exc}")
            return 2
        overrides = {str(k): str(v) for k, v in (got or {}).items()} if isinstance(got, dict) else {}

    wanted = [str(x).strip() for x in args.base if str(x).strip()]
    bases = rag.list_bases()
    if wanted:
        bases = [b for b in bases if b["name"] in wanted or b["id"] in wanted]
        missing = set(wanted) - {b["name"] for b in bases} - {b["id"] for b in bases}
        if missing:
            print(f"[!] 找不到这些库：{'、'.join(sorted(missing))}")
            return 2
    if not bases:
        print("[!] 没有可处理的分类库")
        return 2

    rows = scan(bases, overrides)
    if args.json:
        Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[=] 映射已写入 {args.json}")
    if args.apply:
        return apply(rows)
    report(rows)
    print("\n干跑结束，未改任何数据。加 --apply 落地。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
