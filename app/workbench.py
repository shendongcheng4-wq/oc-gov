"""工作台数据聚合层。

把两个原型的数据缝成一个页面需要的形状：

- metrics-qa/mockdata.py   —— 指标数值与口径（城市罗盘的每张卡片）
- oversight/oversight.py   —— 督办台账（追踪推进的每条预警）

这里只做"取数 + 拼装 + 判定"，不产生任何新数字。所有数值都能顺着
`source` 字段回到某个指标接口的某一次返回，页面上点开即可核对。
"""

from __future__ import annotations

import hashlib
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# core/ 下的模块直接加进 sys.path：指标层与督办层各自内部互相 import，保持平铺改名成本最低。
# core/ 本身也要在路径里 —— store / modelcfg / chat 是平铺模块，不是包。
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "metrics"))
sys.path.insert(0, str(ROOT / "core" / "oversight"))

import compass_rules as cr  # noqa: E402
import mockdata as md  # noqa: E402
import oversight as ov  # noqa: E402
import people  # noqa: E402
import saved as saved_mod  # noqa: E402
import watch_limits as wl  # noqa: E402

CITY = "溧阳市"


# --------------------------------------------------------------------------
# 城市罗盘 · 四个总览指标
# --------------------------------------------------------------------------

KPI_CODES = ["GDP_TOTAL", "GY_VA_GROWTH", "BUDGET_REV", "FAI_GROWTH"]

# 「我的关注」不再是这里的一个写死列表 —— 它按人存在 core/people.py 的
# DEFAULT_WATCH（各身份默认值）和 data/workspaces.json（各人改过的值）里。
# 原来那个 WATCH_CODES 常量已删除：留着会变成第二个真相，改一边忘一边。


def _fmt_yoy(result: dict[str, Any]) -> tuple[str, str, str]:
    """返回 (展示文本, 方向, 说明)。方向用于上色：涨为红、跌为绿（国内习惯）。

    分岔看**单位**而不是 `kind`：比率类（%）的同比是百分点差，其余（亿元/户/项）
    是增长率。以前看 `kind`，而 `kind` 只有几个指标显式写了 "total"，`户` 这类
    就会落进「百分点差」分支，写成「同比 +490 pct」—— 490 户变成 490 个百分点。
    这条规则和 ask._yoy_text、briefdoc._yoy_text 是同一套。
    """
    if (result.get("unit") or "") != "%":
        pct = result.get("yoy_pct")
        if pct is None:
            return "同比 —", "flat", ""
        arrow = "↑" if pct >= 0 else "↓"
        tone = "up" if pct > 0 else ("down" if pct < 0 else "flat")
        return f"同比 {arrow} {abs(pct):.1f}%", tone, "总量为现价，增速按可比价计算"
    delta = result.get("yoy")
    if delta is None:
        return "同比 —", "flat", ""
    sign = "+" if delta >= 0 else ""
    tone = "up" if delta > 0 else ("down" if delta < 0 else "flat")
    return f"同比 {sign}{delta} 个百分点", tone, "较上年同期的百分点变化"


def _target_note(result: dict[str, Any]) -> str | None:
    """口径实现在 `mockdata.target_note()` —— 消息提醒也要说同一句话，不能各写一份。"""
    return md.target_note(result)


def kpis(codes: list[str] | None = None) -> list[dict[str, Any]]:
    out = []
    latest = md.latest_available()
    # 注意用 is None 判：传空列表是"这个人一个都不关注"，
    # 写成 `codes or KPI_CODES` 会把空列表当成没传，清空后又冒出四张罗盘卡。
    for code in (KPI_CODES if codes is None else codes):
        r = md.query_metric(code, None, 7)
        yoy_text, yoy_tone, yoy_why = _fmt_yoy(r)
        note = _target_note(r)
        metric = md.METRICS[code]
        # 当月口径的指标要标出来，否则会被当成累计数看
        if note and not metric["cumulative"]:
            note = f"当月 · {note}"
        out.append(
            {
                "code": code,
                "name": r["name"],
                "value": r["value"],
                "unit": r["unit"],
                # 方向：positive = 越大越好，negative = 越大越差（失业率）。
                # 前端画警戒线时要靠它说「低于线报警」还是「高于线报警」，
                # 不能在前端按指标名猜。
                "direction": metric["direction"],
                "display": f"{r['value']:,}" if r["unit"] == "亿元" else f"{r['value']:g}",
                "yoy_text": yoy_text,
                "yoy_tone": yoy_tone,
                "yoy_why": yoy_why,
                "note": note,
                "note_why": metric.get("target_note"),
                "period_label": r["period_label"],
                # 页头写的是「2026年1—10月」，但 GDP 卡的数是 2025 年全年公报值。
                # 卡片必须自己交代期次，否则唯一一条真实值会被当成当期数读。
                "period_is_current": r["period"] == latest,
                # 页头「2026年1—10月」是**累计口径**的报告期，但规上工业增速、
                # 12345 办结率这些是 10 月单月值 —— 混在一排里会被当成累计数读。
                # 让卡片自己说明口径，前端据此打「10月单月」标。
                "period_scope": "cum" if metric["cumulative"] else "month",
                "real_override": bool(r.get("real_override")),
                # 没接入真数的指标要能一眼看出来，否则演示值会被当成统计局的数
                "demo": bool(r.get("demo")),
                # 另一口径（部门系统同期的数）。空列表 = 没有第二个来源。
                # 界面并排显示，不合并、不算差值的结论 —— 判断交给人。
                "alt": r.get("alt") or [],
                "series": [p["value"] for p in r["series"]],
                "source": {
                    "department": r["source"]["department"],
                    "report": r["source"]["report"],
                    "period": r["period_label"],
                    "api": metric["api"],
                },
                "caveats": r["caveats"],
            }
        )
    return out


# --------------------------------------------------------------------------
# 城市罗盘 · 五大板块 + 第三条推送
# 每张板块卡的核心数字都来自某个已注册指标，判定规则同样可解释。
# --------------------------------------------------------------------------

def _pct_bar(kind: str, fill: float, ref: float | None, bench: str, note: str = "") -> dict[str, Any]:
    """0—100 轴：完成率/水平值本身当长度，基准刻度线画在 ref 处。

    用于「分母就是 100」的口径 —— 投资完成率、办结率。基准是时序进度或考核线，
    两者都比 100 小，所以刻度线看得见；条短于刻度=滞后，长于=超前。
    """
    return {
        "kind": kind,
        "axis": "pct",
        "fill": round(fill, 1),
        "ref": (round(ref, 1) if ref is not None else None),
        "bench": bench,
        "note": note,
    }


