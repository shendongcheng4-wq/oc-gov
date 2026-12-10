#!/usr/bin/env python
"""批量入库「非法规」材料：按**参谋域**分库，制度按章切、政策新闻整篇入。

    python tools/doc_import.py --dir data/doc_src/rule --chunk chapter --role norm --dry-run
    python tools/doc_import.py --dir data/doc_src/rule --chunk chapter --role norm
    python tools/doc_import.py --dir data/doc_src/news --chunk whole --role news

和 `law_import.py` 的分工：那个只管**有条款结构**的法规（一条一条能引用到第X条，
另写一份进 `law.json`）；这个管法规以外的两类 ——

| 材料 | 粒度 | role | 答复里怎么用 |
|---|---|---|---|
| 制度、规范、方案、工作规则 | `chapter`（一、二、三 / 第X章） | `norm` | 可以当依据引：「按《X 办法》第二部分」 |
| 政策新闻、解读、通报、答记者问 | `whole`（整篇一块） | `news` | 只作背景，**不作出处** |

为什么要分：政策新闻里常夹着「预计」「力争」「据了解」，把它按段切开检索，命中的
半句话读起来像规定，实际是记者转述。整篇入、标 `news`，答复层才拦得住。

**目标库由参谋域决定**：同一个目录里的文件可能分属不同域，逐篇判、逐篇入
（`core/domain_router`）。目录不再对应一个库 —— 采集回来的「制度规范」目录里
既有经济口的产业政策，也有生态口的河道办法，按目录建库等于把类型当成了归属。

元数据放同目录 `manifest.json`（按文件名索引）：

    {"某制度.txt": {"title": "某制度", "doc_no": "溧政办发〔2026〕1号",
                     "effective_from": "2026-01-01", "source_url": "https://…",
                     "domain": "economy"}}

`domain` 可写域 id（`economy`）或中文名（「经济运行」），写了就不再打分 ——
这是人工纠偏的入口。缺元数据不影响入库（能在检索里出现、能读），只是正文页面上
不显示文号与施行日期。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import domain_kb  # noqa: E402
import rag  # noqa: E402
from law_import import html_to_text, read_text  # noqa: E402

SUFFIXES = {".txt", ".md", ".html", ".htm"}
ROLES = {"norm": "制度依据", "news": "政策动态"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="批量入库制度规范 / 政策新闻（按参谋域分库）")
    ap.add_argument("--dir", required=True, help="材料目录")
    ap.add_argument("--domain", default="",
                    help="强制归到某个域（id 或中文名）；留空则逐篇判")
    ap.add_argument("--chunk", default="chapter", choices=["article", "chapter", "whole"],
                    help="切块粒度：制度 chapter，新闻 whole")
    ap.add_argument("--role", default="norm", choices=sorted(ROLES), help="答复里能不能当依据")
    ap.add_argument("--manifest", default="", help="元数据清单（默认取目录下 manifest.json）")
    ap.add_argument("--rebuild", action="store_true", help="同名文件重传（换粒度后用）")
    ap.add_argument("--dry-run", action="store_true", help="只报告切块与归属，不写库")
    args = ap.parse_args(argv)

    folder = Path(args.dir)
    if not folder.is_dir():
        print(f"[doc] ! 目录不存在：{folder}")
        return 1
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in SUFFIXES)
    if not files:
        print("[doc] 没有可导入的 txt / md / html")
        return 1

    manifest: dict[str, dict] = {}
    mpath = Path(args.manifest) if args.manifest else folder / "manifest.json"
    if mpath.exists():
        try:
            got = json.loads(mpath.read_text(encoding="utf-8"))
            manifest = got if isinstance(got, dict) else {}
        except json.JSONDecodeError as exc:
            print(f"[doc] ! manifest 解析失败（{exc}），按无元数据处理")

    # 每个库的「已有文件」单独记：同一批文件会落进不同域库，不能共用一个字典。
    existing: dict[str, dict[str, dict]] = {}
    ok, skipped, failed = 0, 0, 0
    for path in files:
        try:
            text = read_text(path)
        except OSError as exc:
            print(f"[doc] ! 读不了 {path.name}：{exc}")
            failed += 1
            continue
        meta = dict(manifest.get(path.name) or {})
        title = str(meta.get("title") or "").strip() or path.stem
        parts = rag.chunk_structured(text, args.chunk)
        if not parts:
            print(f"[doc] ! 《{title}》切不出块（空文件？），跳过")
            failed += 1
            continue

        forced = str(args.domain or meta.get("domain") or "").strip()
        try:
            got, base = domain_kb.route(title, text, forced=forced, create=not args.dry_run)
        except ValueError as exc:
            print(f"[doc] ! 《{title}》{exc}")
            failed += 1
            continue
        avg = sum(len(p["text"]) for p in parts) // max(1, len(parts))
        print(f"[doc] + 《{title}》→ {got['label']}｜{len(parts)} 块 · 粒度 {args.chunk} · "
              f"均 {avg} 字 · {ROLES[args.role]}" + ("（人工指定）" if got.get("forced") else ""))
        if args.dry_run:
            for p in parts[:2]:
                print(f"       · {p['meta']} {p['text'][:50].replace(chr(10), ' ')}")
            ok += 1
            continue

        bucket = existing.setdefault(base["id"], {d["name"]: d for d in rag.list_documents(base["id"])})
        doc = bucket.get(path.name)
        if doc is not None:
            if not args.rebuild:
                print(f"[doc] = 已在库中，跳过：{path.name}（要换粒度加 --rebuild）")
                skipped += 1
                continue
            rag.delete_document(base["id"], doc["id"])
            bucket.pop(path.name, None)
        try:
            doc = rag.upload_document(
                base["id"],
                path.name,
                text.encode("utf-8"),
                content_type="text/plain",
                doc_no=meta.get("doc_no") or "",
                effective_from=meta.get("effective_from") or "",
                effective_to=meta.get("effective_to") or "",
                chunk_mode=args.chunk,
                role=args.role,
                source_url=meta.get("source_url") or "",
            )
        except (ValueError, LookupError) as exc:
            print(f"[doc] ! 《{title}》入库失败：{exc}")
            failed += 1
            continue
        bucket[path.name] = doc
        # 切块粒度是「要来的」，实际拿到什么要如实回报：说是 chapter 结果全是 fixed，
        # 意味着这份文件没有可认的层次，检索仍能命中，但位置说不出来
        got_mode = (doc.get("chunk_count") and parts[0]["meta"].get("mode")) or ""
        if got_mode and got_mode != args.chunk:
            print(f"[doc]   · 注意：实际按 {got_mode} 切（文件里没认出 {args.chunk} 的层次）")
        ok += 1

    print(f"\n[doc] 完成：{ok} 份入库 / 跳过 {skipped} / 失败 {failed}")
    if args.dry_run:
        print("[doc] --dry-run，未写入")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
