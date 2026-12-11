#!/usr/bin/env python
"""给法条库建/更新向量索引（`data/law_idx.sqlite`）。

    python tools/law_reembed.py            # 增量：只补新增/改动的条文
    python tools/law_reembed.py --force    # 全量重算（换模型/维度后）
    python tools/law_reembed.py --stats    # 只看现状
    python tools/law_reembed.py --clear    # 删索引（之后检索退回 BM25）

模型不可用时直接报错、不静默建空索引：向量是加分项，但「以为建了其实没建」
比没建更糟。`lawbook.search` 自己会判断 `lawindex.available()`，不会因此报错。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import lawbook  # noqa: E402
import lawindex  # noqa: E402


def _progress(done: int, total: int) -> None:
    pct = int(done * 100 / total) if total else 100
    print(f"\r  向量化 {done}/{total}（{pct}%）", end="", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="法条向量索引")
    ap.add_argument("--force", action="store_true", help="全量重算")
    ap.add_argument("--stats", action="store_true", help="只看现状")
    ap.add_argument("--clear", action="store_true", help="删索引")
    args = ap.parse_args(argv)

    if args.stats:
        st = lawindex.stats()
        print(f"索引：{st['articles']} 条 / {st['dim']} 维 / 模型 {st['model'] or '—'}")
        print(f"路径：{lawindex.DB_PATH}")
        return 0
    if args.clear:
        lawindex.clear()
        print("已删除向量索引；检索退回 BM25")
        return 0

    s = lawbook.stats()
    print(f"法条库：{s['books']} 部 / {s['articles']} 条")
    try:
        got = lawindex.sync(force=args.force, progress=_progress)
    except RuntimeError as exc:
        print(f"\n[!] {exc}")
        return 2
    print(
        f"\n完成：本次向量化 {got['embedded']} 条，跳过 {got['skipped']} 条；"
        f"索引共 {got['articles']} 条 / {got['dim']} 维"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