def _value_bar(kind: str, value: float, ref: float, bench: str, note: str = "", headroom: float = 1.25) -> dict[str, Any]:
    """数值轴：条长 = 实际值占轴顶的比例，刻度线 = 基准值。

    给「增速对目标」这类用 —— 8.6% 对 6.5%，两者的绝对值才是读者关心的，
    直接算 132% 再画条会撑破 100%，只能截断，一截断就和「刚好达标」长得一样。
    """
    top = max(value, ref) * headroom
    return {
        "kind": kind,
        "axis": "value",
        "fill": round(value / top * 100, 1),
        "ref": round(ref / top * 100, 1),
        "bench": bench,
        "note": note,
        "top": round(top, 2),
    }


def _status_by_gap(
    gap: float,
    watch_gap: float = 0.0,
    warn_gap: float = 3.0,
) -> tuple[str, str]:
    """卡片状态与条上刻度必须说同一件事。

    gap = 实际 − 基准（百分点），基准与两条线都来自 `core/compass_rules.py`：

    - gap ≥ −watch_gap          → 正常（watch_gap 是容许落后的宽度，默认 0）
    - −warn_gap < gap < −watch_gap → 关注
    - gap ≤ −warn_gap           → 预警

    以前五张卡各用各的阈值：招商 70%、民生 80%、重大任何为负就预警 —— 结果
    招商条比时序刻度短 5.6 pct 还挂「正常」，重大只差 1.6 pct 却挂「预警」。
    刻度线一画出来，这种不一致就藏不住了，所以统一成一条规则；现在两条线由
    用户自己定，但**判定只有这一处** —— 卡片状态、条的颜色、越线提示都从它来。
    """
    if gap >= -watch_gap:
        return "正常", "ok"
    return ("预警", "warn") if gap <= -warn_gap else ("关注", "warn")


def _limit_block(code: str, value: float, unit: str, line: float) -> dict[str, Any]:
    """关注卡上的个人警戒线 —— 只回答「这个数掉到我画的线下面了没有」。

    和上面 `_status_by_gap` 是两套：那条是全市统一口径（五张板块卡共用，
    量的是「落后基准多少 pct」），这条是按人按指标的提醒，量的是**指标自己的
    单位**（办结率差 0.7 pct、财政收入差 3.2 亿元）。同一个指标两处结论可以不同，
    因为问的不是同一件事。

    方向取自指标字典的 `direction`：失业率这类 negative 指标是高于线才越线。
    """
    direction = md.METRICS[code]["direction"]
    sign = 1.0 if direction == "positive" else -1.0
    short = round((value - line) * sign, 2)
    crossed = short < 0
    unit_word = "pct" if unit == "%" else unit
    line_txt = f"{line:g}%" if unit == "%" else f"{line:g} {unit}"
    up, down = ("高于", "低于") if direction == "positive" else ("低于", "高于")
    text = (
        f"{down}警戒线 {line_txt}（差 {abs(short):g} {unit_word}）"
        if crossed
        else f"{up}警戒线 {line_txt}（超 {abs(short):g} {unit_word}）"
    )
    return {
        "line": line,
        "line_text": line_txt,
        "crossed": crossed,
        "gap": short,
        "text": text,
        # 卡上那枚徽标不在这里拼：`_watch_state` 要把个人线和全市口径放在一起取舍，
        # 结论（正常/越警戒/关注/预警）只有它一处说了算，这里只管「越没越线」。
        "direction": direction,
        "unit": unit,
    }


def _watch_state(
    limit: dict[str, Any] | None,
    board: dict[str, Any] | None,
) -> dict[str, Any]:
    """关注卡上的状态徽标 —— 这张卡的数，到底算不算正常。

    卡片上没有徽标时，读者只能自己对着同比药丸猜「这算好还是不好」，
    而罗盘卡早就把答案写在右上角了。两处看同一个数，结论不该一处有一处没有。

    三档来源答的是三个不同的问题，能同时存在正是它们各管一段的原因：

    1. 本人画过线 → 先看越没越（「我要盯的那条线」）。这是本人的指令，
       优先级最高；全市口径的结论不一致时，写进 tooltip 而不是改徽标颜色。
    2. 没画线，但这项在罗盘板块里 → 直接用板块的判定（全市统一口径），
       同一期同一个数，工作台和罗盘不能给出两种颜色。
    3. 两样都没有 → 明说「未设线」，不留白。留白会被读成「这张卡不管事」，
       可右上角那个滑杆本来就是留给它用的。
    """
    if limit:
        # 未越线时也把线报出来：只说「正常」不交代拿什么判的，等于让人信一个黑箱。
        # 全市口径只要存在就并列 —— 两条线常常一个松一个紧，读者看到「个人说正常、
        # 全市说预警」时必须能当场看出这是两套判据，而不是以为哪边算错了。
        why = f"本人设的警戒线 {limit['line_text']}：当前{limit['text']}"
        if board:
            why += f"；按全市口径：{board['status_why']}"
        return {
            "label": "越警戒" if limit["crossed"] else "正常",
            "tone": "danger" if limit["crossed"] else "ok",
            "why": why,
            "source": "person",
        }
    if board:
        # 板块卡的 tone 只有 ok/warn 两档，红是前端按「预警」三个字另配的；
        # 徽标这边直接把「预警」落到 danger，两处颜色才对得上。
        return {
            "label": board["status"],
            "tone": "danger" if board["status"] == "预警" else board["status_tone"],
            "why": f"全市口径（与罗盘同一判定）：{board['status_why']}",
            "source": "compass",
        }
    return {
        "label": "未设线",
        "tone": "muted",
        "why": "这项没有年度目标可对，也没设个人警戒线；点右上角滑杆给它定一条，越线就会在卡上标红",
        "source": "none",
    }


def _customized(key: str, rule: dict[str, Any]) -> bool:
    """这条规则是不是改过默认值（界面据此打「自定」标）。"""
    base = cr.DEFAULT_RULES[key]
    return any(rule[f] != base[f] for f in ("bench", "bench_value", "watch_gap", "warn_gap"))


