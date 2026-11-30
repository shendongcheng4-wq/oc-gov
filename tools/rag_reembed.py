#!/usr/bin/env python
"""给知识库里「有切块、没向量」的文档补算向量。

    python tools/rag_reembed.py                # 只修标记为 embedded: false 的
    python tools/rag_reembed.py --kb kb_xxxx   # 只修一个库
    python tools/rag_reembed.py --force        # 已向量化的也重算（换模型后用）
    python tools/rag_reembed.py --dry-run      # 只报告缺多少，不动数据

什么时候需要它：

    `seed_docs.py` / `seed_govinfo.py` 用系统 python 跑，而 fastembed 只装在本机
    venv 里 —— 那两次入库的 5 个库、58 个块全部落成 `embedded: false`。服务进程
    里有模型，检索就只走向量一路，`WHERE embedding IS NOT NULL` 扫回零行。
    现象是「知识库明明有 30 份文件，搜正文一个字都不出来」，而且不报错。

    现在 `rag.search` 已经会按库判断、没向量的库自动走关键词，所以这个脚本不是
    救命用的，是**把检索质量修回来**：关键词只能命中字面，向量才能召回换说法。

注意解释器：必须用装了 fastembed 的那个（本机 `.venv/Scripts/python.exe`），
否则脚本会明确报「向量模型不可用」，不会假装成功。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import rag  # noqa: E402


def _survey(kb_id: str) -> list[dict]:
    """不清点 sqlite，只看控制面：要补的是 doc["embedded"] 为假的那些。"""
    bases = [b for b in rag._state()["bases"] if not kb_id or b["id"] == kb_id]
    out = []
    for b in bases:
        docs = b.get("documents") or []
        missing = [d for d in docs if not d.get("embedded")]
        out.append(
            {
                "id": b["id"],
                "name": b["name"],
                "docs": len(docs),
                "missing": len(missing),
                "chunks": sum(int(d.get("chunk_count") or 0) for d in missing),
            }
        )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="给已有切块补算向量")
    ap.add_argument("--kb", default="", help="只修这个库 id（默认全部）")
    ap.add_argument("--force", action="store_true", help="已向量化的也重算")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不写库")
    args = ap.parse_args(argv)

    rows = _survey(args.kb)
    if not rows:
        print("[reembed] 没有可处理的分类库")
        return 1
    for r in rows:
        print(f"[reembed] {r['name']}（{r['id']}）：{r['docs']} 份，"
              f"缺向量 {r['missing']} 份 / {r['chunks']} 块")
    if args.dry_run:
        print("[reembed] --dry-run，未写入")
        return 0
    if not args.force and all(r["missing"] == 0 for r in rows):
        print("[reembed] 全部已向量化，无需处理（要重算加 --force）")
        return 0

    try:
        got = rag.reembed(args.kb, force=args.force)
    except RuntimeError as exc:
        print(f"[reembed] ! {exc}")
        return 2

    for b in got["bases"]:
        print(f"[reembed] + {b['name']}：补 {b['docs']} 份 / {b['chunks']} 块"
              f"（跳过 {b['skipped']}）")
    print(f"\n[reembed] 完成：{got['docs']} 份文档、{got['chunks']} 个块补上向量"
          f"，跳过 {got['skipped']} 份")
    print("[reembed] 重启服务后生效（索引由进程重新打开；页面刷新即可）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
