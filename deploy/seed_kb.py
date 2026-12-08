#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 seed/ 里的知识库素材铺进 data/，逐文件「没有才拷」。

为什么不是直接 `cp -r seed/. data/`：
  1. install 脚本要能重复执行。第一次装完、跑了一段时间，运维再执行一次安装脚本
     （升级、换目录、补装依赖），如果整目录覆盖，督办台账和会话就被包里的旧版盖了。
     逐文件判断「目标不存在才拷」让重跑变成安全的空操作。
  2. 中断可以续。拷到一半断了，重跑只补缺的那几份。

用法（安装脚本会调，一般不用手执行）：
    python deploy/seed_kb.py                 # seed/ -> data/
    python deploy/seed_kb.py --dry-run       # 只看会拷什么
    python deploy/seed_kb.py --dst /opt/oc-gov/data
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent

# 带出去的就是这几样，其余 data/ 内容属于本机运行时状态，不随包走
MANIFEST = [
    "law.json",      # 法条库本体（册+条已切好）
    "law_src",       # 法规原文 + manifest（重导入用）
    "doc_src",       # 制度/解读原文（重导入用）
    "rag.json",      # 知识库目录（库、文档、切块数）
    "rag_files",     # 原文落盘，供「查看全文」
    "rag_idx",       # 每库一个 SQLite 向量索引
]


def main() -> int:
    ap = argparse.ArgumentParser(description="铺知识库素材到 data/")
    ap.add_argument("--src", default=str(PKG / "seed"), help="种子目录（默认包内 seed/）")
    ap.add_argument("--dst", default=str(PKG / "data"), help="目标数据目录（默认包内 data/）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    src_root = Path(args.src)
    dst_root = Path(args.dst)

    if not src_root.is_dir():
        print(f"[seed] 没有种子目录，跳过：{src_root}")
        return 0

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    dst_root.mkdir(parents=True, exist_ok=True)

    copied = 0
    skipped = 0
    missing = []
    for name in MANIFEST:
        s = src_root / name
        if not s.exists():
            missing.append(name)
            continue
        if s.is_file():
            targets = [s]
        else:
            targets = sorted(p for p in s.rglob("*") if p.is_file())
        for f in targets:
            rel = f.relative_to(src_root)
            d = dst_root / rel
            if d.exists():
                skipped += 1
                continue
            if not args.dry_run:
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, d)
            copied += 1

    verb = "将拷入" if args.dry_run else "已拷入"
    print(f"[seed] {verb} {copied} 个文件，跳过已存在 {skipped} 个")
    if missing:
        print(f"[seed] 种子包缺这些项（不影响启动）：{', '.join(missing)}")
    if copied and not args.dry_run:
        print(f"[seed] 目标：{dst_root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