def _bench_point(
    key: str,
    rule: dict[str, Any],
    target: float | None,
    elapsed: float,
) -> tuple[float, str] | None:
    """把一条规则解析成「刻度画在哪 + 它叫什么」。

    三种基准的语义**跟卡片的轴绑定**，不能只看模式名：

    - 增速轴（经济运行）：条 = 增速本身，基准是「增速的线」。年度目标 6.5%
      就直接是 6.5，不是 100%。
    - 完成率轴（招商 / 重大 / 民生）：条 = 完成率 0—100%。这里的「年度目标」
      等于 100%（把全年任务做完），不能拿「121 个项目」当刻度 —— 那会把条
      画到 100% 以外去。
    - 当期水平轴（社会治理）：办结率本身就是 0—100% 的水平值，没有年度目标，
      默认是一条固定的考核线。

    返回 None 表示这条规则在这张卡上落不了地（比如指标字典里没配 target），
    调用方要退回默认基准，而不是编一个数出来。
    """
    meta = cr.board_meta(key)
    base = cr.DEFAULT_RULES[key]
    mode = rule["bench"]
    custom = _customized(key, rule)

    if mode == cr.BENCH_PROGRESS:
        return float(elapsed), f"时间进度 {elapsed:.0f}%"

    if mode == cr.BENCH_TARGET:
        if key == "economy":
            # 只有增速轴要真去取年度目标；完成率轴上的「年度目标」恒等于 100%
            if target is None:
                return None
            return float(target), f"全年目标 {target:g}%"
        return 100.0, "全年目标 100%"

    if not isinstance(rule.get("bench_value"), (int, float)) or isinstance(rule.get("bench_value"), bool):
        return None  # 自定义基准没有值：交给调用方退回默认规则，不拿 0 去比
    value = float(rule["bench_value"])
    word = "自定线" if custom else meta["bench_word"]
    return value, f"{word} {value:g}%"


def _why_with_rule(why: str, key: str, rule: dict[str, Any], bench_label: str) -> str:
    """判据后面挂一句阈值，只在用户改过默认值时挂。

    没改过就不说 —— 五张卡每张都顶一句「阈值 0 / 3 pct」会把真正的判据挤掉；
    改过就必须说，否则「为什么 4.1 pct 才预警」在页面上找不到答案。
    """
    if not _customized(key, rule):
        return why
    # 关注线是 0（默认）时不再解释「落后超 0 个百分点关注」—— 那句话读起来像
    # 门槛设错了。0 的意思就是「低于这条线就记关注」，直接这么说。
    # 措辞跟着气泡走：对照 / 这条线 / 个百分点，不出现「基准」「pct」。
    watch = float(rule["watch_gap"])
    tail = (
        f"落后超 {watch:g} 个百分点记关注、"
        if watch
        else "低于这条线记关注、"
    )
    return f"{why}（自定阈值：对照{bench_label}，{tail}落后超 {rule['warn_gap']:g} 个百分点记预警）"


def _board(
    key: str,
    title: str,
    code: str,
    value_display: str,
    sub: str,
    progress: float,
    status: str,
    status_tone: str,
    status_why: str,
    trend: list[float],
    bar: dict[str, Any] | None = None,
    rule: dict[str, Any] | None = None,
    bench: float | None = None,
    bench_label: str = "",
    gap: float | None = None,
) -> dict[str, Any]:
    m = md.METRICS[code]
    r = md.query_metric(code, None, 6)
    return {
        "key": key,
        "title": title,
        "code": code,
        "metric_name": m["name"],
        "value_display": value_display,
        "sub": sub,
        # progress 是条的长度，bar 说这条是什么口径、刻度线在哪 —— 两个都要，
        # 只给长度的话五张卡看起来一模一样，实际量的是三件不同的事。
        "progress": max(0.0, min(100.0, round(progress, 1))),
        "bar": bar or {},
        "status": status,
        "status_tone": status_tone,
        "status_why": status_why,
        # 这一张卡是按什么判的：基准、两条线、是不是改过默认。原样带出去，
        # 前端设置弹窗打开时不必再猜「当前这条线是多少」。
        "rule": {
            "bench": (rule or {}).get("bench", ""),
            "bench_value": (round(bench, 2) if bench is not None else None),
            "bench_label": bench_label,
            "watch_gap": (rule or {}).get("watch_gap", 0.0),
            "warn_gap": (rule or {}).get("warn_gap", 3.0),
            "customized": _customized(key, rule) if rule else False,
        },
        # 越线了就带上这一条，跨线多少一并说清；没越线是 null（前端据此不画提示）
        "crossed": (
            {"level": status, "gap": round(gap, 2)}
            if (gap is not None and status != "正常")
            else None
        ),
        "trend": [p["value"] for p in r["series"]],
        "trend_labels": [p["label"] for p in r["series"]],
        # 板块卡上的「数据截至」只说了月份，没说是不是单月口径；和 KPI 卡同一套标记
        "period_label": r["period_label"],
        "period_scope": "cum" if m["cumulative"] else "month",
        "period_is_current": r["period"] == md.latest_available(),
        "source": {
            "department": r["source"]["department"],
            "report": r["source"]["report"],
            "period": r["period_label"],
            "api": m["api"],
        },
        "caveats": r["caveats"],
    }


