"""政务接口接入层 —— 把部门系统的数，变成指标库能认的形状。

**它解决什么问题**：`realdata.py` 里那张 REAL_PERIOD 是手抄统计局月报抄来的，
一期一抄，抄完还得两个人对着表核。拿到接口权限之后，这条链该换成自动拉数 ——
但只换「数从哪来」，不换「数长什么样」：仍然要带口径、来源、披露时间三件套，
仍然只覆盖已披露的期次，仍然宁可不给也不猜。

**它不做什么**（这是边界，不是没做完）：

1. **不覆盖统计局口径的硬指标。** GDP、固投、规上工业总产值、财政收入、工业
   用电，这些是统计局核算出来的。企业上报系统里那些「看着像」的字段 ——
   应税销售收入、总电耗、净入库税收 —— 是**另一个口径**。拿它替换，同一屏上
   会出现两个规上产值，而且两个都能追到「来源」；这比没有来源更糟，因为用户
   没法判断该信哪个。要接就接过程性指标（重大项目投资完成率这类），它们的口径
   本来就长在业务系统里，统计局反而没有。
2. **不在请求路径上实时拉数。** 一屏 11 个指标、每个源 3 张表，源库慢 200ms
   首屏就多一秒；源库一挂整屏空白。拉数由 `tools/govdata_pull.py` 定时跑、
   落快照，指标查询只读快照。快照记着 `pulled_at`，等于「这一刻源库说的数」，
   可回溯、可对账。
3. **不猜单位。** 源库金额是万元还是元，写死在配置里。写错了由量级自检拦下来
   —— 单位错一个量级是接入事故里最常见的一种，它不报错，只让屏幕上的数变成
   另一个数（312 亿变 3.12 亿）。

**为什么放在 metrics 这一层**：它产出的就是指标序列，和 realdata 同层同形。
让 knowledge / agent 反向依赖它，是错的。

**接一个新源要改什么**：配置（`config/govdata.json`）＋一个 `_derive_<源名>` 的
聚合函数。聚合口径写在代码里不写在配置里 —— 「哪些状态算数」是业务判断，
改一次要有人签字，塞进 JSON 既没法注释也没法测。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import re
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "govdata.json"
SNAP_DIR = ROOT / "data" / "govdata"

# 金额单位 → 亿元。只认这三种：政务库里出现「千元」「分」的极少，
# 硬塞进来只是给猜错留口子。
_UNIT_TO_YI = {"亿元": 1.0, "万元": 1e-4, "元": 1e-8}

# 全市重大项目年度计划总投资的合理区间（亿元）。溧阳一年固投三百亿上下，
# 重大项目计划投资在百亿级；落到这个区间外，八成是单位配错了。
_PLAN_TOTAL_SANE = (10.0, 3000.0)

_MONTH_PAT = re.compile(r"^(\d{4})\s*[-/.]\s*(\d{1,2})$")
# 6 位紧凑写法：202609。`cxly_large_company_report.month` 是 varchar(6)，
# 导出的就是这种，不认它整张表都读不出期次。
_MONTH6_PAT = re.compile(r"^(\d{4})(\d{2})$")

_cfg_cache: dict[str, Any] | None = None


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------


def config() -> dict[str, Any]:
    """读配置。读不到就当没配 —— 指标查询不该因为一个可选文件挂掉。"""
    global _cfg_cache
    if _cfg_cache is not None:
        return _cfg_cache
    try:
        _cfg_cache = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _cfg_cache = {}
    return _cfg_cache


def reset_cache() -> None:
    """改了配置或落了新快照之后调用，别让进程抱着旧值不放。"""
    global _cfg_cache
    _cfg_cache = None


def enabled() -> bool:
    cfg = config()
    return bool(cfg.get("enabled")) and bool(cfg.get("sources"))


def sources() -> dict[str, Any]:
    return (config().get("sources") or {}) if enabled() else {}


def metric_rule(code: str) -> dict[str, Any]:
    return ((config().get("metrics") or {}).get(code)) or {}


def served_codes() -> list[str]:
    """这一层负责哪些指标。realdata 据此决定要不要往它这边问。"""
    if not enabled():
        return []
    return [c for c, r in (config().get("metrics") or {}).items() if r.get("source") in sources()]


# --------------------------------------------------------------------------
# 快照
# --------------------------------------------------------------------------


def _snapshot_files(source: str) -> list[Path]:
    d = SNAP_DIR / source
    if not d.is_dir():
        return []
    return sorted(d.glob("*.json"), key=lambda p: p.stem, reverse=True)


def snapshots(source: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
    """已落盘的快照，新的在前。兼容按日期命名的旧文件。"""
    out: list[dict[str, Any]] = []
    for name in [source] if source else list(sources()):
        for p in _snapshot_files(name)[:limit]:
            try:
                snap = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(snap, dict):
                continue
            snap.setdefault("source", name)
            snap.setdefault("file", p.name)
            out.append(snap)
    out.sort(key=lambda s: str(s.get("pulled_at") or ""), reverse=True)
    return out


def _annual_snapshots(source: str, year: int | None = None):
    """按拉取时间逆序，每个业务年只取最后一次成功的发布。"""
    seen = set()
    for p in _snapshot_files(source):
        match = re.match(r"^\d{4}-\d{2}-\d{2}-\d+-(\d{4})-", p.stem)
        if match and (match[1] in seen or (year is not None and match[1] != str(year))):
            continue
        try:
            snap = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        metrics = snap.get("metrics") if isinstance(snap, dict) else None
        if not isinstance(metrics, dict) or not any(metrics.values()):
            continue
        key = str(snap.get("year") or p.stem[:4])
        if key in seen or (year is not None and key != str(year)):
            continue
        seen.add(key)
        snap.setdefault("source", source)
        snap.setdefault("file", p.name)
        yield snap


def latest_snapshot(source: str, year: int | None = None) -> dict[str, Any] | None:
    return next(_annual_snapshots(source, year), None)


def _snapshot_for(code: str, period: str = "") -> dict[str, Any] | None:
    src = metric_rule(code).get("source")
    year = int(period[:4]) if period and period[:4].isdigit() else None
    return latest_snapshot(src, year) if src else None


def _write_snapshot(snap: dict[str, Any]) -> Path:
    src = str(snap.get("source") or "unknown")
    d = SNAP_DIR / src
    d.mkdir(parents=True, exist_ok=True)
    stamp = str(snap.get("pulled_at") or "")[:10] or date.today().isoformat()
    fd, name = tempfile.mkstemp(dir=d, prefix=f"{stamp}-{time.time_ns()}-{snap['year']}-", suffix=".tmp")
    tmp = Path(name)
    path = tmp.with_suffix(".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(snap, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


# --------------------------------------------------------------------------
# 取值小工具
# --------------------------------------------------------------------------


def _get(row: Any, path: str) -> Any:
    """按点号路径取值：`data.list` / `project.id`。取不到返回 None。"""
    cur = row
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return None
    return cur


def _num(val: Any) -> float | None:
    """能读成数就读，读不了返回 None。源库金额字段有 varchar 的（见 p_process），
    所以不能假设类型。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    t = str(val).strip().replace(",", "").replace("，", "")
    if not t or t in {"-", "—", "--", "null", "None", "NaN"}:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _int(val: Any) -> int | None:
    n = _num(val)
    return int(n) if n is not None else None


