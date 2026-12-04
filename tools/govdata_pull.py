"""拉政务接口的数据，落快照。

**为什么是离线定时跑，而不是接口里边查边拉**：见 `core/metrics/govdata.py` 顶部。
一句话 —— 源库慢一点首屏就废，源库挂一次整屏空白。拉数归拉数，查数归查数。

用法：

    python tools/govdata_pull.py --status              # 现在的快照是什么状态
    python tools/govdata_pull.py --year 2026           # 拉数并落盘
    python tools/govdata_pull.py --year 2026 --dry-run # 只算不落盘，先看数对不对
    python tools/govdata_pull.py --demo                # 用合成数据跑通全链路
    python tools/govdata_pull.py --diff                # 和上一份快照比，哪几期变了

定时任务（Windows 任务计划 / cron）每天跑一次 `--year 今年` 就够。发改委的月度
调度表在次月上旬汇总完，8 号以后跑能一次拿到上一月的数。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "metrics"))

import govdata  # noqa: E402


def _fmt(snap: dict) -> str:
    if not snap.get("ok") and snap.get("error"):
        return f"  失败：{snap.get('error')} · {snap.get('message')}"
    lines = []
    metrics = snap.get("metrics") or {}
    for code, periods in metrics.items():
        lines.append(f"  {code}")
        for period in sorted(periods):
            row = periods[period]
            extra = ""
            if "numerator_yi" in row:
                extra = f"（{row['numerator_yi']:g} / {row['denominator_yi']:g} 亿元）"
            lines.append(f"    {period}  {row.get('value')}{extra}")
    totals = snap.get("totals") or {}
    if totals:
        lines.append("  合计：" + "、".join(f"{k}={v}" for k, v in totals.items()))
    for w in snap.get("warnings") or []:
        lines.append(f"  ! {w}")
    return "\n".join(lines)


def _status() -> int:
    h = govdata.health()
    print(f"接口层：{'已启用' if h['enabled'] else '未启用'}")
    print(f"配置：{h['config']}")
    if h.get("message"):
        print(f"  {h['message']}")
    if h.get("configured"):
        print(f"  已配置数据源：{h['configured']}；指标：{h.get('metrics')}")
    for name, s in (h.get("sources") or {}).items():
        print(f"\n[{name}]")
        if s.get("message"):
            print(f"  {s['message']}")
            continue
        print(f"  拉取时间：{s.get('pulled_at')}（{s.get('year')} 年，快照 {s.get('snapshot')}）")
        print(f"  接口行数：{s.get('endpoints')}")
        print(f"  指标期次：{s.get('metrics')}")
        print(f"  合计：{s.get('totals')}")
        for w in s.get("warnings") or []:
            print(f"  ! {w}")
    return 0


def _demo_fetcher(source: str, endpoint: str) -> list[dict]:
    """合成一份「像真的」源库返回，用来验证从取数到指标的整条链。

    数字是编的，但**结构照着源库长**：包括 varchar 存的金额、int 和 str 混着的
    状态码、审核不通过的填报、已删除项目、重复导入的行、退库没清的企业 ——
    这些才是接入时真正会咬人的地方，示例数据太干净等于没测。
    """
    if source == "ent":
        return _demo_ent()
    year = 2026
    projects, plans, processes = [], [], []
    # 12 个项目，年度计划合计 3,120,000 万元 = 312 亿
    for i in range(1, 13):
        projects.append(
            {
                "id": i,
                "del_flag": 1 if i == 12 else 0,          # 第 12 个是已删除的
                "freeze_status": 1 if i == 11 else 0,     # 第 11 个被冻结（仍计入）
                "status": 3,
                "town": (i % 4) + 1,
            }
        )
        plans.append(
            {
                "project_id": i,
                "apply_year": year,
                "year_invest": 260000,                     # varchar 风格的整万
                "status": "1",                             # 字符串状态码
            }
        )
    # 1—9 月填报：每月每项目 26000 万，第 10 个项目 8 月起审核不通过
    for m in range(1, 10):
        for i in range(1, 13):
            status = 2
            if i == 10 and m >= 8:
                status = 1                                # 待审核，不计入
            processes.append(
                {
                    "project_id": i,
                    "apply_year": year,
                    "apply_month": f"{year}-{m:02d}",
                    "used_invest": "26000.000",
                    "apply_status": status,
                }
            )
    return {"plans": plans, "processes": processes, "projects": projects}[endpoint]


def _demo_ent() -> list[dict]:
    """溧企云 · 规上企业产销利税表。300 家规上企业 × 9 个月。

    故意埋了两个坑：
      - 每家企业的 `total_output` 是**本月止累计**（不是当月），所以全市数按月加总，
        不再对月份累计；
      - 第 300 家企业是退库没清的（`is_large=0`），另外有一行是同企业同月的重复
        导入（create_time 更新）—— 两种都会让全市产值虚高。
    """
    rows: list[dict] = []
    for m in range(1, 10):
        for cid in range(1, 301):
            cum = 8800.0 * m
            rows.append(
                {
                    "month": f"2026{m:02d}",          # varchar(6) 的紧凑写法
                    "company_id": cid,
                    "is_large": 0 if cid == 300 else 1,
                    "total_output": cum,
                    "last_total_output": cum / 1.087,  # 同期产值，用来算同比
                    "total_tax": cum * 0.045,
                    "total_profit": cum * 0.082,
                    "create_time": "2026-10-08 09:00:00",
                }
            )
        # 同企业同月的重复导入（月末修订）：不改 create_time 的话会被当成两倍
        rows.append(
            {
                **rows[-2],
                "total_output": rows[-2]["total_output"] + 1200,
                "last_total_output": rows[-2]["last_total_output"],
                "total_tax": rows[-2]["total_tax"] + 60,
                "total_profit": rows[-2]["total_profit"] + 90,
                "create_time": "2026-10-09 16:20:00",
            }
        )
    return rows


def _diff() -> int:
    """和上一份快照比，哪几期变了、变了多少。

    接入初期最该天天看的就是这张表：数突然掉一半，多半是别人的状态码改了；
    数突然涨十倍，多半是单位改了。两种都不报错。
    """
    snaps = govdata.snapshots(limit=3)
    if len(snaps) < 2:
        print("快照不足两份，没有可比的。先跑两次 --year。")
        return 0
    new, old = snaps[0], snaps[1]
    print(f"对比：{old.get('file')} → {new.get('file')}")
    changed = 0
    for code, periods in (new.get("metrics") or {}).items():
        before = ((old.get("metrics") or {}).get(code) or {})
        for period in sorted(periods):
            a = periods[period].get("value")
            b = (before.get(period) or {}).get("value")
            if b is None:
                print(f"  {code} {period}：新增 {a}")
                changed += 1
            elif a != b:
                pct = (a - b) / b * 100 if b else float("inf")
                print(f"  {code} {period}：{b} → {a}（{pct:+.1f}%）")
                changed += 1
    if not changed:
        print("  没有变化。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="政务接口拉数")
    ap.add_argument("--source", default="prj", help="数据源名（config/govdata.json 里的 key）")
    ap.add_argument("--year", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true", help="只算不落盘")
    ap.add_argument("--demo", action="store_true", help="用合成数据跑通链路，不落盘")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--diff", action="store_true")
    ap.add_argument("--json", action="store_true", help="输出原始 JSON")
    args = ap.parse_args()

    if args.status:
        return _status()
    if args.diff:
        return _diff()

    if args.demo:
        snap = govdata.refresh(args.source, args.year or 2026, fetcher=_demo_fetcher, write=False)
    else:
        snap = govdata.refresh(args.source, args.year, write=not args.dry_run)

    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        head = "合成数据（不落盘）" if args.demo else ("试算（不落盘）" if args.dry_run else "已落盘")
        print(f"[{args.source}] {head}  拉取时间 {snap.get('pulled_at')}")
        print(_fmt(snap))
    return 0 if snap.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