def boards() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    # 时序进度按「最新已披露期次」算，不写死 9/12 —— 原来三处硬编码「1—9 月 / 75%」，
    # 期次走到 10 月后这三个数就都错了（应该是 83%）。
    latest = md.latest_available()
    month = int(latest[5:7])
    elapsed = month / 12 * 100
    span_txt = f"1—{month} 月"

    # 阈值一次性读出来：五张卡必须用同一份快照判，中途被改写的话，
    # 会出现「这张按旧的、那张按新的」——同一屏自相矛盾。
    rules = cr.load()

    # 1) 经济运行 —— 规上工业增加值增速 对比 基准（默认年度目标）
    # 增速是「数值」，不是「完成率」：条画成 132% 只能截断，截断后和刚好达标一个样。
    # 所以走数值轴，条 = 实际增速，刻度线 = 基准，超没超一眼能看出来。
    gy = md.query_metric("GY_VA_GROWTH", None, 6)
    rule = rules["economy"]
    got = _bench_point("economy", rule, gy.get("target"), elapsed)
    if got is None:
        # 指标字典漏配 target：退回时序进度，至少还在按一个说得通的基准判。
        # 不能拿 0 顶 —— 那会把每一期都判成「超额完成」，页面还一脸正常。
        rule = {**cr.DEFAULT_RULES["economy"], "bench": cr.BENCH_PROGRESS}
        got = (float(elapsed), f"时间进度 {elapsed:.0f}%")
    bench, bench_lbl = got
    over = round(gy["value"] - bench, 2)
    rate = gy["value"] / bench * 100 if bench else 0.0
    bar = _value_bar(
        "达标度", gy["value"], bench, bench_lbl,
        note=f"实际 {gy['value']:g}%，{bench_lbl}，达标度 {rate:.0f}%",
    )
    st, tone = _status_by_gap(over, rule["watch_gap"], rule["warn_gap"])
    why = (
        f"{gy['period_label']}当月增速 {gy['value']:g}%，对照{bench_lbl}，"
        f"{'高' if over >= 0 else '低'} {abs(over):g} 个百分点（达标度 {rate:.0f}%）"
    )
    out.append(
        _board(
            "economy", "经济运行", "GY_VA_GROWTH",
            f"{gy['value']:g}%",
            f"达标度 · 规上工业增加值增速",
            progress=bar["fill"],
            status=st,
            status_tone=tone,
            status_why=_why_with_rule(why, "economy", rule, bench_lbl),
            trend=[],
            bar=bar,
            rule=rule,
            bench=bench,
            bench_label=bench_lbl,
            gap=over,
        )
    )

    # 2) 招商引资 —— 新签约项目数 对比 基准（默认时序进度：年中拿年度目标当基准，
    # 每张卡全年都是「预警」，等于没有信号）
    inv = md.query_metric("INVEST_SIGNED", None, 6)
    tgt = inv["target"]
    rule = rules["invest"]
    bench, bench_lbl = _bench_point("invest", rule, tgt, elapsed) or _bench_point(
        "invest", cr.DEFAULT_RULES["invest"], tgt, elapsed
    )
    rate = inv["value"] / tgt * 100 if tgt else 0.0
    gap = round(rate - bench, 1)
    bar = _pct_bar(
        "完成率", rate, bench, bench_lbl,
        note=f"已完成年度目标 {rate:.0f}%，{bench_lbl}，"
             f"{'快' if gap >= 0 else '慢'} {abs(gap):.1f} 个百分点",
    )
    st, tone = _status_by_gap(gap, rule["watch_gap"], rule["warn_gap"])
    why = (
        f"年度目标 {tgt} 个，已完成 {inv['value']} 个（{rate:.1f}%），{span_txt}时间进度 {elapsed:.0f}%，"
        f"{'超出' if gap >= 0 else '落后'} {abs(gap):g} 个百分点"
        if rule["bench"] == cr.BENCH_PROGRESS
        else f"年度目标 {tgt} 个，已完成 {inv['value']} 个（{rate:.1f}%），"
             f"{'超出' if gap >= 0 else '落后'}{bench_lbl} 的 {abs(gap):g} 个百分点"
    )
    out.append(
        _board(
            "invest", "招商引资", "INVEST_SIGNED",
            f"{inv['value']:g} 个",
            "完成率 · 新签约亿元以上项目",
            progress=bar["fill"],
            status=st,
            status_tone=tone,
            status_why=_why_with_rule(why, "invest", rule, bench_lbl),
            trend=[],
            bar=bar,
            rule=rule,
            bench=bench,
            bench_label=bench_lbl,
            gap=gap,
        )
    )

    # 3) 重大项目 —— 投资完成率 对比 基准（默认时序进度）
    fai = md.query_metric("FAI_PROGRESS", None, 6)
    rule = rules["project"]
    bench, bench_lbl = _bench_point("project", rule, None, elapsed) or _bench_point(
        "project", cr.DEFAULT_RULES["project"], None, elapsed
    )
    gap = round(fai["value"] - bench, 1)
    bar = _pct_bar(
        "完成率", fai["value"], bench, bench_lbl,
        note=f"年度投资完成率 {fai['value']:g}%，{bench_lbl}，"
             f"{'快' if gap >= 0 else '慢'} {abs(gap):g} 个百分点",
    )
    st, tone = _status_by_gap(gap, rule["watch_gap"], rule["warn_gap"])
    why = (
        f"累计完成率 {fai['value']:g}%，{'低于' if gap < 0 else '高于'}{bench_lbl} "
        f"的 {abs(gap):g} 个百分点（{span_txt}应完成 {elapsed:.0f}%）"
        + ("，滞后项目需跟进" if gap < 0 else "")
    )
    out.append(
        _board(
            "project", "重大项目", "FAI_PROGRESS",
            f"{fai['value']:g}%",
            "完成率 · 重大项目年度投资",
            progress=bar["fill"],
            status=st,
            status_tone=tone,
            status_why=_why_with_rule(why, "project", rule, bench_lbl),
            trend=[],
            bar=bar,
            rule=rule,
            bench=bench,
            bench_label=bench_lbl,
            gap=gap,
        )
    )

    # 4) 社会治理 —— 12345 按期办结率（当期水平，默认对市级考核线）
    tz = md.query_metric("TZ_12345_CLOSURE", None, 6)
    mom = tz.get("mom")
    rule = rules["society"]
    bench, bench_lbl = _bench_point("society", rule, None, elapsed) or _bench_point(
        "society", cr.DEFAULT_RULES["society"], None, elapsed
    )
    gap = round(tz["value"] - bench, 2)
    bar = _pct_bar(
        "当期水平", tz["value"], bench, bench_lbl,
        note=f"按期办结率 {tz['value']:g}%，{bench_lbl}，"
             f"{'高于' if gap >= 0 else '低于'} {abs(gap):g} 个百分点",
    )
    st, tone = _status_by_gap(gap, rule["watch_gap"], rule["warn_gap"])
    why = (
        f"按期办结率 {tz['value']:g}%，对照{bench_lbl}"
        + (f"，环比 {'+' if (mom or 0) >= 0 else ''}{mom} 个百分点" if mom is not None else "")
    )
    out.append(
        _board(
            "society", "社会治理", "TZ_12345_CLOSURE",
            f"{tz['value']:g}%",
            "当期水平 · 12345 按期办结率",
            progress=bar["fill"],
            status=st,
            status_tone=tone,
            status_why=_why_with_rule(why, "society", rule, bench_lbl),
            trend=[],
            bar=bar,
            rule=rule,
            bench=bench,
            bench_label=bench_lbl,
            gap=gap,
        )
    )

    # 5) 民生保障 —— 民生实事完成项数 / 年度总数（默认对比时序进度）
    lv = md.query_metric("LIVELIHOOD_DONE", None, 6)
    total = lv["target"]
    done_rate = lv["value"] / total * 100 if total else 0.0
    rule = rules["livelihood"]
    bench, bench_lbl = _bench_point("livelihood", rule, total, elapsed) or _bench_point(
        "livelihood", cr.DEFAULT_RULES["livelihood"], total, elapsed
    )
    gap = round(done_rate - bench, 1)
    bar = _pct_bar(
        "完成率", done_rate, bench, bench_lbl,
        note=f"已验收 {lv['value']}/{total} 项（{done_rate:.0f}%），{bench_lbl}，"
             f"{'快' if gap >= 0 else '慢'} {abs(gap):g} 个百分点",
    )
    st, tone = _status_by_gap(gap, rule["watch_gap"], rule["warn_gap"])
    why = (
        f"年度 {total} 项，已验收 {lv['value']} 项（{done_rate:.0f}%），{span_txt}时间进度 {elapsed:.0f}%，"
        f"{'超出' if gap >= 0 else '落后'} {abs(gap):g} 个百分点"
        if rule["bench"] == cr.BENCH_PROGRESS
        else f"年度 {total} 项，已验收 {lv['value']} 项（{done_rate:.0f}%），"
             f"{'超出' if gap >= 0 else '落后'}{bench_lbl} 的 {abs(gap):g} 个百分点"
    )
    out.append(
        _board(
            "livelihood", "民生保障", "LIVELIHOOD_DONE",
            f"{lv['value']:g} / {total} 项",
            "完成率 · 民生实事",
            progress=bar["fill"],
            status=st,
            status_tone=tone,
            status_why=_why_with_rule(why, "livelihood", rule, bench_lbl),
            trend=[],
            bar=bar,
            rule=rule,
            bench=bench,
            bench_label=bench_lbl,
            gap=gap,
        )
    )

    # 趋势数据由 _board 内部统一取近 6 期，这里不需要再回填
    return out


