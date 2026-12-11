#!/usr/bin/env python
"""批量导入法规原文：一个目录里的 txt / md / html，逐份解析到条并入库。

    python tools/law_import.py --dir data/law_src --dry-run
    python tools/law_import.py --dir data/law_src
    python tools/law_import.py --file data/law_src/某条例.txt --title "某条例" --doc-no "某令第2号"

和 `seed_lawbook.py` 的分工：那个是**样板库**（固定几部、元数据写死在代码里，给演示
和测试用）；这个是**批量入口**（扫目录、元数据可选，给真实采集用）。

元数据从哪来，按优先级：

1. `--dir` 下的 `manifest.json`，按文件名索引：
       {"某条例.txt": {"title": "某条例", "doc_no": "某令第2号",
                       "issuer": "某市政府", "level": "地方性法规",
                       "effective_from": "2026-01-01",
                       "source_url": "https://…"}}
2. 命令行参数（单文件导入时用）。
3. 都没有 → 标题取正文第一个非空行，文号/生效日期留空（界面上会显示「未标时效」）。

**缺元数据照样入库，但会在汇总里单独列出来。** 一条法规「进了库但没标时效」和
「没进库」是两种状态：前者能检索、能引用，只是界面上会说「未标时效」；后者用户
根本不知道有这份文件。所以不因为缺元数据就拒收 —— 但也不假装它是现行有效。

同一部法规重复导入：默认整本替换（原文有修订时这是想要的行为），`--keep` 则跳过。
"""

from __future__ import annotations

import argparse
import html as html_mod
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import domain_kb  # noqa: E402
import lawbook  # noqa: E402
import rag  # noqa: E402

SUFFIXES = {".txt", ".md", ".html", ".htm"}


def _law_base(title: str, text: str, meta: dict, forced: str, *, create: bool = True) -> tuple[dict, dict | None]:
    """取这本书该进的域库，没有就建。全文进这里，条级结构进 law.json。

    两处都写是有意的：`lawbook` 回答「第X条是什么」，`rag` 回答「这本书长什么样」，
    界面上从法条条目一键跳到按章阅读的原文。**按书判域**：一个目录里的法规
    可能分属不同域（河道蓝线归生态、公积金贴息归民生），不能按目录定一个库。
    """
    return domain_kb.route(title, text, forced=forced, create=create)


def html_to_text(raw: str) -> str:
    """极简 HTML 取文：去脚本样式、块级标签转换行、去标签、反转义。

    不用 bs4：项目零第三方依赖，而法规页的正文结构都很朴素（p / div / br）。
    复杂的页面（Vue SPA、iframe 装正文）本来就得先落到纯文本再进来，见
    docs/lawbook-plan.md 的采集说明。
    """
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|tr|h\d)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html_mod.unescape(text)


def read_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    return html_to_text(raw) if path.suffix.lower() in (".html", ".htm") else raw


_LAW_SUFFIX = ("条例", "规定", "办法", "细则", "决定", "规则", "通知", "意见", "标准")


