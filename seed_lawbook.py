"""入库「法律法规」样板库：法规原文按条解析，问答能引到第几条。

    python seed_lawbook.py            # 入库（已存在则跳过）
    python seed_lawbook.py --force    # 删掉重建
    python seed_lawbook.py --list     # 只看库里有什么

这一步补的是知识库原来没有的那一半：
- 已有的 5 个库是**摘要与栏目索引**（公报要点、民生实事节选、政府信息公开各栏目的
  标题+链接），回答不了「按第几条」；
- 这个库是**法规原文**，切分单位是「条」，检索结果能写成
  《中华人民共和国政府信息公开条例》第三十三条，可以直接拿去做依据。

两份落地：
1. `rag` 分类库「法律法规」—— 存全文，给阅读视图用（按章分节、可全文检索）；
2. `lawbook` 条款库 —— 存按条切好的结构，给「第X条」检索与引用用。
两者用 kb_id / doc_id 互指，同一份文件在两处看得到。

原文从哪来：中国政府网（www.gov.cn）公开发布页，抓下来存成 `data/law_src/*.txt`。
**不改写、不节选**，只去掉了网页的栏目导航尾巴（见 lawbook._TAIL_NOISE）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "core"))

import lawbook  # noqa: E402
import rag  # noqa: E402

SRC_DIR = ROOT / "data" / "law_src"
BASE_NAME = "法律法规"

# 每部法规的登记信息。文号、施行日期、效力层级都是原文里写着的，不是推测 ——
# 这几栏是「这份文件还算不算数」的判据，不能靠猜。
BOOKS = [
    {
        "file": "政府信息公开条例-2019.txt",
        "title": "中华人民共和国政府信息公开条例",
        "short": "政府信息公开条例",
        "doc_no": "国务院令第711号",
        "issuer": "国务院",
        "level": "行政法规",
        "effective_from": "2019-05-15",
        "source_url": "https://www.gov.cn/zhengce/content/2019-04/15/content_5382991.htm",
        "source_name": "中国政府网",
    },
]


def _base() -> dict:
    """取「法律法规」库，没有就建。挂了 kind=law，清单页单独一个 chip。"""
    for b in rag.list_bases():
        if b["name"] == BASE_NAME:
            return b
    return rag.create_base(BASE_NAME, "法规原文：按条解析、可引用到第几条", kind="law", label="法律法规")


def _doc_of(base_id: str, name: str) -> dict | None:
    for d in rag.list_documents(base_id):
        if d["name"] == name:
            return d
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="入库法规原文并解析到条")
    ap.add_argument("--force", action="store_true", help="删掉重建")
    ap.add_argument("--list", action="store_true", help="只列出现状")
    args = ap.parse_args(argv)

    if args.list:
        for b in lawbook.list_books():
            print(f"- 《{b['title']}》 {b['doc_no']}｜{b['chapter_count']} 章 {b['article_count']} 条"
                  f"｜{b['validity']['label']}")
        s = lawbook.stats()
        print(f"共 {s['books']} 部、{s['articles']} 条")
        return 0

    if args.force:
        for b in list(lawbook.list_books()):
            lawbook.delete_book(b["id"])
            print(f"[law] 删除《{b['title']}》")
        for b in rag.list_bases():
            if b["name"] == BASE_NAME:
                rag.delete_base(b["id"])
                print(f"[law] 删除分类库「{BASE_NAME}」")

    base = _base()
    made = 0
    for spec in BOOKS:
        path = SRC_DIR / spec["file"]
        if not path.exists():
            print(f"[law] ! 找不到原文：{path}")
            return 1
        text = path.read_text(encoding="utf-8")
        # 先解析再写入：解析失败就整本不入库，避免留下一份「看着在库里、其实
        # 一条都检索不到」的法规（那比没有更误导人）
        try:
            parsed = lawbook.parse(text)
        except ValueError as exc:
            print(f"[law] ! 《{spec['title']}》解析失败：{exc}")
            return 1

        doc = _doc_of(base["id"], path.name)
        if doc is None:
            doc = rag.upload_document(
                base["id"],
                path.name,
                text.encode("utf-8"),
                content_type="text/plain",
                doc_no=spec.get("doc_no") or "",
                effective_from=spec.get("effective_from") or "",
            )
            print(f"[law] + 原文入库：{doc['name']}（{doc['chars']} 字 · {doc['chunk_count']} 块）")
        else:
            print(f"[law] = 原文已在库：{doc['name']}")

        book = lawbook.add_book(
            title=spec["title"],
            text=text,
            doc_no=spec.get("doc_no") or "",
            issuer=spec.get("issuer") or "",
            level=spec.get("level") or "",
            short=spec.get("short") or "",
            effective_from=spec.get("effective_from") or "",
            source_url=spec.get("source_url") or "",
            source_name=spec.get("source_name") or "",
            kb_id=base["id"],
            doc_id=doc["id"],
            replace=True,
        )
        print(f"[law] + 《{book['title']}》：{len(parsed['chapters'])} 章 {book['article_count']} 条"
              f"｜{spec['doc_no']}｜{spec['effective_from']} 起施行")
        made += 1

    s = lawbook.stats()
    print(f"\n[law] 完成：{made} 部入库，库里共 {s['books']} 部 / {s['articles']} 条")
    print("[law] 试问：申请公开政府信息多久能答复 → 应引到第三十三条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