def crossings(board_list: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """越线的板块清单 —— 页面顶部那一条提示就是它。

    只从 `boards()` 的结果派生，不另算一遍：同一屏上「卡片挂预警」和「提示条
    没提它」是最容易自相矛盾的地方，两处各算一次迟早对不上。

    预警排在关注前面，同级按越线幅度从大到小 —— 差 12 pct 和差 0.2 pct 都叫
    「关注」，但先看哪个不用读者自己排。
    """
    items: list[dict[str, Any]] = []
    for b in board_list if board_list is not None else boards():
        crossed = b.get("crossed")
        if not crossed:
            continue
        amount = abs(float(crossed["gap"]))
        items.append(
            {
                "key": b["key"],
                "title": b["title"],
                "status": crossed["level"],
                "tone": "danger" if crossed["level"] == "预警" else "warn",
                "gap": crossed["gap"],
                "bench_label": b["rule"]["bench_label"],
                "customized": b["rule"]["customized"],
                "text": (
                    f"{b['title']}低于{b['rule']['bench_label']} 的 {amount:g} 个百分点，"
                    f"{'记预警' if crossed['level'] == '预警' else '记关注'}"
                ),
            }
        )
    items.sort(key=lambda x: (0 if x["status"] == "预警" else 1, -abs(x["gap"])))
    return items


def compass_view() -> dict[str, Any]:
    """给设置面板的形状：规则 + 默认值 + 板块清单（带指标名）。"""
    view = cr.view()
    for b in view["boards"]:
        meta = md.METRICS.get(b["code"]) or {}
        b["metric_name"] = meta.get("name", b["code"])
    return view


# --------------------------------------------------------------------------
# 民情焦点（今日推送）
# 真实系统里来自 12345 / 信访 / 舆情的热点聚类，这里给固定条目，但每条都带
# 可核查的来源与工单号，避免"看起来像真的但查不到"。
# --------------------------------------------------------------------------

def focus() -> dict[str, Any]:
    """民情焦点。数据源在指标层（core/metrics/mockdata.py 的 FOCUS_TOPICS），
    罗盘卡片和焦点弹窗用的是同一份，页面上的标题、标签、详情不会两处对不上。

    这里只取不造：接真实的 12345 工单聚类时，改 mockdata 一处即可。"""
    items = md.focus_items()
    return {"count": len(items), "items": items}


# --------------------------------------------------------------------------
# 追踪推进 · 预警提醒（来自督办台账，全部是派生态）
# --------------------------------------------------------------------------

_BUCKET_TONE = {
    "逾期": "danger",
    "今日到期": "warn",
    "临期": "warn",
    "签收超时": "info",
    "停滞": "info",
}


def _alert_text(item: dict[str, Any]) -> str:
    risk = item["risk"]
    if risk == "逾期":
        return f"已逾期 {abs(item['days_left'])} 天"
    if risk == "今日到期":
        return "今日到期"
    if risk == "临期":
        return f"剩 {item['days_left']} 天"
    if risk == "签收超时":
        return "交办未签收"
    if risk == "停滞":
        return f"{item['idle_days']} 天无进展"
    return


def alerts(limit: int = 3) -> list[dict[str, Any]]:
    sc = ov.scan(5)
    out: list[dict[str, Any]] = []
    order = ["逾期", "今日到期", "临期", "签收超时", "停滞"]
    for bucket in order:
        for item in sc["buckets"].get(bucket, []):
            out.append(
                {
                    "id": item["id"],
                    "title": item["title"],
                    "assignee": item["assignee"],
                    "risk": item["risk"],
                    "tag": _alert_text(item),
                    "tone": _BUCKET_TONE.get(bucket, "muted"),
                    "status": item["status"],
                    "deadline": item["deadline"],
                    "remind_count": item["remind_count"],
                    "why": "；".join(item["risk_reasons"]),
                }
            )
            if len(out) >= limit:
                return out
    return out


def oversight_summary() -> dict[str, Any]:
    st = ov.stats()
    return {
        "total": st["total"],
        "open": st["open"],
        "closed": st["closed"],
        "overdue": st["overdue"],
        "due_soon": st["due_soon"],
        "stalled": st["stalled"],
        "on_time_rate": st["on_time_rate"],
    }


# --------------------------------------------------------------------------
# 页面总览
# --------------------------------------------------------------------------

def overview() -> dict[str, Any]:
    latest = md.latest_available()
    kpi_list = kpis()
    board_list = boards()
    cross = crossings(board_list)
    year, month = int(latest[:4]), int(latest[5:7])
    span = f"{year}年1—{month}月" if month > 1 else f"{year}年1月"

    # 页头这句期次只对「累计口径」的指标成立。把例外情况统计出来交给前端提示，
    # 免得读的人以为整页数都是 1—10 月 —— 单月值、年度值、实时台账各是各的口径。
    # KPI 卡和板块卡会重复出现同一个指标（规上工业增速两处都有），按 code 去重
    by_code: dict[str, dict[str, Any]] = {}
    for item in kpi_list + board_list:
        code = item["code"]
        if code not in by_code:
            # 板块卡里叫 metric_name，KPI 卡里叫 name —— 统一成 name 再用
            by_code[code] = {**item, "name": item.get("name") or item.get("metric_name", code)}
    month_only = [v["name"] for v in by_code.values() if v["period_scope"] == "month"]
    off_period = [v for v in by_code.values() if not v["period_is_current"]]
    hint = [f"页头 {span} 是累计口径的报告期。"]
    if month_only:
        hint.append(
            f"其中 {len(month_only)} 项是 {month} 月单月值（{'、'.join(month_only)}），"
            f"卡片上另标「{month}月单月」。"
        )
    if off_period:
        odd = "、".join(
            f"{v['name']}（{v['period_label'].replace('（', '').replace('）', '')}）" for v in off_period
        )
        hint.append(f"{len(off_period)} 项不是这一期：{odd}。")
    hint.append("底部督办台账是实时状态，不按报告期截取。")

    return {
        "city": CITY,
        "title": f"{CITY}AI市长工作台",
        "period": span,
        "period_label": "当期数据",
        "period_hint": "".join(hint),
        "ledger_as_of": date.today().isoformat(),
        "disclosed_on": md.source_of("GDP_TOTAL", latest)["published_at"],
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "kpis": kpi_list,
        "boards": board_list,
        # 越线提示：与板块卡同一份判定派生，前端顶部那条提示读这个，
        # 不在前端另算一遍「谁低于谁」—— 页面上两处结论必须永远一致。
        "crossings": cross,
        "cross_count": {
            "warn": sum(1 for c in cross if c["status"] == "预警"),
            "watch": sum(1 for c in cross if c["status"] == "关注"),
        },
        # 阈值规则与默认值：设置弹窗打开即用，不必再发一次请求；
        # 也让人一眼看出「这张卡是按哪条线判的」。
        "compass_rules": compass_view(),
        "focus": focus(),
        "alerts": alerts(3),
        "oversight": oversight_summary(),
        "pending_periods": md.pending_periods(),
        "metric_count": len(md.METRICS),
        "mock": True,
    }


# --------------------------------------------------------------------------
# 个人工作台 · 我的关注 + 关注动态
# 卡片数值走 kpis(WATCH_CODES)，与罗盘同一条取数路径；
# 动态只做归集排序，不新增判断 —— 每条都能追到某个接口或某张台账。
# --------------------------------------------------------------------------

_FEED_MAX = 6
_OVERSIGHT_MAX = 5
# 「重点注意事项」不设条数上限，只在前端滚动；这里给个保险上限，防止台账涨到几百条时
# 一次吐出满屏 JSON。排序按紧急度，所以被截掉的永远是最后面那些不着急的。
_FOLLOW_MAX = 30
# 督办列表是**全量**清单（含已办结），不是"只看着急的"。给一个远高于实际台账量的
# 上限兜底，防止某天台账涨到四位数时把整个工作台接口拖垮 —— 真到那一步应该分页，
# 而不是悄悄截断。
_OV_LIST_MAX = 60

# 动态右侧的分类胶囊。按**来源**分而不是按颜色分：warn/danger 这个颜色既可能是
# 指标落后，也可能是时限临近，只看颜色不知道"这条为什么冒出来"。
_LABEL_METRIC = "关注指标"
_LABEL_DUE = "临近时限"
_LABEL_OV = "督办动态"
_LABEL_PERIOD = "待披露"
_DUE_BUCKETS = ("逾期", "今日到期", "临期")


def _feed_key(kind: str, ident: str, text: str) -> str:
    """已读标记用的 key，带内容指纹。

    只用 id 当 key 会出问题：同一条指标明天数值变了、同一件事催得更紧了，文字已经
    不同，却因为 id 没变而仍显示"已读"。带上正文指纹，内容一变就重新算未读。
    """
    digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:8]
    return f"{kind}:{ident}:{digest}"


