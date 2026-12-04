"""接入层测试：口径对不对、单位错了会不会拦、启用后指标层认不认。

    python tests/govdata.py

重点不是「代码能跑」，是三条**会静默出错**的地方：
  1. 审核不通过的月度填报被算进分子 —— 完成率凭空多几个点，没人看得出来；
  2. 已删除项目还挂在分母上 —— 完成率偏低，同样看不出来；
  3. 单位配错一个量级 —— 312 亿变 3.12 亿，页面上照样显示得好好的。
三条都用合成数据钉死。合成数据的结构照源库长（varchar 金额、混着 int/str 的
状态码），太干净的样本测不出这些。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "metrics"))
sys.path.insert(0, str(ROOT / "tools"))

TEST = ROOT / "data" / "_test" / "govdata"
shutil.rmtree(TEST, ignore_errors=True)
TEST.mkdir(parents=True, exist_ok=True)

import govdata  # noqa: E402

FAILED: list[str] = []


def ok(cond: bool, what: str, detail: str = "") -> None:
    if cond:
        print(f"  ok  {what}")
    else:
        FAILED.append(what)
        print(f"  FAIL {what}{'  ' + detail if detail else ''}")


def _cfg(unit: str = "万元", enabled: bool = True) -> Path:
    src = json.loads((ROOT / "config" / "govdata.json").read_text(encoding="utf-8"))
    src["enabled"] = enabled
    src["sources"]["prj"]["invest_unit"] = unit
    p = TEST / f"cfg-{unit}.json"
    p.write_text(json.dumps(src, ensure_ascii=False), encoding="utf-8")
    return p


def _point(cfg_path: Path) -> None:
    govdata.CONFIG_PATH = cfg_path
    govdata.SNAP_DIR = TEST / "snap"
    govdata.reset_cache()


def _demo(source: str, endpoint: str):
    from govdata_pull import _demo_fetcher

    return _demo_fetcher(source, endpoint)


def test_rules() -> None:
    print("\n[1] 产业项目库口径：审核态 / 软删除 / 冻结")
    _point(_cfg())
    snap = govdata.refresh("prj", 2026, fetcher=_demo, write=True)
    ok(snap.get("ok") is True, "合成数据能算出指标")
    totals = snap.get("totals") or {}
    ok(totals.get("dead_projects") == 1, "已删除项目被识别", str(totals))
    ok(totals.get("plan_projects") == 11, "已删除项目不计入分母（12 → 11）", str(totals))
    ok(totals.get("frozen_projects") == 1, "冻结项目被单独统计", str(totals))
    # 冻结项目仍计入分母：11 个项目 × 26 万 = 286 亿元
    ok(abs(float(totals.get("plan_invest_yi") or 0) - 286.0) < 0.01, "冻结项目仍在分母里（286 亿）", str(totals))

    m = (snap.get("metrics") or {}).get("FAI_PROGRESS") or {}
    ok("2026-07" in m and "2026-08" in m, "逐月累计出序列")
    ok(abs(float(m["2026-07"]["value"]) - 70.0) < 0.01, "7 月：7×11×26000/2860000=70%", str(m.get("2026-07")))
    # 第 10 个项目 8 月起转「待审核」，分子少了它一个月的 2.6 亿
    ok(abs(float(m["2026-08"]["value"]) - 79.09) < 0.02, "8 月：待审核的填报没进分子（79.09%）", str(m.get("2026-08")))
    ok(abs(float(m["2026-09"]["value"]) - 88.18) < 0.02, "9 月：同上（88.18%）", str(m.get("2026-09")))


def test_ent() -> None:
    print("\n[2] 溧企云：去重、退库过滤、单位")
    _point(_cfg())
    snap = govdata.refresh("ent", 2026, fetcher=_demo, write=True)
    ok(snap.get("ok") is True, "规上企业报表能算出指标")
    totals = snap.get("totals") or {}
    # 300 家里 1 家 is_large=0 → 299
    ok(totals.get("companies") == 299, "退库企业（is_large=0）被排除", str(totals.get("companies")))
    joined = " ".join(snap.get("warnings") or [])
    ok("重复" in joined, "重复导入的行被识别并去重", joined[:100])
    m = (snap.get("metrics") or {}).get("ENT_OUTPUT") or {}
    # 299 家 × 8800 万 × 9 月 + 修订的 1200 万 = 23,681,000 万? 逐月核对到两位
    ok(abs(float(m["2026-09"]["value"]) - 2368.2) < 0.05, "9 月产值累计 2368.2 亿", str(m.get("2026-09")))
    ok(abs(float(m["2026-01"]["value"]) - 263.24) < 0.05, "1 月产值累计 263.24 亿", str(m.get("2026-01")))
    # 本月止累计字段直接加总，不能再对月份累计 —— 2 月若翻倍就是加错了
    ok(float(m["2026-02"]["value"]) < float(m["2026-01"]["value"]) * 2.1, "没有把累计值再累计一次")
    ok(m["2026-09"].get("yoy") is not None, "同期值在表里，同比算得出来", str(m["2026-09"].get("yoy")))

    print("\n[3] 双源并列：统计局主值 + 部门旁证")
    _point(_cfg())
    import mockdata as md

    r = md.query_metric("GY_OUTPUT", "2026-09")
    alts = r.get("alt") or []
    ok(len(alts) == 1, "规上产值带一条旁证", str([a.get("code") for a in alts]))
    if alts:
        a = alts[0]
        ok(a.get("code") == "ENT_OUTPUT", "旁证是溧企云口径", str(a.get("code")))
        ok(a.get("department") == "市工业和信息化局", "旁证出处是工信局", str(a.get("department")))
        ok(abs(float(a.get("diff") or 0) - 217.03) < 0.1, "差值 = 统计局 − 部门口径（217.03 亿）", str(a.get("diff")))
        ok(r.get("value") == 2585.23, "主值仍是统计局核算值，没被覆盖", str(r.get("value")))

    import numgate

    allowed, _ = numgate.facts_of(r)
    ok(any(abs(x - 2368.2) < 0.05 for x in allowed), "旁证的数进数字白名单（模型引用它不算编造）")
    ok(any(abs(x - 217.03) < 0.1 for x in allowed), "差值也在白名单里")

    f = md.query_metric("FAI_TOTAL", "2026-09")
    fa = [x for x in (f.get("alt") or []) if x.get("code") == "PRJ_INVEST_DONE"]
    ok(bool(fa), "固投额也带旁证（清单内完成投资）", str([x.get("code") for x in f.get("alt") or []]))


def test_unit_guard() -> None:
    print("\n[4] 单位配错必须整批拒收")
    _point(_cfg(unit="元"))
    snap = govdata.refresh("prj", 2026, fetcher=_demo, write=False)
    ok(not snap.get("metrics"), "单位配成「元」时不产出任何值", str(snap.get("metrics"))[:80])
    joined = " ".join(snap.get("warnings") or [])
    ok("invest_unit" in joined, "告警里点名是哪个配置项", joined[:120])


def test_metric_layer() -> None:
    print("\n[5] 启用后指标层认不认这条数据")
    _point(_cfg(unit="万元"))
    govdata.refresh("prj", 2026, fetcher=_demo, write=True)

    import mockdata as md
    import realdata as rd

    periods = rd.periods_of("FAI_PROGRESS")
    ok("2026-09" in periods, "realdata 能看到接口期次", str(periods[-3:]))
    src = rd.real_period_source("FAI_PROGRESS", "2026-09") or {}
    ok(src.get("department") == "市发展和改革委员会", "出处部门是发改委，不是统计局", str(src.get("department")))
    ok("产业项目数据库" in str(src.get("interface") or ""), "出处写明走的哪个系统", str(src.get("interface")))

    res = md.query_metric("FAI_PROGRESS", "2026-09")
    ok(res.get("ok") is True, "query_metric 取得出数")
    ok(res.get("real_override") is True, "标记为真数覆盖（界面据此不打「演示值」）")
    ok(res.get("demo") is False, "不再标演示")
    ok(abs(float(res.get("value") or 0) - 88.18) < 0.02, "值来自接口快照", str(res.get("value")))
    ok((res.get("source") or {}).get("department") == "市发展和改革委员会", "source 跟着换成发改委")

    # 接口只到 9 月。10 月已经有演示序列，但绝不能拿演示值冒充接口数 ——
    # 这条是「宁可说没接入，也不答一个编出来的当期数」的最后一道闸。
    miss = md.query_metric("FAI_PROGRESS", "2026-10")
    ok(miss.get("ok") is False, "10 月（接口未覆盖）直说没接入，不回落演示值", str(miss.get("error")))
    ok(miss.get("value") is None, "没有返回值可比", str(miss.get("value")))


def test_closed() -> None:
    print("\n[6] 关掉开关就完全不生效")
    _point(_cfg(enabled=False))
    import realdata as rd

    ok(govdata.enabled() is False, "enabled=false 时整层关闭")
    ok(rd.periods_of("FAI_PROGRESS") == [], "指标层看不到任何接口期次")


def main() -> int:
    test_rules()
    test_ent()
    test_unit_guard()
    test_metric_layer()
    test_closed()
    print()
    if FAILED:
        print(f"{len(FAILED)} 条失败：" + "；".join(FAILED))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