def _eq(val: Any, want: Any) -> bool:
    """状态码比对。源库同一列有的给 int 有的给 "2"，不能直接 ==。"""
    a, b = _num(val), _num(want)
    if a is not None and b is not None:
        return a == b
    return str(val).strip() == str(want).strip()


def _month(val: Any) -> str | None:
    """把 `2026-09` / `2026-9` / `2026/09` / `202609` 读成 `2026-09`。只认年月。"""
    t = str(val or "").strip().replace(" ", "")
    m = _MONTH_PAT.match(t) or _MONTH6_PAT.match(t)
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    return f"{y:04d}-{mo:02d}" if 1 <= mo <= 12 else None


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _auth_headers(src: dict[str, Any]) -> dict[str, str]:
    auth = src.get("auth") or {}
    token = os.environ.get(str(auth.get("env") or ""), "").strip()
    if not token:
        return {}
    return {str(auth.get("name") or "Authorization"): f"{auth.get('prefix') or ''}{token}"}


def _fetch_rows(src_name: str, ep_name: str, year: int) -> list[dict[str, Any]]:
    """拉一张表。失败直接抛 —— 由 refresh 统一兜住，别在这里吞成空列表：
    空列表会被下游当成「这个月没数据」，和「接口挂了」是两件事。"""
    src = sources()[src_name]
    ep = (src.get("endpoints") or {})[ep_name]
    params = "&".join(
        f"{k}={str(v).replace('{year}', str(year))}" for k, v in (ep.get("params") or {}).items()
    )
    url = str(src.get("base_url") or "").rstrip("/") + str(ep.get("path") or "")
    if params:
        url += ("&" if "?" in url else "?") + params

    req = urllib.request.Request(url, headers={"Accept": "application/json", **_auth_headers(src)})
    timeout = float(src.get("timeout") or 8)
    last: Exception | None = None
    for _ in range(int(src.get("retries") or 0) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            rows = _get(body, str(ep.get("rows_key") or "")) if ep.get("rows_key") else body
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
            # 有的接口把列表包一层：{"data": {"list": {...}}}
            if isinstance(rows, dict):
                for key in ("list", "rows", "records", "items"):
                    if isinstance(rows.get(key), list):
                        return [r for r in rows[key] if isinstance(r, dict)]
            raise ValueError(f"{src_name}.{ep_name} 返回里找不到行数组")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
            last = exc
    raise RuntimeError(f"{src_name}.{ep_name} 取数失败：{last}")





# --------------------------------------------------------------------------
# 聚合：产业项目数据库
# --------------------------------------------------------------------------


def _prj_month_done(
    rows: list[dict[str, Any]],
    fr: dict[str, str],
    c: dict[str, Any],
    year: int,
    dead: set[int],
) -> tuple[dict[str, float], int]:
    """按月的审核通过完成投资（源库单位）。返回 (月份→金额, 参与的行数)。"""
    by_month: dict[str, float] = {}
    n = 0
    for row in rows:
        pid = _int(_get(row, fr.get("project_id") or "project_id"))
        if pid is None or pid in dead:
            continue
        if _int(_get(row, fr.get("year") or "apply_year")) not in (None, year):
            continue
        if not _eq(_get(row, fr.get("status") or "apply_status"), c.get("process_status_ok", 2)):
            continue
        m = _month(_get(row, fr.get("month") or "apply_month"))
        if not m:
            continue
        v = _num(_get(row, fr.get("done_invest") or "used_invest"))
        if v is None:
            continue
        by_month[m] = by_month.get(m, 0.0) + v
        n += 1
    return by_month, n


def _cum_series(by_month: dict[str, float], scale: float) -> dict[str, dict[str, Any]]:
    """逐月累计成亿元序列。缺月不补 —— 补等于替源库编一个「本月完成 0」。"""
    out: dict[str, dict[str, Any]] = {}
    cum = 0.0
    for m in sorted(by_month):
        cum += by_month[m]
        out[m] = {"value": round(cum * scale, 2)}
    return out


def _derive_prj(raw: dict[str, list[dict[str, Any]]], src: dict[str, Any], year: int) -> dict[str, Any]:
    """产业项目库 → 市重大项目年度投资完成率。

    口径（这一条要和发改委对的，别自己改）：
      分母 = Σ 该年度「已填报」项目的年度计划总投资
      分子 = Σ 该年度 1 月至当月末「审核通过」的月度完成投资
      完成率 = 分子 / 分母 × 100%

    三个容易被漏掉的过滤，漏一个数就虚高：
      1. `apply_status` 只认审核通过。待审核、审核不通过、暂存都在表里躺着，
         直接把 used_invest 加总，完成率能凭空多出十几个点。
      2. `del_flag=1` 的项目整条排除 —— 分子分母都要排，只排一边会算出怪数。
      3. `year_invest` 为 0 或空的计划不参与 —— 分母加上 0 没用，还会让
         「计划填报率」这种口径看起来比实际好。

    冻结项目（`freeze_status=1`）**不排除**：冻结的是审批流程，不是已经把挖机
    开进场的投资额。排掉会让完成率突然掉下来，而实际投资并没有少。这一点写进
    caveat，让人知道数里含冻结项目。
    """
    f = src.get("fields") or {}
    c = src.get("codes") or {}
    fp, fr, fj = f.get("plans") or {}, f.get("processes") or {}, f.get("projects") or {}
    unit = str(src.get("invest_unit") or "万元")
    scale = _UNIT_TO_YI.get(unit)
    warnings: list[str] = []

    if scale is None:
        return {
            "metrics": {},
            "warnings": [f"invest_unit 配成了「{unit}」，只认 亿元 / 万元 / 元，本期整批拒收。"],
        }

    # 1) 先建「已删除」集合。projects 表可能分页没取全，取不全就 fail-open：
    #    只排除明确标了删除的。宁可多算一个已删项目，也不要因为漏取项目表
    #    把一半项目当已删而算出一个漂亮的假完成率。
    dead: set[int] = set()
    frozen: set[int] = set()
    for row in raw.get("projects") or []:
        pid = _int(_get(row, fj.get("id") or "id"))
        if pid is None:
            continue
        if _eq(_get(row, fj.get("deleted") or "del_flag"), c.get("deleted_yes", 1)):
            dead.add(pid)
        if _eq(_get(row, fj.get("frozen") or "freeze_status"), c.get("frozen_yes", 1)):
            frozen.add(pid)
    if not raw.get("projects"):
        warnings.append("没取到项目表，已删除项目未能排除，完成率可能偏高。")

    # 2) 分子：按月的审核通过完成投资。**先算分子** —— 年度计划没填报（分母为 0）
    #    时，完成投资额本身仍是可用的事实，不该跟着一起被丢掉。
    by_month, n_process = _prj_month_done(raw.get("processes") or [], fr, c, year, dead)
    months = sorted(by_month)
    done_series = _cum_series(by_month, scale)

    # 3) 分母
    plan_total = 0.0
    plan_n = 0
    for row in raw.get("plans") or []:
        pid = _int(_get(row, fp.get("project_id") or "project_id"))
        if pid is None or pid in dead:
            continue
        if _int(_get(row, fp.get("year") or "apply_year")) not in (None, year):
            continue
        if not _eq(_get(row, fp.get("status") or "status"), c.get("plan_status_ok", 1)):
            continue
        v = _num(_get(row, fp.get("plan_invest") or "year_invest"))
        if v is None or v <= 0:
            continue
        plan_total += v
        plan_n += 1

    if plan_total <= 0:
        return {
            "metrics": {"PRJ_INVEST_DONE": done_series} if done_series else {},
            "warnings": [
                f"{year} 年没有生效的年度计划投资，完成率算不出来（分母为 0）；"
                f"完成投资额照常给出。"
            ],
            "totals": {
                "done_invest_yi": round((done_series[months[-1]]["value"] if done_series else 0.0), 2)
            },
        }

    plan_yi = plan_total * scale
    lo, hi = _PLAN_TOTAL_SANE
    if not (lo <= plan_yi <= hi):
        # 单位错的时候，分子分母都错，所以完成投资额也一并扣下 —— 只扣一个会
        # 让屏幕上同时存在「对的」和「错了一个量级的」两个数。
        return {
            "metrics": {},
            "warnings": [
                f"年度计划投资合计换算成 {plan_yi:.2f} 亿元，超出合理区间 {lo:g}–{hi:g} 亿 —— "
                f"多半是 invest_unit 配错了（现在配的是「{unit}」）。整批拒收，不往屏幕上放错数。"
            ],
            "totals": {"plan_invest_raw": round(plan_total, 3), "invest_unit": unit},
        }

    if not by_month:
        return {
            "metrics": {},
            "warnings": [f"{year} 年没有审核通过的月度填报，完成率与完成投资额都无从计算。"],
            "totals": {"plan_invest_yi": round(plan_yi, 2), "plan_projects": plan_n},
        }

    # 4) 完成率序列。缺月不补：2 月没有审核通过的填报，说明源库缺这一期，
    #    补成「2 月与 1 月同值」等于替它编了一个「本月完成 0」。
    holes = _missing_months(months)
    if holes:
        warnings.append(f"缺这些月的审核通过填报：{('、'.join(holes[:6]))}{' 等' if len(holes) > 6 else ''}，相应期次不产出。")

    sane = (metric_rule("FAI_PROGRESS").get("sane") or [0, 200])
    out: dict[str, dict[str, Any]] = {}
    cum = 0.0
    for m in months:
        cum += by_month[m]
        pct = cum / plan_total * 100
        if not (float(sane[0]) <= pct <= float(sane[1])):
            warnings.append(f"{m} 算出来 {pct:.1f}%，超出合理区间 {sane[0]}–{sane[1]}%，本期拒收。")
            continue
        out[m] = {
            "value": round(pct, 2),
            # 分子分母一起落盘：数对不上时能直接看出是哪一边变了，
            # 不用回源库重算。
            "numerator_yi": round(cum * scale, 2),
            "denominator_yi": round(plan_yi, 2),
            "rows": n_process,
        }

    return {
        "metrics": {"FAI_PROGRESS": out, "PRJ_INVEST_DONE": done_series},
        "warnings": warnings,
        "totals": {
            "plan_invest_yi": round(plan_yi, 2),
            "plan_projects": plan_n,
            "done_invest_yi": round(cum * scale, 2),
            "frozen_projects": len(frozen),
            "dead_projects": len(dead),
        },
    }


def _missing_months(months: list[str]) -> list[str]:
    """从第一个月到最后一个月之间缺的月份。"""
    if len(months) < 2:
        return []
    have = set(months)
    y0, m0 = int(months[0][:4]), int(months[0][5:7])
    y1, m1 = int(months[-1][:4]), int(months[-1][5:7])
    out: list[str] = []
    y, m = y0, m0
    while (y, m) <= (y1, m1):
        key = f"{y:04d}-{m:02d}"
        if key not in have:
            out.append(key)
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def _derive_ent(raw: dict[str, list[dict[str, Any]]], src: dict[str, Any], year: int) -> dict[str, Any]:
    """溧企云 · 规上企业产销利税表 → 三个全市汇总指标。

    这张表是**企业级、逐月**的，每个企业每月一行，`total_output` 等字段本身就是
    「本月止累计」。所以全市数按月把企业加起来，**不**再对月份做累计 —— 那会把
    同一段产值加两次。

    两个必须处理的脏数据（这张表里都有）：
      1. 同一企业同月多行（重复导入、月末修订）。不去重，全市产值直接翻倍。
         按 `create_time` 留最新一行。
      2. `is_large=0` 的行还留在表里（企业退库后不清）。只用 `is_large=1`。
    """
    f = (src.get("fields") or {}).get("reports") or {}
    c = src.get("codes") or {}
    unit = str(src.get("invest_unit") or "万元")
    scale = _UNIT_TO_YI.get(unit)
    warnings: list[str] = []
    if scale is None:
        return {
            "metrics": {},
            "warnings": [f"invest_unit 配成了「{unit}」，只认 亿元 / 万元 / 元，本期整批拒收。"],
        }

    rows = raw.get("reports") or []
    if not rows:
        return {"metrics": {}, "warnings": [f"{year} 年没有规上企业月报数据。"], "totals": {}}

    latest: dict[tuple[int, str], tuple[str, dict[str, Any]]] = {}
    skipped_small = 0
    for row in rows:
        cid = _int(_get(row, f.get("company_id") or "company_id"))
        m = _month(_get(row, f.get("month") or "month"))
        if cid is None or not m or m[:4] != f"{year}":
            continue
        if f.get("is_large") and not _eq(_get(row, f.get("is_large")), c.get("is_large_yes", 1)):
            skipped_small += 1
            continue
        stamp = str(_get(row, src.get("stamp") or "create_time") or "")
        key = (cid, m)
        prev = latest.get(key)
        if prev is None or stamp >= prev[0]:
            latest[key] = (stamp, row)
    if skipped_small:
        warnings.append(f"跳过 {skipped_small} 行 is_large≠1 的记录（企业已退库但表里没清）。")
    dup = len(rows) - skipped_small - len(latest)
    if dup > 0:
        warnings.append(f"{dup} 行是同企业同月的重复记录，已按 create_time 留最新一条。")

    agg: dict[str, dict[str, float]] = {}
    for (_cid, m), (_stamp, row) in latest.items():
        b = agg.setdefault(m, {"output": 0.0, "output_last": 0.0, "tax": 0.0, "profit": 0.0, "n": 0})
        b["output"] += _num(_get(row, f.get("output") or "total_output")) or 0.0
        b["output_last"] += _num(_get(row, f.get("output_last") or "last_total_output")) or 0.0
        b["tax"] += _num(_get(row, f.get("tax") or "total_tax")) or 0.0
        b["profit"] += _num(_get(row, f.get("profit") or "total_profit")) or 0.0
        b["n"] += 1

    if not agg:
        return {"metrics": {}, "warnings": warnings + [f"{year} 年的记录里没有可用期次（month 字段读不出年月）。"], "totals": {}}

    # 量级自检放在产值上：它体量最大，单位错一个量级最容易被抓住。
    latest_month = max(agg)
    out_yi = agg[latest_month]["output"] * scale
    lo, hi = (metric_rule("ENT_OUTPUT").get("sane") or [10, 10000])
    if not (float(lo) <= out_yi <= float(hi)):
        return {
            "metrics": {},
            "warnings": [
                f"{latest_month} 规上产值合计换算成 {out_yi:.2f} 亿元，超出合理区间 "
                f"{lo:g}–{hi:g} 亿 —— 多半是 invest_unit 配错了（现在配的是「{unit}」）。整批拒收。"
            ],
            "totals": {"output_raw": round(agg[latest_month]["output"], 3), "invest_unit": unit},
        }

    def _series(field: str, code: str, yoy: bool) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for m in sorted(agg):
            v = agg[m][field] * scale
            row: dict[str, Any] = {"value": round(v, 2)}
            if yoy:
                base = agg[m]["output_last"] * scale if field == "output" else 0.0
                if base:
                    row["yoy"] = round((v / base - 1) * 100, 2)
            out[m] = row
        return out

    return {
        "metrics": {
            "ENT_OUTPUT": _series("output", "ENT_OUTPUT", True),
            "ENT_TAX": _series("tax", "ENT_TAX", False),
            "ENT_PROFIT": _series("profit", "ENT_PROFIT", False),
        },
        "warnings": warnings,
        "totals": {
            "output_yi": round(agg[latest_month]["output"] * scale, 2),
            "tax_yi": round(agg[latest_month]["tax"] * scale, 2),
            "profit_yi": round(agg[latest_month]["profit"] * scale, 2),
            "companies": agg[latest_month]["n"],
            "latest_month": latest_month,
        },
    }


_DERIVERS: dict[str, Callable[[dict[str, list[dict[str, Any]]], dict[str, Any], int], dict[str, Any]]] = {
    "prj": _derive_prj,
    "ent": _derive_ent,
}


# --------------------------------------------------------------------------
# 拉数
# --------------------------------------------------------------------------


def refresh(
    source: str = "prj",
    year: int | None = None,
    fetcher: Callable[[str, str], list[dict[str, Any]]] | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """拉一个源、算指标、落快照。返回快照本身（写盘失败也返回，指标照样能看）。"""
    cfg = config()
    if not cfg:
        return {"ok": False, "error": "no_config", "message": f"没读到 {CONFIG_PATH}"}
    src = (cfg.get("sources") or {}).get(source)
    if not src:
        return {"ok": False, "error": "unknown_source", "message": f"配置里没有数据源 {source}"}
    year = int(year or date.today().year)
    derive = _DERIVERS.get(source)
    if derive is None:
        return {"ok": False, "error": "no_deriver", "message": f"{source} 还没有聚合口径，先写 _derive_{source}()"}

    raw: dict[str, list[dict[str, Any]]] = {}
    try:
        for ep_name in (src.get("endpoints") or {}):
            raw[ep_name] = fetcher(source, ep_name) if fetcher else _fetch_rows(source, ep_name, year)
    except Exception as exc:  # noqa: BLE001
        # 一个接口挂掉就整批不出数：三张表凑不齐，算出来的完成率是错的，
        # 而错的数比没有数危险。
        return {
            "ok": False,
            "error": "fetch_failed",
            "source": source,
            "year": year,
            "message": str(exc),
            "pulled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    got = derive(raw, src, year)
    snap = {
        "source": source,
        "label": src.get("label") or source,
        "year": year,
        "pulled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "invest_unit": src.get("invest_unit"),
        "endpoints": {k: len(v) for k, v in raw.items()},
        "metrics": got.get("metrics") or {},
        "totals": got.get("totals") or {},
        "warnings": got.get("warnings") or [],
    }
    if not any(snap["metrics"].values()):
        snap["ok"] = False
        return snap
    if write:
        try:
            snap["file"] = _write_snapshot(snap).name
        except OSError as exc:
            snap["warnings"] = list(snap["warnings"]) + [f"快照写盘失败：{exc}"]
            snap["ok"] = False
            return snap
        reset_cache()
    snap["ok"] = bool(snap["metrics"])
    return snap


# --------------------------------------------------------------------------
# 对指标层的接口 —— 形状对齐 realdata，realdata 直接转手给这里
# --------------------------------------------------------------------------


def periods_of(code: str) -> list[str]:
    """某指标已接到的期次（升序）。没启用、没快照、没这个指标都返回空列表。"""
    rule = metric_rule(code)
    if not enabled() or not rule:
        return []
    if not rule.get("source"):
        return []
    return sorted({period for snap in _annual_snapshots(rule["source"])
                   for period in (snap["metrics"].get(code) or {})})


def real_period_value(code: str, period: str) -> dict[str, Any] | None:
    """某期真数。形状对齐 realdata.REAL_PERIOD 的记录，另带分子分母便于对账。"""
    snap = _snapshot_for(code, period)
    if not snap:
        return None
    row = ((snap.get("metrics") or {}).get(code) or {}).get(str(period or ""))
    if not row:
        return None
    return {
        **row,
        "report": str(snap.get("label") or ""),
        "published_at": str(snap.get("pulled_at") or "")[:10],
        "pulled_at": snap.get("pulled_at"),
    }


def real_period_source(code: str, period: str) -> dict[str, Any] | None:
    """出处三件套。部门、报表名取配置，披露时间取快照拉取日 —— 接口数没有
    「发布日」这个概念，能说清的是「哪天从哪个接口拉到」。"""
    snap = _snapshot_for(code, period)
    if not snap:
        return None
    rule = metric_rule(code)
    src = sources().get(str(rule.get("source") or "")) or {}
    y, m = (str(period or "0000-00").split("-") + ["0", "0"])[:2]
    try:
        label = f"{int(y)}年{int(m)}月"
    except ValueError:
        label = str(period or "")
    eps = "、".join((src.get("endpoints") or {}).keys())
    return {
        "code": code,
        "department": src.get("department") or "",
        "report": src.get("report") or "",
        "period": label,
        "published_at": str(snap.get("pulled_at") or "")[:10],
        "definition": str(rule.get("caveat") or ""),
        "api": f"GET /api/metrics/{code}",
        "interface": f"{src.get('label') or ''}（{eps}）",
        "snapshot": snap.get("file") or "",
        "mock": False,
        "note": "接口数，非统计公报；口径以业务系统填报为准。",
    }


def caveat(code: str) -> str:
    return str(metric_rule(code).get("caveat") or "")


# --------------------------------------------------------------------------
# 健康检查
# --------------------------------------------------------------------------


def health() -> dict[str, Any]:
    """给运维看的：每个源最后一次拉到没拉到、多少个指标多少期、有什么告警。"""
    out: dict[str, Any] = {"enabled": enabled(), "config": str(CONFIG_PATH), "sources": {}}
    if not enabled():
        # 关着的时候也要把「配了哪些源」列出来，否则运维分不清「没配」和「配了没开」。
        cfg = config()
        out["configured"] = list((cfg.get("sources") or {}).keys())
        out["metrics"] = list((cfg.get("metrics") or {}).keys())
        out["message"] = "未启用（config/govdata.json 里 enabled=false 或没配数据源）"
        return out
    for name in sources():
        snap = latest_snapshot(name)
        if not snap:
            out["sources"][name] = {"ok": False, "message": "还没有快照，跑一次 tools/govdata_pull.py"}
            continue
        out["sources"][name] = {
            "ok": bool(snap.get("metrics")),
            "pulled_at": snap.get("pulled_at"),
            "year": snap.get("year"),
            "endpoints": snap.get("endpoints"),
            "metrics": {k: len(v) for k, v in (snap.get("metrics") or {}).items()},
            "totals": snap.get("totals"),
            "warnings": snap.get("warnings") or [],
            "snapshot": snap.get("file"),
        }
    return out