def _watch_feed(
    cards: list[dict[str, Any]],
    seen: list[str] | None = None,
    units: list[str] | None = None,
) -> list[dict[str, Any]]:
    known = set(seen or [])
    # 分管单位非空时，督办类动态只收自己分管的 —— 否则局长的「我的动态」里会冒出
    # 别的部门逾期，和下面「我跟进的」自相矛盾。指标类动态跟着关注列表走，不用再筛。
    scope = {u for u in (units or []) if u}
    feed: list[dict[str, Any]] = []

    def add(
        kind: str,
        ident: str,
        text: str,
        label: str,
        tone: str,
        source: str,
        code: str | None = None,
        ov_id: str | None = None,
    ) -> None:
        key = _feed_key(kind, ident, text)
        feed.append(
            {
                "kind": kind,
                "key": key,
                "text": text,
                "label": label,
                "tag": label,  # 老字段名保留：预警条和测试都在用 tag
                "tone": tone,
                "source": source,
                "code": code,
                "ov_id": ov_id,
                "unread": key not in known,
            }
        )

    # 1) 指标层面：低于年度目标的最该被看见
    for c in cards:
        note = c.get("note") or ""
        if "低于" in note or "还差" in note:
            add(
                "metric",
                c["code"],
                f"{c['name']}{note}",
                _LABEL_METRIC,
                "warn",
                c["source"]["department"],
                code=c["code"],
            )

    # 2) 督办层面：与底部预警条同一套派生规则，只是这里按紧急度全量收
    sc = ov.scan(5)
    picked: set[str] = set()
    ov_count = 0
    for bucket in ("逾期", "今日到期", "临期", "签收超时", "停滞"):
        for item in sc["buckets"].get(bucket, []):
            if item["id"] in picked:  # 同一件事可能同时命中「逾期」和「停滞」
                continue
            if scope and item["assignee"] not in scope:
                continue
            picked.add(item["id"])
            why = _alert_text(item)
            add(
                "oversight",
                item["id"],
                f"{item['title']} · {why}" if why else item["title"],
                _LABEL_DUE if bucket in _DUE_BUCKETS else _LABEL_OV,
                _BUCKET_TONE.get(bucket, "muted"),
                item["assignee"],
                ov_id=item["id"],
            )
            ov_count += 1
            if ov_count >= _OVERSIGHT_MAX:
                break
        if ov_count >= _OVERSIGHT_MAX:
            break

    # 3) 期次层面：哪一期还没披露，避免把旧数当最新
    for p in md.pending_periods()[:2]:
        add(
            "period",
            p,
            f"{p} 期数据尚未披露，当前展示的是 {md.latest_available()} 期",
            _LABEL_PERIOD,
            "info",
            "指标接口",
        )

    if not feed:
        add(
            "none",
            "none",
            "所关注指标均在年度目标内，暂无逾期事项",
            "正常",
            "ok",
            "系统",
        )
    return feed[:_FEED_MAX]