def guess_title(text: str) -> str:
    """猜标题，按可信度从高到低，只在前 15 行里找。

    为什么不能直接取第一行：门户站和红头文件的第一行常常是「中华人民共和国国务院令」
    或「XX市人民政府文件」，那只是发文机关，不是法规名称（实测第一版就猜成了这样）。
    所以先找**整行就是《书名》**的、再找**以条例/办法结尾且不含「公布/印发」**的行，
    最后才退回第一行。猜出来的标题一律在汇总里提示补 manifest —— 猜不是登记。
    """
    lines = []
    for line in text.split("\n")[:15]:
        s = line.strip().strip("　 \t")
        if s:
            lines.append(s)
    if not lines:
        return ""
    # 1) 整行就是《书名》
    for s in lines:
        m = re.fullmatch(r"《([^》]{4,60})》", s)
        if m:
            return m.group(1)
    # 2) 以法规类型结尾、且不是在说「公布/印发/转发」
    for s in lines:
        if len(s) > 60 or any(w in s for w in ("公布", "印发", "转发", "解读", "答记者问")):
            continue
        if s.endswith(_LAW_SUFFIX):
            return s
    # 3) 行内出现《书名》
    for s in lines:
        m = re.search(r"《([^》]{4,60})》", s)
        if m:
            return m.group(1)
    return lines[0] if len(lines[0]) <= 60 else ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="批量导入法规原文并解析到条")
    ap.add_argument("--dir", default="", help="扫描目录")
    ap.add_argument("--file", default="", help="单个文件")
    ap.add_argument("--manifest", default="", help="元数据清单（默认取目录下 manifest.json）")
    ap.add_argument("--title", default="", help="单文件导入时的标题")
    ap.add_argument("--doc-no", default="", help="发文字号")
    ap.add_argument("--issuer", default="", help="制定机关")
    ap.add_argument("--level", default="", help="效力层级，如 行政法规 / 地方性法规")
    ap.add_argument("--effective", default="", help="施行日期 2026-01-01")
    ap.add_argument("--source-url", default="", help="原文链接")
    ap.add_argument("--keep", action="store_true", help="同名法规已存在时跳过（默认整本替换）")
    ap.add_argument("--no-embed", action="store_true", help="不更新法条向量索引（模型不可用/只想快导）")
    ap.add_argument("--domain", default="",
                    help="强制归到某个域（id 或中文名）；留空则按书名判")
    ap.add_argument("--no-rag", action="store_true", help="只入条级结构，不把全文放进分类库")
    ap.add_argument("--rebuild-rag", action="store_true",
                    help="重传全文（换切块粒度后必须用；doc_id 会变）")
    ap.add_argument("--dry-run", action="store_true", help="只解析报告，不写库")
    args = ap.parse_args(argv)

    files: list[Path] = []
    if args.file:
        files = [Path(args.file)]
    elif args.dir:
        base = Path(args.dir)
        if not base.is_dir():
            print(f"[import] ! 目录不存在：{base}")
            return 1
        files = sorted(p for p in base.iterdir() if p.suffix.lower() in SUFFIXES)
    else:
        print("[import] ! 要么给 --dir，要么给 --file")
        return 1
    if not files:
        print("[import] 没有可导入的 txt / md / html")
        return 1

    manifest: dict[str, dict] = {}
    mpath = Path(args.manifest) if args.manifest else (
        files[0].parent / "manifest.json" if args.dir or args.file else None
    )
    if mpath and mpath.exists():
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                manifest = {}
        except json.JSONDecodeError as exc:
            print(f"[import] ! manifest 解析失败（{exc}），按无元数据处理")

    ok, skipped, failed, no_meta = 0, 0, 0, []
    added_ids: list[str] = []
    # 全文按书进各自的域库：同一批法规可能分属不同域。
    docs_by_base: dict[str, dict[str, dict]] = {}
    for path in files:
        try:
            text = read_text(path)
        except OSError as exc:
            print(f"[import] ! 读不了 {path.name}：{exc}")
            failed += 1
            continue
        meta = dict(manifest.get(path.name) or {})
        if args.file:
            for key, val in (
                ("title", args.title), ("doc_no", args.doc_no), ("issuer", args.issuer),
                ("level", args.level), ("effective_from", args.effective),
                ("source_url", args.source_url),
            ):
                if val:
                    meta[key] = val
        title = str(meta.get("title") or guess_title(text)).strip()
        if not title:
            print(f"[import] ! {path.name} 认不出标题，跳过")
            failed += 1
            continue
        try:
            parsed = lawbook.parse(text)
        except ValueError as exc:
            print(f"[import] ! 《{title}》解析失败：{exc}")
            failed += 1
            continue
        flag = ""
        if not (meta.get("doc_no") or meta.get("effective_from")):
            no_meta.append(title)
            flag = "（缺文号/施行日期，界面会显示未标时效）"
        # 判域放在 dry-run 之前：干跑就要能看出这本书会进哪个库。
        base = None
        domain_label = "只入条级"
        if not args.no_rag:
            try:
                got_dom, base = _law_base(
                    title, text, meta, str(args.domain or meta.get("domain") or "").strip(),
                    create=not args.dry_run,
                )
                domain_label = got_dom["label"] + ("（人工指定）" if got_dom.get("forced") else "")
            except ValueError as exc:
                print(f"[import] ! 《{title}》{exc}")
                failed += 1
                continue
        print(f"[import] + 《{title}》→ {domain_label}｜"
              f"{len(parsed['chapters'])} 章 {len(parsed['articles'])} 条{flag}")
        if args.dry_run:
            ok += 1
            continue
        if args.keep and (lawbook.find_by_title(title) is not None
                          or lawbook.find_by_source(meta.get("source_url") or "") is not None):
            print(f"[import] = 已在库中，跳过：{title}")
            skipped += 1
            continue
        kb_id, doc_id = "", ""
        if base is not None:
            # 全文先入分类库（已有同名文件就不重复上传，避免同一份文件堆两遍）
            bucket = docs_by_base.setdefault(
                base["id"], {d["name"]: d for d in rag.list_documents(base["id"])}
            )
            doc = bucket.get(path.name)
            if doc is not None and args.rebuild_rag:
                # 换切块粒度必须重建：旧的块是 800 字窗口，检索会回「第 7 块」，
                # 而法条要回「第X条」。删了重上，doc_id 会变，law.json 跟着更新。
                rag.delete_document(base["id"], doc["id"])
                bucket.pop(path.name, None)
                doc = None
            if doc is None:
                try:
                    doc = rag.upload_document(
                        base["id"],
                        path.name,
                        text.encode("utf-8"),
                        content_type="text/plain",
                        doc_no=meta.get("doc_no") or "",
                        effective_from=meta.get("effective_from") or "",
                        effective_to=meta.get("effective_to") or "",
                        superseded_by=meta.get("superseded_by") or "",
                        # 法规全文按条切：和 lawbook 的分条同源，检索能指到第几条
                        chunk_mode=meta.get("chunk_mode") or "article",
                        role="norm",
                        # 出处网址要存：政策解读靠它配原文，迁移/重建索引后也靠它认人
                        source_url=meta.get("source_url") or "",
                    )
                    bucket[path.name] = doc
                except (ValueError, LookupError) as exc:
                    print(f"[import] ! 《{title}》全文入库失败（条级仍会入库）：{exc}")
            if doc is not None:
                kb_id, doc_id = base["id"], doc["id"]
        added = lawbook.add_book(
            title=title,
            text=text,
            doc_no=meta.get("doc_no") or "",
            issuer=meta.get("issuer") or "",
            level=meta.get("level") or "",
            short=meta.get("short") or "",
            effective_from=meta.get("effective_from") or "",
            effective_to=meta.get("effective_to") or "",
            superseded_by=meta.get("superseded_by") or "",
            source_url=meta.get("source_url") or "",
            source_name=meta.get("source_name") or "",
            kb_id=kb_id,
            doc_id=doc_id,
            replace=not args.keep,
        )
        if added.get("id"):
            added_ids.append(str(added["id"]))
        ok += 1

    # 新入库的法规补向量：只同步这几本，不全量重算。模型不可用就跳过，不挡入库。
    if added_ids and not args.no_embed:
        try:
            import lawindex

            if lawindex.available():
                scope = [b for b in lawbook._state()["books"] if str(b["id"]) in set(added_ids)]
                got = lawindex.sync(scope)
                print(f"[import] 向量索引：+{got['embedded']} 条（索引共 {got['articles']} 条）")
            else:
                print("[import] 向量索引跳过：模型不可用，检索继续走 BM25")
        except Exception as exc:  # noqa: BLE001 —— 向量坏了不该连坐条文入库
            print(f"[import] ! 向量索引更新失败（不影响条文入库）：{exc}")

    stats = lawbook.stats()
    print(f"\n[import] 完成：{ok} 部入库 / 跳过 {skipped} / 失败 {failed}；"
          f"库里共 {stats['books']} 部 {stats['articles']} 条")
    if no_meta:
        print(f"[import] 缺元数据（{len(no_meta)} 部，需补文号与施行日期）：")
        for t in no_meta[:10]:
            print(f"  - {t}")
    if args.dry_run:
        print("[import] --dry-run，未写入")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