_RISK_ORDER = {"逾期": 0, "今日到期": 1, "临期": 2, "签收超时": 3, "停滞": 4}


def follow_items(person: dict[str, Any]) -> list[dict[str, Any]]:
    """「我跟进的」：分管单位派生的 + 本人手动挑的。

    为什么派生优先、而不是另建一张"谁跟进"的映射表：台账里没有这个字段，凭空加一个
    就要有人维护，维护不动就会变成假数据。分管单位是身份自带的（见 core/people.py），
    台账里每条都有 assignee，两边对得上就是真关系，对不上就不出现——不会编。

    为什么还要手动挑：分管范围是**组织关系**，不是**注意力**。市长可能就盯着某一个
    开发区的路网工程，那不属于他分管的任何一个单位，但确实是他要跟的。所以两条路都留，
    `source` 标出这一条是怎么来的，界面上手动项带个小标记，免得看起来像系统派的。
    """
    units = [u for u in (person.get("units") or []) if u]
    unit_set = set(units)
    manual = {i for i in (person.get("follow") or []) if i}
    rows: list[dict[str, Any]] = []
    for it in ov.list_items():
        if it["status"] == ov.CLOSED:
            continue
        in_unit = (not unit_set) or it["assignee"] in unit_set or bool(unit_set & set(it["co_assignees"]))
        in_manual = it["id"] in manual
        if not (in_unit or in_manual):
            continue
        rows.append(
            {
                "id": it["id"],
                "title": it["title"],
                "assignee": it["assignee"],
                "co_assignees": it["co_assignees"],
                "status": it["status"],
                "risk": it["risk"],
                "risk_reasons": it["risk_reasons"],
                "tone": _BUCKET_TONE.get(it["risk"], "muted"),
                "days_left": it["days_left"],
                "progress": it["progress"],
                "deadline": it["deadline"],
                "priority": it["priority"],
                # both = 既在分管范围内、我又手动挑了；界面只在 manual/both 上打标
                "source": "both" if (in_unit and in_manual) else ("manual" if in_manual else "unit"),
            }
        )
    rows.sort(key=lambda r: (_RISK_ORDER.get(r["risk"], 9), r["days_left"]))
    return rows


def oversight_list(person: dict[str, Any]) -> dict[str, Any]:
    """「督办列表」：本单位主办 ∪ 协办的全部事项（含已办结）。

    和上面「重点注意事项」的区别，正是这块非开不可的理由：
    - follow 只留**需要注意的**（risk≠正常），且派生的正常项会被滤掉 —— 它是
      "今天该盯哪几件"，不是清单；
    - 这里**一件不筛**：待签收的、正常推进的、已办结的都在，因为它回答的是
      "本单位在台账上总共背着几件事、各到哪一步了"。

    行级收窄沿用台账读口的口径（主办 ∪ 协办）：单位账号只看得到本单位的账，
    全市身份（市长/秘书）unit_set 为空 = 不筛，看全量。这就是"都是属于自己单位的
    督办事件"——不是前端过滤出来的，是取数时按 assignee/co_assignees 收窄的。
    """
    units = [u for u in (person.get("units") or []) if u]
    unit_set = set(units)
    raw = ov.list_items(scope=unit_set if unit_set else None)
    rows: list[dict[str, Any]] = []
    for it in raw[:_OV_LIST_MAX]:
        rows.append(
            {
                "id": it["id"],
                "title": it["title"],
                "assignee": it["assignee"],
                "co_assignees": it["co_assignees"],
                "status": it["status"],
                "risk": it["risk"],
                "risk_reasons": it["risk_reasons"],
                "tone": _BUCKET_TONE.get(it["risk"], "muted"),
                "days_left": it["days_left"],
                "progress": it["progress"],
                "deadline": it["deadline"],
                "priority": it["priority"],
                "closed": it["status"] == ov.CLOSED,
                # 这一条对本单位是主办还是只协办：界面上标一下，免得协办的人
                # 点开详情发现"签收/报进展"按钮没有，以为功能坏了。
                "role_in_item": "host" if it["assignee"] in unit_set else ("cc" if unit_set else ""),
            }
        )
    return {
        "count": len(rows),
        "open": sum(1 for r in rows if not r["closed"]),
        "overdue": sum(1 for r in rows if r["risk"] == "逾期"),
        "due_soon": sum(1 for r in rows if r["risk"] in _DUE_BUCKETS),
        "items": rows,
        "units": units,
        "basis": "本单位：" + "、".join(units) if units else "全市",
    }


def workspace(person_id: str = "mayor") -> dict[str, Any]:
    """个人工作台：谁看的，就给他谁的关注、动态和跟进事项。

    身份来自 core/people.py（演示身份，不是登录态）。关注列表按人存在
    data/workspaces.json，没存过就是该身份的默认值。
    """
    person = people.meta(person_id)
    codes = person["watch"]
    cards = kpis(codes)
    # 个人警戒线：按人按指标存（core/watch_limits.py），没设线的卡不带 limit 字段，
    # 前端据此决定要不要挂那个小图标 —— 不能给每张卡都画一条默认线，那是替人做主。
    # 但**状态徽标每张都有**：没线可判就明说「未设线」，别让卡片看起来不管事。
    limits = wl.all_of(person["id"])
    on_board = {c["code"] for c in cards} & {b["code"] for b in cr.BOARDS}
    board_by_code = {b["code"]: b for b in boards() if b["code"] in on_board} if on_board else {}
    for c in cards:
        hit = limits.get(c["code"])
        if hit:
            c["limit"] = _limit_block(c["code"], c["value"], c["unit"], float(hit["line"]))
        c["state"] = _watch_state(c.get("limit"), board_by_code.get(c["code"]))
    latest = md.latest_available()
    year, month = int(latest[:4]), int(latest[5:7])
    feed = _watch_feed(cards, people.seen_of(person_id), person.get("units") or [])
    follow_all = follow_items(person)
    # 派生项只留需要注意的（risk=正常 的挤进来会把逾期的稀释掉）；
    # **手动挑进来的照留** —— 那是本人明确要看的事，系统再替他筛一遍就等于没让他挑。
    attention = [i for i in follow_all if i["source"] != "unit" or i["risk"] != "正常"]
    follow = attention[:_FOLLOW_MAX]
    units = [u for u in (person.get("units") or []) if u]
    return {
        "city": CITY,
        "title": "个人工作台",
        "person": person,
        "period": f"{year}年1—{month}月" if month > 1 else f"{year}年1月",
        "period_label": f"{year}年{month}月",
        "watch": cards,
        "watch_count": len(cards),
        # 收藏的问答：和指标关注并列显示在同一板块，但两套数据、两套上限。
        # 这里只做投影，取数/写入全在 core/saved.py。
        "saved": saved_mod.to_meta(person_id),
        "catalog": metric_catalog(codes),
        "feed": feed,
        "unread": sum(1 for f in feed if f["unread"]),
        # 督办列表：与「关注动态」里的督办条目不同 —— 那条按紧急度截到 5 条，
        # 这块是全量清单，本单位背着几件事一眼看全（含已办结）。
        "oversight": oversight_list(person),
        "follow": {
            "count": len(follow),
            "items": follow,
            # total 是分管范围内未办结总数，count 是其中需要注意的。两个数分开报，
            # 是为了让"没有注意事项"和"没有在办事项"能说成两句不同的话。
            "total": len(follow_all),
            "normal": len(follow_all) - len(attention),
            "manual": sum(1 for i in follow if i["source"] in ("manual", "both")),
            "units": units,
            # 说清这块是怎么来的：按分管单位派生，不是人工维护的"我要跟进"
            "basis": "分管单位：" + "、".join(units) if units else "全市",
        },
        # 板块顺序与显隐（按人配）；前端照着排，没有就退回这个人自己的缺省块
        # （市长没有「督办列表」，不能退回那张全量名单）
        "layout": person.get("layout") or people.default_layout(person_id),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mock": True,
    }


def metric_catalog(watched: list[str]) -> list[dict[str, Any]]:
    """「添加关注」选择器的数据：全部已注册指标 + 当前值 + 是否已关注。

    带当前值是有意的：选指标时人想知道"这个数现在是多少"，只给名字等于让人瞎选。
    """
    seen = set(watched or [])
    out: list[dict[str, Any]] = []
    for code, meta in md.METRICS.items():
        r = md.query_metric(code, None, 2)
        # 已注册但接口还没接到数的指标是正常状态（部门口径那几个一开始就是空的）。
        # 以前这里直接 r["unit"]，加一个没真数的指标就整页 500 —— 目录页不该被
        # 一个空指标带崩。缺值显示「—」，不显示 0（0 是另一个意思）。
        unit = r.get("unit") or meta["unit"]
        value = r.get("value")
        out.append(
            {
                "code": code,
                "name": r.get("name") or meta["name"],
                "unit": unit,
                "display": (
                    "—"
                    if value is None
                    else (f"{value:,}" if unit in ("亿元", "户", "个", "项") else f"{value:g}")
                ),
                "note": _target_note(r),
                "watched": code in seen,
            }
        )
    return out


def _period_text(code: str, label: str) -> str:
    """累计口径要说清是 1—N 月累计，不能只说月份。"""
    meta = md.METRICS.get(code, {})
    if not meta.get("cumulative") or len(label) < 7:
        return label
    try:
        year, month = int(label[:4]), int(label[5:-1])
    except (ValueError, TypeError):
        return label
    return f"{year}年全年" if month == 12 else f"{year}年1—{month}月累计"


def metric_detail(code: str) -> dict[str, Any] | None:
    if code not in md.METRICS:
        return None
    r = md.query_metric(code, None, 12)
    if not r.get("ok"):
        return r
    m = md.METRICS[code]
    yoy_text, yoy_tone, yoy_why = _fmt_yoy(r)
    # 真实年度值不配演示走势：`query_metric` 覆盖后 value 是 2025 年公报值，
    # series 仍停在演示序列的 2026-10。两条一起画，就成了「1746.3，正在跌到
    # 1428.7」—— 一期真实的年度数和一条编出来的月度曲线，读者没法分辨哪半是真的。
    # 这里干脆不给序列，用一句话说明为什么没有，比画一条假线诚实。
    overridden = bool(r.get("real_override"))
    series_note = ""
    if overridden:
        # 「2025年（全年）」→「2025年全年」：括号在句子里读着别扭
        plabel = r["period_label"].replace("（", "").replace("）", "")
        series_note = (
            f"本指标目前只接入 {plabel}统计公报值，没有可比的月度序列。"
            "演示用的月度曲线与它不是同一期、也不是同一口径，已隐藏 —— "
            "把它和上面的年度数并排看，会被误当成年内下滑。"
        )
    return {
        "code": code,
        "name": r["name"],
        "value": r["value"],
        "unit": r["unit"],
        "period_label": r["period_label"],
        "period_text": _period_text(code, r["period_label"]),
        "yoy_text": yoy_text,
        "yoy_tone": yoy_tone,
        "yoy_why": yoy_why,
        "target": r.get("target"),
        "target_note": m.get("target_note"),
        "definition": m["definition"],
        "caveats": r["caveats"],
        "aliases": m["aliases"],
        "source": {
            "department": r["source"]["department"],
            "report": r["source"]["report"],
            "period": r["period_label"],
            "disclosed_on": r["source"].get("published_at"),
            "api": m["api"],
        },
        "real_override": overridden,
        # 同一期的第二口径：部门系统的数，与统计局并列展示。抽屉里单独一行，
        # 各自写出处 —— 谁更权威、差多少，让看的人自己判。
        "alt": r.get("alt") or [],
        "series": [] if overridden else r["series"],
        "series_note": series_note,
    }
