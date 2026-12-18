"""冒烟测试：数据层的结构性约束 + （服务在跑时）HTTP 接口。

    python tests/smoke.py

不依赖 pytest，失败即非零退出。有一条硬断言值得单说：
罗盘卡片和问数必须读同一套指标字典 —— 这里用「同一个指标代码取两次，
数值必须相等」来兜住，防止有人给页面单独备一份数字。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "metrics"))
sys.path.insert(0, str(ROOT / "core" / "oversight"))
sys.path.insert(0, str(ROOT / "core" / "meeting"))

# 数据层测试必须跑在独立目录里：modelcfg / chat 会写文件，不能把真实配置和会话
# 搅坏。HTTP 测试打的是已启动的服务（另一个进程），读的是真实数据，所以那里的
# 写操作要自己收尾（用完就删会话）。
TEST_DATA = ROOT / "data" / "_test"
if not os.environ.get("OCGOV_TEST_KEEP"):
    shutil.rmtree(TEST_DATA, ignore_errors=True)
    # delete 有可能被拦（有的环境把删除重定向到回收站，回收站失败就整次删除中止），
    # 而 ignore_errors=True 会把这个失败咽掉。后果不是「数据脏一点」，是**第二次跑
    # 直接红**：上一轮的「政策文件库」还在 rag.json 里，create_base 撞同名抛异常，
    # 报错却指向一个和真正原因无关的地方。所以删不掉就改名让开 —— rename 不改内容，
    # 不会被拦，下一次跑照样是干净起点。
    if TEST_DATA.exists():
        import time as _time

        aside = TEST_DATA.with_name(f"_test_stale_{int(_time.time())}")
        try:
            os.replace(TEST_DATA, aside)
            print(f"  注意：{TEST_DATA.name} 删不掉（删除被拦），已改名为 {aside.name}")
        except OSError as exc:  # 连改名都不行才报错，并且说清后果
            raise SystemExit(
                f"测试数据目录 {TEST_DATA} 删不掉也挪不开：{exc}。"
                "请手动清掉它再跑，否则同名分类库会冲突。"
            )
os.environ["OCGOV_DATA"] = str(TEST_DATA)

# 专家名单也指到副本。experts/ 是**真实配置**（七份人设卡在 git 里），而名单接口是
# 「整体替换」语义 —— 测试里任何一次保存都会真的改写它。压到副本上，测试怎么写都
# 碰不到仓库里的那份；不压的话，一次失败的用例就能让本机工作台「参谋读不到东西」。
TEST_EXPERTS = TEST_DATA / "experts"
if (ROOT / "experts").is_dir() and not TEST_EXPERTS.exists():
    shutil.copytree(ROOT / "experts", TEST_EXPERTS)
os.environ["OCGOV_EXPERTS"] = str(TEST_EXPERTS)

import chat  # noqa: E402
import directives as dr  # noqa: E402
import docparse  # noqa: E402
import extdata as ext_mod  # noqa: E402
import extract as mt_extract  # noqa: E402
import ledger as mt_ledger  # noqa: E402
import notice as mt_notice  # noqa: E402
import modelcfg  # noqa: E402
import numgate  # noqa: E402
import oversight as ov  # noqa: E402
import pdfdoc  # noqa: E402
import rag as rag_mod  # noqa: E402
import domain_kb as dom_kb  # noqa: E402
import domain_router as dom_router  # noqa: E402
import wemeet as wm_mod  # noqa: E402
import workbench as wb  # noqa: E402
from mockdata import DISCLOSURE_DAY, METRICS, latest_available, query_metric  # noqa: E402

from datetime import date, timedelta  # noqa: E402

FAILS: list[str] = []


def _tmpdir() -> str:
    """建一个本进程可写的临时目录（用完即删）。

    不用 `tempfile.mkdtemp`：它按 0700 建目录，在 Windows 沙箱里会被翻成
    「只给 OWNER RIGHTS」，提权被过滤的进程随后写不进去（Errno 13）。
    这里只是要个临时落脚点，显式 0777 才是本意。
    """
    import tempfile

    p = Path(tempfile.gettempdir()) / f"ocgov-smoke-{uuid.uuid4().hex[:8]}"
    p.mkdir(mode=0o777, parents=True, exist_ok=True)
    return str(p)


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        FAILS.append(f"{name} {detail}")


def _put_layout(pid: str, blocks: list[str]) -> None:
    """直接往存储里写一份「老布局」：只有 `layout`，没有 `layout_hidden`。

    模拟这次改动之前存下的配置 —— 那时还没有「显式藏起来」这个概念，
    所以 layout_of 的"补新块"逻辑对这份记录必须照常生效。
    """
    import people

    def _apply(doc: object) -> dict[str, object]:
        doc = doc if isinstance(doc, dict) else {}
        rows = doc.get("people") if isinstance(doc.get("people"), dict) else {}
        row = dict(rows.get(pid) or {})
        row["layout"] = list(blocks)
        row.pop("layout_hidden", None)
        rows[pid] = row
        return {"people": rows}

    people.store.update(people.STORE_NAME, _apply, {})


def test_data_layer() -> None:
    print("[1] 数据层")

    kpis = wb.kpis()
    check("四个 KPI 卡", len(kpis) == 4, f"实际 {len(kpis)}")
    for k in kpis:
        check(
            f"KPI {k['code']} 带出处",
            bool(k.get("source", {}).get("department") and k["source"].get("report") and k["source"].get("api")),
            str(k.get("source")),
        )
        check(f"KPI {k['code']} 有走势", len(k.get("series") or []) >= 2, f"{len(k.get('series') or [])} 期")
        check(f"KPI {k['code']} 有口径提示", bool(k.get("caveats")), "")

    boards = wb.boards()
    check("五个板块", len(boards) == 5, f"实际 {len(boards)}")
    for b in boards:
        check(f"板块 {b['key']} 有判定依据", bool(b.get("status_why")), str(b.get("status")))
        check(f"板块 {b['key']} 状态合法", b.get("status") in ("正常", "关注", "预警"), str(b.get("status")))

    # 进度条：五张卡长得一样，量的是三件事（达标度 / 完成率 / 当期水平），
    # 所以每条都要自报口径 + 基准，不能只给一个长度。
    for b in boards:
        bar = b.get("bar") or {}
        check(f"板块 {b['key']} 标了进度条口径", bar.get("kind") in ("达标度", "完成率", "当期水平"), str(bar.get("kind")))
        check(f"板块 {b['key']} 标了基准", bool(bar.get("bench")), str(bar.get("bench")))
        check(f"板块 {b['key']} 条长与 bar.fill 一致", abs(float(b["progress"]) - float(bar.get("fill", -1))) < 0.05, "")

    by_key = {b["key"]: b for b in boards}
    # 增速 8.6% 对目标 6.5% 是 132%，按比例画条只能截断在 100%，截断后和「刚好达标」
    # 长得一模一样。改成数值轴后：条（80）必须越过刻度线（60.5）。
    eco = by_key["economy"]["bar"]
    check("超额不被截断（走数值轴）", eco["axis"] == "value" and eco["fill"] < 100, str(eco))
    check("超额时条越过目标刻度", eco["ref"] is not None and eco["fill"] > eco["ref"], f'{eco["fill"]} vs {eco["ref"]}')
    check("超额的达标度写在提示里", "132%" in eco["note"], eco["note"])
    # 滞后的两张：条必须短于时序刻度，否则「落后」这件事在图上不存在
    for key in ("invest", "project"):
        bar = by_key[key]["bar"]
        check(f"{key} 条短于时序刻度", bar["ref"] is not None and bar["fill"] < bar["ref"], f'{bar["fill"]} vs {bar["ref"]}')
    check("民生实事条长于时序刻度", by_key["livelihood"]["bar"]["fill"] > by_key["livelihood"]["bar"]["ref"], "")
    # 办结率是「水平值对考核线」，不是完成率
    soc = by_key["society"]["bar"]
    check("办结率按当期水平标", soc["kind"] == "当期水平" and soc["ref"] == 95.0, str(soc))
    # 状态必须和条上刻度说同一件事：条没过刻度就不能挂「正常」
    for b in boards:
        ref = (b.get("bar") or {}).get("ref")
        if ref is None:
            continue
        check(
            f"板块 {b['key']} 状态与刻度一致",
            (b["status"] == "正常") == (float(b["progress"]) >= float(ref) - 0.05),
            f'{b["status"]} / bar {b["progress"]} vs 刻度 {ref}',
        )
    # 时序进度按实际期次算，不能写死 9/12（走过 10 月后本该是 83%，硬编码会停在 75%）
    month = int(latest_available()[5:7])
    elapsed = month / 12 * 100
    check(
        "时序进度按当期算出来",
        abs(by_key["project"]["bar"]["ref"] - elapsed) < 0.2,
        f'{by_key["project"]["bar"]["ref"]} vs {elapsed:.1f}',
    )
    check("判定依据里的月份跟着期次走", f"1—{month} 月" in by_key["project"]["status_why"], by_key["project"]["status_why"])
    check("文案里没有写死的 1—9 月", all("1—9 月" not in b["status_why"] for b in boards), "")

    overview = wb.overview()
    check("总览带城市名", bool(overview.get("city")), "")
    check("总览带披露日期", bool(overview.get("disclosed_on")), "")
    check("总览指标数与字典一致", overview["metric_count"] == len(METRICS), f"{overview['metric_count']} vs {len(METRICS)}")

    # 期次：页头是当期（2026年1—10月），但真数只到 1—9 月 —— GDP、预算收入、
    # 固投增速三张卡给的是 9 月的数。卡片不带期次，这个数就会被当成当期数读。
    for k in kpis:
        check(f"KPI {k['code']} 带期次", bool(k.get("period_label")), str(k.get("period_label")))
        check(f"KPI {k['code']} 标出是否当期", isinstance(k.get("period_is_current"), bool), str(k.get("period_is_current")))
    REAL_KPI = {"GDP_TOTAL", "BUDGET_REV", "FAI_GROWTH"}
    gdp = next(k for k in kpis if k["code"] == "GDP_TOTAL")
    check("GDP 卡不是当期数", gdp["period_is_current"] is False, str(gdp.get("period_label")))
    check("GDP 卡期次是真数期", gdp["period_label"] == "2026年9月", gdp["period_label"])
    check(
        "有真数的 KPI 都停在 1—9 月",
        all(k["period_label"] == "2026年9月" for k in kpis if k["code"] in REAL_KPI),
        str([(k["code"], k["period_label"]) for k in kpis if k["code"] in REAL_KPI]),
    )
    check("其余 KPI 是当期数", all(k["period_is_current"] for k in kpis if k["code"] not in REAL_KPI), "")

    # 页头「2026年1—10月」是累计口径，页面上却混着单月值 —— 每张卡要自己说口径，
    # 否则读的人会把「10 月单月增速 8.6%」当成「1—10 月累计增速 8.6%」。
    for k in kpis:
        check(f"KPI {k['code']} 标了口径", k.get("period_scope") in ("cum", "month"), str(k.get("period_scope")))
    gy = next(k for k in kpis if k["code"] == "GY_VA_GROWTH")
    check("规上工业是当月口径", gy["period_scope"] == "month", gy["period_scope"])
    check("预算收入是累计口径", next(k for k in kpis if k["code"] == "BUDGET_REV")["period_scope"] == "cum", "")
    check("板块也标口径", all(b.get("period_scope") in ("cum", "month") for b in boards), "")
    check(
        "12345 办结率是当月口径",
        next(b for b in boards if b["code"] == "TZ_12345_CLOSURE")["period_scope"] == "month",
        "",
    )

    # ── 罗盘阈值：可以自己定，越线就提示 ──
    # 这一段改的是 core/compass_rules.py 落盘的规则，跑完必须恢复默认，
    # 否则后面所有断言都会在「别人改过的线」上跑。
    import compass_rules as compass

    base_rules = compass.load()
    check("五张卡都有阈值规则", set(base_rules) == {b["key"] for b in boards}, str(sorted(base_rules)))
    check("默认规则未被标为自定", compass.view()["customized"] is False, "")

    # 默认阈值下的判定要和改动前完全一致：8.6% 对 6.5% 正常；招商落后 5.6 pct 预警
    check("默认判定：经济正常", by_key["economy"]["status"] == "正常", by_key["economy"]["status"])
    check("默认判定：招商预警", by_key["invest"]["status"] == "预警", by_key["invest"]["status"])

    # 同一条落后幅度，把预警线从 3 pct 放宽到 8 pct，应当降为「关注」——
    # 这条是「阈值真的参与判定」的最小证明：数值一个都没动，结论变了。
    before = by_key["invest"]["status"]
    got = compass.set_rules({"invest": {"warn_gap": 8.0, "watch_gap": 0.0}}, "test")
    check("阈值写入成功", bool(got.get("ok")), str(got)[:80])
    after = {b["key"]: b for b in wb.boards()}["invest"]["status"]
    check("放宽预警线后不再预警", before == "预警" and after == "关注", f"{before} → {after}")

    # 越线提示必须和卡片状态同源：同一屏两处说两套话是最难查的那种错
    ov2 = wb.overview()
    for c in ov2["crossings"]:
        card = next(x for x in ov2["boards"] if x["key"] == c["key"])
        check(f"越线提示与 {c['key']} 卡片同状态", card["status"] == c["status"], f'{card["status"]} vs {c["status"]}')
        check(f"越线提示带落后幅度 {c['key']}", abs(c["gap"]) > 0 and c["text"], c["text"])
    check("正常卡不进越线清单", all(c["key"] != "economy" for c in ov2["crossings"]), "")
    check("越线提示与计数一致", ov2["cross_count"]["warn"] + ov2["cross_count"]["watch"] == len(ov2["crossings"]), "")

    # 校验：关注线必须窄于预警线；增速轴没有「时序进度」这种基准
    bad = compass.set_rules({"invest": {"watch_gap": 5, "warn_gap": 2}}, "test")
    check("关注线≥预警线被拒", not bad.get("ok") and "关注线" in bad.get("error", ""), str(bad)[:80])
    bad2 = compass.set_rules({"economy": {"bench": "progress"}}, "test")
    check("增速轴不接受时序基准", not bad2.get("ok"), str(bad2)[:80])
    check("被拒时不留半份规则", compass.get("invest")["warn_gap"] == 8.0, str(compass.get("invest")))

    # 自定义基准：给招商画一条 80% 的线，77.7% 落在关注带（落后 2.3 pct）
    compass.set_rules(
        {"invest": {"bench": "fixed", "bench_value": 80, "watch_gap": 0, "warn_gap": 3}}, "test"
    )
    inv2 = {b["key"]: b for b in wb.boards()}["invest"]
    check(
        "自定义基准参与判定",
        inv2["rule"]["bench"] == "fixed" and inv2["rule"]["customized"] and inv2["status"] == "关注",
        f'{inv2["rule"]} / {inv2["status"]}',
    )
    check("自定基准写进判据", "自定阈值" in inv2["status_why"], inv2["status_why"])

    # 恢复默认：写空规则表（不是把默认值抄进去），默认值改了才能对所有人立即生效
    compass.reset("test")
    check(
        "恢复默认后判定回到默认",
        {b["key"]: b["status"] for b in wb.boards()} == {b["key"]: b["status"] for b in boards},
        "",
    )
    check("恢复默认写的是空规则表", compass._stored().get("rules") == {}, str(compass._stored().get("rules"))[:60])

    # ── 关注指标的警戒线：按人按指标，和罗盘阈值是两套 ──
    # 罗盘那套是全市统一判定（五张卡共用），这套是「我自己的提醒」。
    # 所以这里验的是：设了线才判定、按指标自身单位算、方向跟着指标走、能清掉。
    import watch_limits as wl

    wl.clear("bureau")
    check("默认没有警戒线", wl.all_of("bureau") == {}, str(wl.all_of("bureau")))

    got = wl.set_line("bureau", "AQI_GOOD_DAYS", 95)
    check("设警戒线成功", got.get("ok") is True and got.get("line") == 95.0, str(got)[:70])
    card_aqi = next(c for c in wb.workspace("bureau")["watch"] if c["code"] == "AQI_GOOD_DAYS")
    check("越线的卡带 limit 且已越线", bool(card_aqi.get("limit")) and card_aqi["limit"]["crossed"] is True,
          str(card_aqi.get("limit")))
    check("越线文案说清方向与单位", "低于警戒线" in card_aqi["limit"]["text"] and "pct" in card_aqi["limit"]["text"],
          card_aqi["limit"]["text"])
    check("越线卡挂越警戒徽标", (card_aqi.get("state") or {}).get("label") == "越警戒",
          str(card_aqi.get("state")))

    # 线画到当前值以下就不该再报 —— 判定用的是实际值，不是「设过线」这件事
    wl.set_line("bureau", "AQI_GOOD_DAYS", round(card_aqi["value"] - 5, 1))
    card_aqi2 = next(c for c in wb.workspace("bureau")["watch"] if c["code"] == "AQI_GOOD_DAYS")
    check("线在下方时不标越线", card_aqi2["limit"]["crossed"] is False
          and (card_aqi2.get("state") or {}).get("label") == "正常",
          card_aqi2["limit"]["text"])

    # 方向：失业率越大越差，越线是「高于」而不是「低于」
    neg = wb._limit_block("UR_RATE", 5.2, "%", 5.0)
    check("负向指标越高越差", neg["crossed"] is True and "高于警戒线" in neg["text"], neg["text"])
    check("负向指标没越线时说低于", "低于警戒线" in wb._limit_block("UR_RATE", 4.7, "%", 5.0)["text"], "")

    # 绝对额指标按自己的单位算差额（不是 pct）
    yuan = wb._limit_block("BUDGET_REV", 94.9, "亿元", 100)
    check("亿元指标差额按亿元算", "亿元" in yuan["text"] and "pct" not in yuan["text"], yuan["text"])

    # 校验：未注册指标 / 非数字都要被拦
    check("未注册指标被拒", not wl.set_line("bureau", "NOPE", 1).get("ok"), "")
    check("非数字被拒", not wl.set_line("bureau", "AQI_GOOD_DAYS", "abc").get("ok"), "")
    check("布尔值不算数字", not wl.set_line("bureau", "AQI_GOOD_DAYS", True).get("ok"), "")

    # 清除：这个人这条线没了，卡上也不该再挂 limit 字段
    wl.clear("bureau", "AQI_GOOD_DAYS")
    card_aqi3 = next(c for c in wb.workspace("bureau")["watch"] if c["code"] == "AQI_GOOD_DAYS")
    check("清除后卡上不再有 limit", "limit" not in card_aqi3, str(card_aqi3.get("limit")))
    check("清除后存储为空", wl.all_of("bureau") == {}, str(wl.all_of("bureau")))

    # 警戒线是个人设置：别人设的线不该影响我的卡
    wl.set_line("vmayor", "AQI_GOOD_DAYS", 99)
    check("警戒线按人隔离", "limit" not in next(
        c for c in wb.workspace("bureau")["watch"] if c["code"] == "AQI_GOOD_DAYS"), "")
    wl.clear("vmayor")

    # ── 卡上的状态徽标：没有线也要有话说 ──
    # 之前只有「越线」才挂一枚红标签，没越线（或没设线）的卡一片空白，
    # 读者得自己对着一颗同比药丸猜这算好还是不好 —— 罗盘卡早就把结论写在角上了。
    # _watch_state 的三档来源：个人线 > 全市罗盘口径 > 未设线，逐档验。
    def state_of(pid: str, code: str) -> dict:
        return next(c for c in wb.workspace(pid)["watch"] if c["code"] == code).get("state") or {}

    bcards = {c["code"]: c for c in wb.workspace("bureau")["watch"]}
    check("每张关注卡都有状态徽标",
          all(c.get("state", {}).get("label") for c in bcards.values()), str(list(bcards)))
    check("徽标色调只用这四种",
          {c["state"]["tone"] for c in bcards.values()} <= {"ok", "warn", "danger", "muted"},
          str({c["state"]["tone"] for c in bcards.values()}))

    # 1) 既没年度目标也没设线 → 明说「未设线」，不能留白
    st_aqi = state_of("bureau", "AQI_GOOD_DAYS")
    check("无基准无线的卡说未设线", st_aqi["label"] == "未设线" and st_aqi["tone"] == "muted", str(st_aqi))
    check("未设线时教人怎么设", "滑杆" in st_aqi["why"], st_aqi["why"])

    # 2) 没设线但在罗盘板块里 → 结论必须和罗盘卡一模一样（同一期同一个数）
    boards_now = {b["code"]: b for b in wb.boards()}
    for code in ("TZ_12345_CLOSURE", "GY_VA_GROWTH"):
        st_b = state_of("bureau", code)
        check(f"{code} 徽标沿用罗盘判定",
              st_b["label"] == boards_now[code]["status"] and st_b["label"] != "未设线",
              f'{st_b["label"]} vs {boards_now[code]["status"]}')
        check(f"{code} 徽标标明口径来源", st_b["source"] == "compass", st_b["source"])
    check("预警徽标落红色",
          (lambda s: s["tone"] == "danger")(state_of("vmayor", "INVEST_SIGNED"))
          or state_of("vmayor", "INVEST_SIGNED")["label"] != "预警",
          str(state_of("vmayor", "INVEST_SIGNED")))
    check("关注徽标落琥珀",
          (lambda s: s["tone"] == "warn")(state_of("vmayor", "FAI_PROGRESS"))
          or state_of("vmayor", "FAI_PROGRESS")["label"] != "关注",
          str(state_of("vmayor", "FAI_PROGRESS")))

    # 3) 本人画了线 → 本人的线优先。线画在 9.5（现值 8.6）就是越线，
    #    哪怕全市口径判它正常；两套结论不一致时，把全市那句写进 tooltip 而不是改颜色。
    gy_val = next(c["value"] for c in bcards.values() if c["code"] == "GY_VA_GROWTH")
    wl.set_line("bureau", "GY_VA_GROWTH", round(gy_val + 1, 1))
    st_gy = state_of("bureau", "GY_VA_GROWTH")
    check("本人离线优先于全市口径", st_gy["label"] == "越警戒" and st_gy["tone"] == "danger", str(st_gy))
    check("个人线的徽标写清那条线", "警戒线" in st_gy["why"], st_gy["why"])
    check("与全市口径不一致时如实并列", "全市口径" in st_gy["why"], st_gy["why"])

    # 线往下挪 → 恢复正常。正常也要说「拿什么判的」，否则等于让人信黑箱
    wl.set_line("bureau", "GY_VA_GROWTH", round(gy_val - 2, 1))
    st_gy2 = state_of("bureau", "GY_VA_GROWTH")
    check("没越线挂正常", st_gy2["label"] == "正常" and st_gy2["tone"] == "ok", str(st_gy2))
    check("正常也交代判定依据", "警戒线" in st_gy2["why"], st_gy2["why"])

    # 清掉个人的线 → 退回全市口径，而不是变回空白
    wl.clear("bureau", "GY_VA_GROWTH")
    st_gy3 = state_of("bureau", "GY_VA_GROWTH")
    check("清线后回到全市口径", st_gy3["source"] == "compass" and st_gy3["label"] == boards_now["GY_VA_GROWTH"]["status"],
          str(st_gy3))


    # 页头 chip 的 tooltip 要把例外讲清：不然一句日期就把整页数据都框进去了
    hint = overview.get("period_hint") or ""
    check("页头说明点明累计口径", "累计口径" in hint, hint[:40])
    check("页头说明列出单月项", "单月" in hint, "")
    check("页头说明点出不同期的指标", "地区生产总值" in hint, "")
    check("页头说明点出台账不按报告期", "台账" in hint, "")
    check("总览给出台账截止日", bool(overview.get("ledger_as_of")), str(overview.get("ledger_as_of")))

    # 真数覆盖后不能配演示月度走势：两者不同期、不同口径，画在一起就是「1746 跌到 1428」
    d_gdp = wb.metric_detail("GDP_TOTAL")
    check("真数覆盖不给演示序列", d_gdp["series"] == [], f"{len(d_gdp['series'])} 期")
    check("真数覆盖标记 real_override", d_gdp.get("real_override") is True, str(d_gdp.get("real_override")))
    check("无序列时给出原因", bool(d_gdp.get("series_note")), str(d_gdp.get("series_note")))
    check("GDP 取到 1—9 月真数", d_gdp["value"] == 1300.07, str(d_gdp["value"]))
    d_gy = wb.metric_detail("GY_VA_GROWTH")
    check("演示指标仍有走势", len(d_gy["series"]) >= 2, f"{len(d_gy['series'])} 期")
    check("演示指标不标覆盖", d_gy.get("real_override") is False, str(d_gy.get("real_override")))

    # 绝对额指标：2026-11 补进来的产值、用电、固投额。它们没有演示序列，
    # 只认真实期次 —— 问没接入的期次必须说没有，不能回落编一个。
    d_out = wb.metric_detail("GY_OUTPUT")
    check("产值指标在字典里", d_out is not None and d_out["value"] == 2585.23, str(d_out and d_out["value"]))
    check("产值来源是统计局月报", "1-9月" in (d_out or {}).get("source", {}).get("report", ""), str((d_out or {}).get("source")))
    check("固投增速是真数（-9.4%）", query_metric("FAI_GROWTH")["value"] == -9.4, str(query_metric("FAI_GROWTH")["value"]))
    check("固投额是真数（290.86）", query_metric("FAI_TOTAL")["value"] == 290.86, str(query_metric("FAI_TOTAL")["value"]))
    nodata = query_metric("GY_OUTPUT", "2026-10")
    check("没接入的期次直接说没有", nodata.get("ok") is False and nodata.get("error") == "no_data", str(nodata)[:80])
    check("没接入时给出最近可得期", nodata.get("latest") == "2026-09", str(nodata.get("latest")))

    # 问「总产值增速」不能答成「增加值增速」。两个是不同的指标，差一个字、
    # 差一个量级；更麻烦的是增加值那条还是演示值 —— 答错了用户连「这是演示」
    # 都看不出来。备用模型会把字典里的标准指标顺手套上来（现场答成 8.6%），
    # 所以 ask 里加了一道选码守卫，这里卡的就是它。
    import ask as ask_mod

    for q in ("规上工业总产值增速是多少", "1—9 月全市规上工业总产值多少？增速怎么样？"):
        got = ask_mod.ask(q)
        codes = got.get("metric_codes") or []
        check(
            f"产值增速不串到增加值（{q[:8]}…）",
            "GY_OUTPUT" in codes and "GY_VA_GROWTH" not in codes,
            str(codes),
        )
        check(f"产值增速答的是 18.5%（{q[:8]}…）", "18.5" in (got.get("headline") or ""), (got.get("headline") or "")[:60])

    # 模型交白卷时不能掉进近似匹配。模型认不出「总产值增速」这种说法时会把计划
    # 交成空的，接下来那句近似兜底会按名字挑一条「最像的」—— 实测挑中过「规上工业
    # 企业总产值（部门口径）」，那条没接真数，用户拿到「还没接入统计部门的真数」，
    # 而同一句话里的「规上工业总产值」就是 GY_OUTPUT 的别名原文。
    # 这里把模型钉成「认不出」，卡两件事：别名逐字在的问句必须回填精确命中；
    # 真的差一个字的错字问句才该走近似，并且必须自己说明「按最接近的理解」。
    import llm as llm_mod

    real_plan = llm_mod.plan

    def _blank_plan(*a, **k):
        return {
            "metric_codes": [], "intent": "value", "period": None, "months": 1,
            "dim": None, "reason": "已注册指标中没有这个指标", "material_refs": [], "usage": {},
        }

    llm_mod.plan = _blank_plan
    try:
        blank = ask_mod.ask("规上工业总产值增速是多少")
        check("模型认不出时按别名精确命中", (blank.get("metric_codes") or []) == ["GY_OUTPUT"], str(blank.get("metric_codes")))
        check("回落后答的仍是 18.5%", "18.5" in (blank.get("headline") or ""), (blank.get("headline") or "")[:40])
        typo = ask_mod.ask("民生项木完成了几项")
        check(
            "错一个字仍走近似匹配",
            (typo.get("interpreted_as") or {}).get("code") == "LIVELIHOOD_DONE",
            str(typo.get("interpreted_as")),
        )
    finally:
        llm_mod.plan = real_plan


def test_workspace() -> None:
    """个人工作台：关注卡片与罗盘同源，动态每条可追溯到台账或接口；
    关注列表按人存、互不串。"""
    print("[6] 个人工作台")

    import people

    base = people.watch_of("mayor")
    ws = wb.workspace("mayor")
    check("默认身份关注数 = 默认表", [c["code"] for c in ws["watch"]] == base, f"{[c['code'] for c in ws['watch']]} vs {base}")
    check("关注指标全部在字典里", all(c in METRICS for c in base), str(base))
    check("关注数与声明一致", ws["watch_count"] == len(ws["watch"]), str(ws.get("watch_count")))

    for card in ws["watch"]:
        raw = query_metric(card["code"], None, 7)
        check(
            f"{card['code']} 卡片值 == 指标接口值",
            abs(float(card["value"]) - float(raw["value"])) < 1e-9,
            f"卡片 {card['value']} / 接口 {raw['value']}",
        )
        check(f"{card['code']} 有口径提示", bool(card.get("caveats")), "")

    check("动态有内容", len(ws["feed"]) > 0, "空列表")
    check("动态不超过上限", len(ws["feed"]) <= 6, f"实际 {len(ws['feed'])}")
    titles = [f["text"] for f in ws["feed"]]
    check("动态不重复", len(titles) == len(set(titles)), str(titles))
    for item in ws["feed"]:
        check(f"动态「{item['text'][:12]}」有状态标签", bool(item.get("tag")), "")
        check(f"动态「{item['text'][:12]}」有来源", bool(item.get("source")), "")
        check(f"动态「{item['text'][:12]}」色标合法", item.get("tone") in ("danger", "warn", "info", "ok", "muted"), str(item.get("tone")))
        check(f"动态「{item['text'][:12]}」有分类标签", item.get("label") in ("关注指标", "临近时限", "督办动态", "待披露", "正常"), str(item.get("label")))
        check(f"动态「{item['text'][:12]}」有已读标记", isinstance(item.get("unread"), bool), str(item.get("unread")))

    # 未读数不是数出来的一个假数字，必须等于 feed 里 unread 的条数
    check("未读数 = 未读条数", ws["unread"] == sum(1 for f in ws["feed"] if f["unread"]), f"{ws['unread']}")

    # 「我跟进的」：按分管单位从台账派生，台账里没有的不会凭空出现
    for pid in ("mayor", "vmayor", "bureau"):
        w = wb.workspace(pid)
        fu = w["follow"]
        units = set(w["person"].get("units") or [])
        check(f"{pid} 跟进数 = 列表长度", fu["count"] == len(fu["items"]), f"{fu['count']}")
        check(f"{pid} 跟进不含已办结", all(i["status"] != "已办结" for i in fu["items"]), str([i["status"] for i in fu["items"]]))
        if units:
            check(
                f"{pid} 跟进都落在分管单位内",
                all(units & ({i["assignee"]} | set(i["co_assignees"])) for i in fu["items"]),
                str([(i["assignee"], i["co_assignees"]) for i in fu["items"]]),
            )
        ranks = [wb._RISK_ORDER.get(i["risk"], 9) for i in fu["items"]]
        check(f"{pid} 跟进按紧急度排序", ranks == sorted(ranks), str(ranks))
        for i in fu["items"]:
            raw = ov.detail(i["id"])
            check(f"{pid}/{i['id']} 进度与台账一致", raw["progress"] == i["progress"], f"{raw['progress']} vs {i['progress']}")
            check(f"{pid}/{i['id']} 剩余天数与台账一致", raw["days_left"] == i["days_left"], f"{raw['days_left']} vs {i['days_left']}")

    # 局长的跟进里不该出现别人独办的事 —— 这是「按分管派生」最容易写错的地方
    bu = wb.workspace("bureau")["follow"]["items"]
    check(
        "局长跟进不含他部门独办事项",
        all(i["assignee"] == "市生态环境局" or "市生态环境局" in i["co_assignees"] for i in bu),
        str([(i["id"], i["assignee"]) for i in bu]),
    )

    # 标题是「重点注意事项」，就不能混进 risk=正常 的事项：那样这一块会退化成
    # 「我的待办全表」，真正逾期的反被稀释。total 与 count 要能区分开。
    for pid in ("mayor", "vmayor", "bureau"):
        fu = wb.workspace(pid)["follow"]
        check(f"{pid} 注意事项不含正常项", all(i["risk"] != "正常" for i in fu["items"]), str([i["risk"] for i in fu["items"]]))
        check(f"{pid} total ≥ count", fu["total"] >= fu["count"], f"{fu['total']} vs {fu['count']}")
        check(f"{pid} total = count + normal", fu["total"] == fu["count"] + fu["normal"], f"{fu['total']} {fu['count']} {fu['normal']}")

    # 已读：写进去之后未读归零，且不影响关注列表
    import people
    before_watch = people.watch_of("mayor")
    keys = [f["key"] for f in wb.workspace("mayor")["feed"]]
    people.mark_seen("mayor", keys)
    w2 = wb.workspace("mayor")
    check("标为已读后未读归零", w2["unread"] == 0, f"{w2['unread']}")
    check("已读不影响关注列表", people.watch_of("mayor") == before_watch, str(people.watch_of("mayor")))
    check("已读不影响动态条数", len(w2["feed"]) == len(keys), f"{len(w2['feed'])} vs {len(keys)}")

    # 内容变了要重新算未读：key 里带指纹，否则「数变了还显示已读」
    k1 = wb._feed_key("metric", "GDP_TOTAL", "地区生产总值低于目标 0.8 个点")
    k2 = wb._feed_key("metric", "GDP_TOTAL", "地区生产总值低于目标 0.3 个点")
    check("内容变则 key 变", k1 != k2, f"{k1} / {k2}")
    check("内容同则 key 同", k1 == wb._feed_key("metric", "GDP_TOTAL", "地区生产总值低于目标 0.8 个点"), "")


def test_people() -> None:
    """「每个人」这层：几个身份、各自一份关注、互不影响。

    这里刻意不用 HTTP：身份是数据层的事，接个新入口（MCP/CLI）也得走同一套规则。
    """
    print("[7] 演示身份与个人关注")

    import directory
    import people

    ids = [p["id"] for p in people.all_people()]
    check("四个演示身份仍在", {"mayor", "vmayor", "bureau", "secretary"} <= set(ids), str(ids)[:90])
    # 访客：未登录时的身份。它不是可登录账号，角色必须是最窄的，
    # 否则「匿名读全市」只是换了个名字又回来了。
    check("访客不在可登录身份里", people.VISITOR_ID not in ids, people.VISITOR_ID)
    vscope = directory.person_scope(people.VISITOR_ID)
    check(
        "访客：最窄角色、无分管单位、非全市",
        vscope["role"] == directory.ROLE_BUREAU
        and tuple(vscope["units"]) == ()
        and vscope["is_citywide"] is False,
        str(vscope),
    )
    check("访客关注列表为空", people.watch_of(people.VISITOR_ID) == [], str(people.watch_of(people.VISITOR_ID)))
    # 单位账号：台账里的 assignee 只是字符串，没有账号就没人收得到催办、没人签收。
    # 这条守的是「每个单位都能被投递」，漏一个就等于那个单位永远收不到消息。
    missing = [u for u in directory.UNITS if not directory.accounts_of_unit(u)]
    check("每个单位都有账号", not missing, str(missing))
    bad = [
        pid
        for unit, pids in directory.UNIT_ACCOUNT.items()
        for pid in pids
        if (people.find(pid) or {}).get("units") != [unit]
    ]
    check("单位账号只挂本单位", not bad, str(bad))
    check(
        "单位账号角色是委办局",
        all(directory.role_of(pid) == directory.ROLE_BUREAU for pids in directory.UNIT_ACCOUNT.values() for pid in pids),
        "",
    )

    # 补齐的这批要**真能收到东西**，不只是下拉里多几行。链一那场经济运行分析会点了
    # 「发改委、工信局、统计局、财政局」，早先后两家只在回执里留一句「没有系统账号」。
    # 这里直接跑台账的收件人算法（不走 HTTP）：发不发得出去是数据层的结论。
    m = {"attendees": ["市发改委", "市工信局", "市统计局", "市财政局"], "host": "常务副市长"}
    rc = mt_ledger.recipients(m)
    check("补齐的单位能收会议通知", not rc["uncovered"], str(rc["uncovered"]))
    check("通知按单位去重后一个不少", sorted(rc["units"]) == sorted(["市发改委", "市工信局", "市财政局", "市统计局"]), str(rc["units"]))

    # 口语写作要能收敛成全称：纪要是照原话抄的，抄进来的就是简称。
    for alias, full in (("卫健局", "市卫健局"), ("统计局", "市统计局"), ("工信局", "市工信局"),
                        ("人社局", "市人社局"), ("共青团", "团市委"), ("法院", "市法院")):
        check(f"简称归一到全称：{alias}", directory.normalize_unit(alias) == full, str(directory.normalize_unit(alias)))

    # 「包在更长单位名里」不算点名：原文写「市公安局交警支队」，不该被当成也点了
    # 「市公安局」—— 那正是「原文没提、模型自己填」要抓的那种情况。
    check("交警支队不算点名公安局",
          not directory.mentioned_in("请市公安局交警支队参会", "市公安局"), "")
    check("点名公安局仍能认出", directory.mentioned_in("请市公安局派人参会", "市公安局"), "")
    check("未知身份回落默认", people.resolve("ghost") == "mayor", people.resolve("ghost"))
    check("未知身份读到默认关注", people.watch_of("ghost") == people.DEFAULT_WATCH["mayor"], str(people.watch_of("ghost")))

    # 几个身份的关注范围设计上就不同，否则"换人"看不出来
    mayor = [c["code"] for c in wb.workspace("mayor")["watch"]]
    vm = [c["code"] for c in wb.workspace("vmayor")["watch"]]
    bu = [c["code"] for c in wb.workspace("bureau")["watch"]]
    sec = [c["code"] for c in wb.workspace("secretary")["watch"]]
    check("市长与常务看的不一样", mayor != vm, f"{mayor} / {vm}")
    check("常务与局长看的不一样", vm != bu, f"{vm} / {bu}")
    check("秘书的关注是另一份", sec and len(set(sec) - set(mayor + vm + bu)) > 0, f"{sec}")
    check("返回里带身份信息", wb.workspace("vmayor")["person"]["id"] == "vmayor", "")

    # 存一份、读回来
    r = people.set_watch("bureau", ["AQI_GOOD_DAYS", "UR_RATE"])
    check("写入关注", r.get("ok") is True and people.watch_of("bureau") == ["AQI_GOOD_DAYS", "UR_RATE"], str(r))
    check("只影响本人", people.watch_of("mayor") == people.DEFAULT_WATCH["mayor"], str(people.watch_of("mayor")))

    r = people.set_watch("bureau", ["AQI_GOOD_DAYS", "AQI_GOOD_DAYS", "UR_RATE"])
    check("重复项自动去重", r.get("watch") == ["AQI_GOOD_DAYS", "UR_RATE"], str(r.get("watch")))

    # 已读状态和关注列表存在同一个人身上，两次写入不能互相抹掉
    people.mark_seen("bureau", ["metric:AQI_GOOD_DAYS:seed"])
    check("已读写进本人", people.seen_of("bureau") == ["metric:AQI_GOOD_DAYS:seed"], str(people.seen_of("bureau")))
    check("已读不串到别人", "metric:AQI_GOOD_DAYS:seed" not in people.seen_of("mayor"), str(people.seen_of("mayor")))
    people.set_watch("bureau", ["AQI_GOOD_DAYS", "UR_RATE"])
    check("改关注不清空已读", "metric:AQI_GOOD_DAYS:seed" in people.seen_of("bureau"), str(people.seen_of("bureau")))
    check("改关注照常生效", people.watch_of("bureau") == ["AQI_GOOD_DAYS", "UR_RATE"], str(people.watch_of("bureau")))
    people.mark_seen("bureau", ["metric:AQI_GOOD_DAYS:seed"])
    check("重复标已读不重复计", people.seen_of("bureau").count("metric:AQI_GOOD_DAYS:seed") == 1, str(people.seen_of("bureau")))
    r = people.mark_seen("bureau", "not-a-list")
    check("已读参数类型被拒", r.get("ok") is False, str(r))

    r = people.set_watch("bureau", ["NO_SUCH_METRIC"])
    check("未注册指标被拒", r.get("ok") is False and "没有注册" in (r.get("error") or ""), str(r))

    nine = ["GDP_TOTAL", "GY_VA_GROWTH", "BUDGET_REV", "TZ_12345_CLOSURE", "FAI_GROWTH",
            "AQI_GOOD_DAYS", "UR_RATE", "SS_ENTERPRISE", "INVEST_SIGNED"]
    r = people.set_watch("bureau", nine)
    check("超上限被拒", r.get("ok") is False and "最多关注" in (r.get("error") or ""), str(r))
    check("被拒后原列表不变", people.watch_of("bureau") == ["AQI_GOOD_DAYS", "UR_RATE"], str(people.watch_of("bureau")))

    people.set_watch("bureau", [])
    check("清空后返回空卡片", wb.workspace("bureau")["watch"] == [], "还有卡片")
    check("清空不影响罗盘", len(wb.kpis()) == 4, "罗盘被带走了")

    people.set_watch("bureau", list(people.DEFAULT_WATCH["bureau"]))

    # codes=None = 取消覆盖、回到默认表。留一份写死的默认值会盖住以后对默认表的调整：
    # 改默认的人会发现「改了却对这个人不生效」，所以要看落库里 watch 键是否真的消失。
    import store

    r = people.set_watch("bureau", None)
    check("reset 回到默认表", r.get("ok") is True and r.get("reset") is True and people.watch_of("bureau") == list(people.DEFAULT_WATCH["bureau"]), str(r))
    raw = (store.read("workspaces", {}) or {}).get("people", {}).get("bureau") or {}
    check("reset 删掉 watch 键而非写入默认值", "watch" not in raw, str(raw)[:90])
    check("reset 保留已读", "metric:AQI_GOOD_DAYS:seed" in people.seen_of("bureau"), str(people.seen_of("bureau")))

    # 手动跟进：分管范围是**组织关系**，不是**注意力**。市长要盯一件不归他分管的事，
    # 必须能加进来，而且不能被"risk=正常就过滤掉"那条规则顺手删掉。
    bu_units = {"市生态环境局"}
    opened = [i for i in ov.list_items() if i["status"] != ov.CLOSED]
    outside = [
        i["id"]
        for i in opened
        if i["assignee"] not in bu_units and not (bu_units & set(i["co_assignees"]))
    ]
    if outside:
        r = people.set_follow("bureau", [outside[0]])
        check("手动跟进写入", r.get("ok") is True and people.follow_of("bureau") == [outside[0]], str(r))
        items = wb.workspace("bureau")["follow"]["items"]
        row = next((x for x in items if x["id"] == outside[0]), None)
        check("不归分管的事项也能进跟进", row is not None, str([x["id"] for x in items]))
        check("手动项标为 manual", row["source"] == "manual" if row else False, str(row and row["source"]))
        check("手动跟进不串到别人", people.follow_of("mayor") == [], str(people.follow_of("mayor")))
        normal = [i["id"] for i in opened if i["risk"] == "正常"]
        if normal:
            people.set_follow("bureau", [normal[0]])
            got = wb.workspace("bureau")["follow"]["items"]
            check("手动项不因「正常」被过滤", any(x["id"] == normal[0] for x in got), str([x["id"] for x in got]))
    r = people.set_follow("bureau", ["NO-SUCH-ITEM"])
    check("不存在的事项被拒", r.get("ok") is False and "台账里没有" in (r.get("error") or ""), str(r))
    people.set_follow("bureau", [])

    # 工作台布局：顺序与显隐按人存，但至少留一块（空工作台等于把自己锁在门外）
    r = people.set_layout("bureau", ["follow", "watch"])
    check("布局写入", r.get("ok") is True and people.layout_of("bureau") == ["follow", "watch"], str(r))
    check("布局回显到工作台", wb.workspace("bureau")["layout"] == ["follow", "watch"], str(wb.workspace("bureau")["layout"]))
    check(
        "布局只影响本人",
        people.layout_of("mayor") == people.default_layout("mayor"),
        str(people.layout_of("mayor")),
    )
    r = people.set_layout("bureau", [])
    check("空布局被拒", r.get("ok") is False and "至少" in (r.get("error") or ""), str(r))
    check("被拒后布局不变", people.layout_of("bureau") == ["follow", "watch"], str(people.layout_of("bureau")))
    r = people.set_layout("bureau", ["weather"])
    check("未知板块被拒", r.get("ok") is False and "没有这个板块" in (r.get("error") or ""), str(r))
    people.set_layout("bureau", list(people.DEFAULT_LAYOUT))

    # 单位账号没有关注指标：缺省不能把空的「我的关注」摆第一，
    # 否则局长登录进来第一眼是白板，而他要办的账排在后面。
    check(
        "单位工作台缺省先放督办列表",
        people.layout_of("u-zhujian") == ["oversight", "follow", "feed"],
        str(people.layout_of("u-zhujian")),
    )

    # 督办列表是「按单位归口的账」：市长看全市综合面，缺省台面上不放这一块；
    # 常务/秘书/局长/单位账号都放，且排在最上面（他们进来先看自己背着几件）。
    check(
        "市长缺省没有督办列表",
        people.layout_of("mayor") == ["watch", "feed", "follow"],
        str(people.layout_of("mayor")),
    )
    for pid in ("vmayor", "secretary", "bureau"):
        check(
            f"{pid} 缺省有督办列表且在最上面",
            people.layout_of(pid)[:1] == ["oversight"],
            str(people.layout_of(pid)),
        )
    # 「自定义」里仍能勾回来：块本身没删，只是缺省不给
    people.set_layout("mayor", ["oversight", "watch", "feed", "follow"])
    check("市长手动勾回督办列表有效", people.layout_of("mayor")[:1] == ["oversight"], str(people.layout_of("mayor")))
    people.set_layout("mayor", ["watch", "feed", "follow"])

    # 老布局（只存了显示的块、没有 layout_hidden）遇到新块：
    # 补，但只补这个人缺省就该有的 —— 市长不能因为"补新块"长出一条督办列表。
    _put_layout("mayor", ["watch", "follow", "feed"])
    check(
        "老布局不给市长补督办列表",
        people.layout_of("mayor") == ["watch", "follow", "feed"],
        str(people.layout_of("mayor")),
    )
    _put_layout("vmayor", ["watch", "follow", "feed"])
    check(
        "老布局给常务补上督办列表且在关注指标之前",
        people.layout_of("vmayor") == ["oversight", "watch", "follow", "feed"],
        str(people.layout_of("vmayor")),
    )
    _put_layout("vmayor", [])


def test_oversight_list() -> None:
    """工作台「督办列表」：本单位主办 ∪ 协办的全量清单，一件不筛（含已办结）。

    这块和「重点注意事项」同一本台账、两种口径，最容易写错的是**收窄**：
    前端再筛一遍就会出现「列表里有、点开详情 404」。
    """
    print("[7b] 工作台督办列表")

    # 全市身份：不按单位筛，全量
    mayor = wb.workspace("mayor")["oversight"]
    total = len(ov.list_items())
    check("市长看到全量督办任务", mayor["count"] == total, f"{mayor['count']} vs {total}")
    check("督办列表含已办结", any(i["closed"] for i in mayor["items"]) or total == 0, "")
    check("在办数与列表一致", mayor["open"] == sum(1 for i in mayor["items"] if not i["closed"]), str(mayor["open"]))

    # 单位账号：只看得到本单位主办或协办的事
    for pid in ("u-civil", "u-zhujian", "bureau"):
        o = wb.workspace(pid)["oversight"]
        units = set(wb.workspace(pid)["person"].get("units") or [])
        check(
            f"{pid} 督办列表只含本单位事项",
            all(units & ({i["assignee"]} | set(i["co_assignees"])) for i in o["items"]),
            str([(i["assignee"], i["co_assignees"]) for i in o["items"]]),
        )
        check(
            f"{pid} 主办/协办标对了",
            all(
                (i["role_in_item"] == "host") == (i["assignee"] in units)
                for i in o["items"]
            ),
            str([(i["id"], i["assignee"], i["role_in_item"]) for i in o["items"]]),
        )

    # 和台账同一口径：列表里每一条都点得开（详情不会因为收窄而 404）
    for pid in ("u-civil", "u-zhujian", "bureau"):
        units = set(wb.workspace(pid)["person"].get("units") or [])
        for i in wb.workspace(pid)["oversight"]["items"]:
            check(f"{pid}/{i['id']} 详情可打开", ov.detail(i["id"], scope=units) is not None, "")

    # 空台账的单位不是"报错"，是"本单位还没有督办事项"（0 项、列表为空）
    empty = wb.workspace("bureau")["oversight"]
    check("没有事项时列表为空而不是报错", isinstance(empty["items"], list) and empty["count"] == len(empty["items"]), str(empty["count"]))


def test_alerts() -> None:
    print("[2] 督办预警")

    alerts = wb.alerts()
    check("预警条有内容", len(alerts) > 0, "台账为空")
    check("预警条不超过 3 条", len(alerts) <= 3, f"实际 {len(alerts)}")
    for a in alerts:
        check(f"{a['id']} 有风险等级", a.get("risk") in ("逾期", "今日到期", "临期", "签收超时", "停滞"), str(a.get("risk")))
        check(f"{a['id']} 有判定理由", bool(a.get("why")), "")
        check(f"{a['id']} 有责任单位", bool(a.get("assignee")), "")


def test_same_source() -> None:
    """罗盘和问数必须读同一套字典。

    boards() 对外只给格式化好的 value_display（「8.9%」「38 / 45 项」），所以从
    展示串里取第一个数字，与指标接口返回的 value 对齐 —— 对不上就说明卡片藏了
    一份自己的数字。
    """
    print("[3] 罗盘与问数同源")

    for board in wb.boards():
        code = board["code"]
        raw = query_metric(code, None, 7)
        m = re.search(r"-?\d+(?:\.\d+)?", board.get("value_display") or "")
        check(f"{code} 卡片值可解析", m is not None, str(board.get("value_display")))
        if not m:
            continue
        check(
            f"{code} 卡片值 == 指标接口值",
            abs(float(m.group()) - float(raw["value"])) < 1e-9,
            f"卡片 {m.group()} / 接口 {raw['value']}",
        )

    check("KPI 全部在指标字典里", all(c in METRICS for c in wb.KPI_CODES), str(wb.KPI_CODES))


def test_models() -> None:
    print("[4] 模型配置层")

    p = modelcfg.upsert_provider(
        {
            "name": "testprov",
            "base_url": "https://example.invalid/v1",
            "api_key": "sk-unit-test-0001",
            "models": [
                {"id": "m-chat"},
                {"id": "m-embed", "chat": False},
                {"id": "m-off", "enabled": False},
            ],
        }
    )
    check("新建 provider", p.get("name") == "testprov", str(p.get("name")))

    listed = next((x for x in modelcfg.list_providers() if x["id"] == p["id"]), {})
    check("列表默认不返回明文密钥", "api_key" not in listed, str(list(listed.keys())))
    check("列表给出掩码", str(listed.get("api_key_masked", "")).endswith("0001"), listed.get("api_key_masked"))

    refs = [r["ref"] for r in modelcfg.resolved()]
    check("chat=true 进选择器", "testprov/m-chat" in refs, str(refs))
    check("chat=false 不进选择器", "testprov/m-embed" not in refs, str(refs))
    check("enabled=false 不进选择器", "testprov/m-off" not in refs, str(refs))

    modelcfg.set_active("testprov/m-chat")
    check("默认模型可设置", modelcfg.active_ref() == "testprov/m-chat", str(modelcfg.active_ref()))

    conn = modelcfg.resolve("testprov/m-chat")
    check(
        "resolve 返回可调用参数",
        bool(conn) and conn["model"] == "m-chat" and conn["api_key"] == "sk-unit-test-0001",
        str(conn and conn.get("ref")),
    )
    check("显式 ref 不标记回退", bool(conn) and conn["fell_back"] is False, str(conn and conn.get("fell_back")))

    fallback = modelcfg.resolve("ghost/none")
    check(
        "无效 ref 显式标记已回退（不静默）",
        bool(fallback) and fallback["fell_back"] is True,
        str(fallback and fallback.get("ref")),
    )

    modelcfg.delete_provider(p["id"])
    refs_after = [r["ref"] for r in modelcfg.resolved()]
    check("删除后不在选择器", "testprov/m-chat" not in refs_after, str(refs_after))
    check("删除后默认模型不悬空", modelcfg.active_ref() != "testprov/m-chat", str(modelcfg.active_ref()))

    # 只改备注不该把密钥清掉（对应 octop 的 UNSET 哨兵）
    p2 = modelcfg.upsert_provider(
        {"name": "keepkey", "base_url": "https://example.invalid/v1", "api_key": "sk-keep-9999", "models": [{"id": "k1"}]}
    )
    modelcfg.upsert_provider(
        {"id": p2["id"], "name": "keepkey", "base_url": "https://example.invalid/v1", "note": "只改备注", "models": [{"id": "k1"}]}
    )
    kept = next((x for x in modelcfg.list_providers(True) if x["id"] == p2["id"]), {})
    check("改备注不清空密钥", kept.get("api_key") == "sk-keep-9999", str(kept.get("api_key")))
    modelcfg.delete_provider(p2["id"])


def test_chat() -> None:
    print("[5] 会话层")

    t = chat.create()
    check("新建会话", bool(t["id"]), str(t.get("id")))

    chat.append(t["id"], "user", "9月规上工业增加值增速是多少")
    # 发送那一刻就得有标题，不能等答案 —— 侧栏空一行比标题难看更糟
    check(
        "首条用户消息先顶上标题",
        chat.get(t["id"])["title"] == "9月规上工业增加值增速",
        chat.get(t["id"])["title"],
    )
    chat.append(
        t["id"],
        "assistant",
        "2026年9月全市规模以上工业增加值增速为 8.9%",
        meta={
            "intent": "value",
            "metric_names": ["规模以上工业增加值增速"],
            "period_label": "2026年9月",
            "refused": False,
        },
    )
    chat.append(t["id"], "user", "那上个月呢")

    thread = chat.get(t["id"])
    seqs = [m["seq"] for m in thread["messages"]]
    check("seq 从 1 单调递增", seqs == [1, 2, 3], str(seqs))
    check("答完后按「期次 · 指标」起标题", thread["title"] == "9月 · 规上工业增加值增速", thread["title"])

    # 标题派生是纯函数（core/chat.derive_title），单独断言几条边界：
    # 今年的期次省年份、跨年要带年、问口径不改成指标名、套话要清掉、别超长。
    def _tt(q: str, meta: dict | None = None) -> str:
        return chat.derive_title(q, meta)[0]

    _m = {"metric_names": ["规模以上工业增加值增速"], "period_label": "2026年9月"}
    check("今年的期次省掉年份", _tt("x", _m) == "9月 · 规上工业增加值增速", _tt("x", _m))
    check(
        "去年的期次要带年份",
        _tt("x", {"metric_names": ["规模以上工业增加值增速"], "period_label": "2025年9月"})
        == "2025年9月 · 规上工业增加值增速",
        _tt("x", {"metric_names": ["规模以上工业增加值增速"], "period_label": "2025年9月"}),
    )
    check(
        "问口径就不硬塞指标名",
        _tt("规上工业增加值的口径是什么", dict(_m, intent="definition")) == "规上工业增加值的口径",
        _tt("规上工业增加值的口径是什么", dict(_m, intent="definition")),
    )
    check("清掉句首套话和句尾问法", _tt("请帮我看看今年经济形势怎么样") == "今年经济形势", _tt("请帮我看看今年经济形势怎么样"))
    check("标题不超过 24 字", len(_tt("很长" * 40)) == chat.MAX_TITLE, str(len(_tt("很长" * 40))))

    # 升级阶梯：闲聊先起名 → 问到指标后升级 → 用户手改后冻结
    t2 = chat.create()
    chat.append(t2["id"], "user", "你好")
    chat.append(t2["id"], "assistant", "您好，可以问我指标和督办事项。", meta={"intent": "answer"})
    check("闲聊不硬凑指标标题", chat.get(t2["id"])["title"] == "你好", chat.get(t2["id"])["title"])
    chat.append(t2["id"], "user", "9月规上工业增加值增速是多少")
    chat.append(t2["id"], "assistant", "8.9%", meta=dict(_m, intent="value"))
    check("后来查到指标，标题升级", chat.get(t2["id"])["title"] == "9月 · 规上工业增加值增速", chat.get(t2["id"])["title"])
    chat.rename(t2["id"], "我自己起的")
    chat.append(
        t2["id"], "assistant", "8.7%",
        meta={"intent": "value", "metric_names": ["规模以上工业增加值增速"], "period_label": "2026年8月"},
    )
    check("用户改过名字就冻结", chat.get(t2["id"])["title"] == "我自己起的", chat.get(t2["id"])["title"])

    ctx = chat.context(t["id"])
    check("上下文条数一致", len(ctx) == 3, str(len(ctx)))
    check("上下文只有 user/assistant", all(c["role"] in ("user", "assistant") for c in ctx), str(ctx))

    # 出参统计：界面要据此告诉用户「哪几轮已经不在上下文里」。
    # 少这两行，用户唯一能感知到的就是「它怎么把刚才说的忘了」。
    stats: dict = {}
    chat.context(t["id"], out=stats)
    check(
        "上下文统计回传总轮数与使用轮数",
        stats.get("turns_total") == 2 and stats.get("turns_used") == 2 and stats.get("dropped") == 0,
        str(stats),
    )

    # token 估算必须按字符类型分档。同一个系数套中英文，必有一种错得离谱：
    # 按汉字的价算英文会高估两倍多，表现是「本来能带上的轮次被当成超额裁掉」，
    # 而界面只会显示「前 N 轮已裁掉」，看不出是算贵了。等长对比才有意义 ——
    # 比同内容长度，英文本来就该更短。
    zh = chat._est_tokens("规上工业增加值增速")     # 9 个汉字
    en = chat._est_tokens("growthrat")             # 9 个拉丁字符
    check("等长文本里英文估算不到中文一半", en * 2 < zh, f"zh={zh} en={en}")
    check("空文本也至少算 1 token", chat._est_tokens("") == 1, "")

    # framing 必须在场：chat template 给每条消息加的角色标记与分隔符，
    # 不会因为内容短就消失。这里按和 context() 完全相同的口径重算一遍，
    # 防止以后有人改动其中一侧而漏掉另一侧。
    expect = 0
    for m in thread["messages"]:
        if m["role"] == "user":
            text = (m.get("content") or "").strip()
        elif m["role"] == "assistant":
            text = (m.get("content") or "").strip() or chat._summary(m.get("meta"))
        else:
            continue
        expect += chat._est_tokens(text) + chat._MESSAGE_FRAMING_TOKENS
    check(
        "上下文 token 统计含每条消息的 framing 开销",
        stats.get("tokens") == expect,
        f"{stats.get('tokens')} != {expect}",
    )

    # 预算按「模型窗口 × 比例」算，不再写死 600。钉住两件事：
    # 窗口变大预算要跟着变；窗口没填必须落到兜底值而不是 0。
    check("预算随窗口放大", chat.history_budget(65_536) > chat.history_budget(8_192), "")
    check("窗口缺失时回落到兜底预算", chat.history_budget(None) >= 600, str(chat.history_budget(None)))

    # 分段统计：只报「历史用了多少」看不出大头是固定的系统提示。
    seg: dict = {}
    chat.context(t["id"], out=seg, window=8_192, system_text="你是意图解析器")
    check(
        "分段统计带系统段、窗口与合计",
        bool(seg.get("system"))
        and seg.get("window") == 8_192
        and seg.get("total") == seg["system"] + seg["tokens"],
        str(seg),
    )

    # 内网兜底：窗口没填时按 8k 算。这个方向上的错是不对称的 —— 高估会把
    # prompt 撑爆、请求直接被拒；低估只是少带几轮。所以只能宁小勿大。
    check("窗口缺失时按 8k 兜底", chat.model_window(None) == 8_192, str(chat.model_window(None)))

    # 材料和历史抢同一个窗口：材料占掉的额度必须从历史预算里扣，
    # 否则就是「历史算着没超、合起来超了」。
    check(
        "材料占用从历史预算里扣",
        chat.history_budget(8_192, reserved=1_000) == chat.history_budget(8_192) - 1_000,
        str(chat.history_budget(8_192, reserved=1_000)),
    )
    check("无材料时不占额度", chat.clip_materials([], 8_192) == ([], 0), "")

    # 3 万字材料约 1.9 万 token，在 8k 模型上一份就撑爆窗口。旧代码按字符截
    # （合计 3 万字），跟模型是谁完全无关 —— 撑爆后会被当成普通模型故障退回
    # 规则解析，用户只看到答案变糙。
    huge = [{"name": "材料.txt", "text": "政务材料正文" * 2_000, "chars": 12_000, "truncated": False}]
    clipped, cost = chat.clip_materials(huge, 8_192)
    check(
        "材料按窗口裁剪并标记截断",
        cost <= int(8_192 * 0.25)
        and clipped[0]["truncated"] is True
        and len(clipped[0]["text"]) < len(huge[0]["text"]),
        f"cost={cost} chars={len(clipped[0]['text']) if clipped else 0}",
    )

    seg2: dict = {}
    chat.context(t["id"], out=seg2, window=8_192, system_text="意图解析器", reserved=700)
    check(
        "分段统计把材料计入合计",
        seg2.get("reserved") == 700
        and seg2.get("total") == seg2["system"] + seg2["tokens"] + 700,
        str(seg2),
    )

    # 预算压到极小：至少保最近一轮，并把裁掉的轮数如实报出来
    tight: dict = {}
    chat.context(t["id"], token_budget=1, out=tight)
    check(
        "预算不够时只保最近一轮且报出裁掉数",
        tight.get("turns_used") == 1 and tight.get("dropped") == tight.get("turns_total") - 1,
        str(tight),
    )
    # 不传 out 时不能炸（老调用方还在用两参数形式）
    check("不传出参时不报错", isinstance(chat.context(t["id"], token_budget=1), list), "")

    # 回灌策略：原文，含数值（对齐 octop）。
    # 这条断言以前是反过来的 ——「摘要不能带数字」。改成原文之后，它要守的是
    # 「回灌的和用户看到的是同一句话」：一旦有人又换回模板摘要，指代解析就退回
    # 到「我取值了」这种没有信息量的句子，而界面上看不出任何异常。
    assistant_ctx = ctx[1]["content"]
    check(
        "历史回灌的是上一轮原文",
        assistant_ctx == "2026年9月全市规模以上工业增加值增速为 8.9%",
        assistant_ctx,
    )
    check("回灌原文保留数值", "8.9" in assistant_ctx, assistant_ctx)

    # 兜底路径仍在：没有正文的消息才走模板摘要，且模板本身不带数值。
    fallback = chat._summary({"intent": "value", "metric_names": ["规模以上工业增加值增速"]})
    check(
        "无正文时退回模板摘要且不含数值",
        not re.search(r"\d+\.\d+|\d+\s*%", fallback) and "具体数值见界面" in fallback,
        fallback,
    )

    check("清理不匹配前缀返回 0", chat.clear_model_refs(prefix="nonexistent/") == 0, "")
    check("删除会话", chat.delete(t["id"]) is True, "")
    check("删除后取不到", chat.get(t["id"]) is None, "")

    # known_metrics 现在是「本会话 + 本身份历史会话」双来源：跨会话档案要能
    # 接住「昨天那个工业增速」。只传 thread_id 仍只回本会话（旧行为不变）；
    # 传 owner 后能扫到别的会话，且 owner 不同互不串味。
    ta = chat.create(owner="mayor")
    chat.append(ta["id"], "assistant", "x", meta={"metric_names": ["规上工业增加值增速"]})
    tb = chat.create(owner="mayor")
    chat.append(tb["id"], "assistant", "x", meta={"metric_names": ["固定资产投资增速"]})
    tc = chat.create(owner="deputy")
    chat.append(tc["id"], "assistant", "x", meta={"metric_names": ["社会消费品零售总额增速"]})

    check(
        "本会话指标 + 身份历史会话指标合并去重",
        chat.known_metrics(tb["id"], owner="mayor") == ["固定资产投资增速", "规上工业增加值增速"],
        str(chat.known_metrics(tb["id"], owner="mayor")),
    )
    check(
        "owner 过滤防串味（副市长看不到市长的指标）",
        "社会消费品零售总额增速" not in chat.known_metrics(tb["id"], owner="mayor"),
        str(chat.known_metrics(tb["id"], owner="mayor")),
    )
    check(
        "只传 thread_id 仍只回本会话",
        chat.known_metrics(ta["id"]) == ["规上工业增加值增速"],
        str(chat.known_metrics(ta["id"])),
    )

    chat.delete(ta["id"])
    chat.delete(tb["id"])
    chat.delete(tc["id"])


def test_external_digest() -> None:
    """外部数据对照的回灌：让「哪期差最多」这类追问有落点。

    B 档边界把外部数字挡在 headline/facts 外，历史里就只剩「一张表对过」的
    残影。不补这段摘要，追问会掉进拒答，而用户只觉得文件白传了。
    """
    print("[5c] 外部数据对照回灌")

    ext = {
        "ok": True,
        "files": ["月报2026-08.xlsx"],
        "metrics": [
            {
                "code": "M_X",
                "name": "12345 办结率",
                "unit": "%",
                "rows": [
                    {"period": "2026-07", "label": "2026-07", "external": "98.3",
                     "internal": "97.4", "diff": 0.9, "state": "diff"},
                    {"period": "2026-08", "label": "2026-08", "external": "98.6",
                     "internal": "98.6", "diff": 0.0, "state": "same"},
                ],
            }
        ],
    }
    t = chat.create()
    chat.append(t["id"], "user", "把这份月报和系统对一下")
    chat.append(t["id"], "assistant", "对照结果见下方。", meta={"external": ext})
    chat.append(t["id"], "user", "哪期差最多")

    said = chat.context(t["id"])[1]["content"]
    check(
        "对照结论回灌进上一条回答",
        "外部数据对照" in said and "月报2026-08.xlsx" in said,
        said[:120],
    )
    check(
        "回灌带差异期与两侧数值",
        all(k in said for k in ("2026-07", "97.4", "98.3")),
        said[:200],
    )
    # 回灌是「追加」而不是「替换」：原文回灌那条边界不能因为补摘要就破了，
    # 否则界面上看到的和模型看到的是两句不同的话。
    check("回灌不覆盖原回答", said.startswith("对照结果见下方。"), said[:40])

    # 只认最后一条带对照的回答。前面那轮的对照已被后面的问题顶掉，再往回灌
    # 就是拿过期的表污染 prompt，还会挤掉真正有用的历史。
    chat.append(t["id"], "assistant", "2026-08 办结率 98.6%", meta={"metric_names": ["12345 办结率"]})
    chat.append(t["id"], "user", "那上个月呢")
    later = chat.context(t["id"])
    check(
        "新一轮没有对照就不再回灌旧表",
        all("外部数据对照" not in m["content"] for m in later),
        "",
    )

    # 没对上也要说清「没对上」，否则模型会把「没有对照」说成「没有这张表」
    miss = chat.external_digest(
        {"ok": False, "files": ["a.csv"], "metrics": [], "notes": ["表头里认不出的列：x"]}
    )
    check(
        "没对上时也如实回灌",
        "没有能和指标库" in miss and "表头里认不出" in miss,
        miss,
    )
    check("空 meta 不产生摘要", chat.external_digest(None) == "" and chat.external_digest({}) == "", "")
    check("摘要不超过预算量级", len(chat.external_digest(ext)) < 600, str(len(chat.external_digest(ext))))

    # 追问点名某一期时，把那一期补进来 —— 一致的那几期原本不在摘要里，
    # 「表里 8 月写的是多少」以前只能答「没有材料」。
    asked = chat.external_digest(ext, "表里 2026-08 办结率写的是多少")
    check(
        "追问点名期次时补上那一期（含一致的）",
        "问到的这一期" in asked and "2026-08" in asked and "98.6" in asked,
        asked,
    )
    # 不问期次就不加这一段：把最近几期铺开是一千多 token，摘要的意义就没了
    check("不问期次不展开那一期", "问到的这一期" not in chat.external_digest(ext, "哪期差最多"), "")
    # 「3 个月」是时长，不是三月 —— 误判成期次会凭空多带一期不相干的数
    check("「3 个月」不当作期次", "问到的这一期" not in chat.external_digest(ext, "3 个月前的数"), "")
    # 期次不在对照范围内要如实说，不能静默，更不能拿相邻那期顶上
    out_of = chat.external_digest(ext, "2026年5月呢")
    check(
        "期次不在对照范围内时如实说明",
        "没有这一期" in out_of and "2026-07" in out_of,
        out_of,
    )

    # 追问句必须真的从会话里取到：摘要挂在带对照的那条回答上，问句在它之后。
    # 这一环断了，上面几条纯函数测试照样全绿，而线上一个字都不会变。
    t2 = chat.create()
    chat.append(t2["id"], "user", "对一下这份月报")
    chat.append(t2["id"], "assistant", "对照结果见下方。", meta={"external": ext})
    chat.append(t2["id"], "user", "表里 2026-08 是多少")
    got = chat.context(t2["id"])[1]["content"]
    check(
        "context 把追问句递给摘要",
        "问到的这一期" in got and "98.6" in got,
        got[-160:],
    )
    chat.delete(t2["id"])

    chat.delete(t["id"])


def test_memory() -> None:
    """跨会话记忆：只记「关注了什么」，不记数值。

    记忆层是可选的（octop-memory 没装就静默降级），所以这里先探明是否可用，
    可用才跑断言；不可用时也要确认「无记忆不抛异常」这一条兜得住。
    """
    print("[5b] 跨会话记忆")

    import memory as mem_mod

    # 没装库时，record/background 都不该抛异常，且 background 返回空。
    if not mem_mod._HAVE_MEMORY:
        check("无记忆库时不抛异常", mem_mod.background("x") == [], "")
        mem_mod.record("t", "x", {"metric_codes": [], "metric_names": []})
        check("无记忆库时 record 静默", True, "")
        return

    def rec(thread, codes, names, q):
        mem_mod.record(thread, q, {"metric_codes": codes, "metric_names": names})

    # 工业问 3 次、GDP 2 次、环保 1 次，维度区县 2 次
    rec("t1", ["GY_VA_GROWTH"], ["规模以上工业增加值增速"], "工业增加值增速多少")
    rec("t2", ["GY_VA_GROWTH"], ["规模以上工业增加值增速"], "规上工业再问一次")
    rec("t3", ["GY_VA_GROWTH"], ["规模以上工业增加值增速"], "工业增速按镇街看")
    rec("t4", ["GDP_TOTAL"], ["地区生产总值"], "GDP 多少")
    rec("t5", ["GDP_TOTAL"], ["地区生产总值"], "地区生产总值再问")
    rec("t6", ["AQI_GOOD_DAYS"], ["空气质量优良天数比例"], "空气优良天数")

    bg = mem_mod.background("随便问点啥", limit=5)
    check("有记忆时能召回", len(bg) == 1 and bg[0]["role"] == "system", str(bg))
    text = bg[0]["content"] if bg else ""

    # 频次优先：工业（3 次）应排在 GDP（2 次）之前
    check("关注指标按频次排序", text.find("规模以上工业增加值增速") < text.find("地区生产总值"), text[:120])
    # 维度归位（「区县」是「板块」的同义词，溧阳是县级市，下辖镇和街道）
    check("维度被记住", "镇街" in text, text[:120])
    # 主题归位：工业→宏观经济、环保→生态环境、GDP→宏观经济
    check("主题被记住", "宏观经济" in text and "生态环境" in text, text[:120])

    # 安全边界：跨会话背景跟 chat.context 同一条线，绝不能带数值
    check("记忆背景不含数值", not re.search(r"\d+", text), text[:120])
    check("记忆背景不含百分比", "%" not in text, text[:120])

    # 问一个无关的宽泛问题，也能给背景（不因问句措辞漂移）
    bg2 = mem_mod.background("你好", limit=5)
    check("宽泛问句也召回背景", bool(bg2), "")

    # 口径偏好：只在用户明说「以后都这样」时记，且带数字的一律不记
    check("明说的口径偏好被识别",
          mem_mod._prefs_for_question("以后都按投资额加权看镇街") != [], "")
    check("一次性的话不当偏好",
          mem_mod._prefs_for_question("9 月工业增速按镇街看") == [], "")
    check("带数字的偏好不落库",
          mem_mod._prefs_for_question("以后都看 1-9 月累计") == [], "")
    check("太长的句子不当偏好",
          mem_mod._prefs_for_question("以后都按这个口径算" + "很长的说明" * 15) == [], "")

    rec("t7", [], [], "记住：镇街分解一律按投资额加权")
    bg3 = mem_mod.background("镇街怎么样")
    t3 = bg3[0]["content"] if bg3 else ""
    check("口径偏好被召回", "按投资额加权" in t3, t3[:120])
    check("偏好排在指标前面", t3.find("按投资额加权") < t3.find("关注指标"), t3[:120])
    check("偏好背景仍不含数值", not re.search(r"\d+", t3), t3[:120])


def test_experts() -> None:
    """专家团：能判断、能给动作，数值必须可溯源。

    这里重点验「数字闸」—— 它是专家团唯一能伤到数值可信度的地方，
    所以规则必须是纯函数、可单独断言，而不是藏在提示词里靠模型自觉。
    闸的规则：清单里的数放行；清单外要算，就得把算式写出来，等式还得成立。
    """
    print("[8] 可召唤的专家团")

    import experts as ex

    roster = ex.all_experts()
    # 不写死 ==3：名单是可扩的。这里验「至少三位、且每条都完整」，
    # 扩名单不会误红，删到不足三位会红。
    check("专家名单至少三位", len(roster) >= 3, str([e["id"] for e in roster]))
    check("每位都有头像与关注面", all(e.get("avatar") and e.get("focus") for e in roster), str(roster)[:90])
    check("未知专家被忽略", ex.interpret({"question": "x", "metric_names": []}, ["ghost"]) == [], "居然产生了数据")

    # 名单落盘的护栏：提交了东西却一条都规范化不出来（元素不是对象 / 都没 id），
    # 这时候写下去不是「保存」而是「清空」—— 现有每位参谋都会被移进 _removed/。
    # 必须抛，不能静默把配置丢掉。
    roster_ids = [e["id"] for e in roster]
    try:
        ex.save_experts(["economy"])  # type: ignore[list-item]
        refused = False
    except ValueError:
        refused = True
    check("参谋名单结构不对时拒绝落盘", refused, "")
    check(
        "拒绝之后名单没被动过",
        [e["id"] for e in ex.all_experts()] == roster_ids,
        str([e["id"] for e in ex.all_experts()]),
    )

    # 数字闸：数值可以过模型，但每个数都要能追到来源（core/numgate.py）
    payload = {
        "question": "7月份的GDP是多少",
        "facts": [{"label": "2026年1-7月", "value": "1024.8 亿元"}],
        "numbers": [
            {"label": "2026年1-7月", "value": "1024.8 亿元"},
            {"label": "2026年1-6月累计", "value": "882.6 亿元"},
        ],
        "period_label": "2026年1-7月",
    }
    check("清单里的数放行", numgate.audit("累计 1024.8 亿元", payload)["ok"] is True, "")
    check("清单外的数判违规", numgate.audit("增速上升 2 个百分点", payload)["ok"] is False, "")
    check("纯定性文字放行", numgate.audit("增速偏高，投资偏弱", payload)["ok"] is True, "")
    # 法规原文写「二十日内」，模型照着说「20 日内」不该被判编造。默认关着：
    # 台账、纪要里的中文数字多是「第一项」这类序数，折算成数值只会把白名单放松。
    check("中文数字默认不折算（序数不进白名单）",
          numgate.numbers_in("第一项、一站式、共十五") == set(), "")
    check("法规原文的中文数字按量词折算",
          numgate.numbers_in("自受理之日起二十日内作出决定", with_chinese=True) == {20.0}, "")
    check("中文数字折算认得出四十五与十五",
          numgate.numbers_in("四十五日内不能办结的，可以延长十五日", with_chinese=True) == {45.0, 15.0}, "")
    check(
        "算式成立则放行推算值",
        numgate.audit("1024.8 - 882.6 = 142.2 亿元", payload)["ok"] is True,
        "",
    )
    check(
        "算式不成立则整段判坏",
        numgate.audit("1024.8 - 882.6 = 140 亿元", payload)["ok"] is False,
        "",
    )
    check(
        "指标名里的 12345 不误判",
        numgate.audit("12345 热线办理质量偏弱", payload, extra_literals=["12345 群众诉求按期办结率"])["ok"]
        is True,
        "",
    )
    # 模型写算式常用排版减号 U+2212（「1,024.8 − 882.6 = 142.2」）。只认 ASCII 减号
    # 会把正确算式判成编造，然后那句话被 `_salvage` 整句剔除 —— 用户看到的是
    # 「口径说了半天、数没了」。破折号 `—` 不能收进来：期次区间就写「1—7月」。
    check(
        "排版减号的算式也认",
        numgate.audit("1,024.8 − 882.6 = 142.2 亿元", payload)["ok"] is True,
        str(numgate.audit("1,024.8 − 882.6 = 142.2 亿元", payload)["bad"]),
    )
    check(
        "破折号不当算式",
        numgate.audit("1—7月累计 1024.8 亿元", payload)["computed"] == [],
        str(numgate.audit("1—7月累计 1024.8 亿元", payload)["computed"]),
    )

    # 首句报数：数对了、出处也齐，但第一句在讲口径，用户要的数埋在第三句。
    # 这不是数值问题，是顺序问题 —— 由 numgate.leads_with_value 判，agent 让它重说。
    buried = (
        "GDP 按累计口径公布，没有 7 月单月值。2026 年 1—7 月累计 1,024.8 亿元。"
        "要 7 月单月：1,024.8 − 882.6 = 142.2 亿元。"
    )
    led = "7 月单月约 142.2 亿元（1,024.8 − 882.6 = 142.2 亿元）。GDP 没有官方单月值。"
    check("首句在讲口径判为埋在后面", numgate.leads_with_value(buried, payload) is False, "")
    check("首句给数判为合格", numgate.leads_with_value(led, payload) is True, "")
    check(
        "期次里的月数不算报数",
        numgate.leads_with_value("这个指标按累计口径公布，没有 7 月单月值。", payload) is None,
        "",
    )

    # 未来时限：建议里最该留下的就是「什么时候之前办完」。以前只认
    # 「X月X日前 / X月底前」，写成「2026年11月上旬前」会把 2026 剩成裸数字，
    # 整条建议跟着被丢 —— 建议越多越容易被自己的闸罚。
    for t in ("2026年11月上旬前报一次", "11月中旬前完成", "2026年11月前完成", "2026年12月31日前完成"):
        check(f"未来时限放行：{t}", numgate.audit(t, {"facts": []})["ok"], "")
    check("已发生的年月仍要溯源", numgate.audit("2026年11月完成", {"facts": []})["ok"] is False, "")

    # 出处里的期次常被模型抄成带空格的样子（《统计月报》2026 年 9 月）。期次归一
    # 只抹了「数字+空格+单位」，抹完还剩「2026年 9月」，匹配不上「2026年9月」的
    # 变体，于是短的「9月」先被抹掉、剩下裸的 2026 —— 模型照实交代来源却被判编数，
    # 每轮白烧一次重答（还会连带重复调一次 query_metric）。
    _p = {"facts": [{"label": "2026年9月增速", "value": "8.9%"}]}
    _t = "出处：《本市统计月报》2026 年 9 月。增速 8.9%。"
    check("带空格的期次照样认得出", numgate.audit(_t, _p)["ok"], str(numgate.audit(_t, _p)["bad"]))
    check(
        "出处里的年份单独出现也放行",
        numgate.audit("2026 年度目标已超额完成", _p)["ok"],
        str(numgate.audit("2026 年度目标已超额完成", _p)["bad"]),
    )
    check(
        "库里没有的年份仍要溯源",
        numgate.audit("2023 年增速 8.9%", _p)["ok"] is False,
        "",
    )

    # 逐句剔除：建议句通常不含数，不该跟着违规句一起丢
    part = numgate.salvage(
        "增速比目标高 2 个百分点。建议请统计局本月内按行业拆分数据。",
        {"facts": []},
        min_chars=10,
    )
    check("逐句剔除保留动作句", bool(part) and "建议" in part[0] and len(part[1]) == 1, str(part)[:80])
    check(
        "整段都违规时救不回来",
        numgate.salvage("增速高 2 个百分点。压力 3.4。", {"facts": []}, min_chars=10) is None,
        "",
    )
    check(
        "单句不拆分（半句话不能当结论）",
        numgate.salvage("增速高 2 个百分点。", {"facts": []}, min_chars=10) is None,
        "",
    )


    # ---- 记录类问题：参谋的底稿里要有「本轮查到的记录」 ----
    #
    # 参谋原来的底稿只有指标名、方向信号、本域知识库。问民情焦点、督办台账这类
    # 没有指标的问题时这三样全空，六位参谋一律回「本轮没有可用数值，无法判断」——
    # 链五前三句实测就是这样：正文对，卡上像系统答不上来。
    import agent as agent_rec  # noqa: PLC0415 只在断言里用

    focus_part = {
        "kind": "focus",
        "items": [
            {
                "id": "F1",
                "title": "城区初中学区归属咨询",
                "meta": "受理 128 件、环比 ↑42%",
                "state": "集中答复",
                "people": 96,
                "tickets": [["TZ20261116032", "学区咨询", "办理中"]],
            }
        ],
    }
    focus_digest = agent_rec._records_digest([focus_part])
    check(
        "焦点记录能进参谋底稿",
        "F1" in focus_digest and "128" in focus_digest and "TZ20261116032" in focus_digest,
        focus_digest[:90],
    )
    check(
        "记录里的数按系统数据放行",
        numgate.numbers_in(focus_digest) >= {128.0, 42.0, 96.0},
        str(sorted(numgate.numbers_in(focus_digest))),
    )
    meet_digest = agent_rec._records_digest(
        [
            {
                "kind": "meeting",
                "payload": {
                    "meet_draft": {
                        "title": "民情焦点研判会",
                        "held_at": "2026-11-29 09:00",
                        "attendees": ["市教育局", "市住建局"],
                        "topics": ["学区归属"],
                    }
                },
            }
        ]
    )
    check("会议草稿能进参谋底稿", "民情焦点研判会" in meet_digest and "市教育局" in meet_digest, meet_digest[:90])
    check("没有记录就不写空段", agent_rec._records_digest([{"kind": "metric", "payload": {}}]) == "", "")

    # 同一句「受理 128 件」：带记录时放行，不带记录时仍判编造。放行的是记录里的数，
    # 不是「参谋可以随便报数」。
    old_chat_rec = ex.llmclient.chat_text
    old_avail_rec = ex.llmclient.available
    ex.llmclient.available = lambda: True
    ex.llmclient.chat_text = lambda *a, **k: {
        "text": "学区咨询受理 128 件，建议本周内立项督办。",
        "model": "stub",
    }
    try:
        with_rec = ex.interpret(
            {"question": "最近民情焦点有哪些", "metric_names": []},
            ["society"],
            records=focus_digest,
        )[0]
        without_rec = ex.interpret(
            {"question": "最近民情焦点有哪些", "metric_names": []}, ["society"]
        )[0]
    finally:
        ex.llmclient.chat_text = old_chat_rec
        ex.llmclient.available = old_avail_rec
    check(
        "带记录时参谋能引用记录里的数",
        with_rec["ok"] is True and "128" in with_rec["text"],
        str(with_rec)[:90],
    )
    check(
        "不带记录时同一个数仍判编造",
        without_rec["ok"] is False and "128" in (without_rec.get("why") or ""),
        str(without_rec)[:90],
    )

    # compare 型回答的数值落在 compare_rows、facts 是空列表。只读 facts 的话，
    # 多指标一问里专家看不到任何方向，只会回「信息不足」—— 召唤了等于没召唤。
    cmp_sig = ex._signals(
        {
            "metric_names": ["规模以上工业增加值增速", "空气质量优良天数比例"],
            "facts": [],
            "compare_rows": [
                {"name": "规模以上工业增加值增速", "yoy": 2.2},
                {"name": "空气质量优良天数比例", "yoy": -0.7},
            ],
        }
    )
    check("compare 型也能拿到方向信号", len(cmp_sig) == 2, str(cmp_sig))
    # 防回退：信号必须按行归属。统一用 metric_names[0] 套的话，会把空气质量的方向
    # 安到工业增速头上 —— 错位的方向比没有方向更危险。
    check("compare 型信号按指标逐行归属", "空气质量" in cmp_sig[1] and "下降" in cmp_sig[1], str(cmp_sig))
    # value 型仍走 facts 分支，两条路径不能互相挤掉
    val_sig = ex._signals(
        {"metric_names": ["规模以上工业增加值增速"], "facts": [{"label": "环比", "raw": 1.7}, {"label": "同比", "raw": -0.2}]}
    )
    check("value 型仍从 facts 取信号", len(val_sig) == 2 and "上升" in val_sig[0] and "下降" in val_sig[1], str(val_sig))

    # 数字闸要端到端验：模型真吐了数字，那一段必须被整段丢掉，而不是「修正」后放行
    old_chat = ex.llmclient.chat_text
    old_avail = ex.llmclient.available
    ex.llmclient.available = lambda: True
    ex.llmclient.chat_text = lambda *a, **k: {"text": "增速上升 2 个百分点，压力仍在", "model": "stub"}
    try:
        dirty = ex.interpret({"question": "x", "metric_names": ["规模以上工业增加值增速"], "facts": []}, ["economy"])[0]
    finally:
        ex.llmclient.chat_text = old_chat
        ex.llmclient.available = old_avail
    check("模型回了数字则整段丢弃", dirty["ok"] is False and not dirty["text"], str(dirty)[:90])
    check("丢弃时写明原因", "数字" in (dirty["why"] or ""), str(dirty.get("why")))

    # 整段违规时先逐句救一次：动作句通常不含数，不该跟着一起丢
    old_chat_s = ex.llmclient.chat_text
    old_avail_s = ex.llmclient.available
    ex.llmclient.available = lambda: True
    ex.llmclient.chat_text = lambda *a, **k: {
        "text": "增速比目标高 2 个百分点，压力仍在。建议请统计局本月内按行业拆分数据。",
        "model": "stub",
    }
    try:
        saved_view = ex.interpret(
            {"question": "x", "metric_names": ["规模以上工业增加值增速"], "facts": []},
            ["economy"],
        )[0]
    finally:
        ex.llmclient.chat_text = old_chat_s
        ex.llmclient.available = old_avail_s
    check("整段违规时逐句救回动作句", saved_view["ok"] is True and "建议" in saved_view["text"], str(saved_view)[:100])
    check("救回时注明删了几句", "删去" in (saved_view.get("note") or ""), str(saved_view.get("note")))

    # ---- 参谋的知识域：读得到自己那几块，读不到别人的 ----
    #
    # 这段的由来：参谋团原本根本不读知识库（experts.py 没有 import knowledge），
    # 只在指标问数之后补一句「怎么看」。而知识库那条路径返回时 metric_names 和
    # 方向信号都是空的 —— 参谋手上只剩一句问话，仍然硬说三句。
    # 现在每位参谋按 domain 读自己域内的记录，这里卡的是「域有没有真的分开」。
    import ask as ask_mod
    import knowledge as kb_mod
    import mockdata as md_mod
    import people as people_mod

    mayor = people_mod.meta("mayor")
    for e in roster:
        if e["id"] == "chief":
            # 总参谋统筹不绑域：依据由分管参谋各自提供，给他绑一份大杂烩
            # 反而违背「一个指标只归一位参谋」。对他是「必须没有」而不是「必须有」。
            check("总参谋不绑域", not e.get("domain"), str(e.get("domain"))[:40])
            continue
        dom = e.get("domain") or {}
        check(f"{e['id']} 有知识域", bool(dom.get("codes") or dom.get("units")), str(dom)[:60])
        bad = [c for c in (dom.get("codes") or []) if c not in md_mod.METRICS]
        check(f"{e['id']} 的指标代码都存在", not bad, str(bad))

    # 一个指标只能属于一位参谋。两边都认的话，同一份口径被两个域各引一半，
    # 又回到「同一场会两个说法」—— 那正是当初把专家挡在取数之外的原因。
    seen: dict[str, str] = {}
    dup = []
    for e in roster:
        for c in (e.get("domain") or {}).get("codes") or []:
            if c in seen:
                dup.append(f"{c}:{seen[c]}/{e['id']}")
            seen[c] = e["id"]
    check("指标不跨域重复归属", not dup, str(dup))

    idx_all = kb_mod.index(mayor)
    by_id = {e["id"]: e for e in roster}

    # ---- 政策库绑定 ----
    # 参谋读的不止系统记录：域里挂了分类库，就该去那个库里查原文。分类库按
    # 参谋域建（core/domain_router），**每位分管参谋只绑自己的域库** —— 绑成
    # 别人的库，他会拿另一域的政策原文当依据，界面上还看不出错。
    # 下面 _expert_refs 那组卡「真的查了」。
    want_bases = {
        "economy": "经济运行", "investment": "招商引资", "project": "重大项目",
        "society": "社会治理", "livelihood": "民生保障", "eco": "生态环境",
    }
    for eid, want in want_bases.items():
        got = ((by_id[eid].get("domain") or {}).get("bases") or [])
        check(f"{eid} 只绑本域库", got == [want], str(got))
    # 域里只有 bases（没 codes/units）表示「只读政策原文」，不是「读全域」。
    # 早先空 codes+units 会落到「不限」，只挂库的参谋会悄悄读全台账，看不出来。
    check(
        "只挂库的域不读系统记录",
        not kb_mod.in_domain(idx_all[0], {"bases": ["x"]}),
        str(idx_all[0].get("kind")),
    )
    # 总参谋不绑域 = 不限，不是「什么都读不到」。这条以前只断言「没有 domain」，
    # 没卡住实际行为；现在把它写明：全域每条都算落在他的范围里。
    check(
        "总参谋不绑域即读全域",
        bool(idx_all) and all(kb_mod.in_domain(r, None) for r in idx_all),
        str(len(idx_all)),
    )
    # 已排期、没有纪要的会：条目保留，但正文要有占位说明，不能是空串
    check("空正文会议给占位说明", kb_mod._meeting_body({"text": ""}) == kb_mod._NO_MINUTES, "")
    check("有纪要的会议不改正文", kb_mod._meeting_body({"text": "会议原文"}) == "会议原文", "")

    # 不属于关注面的参谋不发言。实测三位一起叫上、问工业加空气质量时，
    # 民生参谋会逐字复述经济与生态的观点 —— 同一段话印三遍，
    # 而市长会以为真有三个人在会诊。方向信号是全组共享的，这是它能复述的原因，
    # 也是它不该复述的原因。
    check(
        "越界指标不硬评（民生参谋 vs 工业+空气）",
        ex._out_of_scope(by_id["livelihood"], ["GY_VA_GROWTH", "AQI_GOOD_DAYS"]),
        "",
    )
    check(
        "相关指标照常发言（生态参谋 vs 空气）",
        not ex._out_of_scope(by_id["eco"], ["GY_VA_GROWTH", "AQI_GOOD_DAYS"]),
        "",
    )
    check("没有指标代码时不判相关性", not ex._out_of_scope(by_id["eco"], []), "")

    steps2: list[dict] = []
    v_skip = ex.interpret(
        {
            "question": "工业加空气",
            "metric_names": ["规模以上工业增加值增速", "空气质量优良天数比例"],
            "metric_codes": ["GY_VA_GROWTH", "AQI_GOOD_DAYS"],
            "facts": [],
        },
        ["livelihood"],
        on_step=lambda name, data: steps2.append(data),
    )[0]
    check("越界参谋被标记跳过", v_skip.get("skipped") is True, str(v_skip)[:90])
    check("跳过的参谋仍报 end", [s["phase"] for s in steps2] == ["start", "end"], str(steps2))
    check("跳过时写明原因", "不是" in (v_skip.get("why") or ""), str(v_skip.get("why")))
    eco_metrics = {
        x["id"] for x in idx_all if x["kind"] == "metric" and kb_mod.in_domain(x, by_id["eco"]["domain"])
    }
    check("生态域只含空气质量指标", eco_metrics == {"AQI_GOOD_DAYS"}, str(eco_metrics))
    liv_units = {x.get("unit") for x in idx_all if x["kind"] != "metric" and kb_mod.in_domain(x, by_id["livelihood"]["domain"])}
    check("民生域读不到生态环境局的事项", "市生态环境局" not in liv_units, str(liv_units)[:80])

    # ---- 台账覆盖：每条督办事项都得有人认领 ----
    #
    # 这段的由来：15 条督办事项里原来有 11 条，六位分管参谋一位都读不到 ——
    # 民生实事的责任单位是民政/卫健/教育/人社/工信/商务/公安/团市委，这些单位
    # 一个都不在任何域的 units 里，于是只有总参谋看得到。表现是正文答得出
    # 「完成 40 项」，参谋却说不出「哪几项卡在签收」：它手上一条台账都没有。
    # 补单位之后这里必须是 0。只要还漏一条，就是配置的问题，不是模型没说好。
    spans = [e for e in roster if e["id"] != "chief"]
    ov_rows = [r for r in idx_all if r["kind"] == "oversight"]
    orphan = [r["id"] for r in ov_rows if not any(kb_mod.in_domain(r, e.get("domain")) for e in spans)]
    check("督办事项没有无人认领的", not orphan, f"{len(orphan)}/{len(ov_rows)} {orphan}")

    liv_ids = {r["id"] for r in ov_rows if kb_mod.in_domain(r, by_id["livelihood"]["domain"])}
    # 颐养、护育、教育、医疗、就业各挑一条：新补的五个单位每个都要真能命中，
    # 只验总数的话，漏配一个单位仍可能凑够条数。
    check(
        "民生参谋读得到颐养护育教育医疗就业",
        {"DB2026-0027", "DB2026-0033", "DB2026-0035", "DB2026-0018", "DB2026-0030", "DB2026-0031"} <= liv_ids,
        str(sorted(liv_ids)),
    )
    eco_ids = {r["id"] for r in ov_rows if kb_mod.in_domain(r, by_id["economy"]["domain"])}
    # 夹具里没有工信、商务主办的事项，用新增就业那条验：它的协办里正是这两家。
    # 单靠这一条还不够 —— 有人把 units 里两个单位删了，只要 0031 还过，测试照样绿。
    # 所以再直接卡一次配置。
    check("经济参谋读得到协办到工业商贸口的事项", "DB2026-0031" in eco_ids, str(sorted(eco_ids)))
    eco_units = set((by_id["economy"].get("domain") or {}).get("units") or ())
    check("经济域挂着工业与商贸口", {"市工信局", "市商务局"} <= eco_units, str(sorted(eco_units)))
    check(
        "社会治理参谋读得到事故处理中心",
        "DB2026-0029" in {r["id"] for r in ov_rows if kb_mod.in_domain(r, by_id["society"]["domain"])},
        "",
    )
    # 协办会让同一条事项落进几个域（新增就业：人社局主办，发改委、工信局、商务局
    # 协办，于是民生、项目、经济三位都看得到）。这是设计允许的 —— 会议参会方同理
    # —— 但得知道有几条，太多就说明该改成「主办优先、协办兜底」了。
    multi = {
        r["id"]: [e["id"] for e in spans if kb_mod.in_domain(r, e.get("domain"))]
        for r in ov_rows
    }
    wide = {k: v for k, v in multi.items() if len(v) > 1}
    check("跨域同看的事项不超过 3 条", len(wide) <= 3, str(wide))

    # 简称/全称的归一。台账写「市发改委」、指标字典写「市发展和改革委员会」，
    # 不归一的话经济参谋的督办条目是 0 条，而界面只会显示「本域内无记录」。
    check("简称能归到全称（发改委）", kb_mod._unit_related("市发改委", {"市发展和改革委员会"}), "")
    check("简称能归到全称（市场监管局）", kb_mod._unit_related("市市场监管局", {"市市场监督管理局"}), "")
    # 但「统计局」不能把「国家统计局本市调查队」带进来 —— 那样民生参谋管的
    # 失业率事项会跑进经济参谋的材料里，而错位的归类比没有更糟
    check("相近的单位不串域", not kb_mod._unit_related("国家统计局本市调查队", {"市统计局"}), "")
    check(
        "带括号的单位名仍能对上",
        kb_mod._unit_related("市政务服务和数据管理局", {"市政务服务和数据管理局（12345 热线中心）"}),
        "",
    )

    # 域内检索：问句和域无关时返回空，而不是拿别的域凑数
    refs = ask_mod._expert_refs(
        "规上工业增加值增速",
        {"metric_names": ["规模以上工业增加值增速"]},
        "mayor",
        ["economy", "eco"],
    )
    check("域内检索：经济域有记录", bool(refs.get("economy")), str(refs.get("economy"))[:60])
    check("域内检索：无关的域返回空", refs.get("eco") == [], str(refs.get("eco"))[:60])
    check(
        "域内检索不越界（生态域看不到工业指标）",
        not [r for r in (refs.get("eco") or []) if r.get("kind") == "metric"],
        str(refs.get("eco"))[:60],
    )

    # ---- 挂了库，就得真的去库里查 ----
    # 建一个和 expert.md 里同名的库（生态环境）、传一篇文档，生态参谋的
    # 依据里必须出现这一篇；招商参谋绑的是另一个库，必须一条都没有。
    # 只用库名不用库 id：库 id 换个数据目录就废了，专家卡里存的是名字。
    tbase = rag_mod.create_base("生态环境", "参谋域测试，跑完即删")
    try:
        rag_mod.upload_document(
            tbase["id"],
            "入河排污口整治指引.md",
            "# 入河排污口\n\n排查整治要建立问题台账、逐项销号，2027 年底前完成。".encode("utf-8"),
        )
        check("库名能解析成库 id", rag_mod.resolve_bases(["生态环境"]) == [tbase["id"]], "")
        check("解析不到的库直接跳过", rag_mod.resolve_bases(["没有这个库"]) == [], "")
        refs2 = ask_mod._expert_refs(
            "入河排污口排查整治进展",
            {"metric_names": ["空气质量优良天数比例"]},
            "mayor",
            ["eco", "investment"],
        )
        eco_docs = [r for r in (refs2.get("eco") or []) if r.get("kind") == "doc"]
        check("生态参谋读得到挂上的政策库", bool(eco_docs), str([r.get("kind") for r in refs2.get("eco") or []])[:80])
        check(
            "政策原文带库与文档出处",
            bool(eco_docs) and all((r.get("ref") or {}).get("kb_id") and (r.get("ref") or {}).get("id") for r in eco_docs),
            str(eco_docs)[:80],
        )
        check(
            "别的域的参谋读不到这一篇",
            all(r.get("kind") != "doc" for r in (refs2.get("investment") or [])),
            str(refs2.get("investment"))[:80],
        )
        block = ex._refs_block(refs2.get("eco"))
        check("prompt 里政策原文单独一段", "可参考的政策原文" in block, block[:60])
        check("没有记录时仍明说本域无记录", "本域内没有相关记录" in ex._refs_block([]), "")
    finally:
        rag_mod.delete_base(tbase["id"])
    check("库删掉后解析不到（不拿别的库顶上）", rag_mod.resolve_bases(["生态环境"]) == [], "")

    # 白名单只放行**标题**里的数字：记录名是专有名词，正文里的数字才是要拦的东西
    check(
        "记录标题里的数字不误判",
        numgate.audit(
            "第 14 次常务会要求加强巡查",
            {"facts": []},
            extra_literals=["市政府第14次常务会议"],
        )["ok"]
        is True,
        "",
    )
    check(
        "记录正文里的数字照样拦",
        numgate.audit("巡查覆盖 96%", {"facts": []})["ok"] is False,
        "",
    )

    # 端到端：记录要真的进 prompt，而不是只存在 refs 里当好听的话
    # （专家输出已改纯文本 chat_text —— 推理模型的 content 不会再被 JSON 模式吃掉）
    old_chat2 = ex.llmclient.chat_text
    old_avail2 = ex.llmclient.available
    seen_prompt: list[str] = []

    def _capture(*a, **k):
        seen_prompt.append(a[1] if len(a) > 1 else "")
        return {"text": "结构偏弱，需要盯住后半程", "model": "stub"}

    ex.llmclient.available = lambda: True
    ex.llmclient.chat_text = _capture
    try:
        v = ex.interpret(
            {"question": "规上工业增速怎么样", "metric_names": ["规模以上工业增加值增速"], "facts": []},
            ["economy"],
            refs_by_expert={"economy": refs["economy"]},
        )[0]
    finally:
        ex.llmclient.chat_text = old_chat2
        ex.llmclient.available = old_avail2
    prompt_txt = seen_prompt[0] if seen_prompt else ""
    check("记录进了 prompt", "可参考的记录" in prompt_txt and "指标口径" in prompt_txt, prompt_txt[:100])
    check("无数字的解读正常产出", v["ok"] is True, str(v)[:80])
    check("解读带依据条目", bool(v.get("refs")), str(v.get("refs"))[:80])
    check("依据只留回放字段", all(set(r) == set(ex.REF_META_KEYS) for r in v["refs"]), str(v["refs"])[:80])
    # ---- 建议动作：正文之外那一行机器可读的 ----
    #
    # 四句话里那句动作是给人读的，前端抠不出来单位/事项/时限。多要一行
    # 【动作】{json}，解析和校验都在服务端：target 必须是这位参谋**真读过**的
    # 那几条（按编号指认），编的编号直接丢；动作句自己也过数字闸。
    refs_act = [
        {"kind": "oversight", "kind_label": "督办", "id": "DB-1", "title": "高铁东站周边路网改造",
         "ref": {"type": "oversight", "id": "DB-1"}, "text": "未验收"},
        {"kind": "meeting", "kind_label": "会议", "id": "M-1", "title": "市政府第14次常务会议",
         "ref": {"type": "meeting", "id": "M-1"}, "text": "要求加强巡查"},
    ]
    blk = ex._refs_block(refs_act)
    check("依据带编号", "- [1]〔督办〕" in blk and "- [2]〔会议〕" in blk, blk[:60])

    raw_act = (
        "结论偏弱。请专班在 11 月底前把未验收项列出来。\n"
        '【动作】{"text":"找专班核未验收清单","target":"1","due":"11月底前"}'
    )
    prose, act_raw = ex._split_action(raw_act)
    check("动作行从正文里切走", "【动作】" not in prose and "未验收项列出来" in prose, prose[:60])
    got = ex._parse_action(act_raw, refs_act, {"facts": []}, None, [])
    check(
        "动作解析出文本/时限/条目",
        bool(got) and got["text"] == "找专班核未验收清单" and got.get("due") == "11月底前"
        and (got.get("ref") or {}).get("id") == "DB-1" and got.get("title") == "高铁东站周边路网改造",
        str(got),
    )
    # 编号越界 = 它指的条目并不在它读过的记录里。宁可这颗按钮不出现，
    # 也不能让它指向一条参谋没看过的记录。
    off = ex._parse_action('{"text":"找专班核一下","target":"9"}', refs_act, {"facts": []}, None, [])
    check("越界编号只丢按钮不丢建议", bool(off) and "ref" not in off, str(off))
    bad_num = ex._parse_action('{"text":"完成 40 项验收"}', refs_act, {"facts": []}, None, [])
    check("动作句也要过数字闸", bad_num is None, str(bad_num))
    broken = ex._parse_action('{"text":"找专班核一下","target":1,"due":"11月底",}', refs_act, {"facts": []}, None, [])
    check("JSON 写坏也抠得出文本", bool(broken) and broken["text"] == "找专班核一下", str(broken))
    check("没有 text 就不算动作", ex._parse_action('{"target":"1"}', refs_act, {"facts": []}, None, []) is None, "")

    old_chat_act = ex.llmclient.chat_text
    old_avail_act = ex.llmclient.available

    def _with_action(*a, **k):
        return {
            "text": "结论偏弱，建议盯住验收。\n" + '【动作】{"text":"找专班核未验收清单","target":"1","due":"11月底"}',
            "model": "stub",
        }

    ex.llmclient.available = lambda: True
    ex.llmclient.chat_text = _with_action
    try:
        va = ex.interpret(
            {"question": "验收进度怎么样", "metric_names": [], "facts": []},
            ["economy"],
            refs_by_expert={"economy": refs_act},
        )[0]
    finally:
        ex.llmclient.chat_text = old_chat_act
        ex.llmclient.available = old_avail_act
    check("卡片上带着结构化动作", (va.get("action") or {}).get("ref", {}).get("id") == "DB-1", str(va)[:120])
    check("正文里不留动作行", "【动作】" not in (va.get("text") or ""), (va.get("text") or "")[:60])
    check(
        "落库保留动作（回放要能重新画按钮）",
        (ex.to_meta([va])[0].get("action") or {}).get("text") == "找专班核未验收清单",
        str(ex.to_meta([va])[:1])[:120],
    )

    # 域内没记录时不能省掉这一段：省了模型会以为自己漏看了什么，反而更爱编
    check(
        "空域也明写没有记录",
        "本域内没有相关记录" in ex._refs_block([]),
        ex._refs_block([])[:60],
    )

    # ---- 参谋记忆：追问「那第二件呢」要接得上 ----
    #
    # 参谋这一层原来只有本轮数值，正文有 history、参谋没有 —— 追问一句它就像
    # 第一次听说，把上一轮的判断原样再说一遍，或者答成另一件事。这里卡四件事：
    # 上一轮取得到、换了话题不硬接、相关时进 prompt、上一轮的数不算编造。
    th = chat.create("smoke-expert-recall")
    chat.append(th["id"], "user", "现在最该盯哪几件")
    chat.append(
        th["id"],
        "assistant",
        "城管局两件在办且都逾期，供暖预案逾期 9 天，先看签收。",
        meta={
            "metric_codes": ["LIVELIHOOD_DONE"],
            "metric_names": ["民生实事完成项数"],
            "expert_views": [
                {
                    "id": "livelihood",
                    "name": "民生保障参谋",
                    "ok": True,
                    "text": "供暖预案还没签收，先督城管局补签。",
                    "refs": [{"title": "冬季供暖保障预案报备"}],
                },
                {"id": "eco", "name": "生态环境参谋", "ok": False, "skipped": True,
                 "text": "", "why": "不涉其域"},
            ],
        },
    )
    got = chat.recall(th["id"])
    last = got[-1] if got else {}
    check(
        "recall 取到上一轮问句",
        str(last.get("question") or "").startswith("现在最该盯"),
        str(got)[:90],
    )
    check(
        "recall 带参谋原话",
        "供暖预案" in str((last.get("said") or {}).get("livelihood") or ""),
        str(got)[:90],
    )
    check("recall 带指标代码", last.get("codes") == ["LIVELIHOOD_DONE"], str(got)[:90])
    check(
        "没说过话的参谋不进 said",
        "eco" not in (last.get("said") or {}),
        str(last.get("said"))[:80],
    )
    check("recall 带事项标题", "冬季供暖保障预案报备" in (last.get("titles") or []), str(last.get("titles"))[:80])

    # 判据：同指标、同事项、或这一句本身是短追问
    check("追问句判为同一件事", ex._is_followup("那第二件谁在办", [], [], last) is True, "")
    check("换了话题不硬接", ex._is_followup("7月GDP是多少", [], [], last) is False, "")
    check(
        "同指标一定算接续",
        ex._is_followup("这个指标还行吗", ["LIVELIHOOD_DONE"], [], last) is True,
        "",
    )
    check(
        "同事项一定算接续",
        ex._is_followup("后来怎么样了", [], [{"title": "冬季供暖保障预案报备"}], last) is True,
        "",
    )
    # 「再」只在「再看/再算」这类动词前才算追问：「再就业人员多少」是一个完整
    # 的新问题，把它判成追问会把上一轮的话题硬拽进来。
    check("「再拆开看」判为追问", ex._is_followup("再拆开看", [], [], last) is True, "")
    check("「再就业人员多少」不判追问", ex._is_followup("再就业人员多少", [], [], last) is False, "")
    blk = ex._recall_block(got, "livelihood", "那第二件谁在办", [], [])
    check("记忆段带上上一轮原话", "你上一轮说的是" in blk and "供暖预案" in blk, blk[:90])
    check(
        "没发言的参谋明确写出来",
        "你上一轮没有发言" in ex._recall_block(got, "eco", "那第二件谁在办", [], []),
        "",
    )
    check(
        "要求里写明别重复上一轮",
        "不要重复上一轮已经说过的话" in blk,
        blk[-90:],
    )
    check("不相关时整段为空", ex._recall_block(got, "livelihood", "7月GDP是多少", [], []) == "", "")
    check("没有历史时整段为空", ex._recall_block([], "livelihood", "那第二件呢", [], []) == "", "")

    # 端到端：相关时进 prompt，且上一轮的数被当作出处（否则「接住上一轮」的
    # 第一句就会被数字闸判成编造、整段丢掉 —— 越会接话越容易被罚）
    old_chat_r = ex.llmclient.chat_text
    old_avail_r = ex.llmclient.available
    seen_recall: list[str] = []

    def _capture_recall(*a, **k):
        seen_recall.append(a[1] if len(a) > 1 else "")
        return {"text": "那件逾期 9 天还没签收，先督城管局补签。", "model": "stub"}

    ex.llmclient.available = lambda: True
    ex.llmclient.chat_text = _capture_recall
    try:
        v = ex.interpret(
            {"question": "那第二件谁在办", "metric_names": [], "facts": [], "numbers": []},
            ["livelihood"],
            recall=got,
        )[0]
        v_off = ex.interpret(
            {"question": "7月GDP是多少", "metric_names": [], "facts": [], "numbers": []},
            ["livelihood"],
            recall=got,
        )[0]
    finally:
        ex.llmclient.chat_text = old_chat_r
        ex.llmclient.available = old_avail_r
    check("上一轮进了参谋 prompt", "同一场会的上一轮" in seen_recall[0], seen_recall[0][:90])
    check(
        "上一轮的数算出处",
        v["ok"] is True and "9 天" in v["text"],
        str(v)[:120],
    )
    check("换了话题不带上一轮", "同一场会的上一轮" not in seen_recall[1], seen_recall[1][:90])
    check("换话题时不受上一轮数字影响（该拦就拦）", v_off["ok"] is False, str(v_off)[:120])

    # 没模型时必须给出原因，而不是抛异常或编一段
    old = ex.llmclient.available
    ex.llmclient.available = lambda: False
    try:
        views = ex.interpret(
            {"question": "规上工业多少", "metric_names": ["规模以上工业增加值增速"], "facts": []},
            ["economy", "livelihood", "investment", "economy"],
        )
    finally:
        ex.llmclient.available = old
    check("一次最多三段", len(views) == 3, f"{len(views)} 段")
    check("无模型时标注原因", all(v["ok"] is False and v["why"] for v in views), str(views)[:90])
    check("无模型时不编内容", all(not v["text"] for v in views), str(views)[:90])

    # 进度事件：每位专家都要有 start 和 done。失败路径漏掉 done 的话，
    # 流式界面会永远停在「正在看材料」，比不报进度更糟。
    steps: list[dict] = []
    ex.llmclient.available = lambda: False
    try:
        ex.interpret(
            {"question": "x", "metric_names": [], "facts": []},
            ["economy", "livelihood"],
            on_step=lambda name, data: steps.append(data),
        )
    finally:
        ex.llmclient.available = old
    # 并发：两次 start 先按名单顺序打完，再按完成顺序收尾 —— 不再是一条 start
    # 一条 end 交替。相位名是 end（不是 done），StepLog / 前端只认这一个。
    check(
        "并发时先报齐 start 再报 end",
        [s["phase"] for s in steps] == ["start", "start", "end", "end"],
        str([s["phase"] for s in steps]),
    )
    check(
        "start 按名单顺序",
        [s["index"] for s in steps if s["phase"] == "start"] == [1, 2],
        str([s.get("index") for s in steps]),
    )
    check("收尾带 ok=False", all(s["ok"] is False for s in steps if s["phase"] == "end"), str(steps)[:90])

    # 并发与用量：参谋们同时调模型，但两件事不能因此在账上/顺序上出错。
    import threading as _threading
    import time as _time

    old_chat_c = ex.llmclient.chat_text
    old_avail_c = ex.llmclient.available
    label = {e["id"]: e["name"] for e in ex._load()}
    in_flight = {"now": 0, "peak": 0}
    gate = _threading.Lock()

    def slow_chat(system_prompt, user_content, **kw):
        with gate:
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
        try:
            _time.sleep(0.40)
        finally:
            with gate:
                in_flight["now"] -= 1
        # 用量必须走 llmclient 自己的 sink：这里是 contextvar，线程池不会自动
        # 继承。直接调 _record 才能真的测到「并发有没有把账弄丢」。
        ex.llmclient._record({"ok": True, "usage": {"total_tokens": 5}, "model": "fake"})
        return {"text": "压力仍在，建议本周核一次进度。", "model": "fake", "usage": {"total_tokens": 5}}

    ex.llmclient.chat_text = slow_chat
    ex.llmclient.available = lambda: True
    try:
        with ex.llmclient.track_usage() as sink_c:
            t0 = _time.monotonic()
            vc = ex.interpret(
                {"question": "经济民生怎么样", "metric_names": [], "facts": []},
                ["livelihood", "economy"],
                model_ref="fake/x",
            )
            cost = _time.monotonic() - t0
    finally:
        ex.llmclient.chat_text = old_chat_c
        ex.llmclient.available = old_avail_c
    check("分管参谋真并发（耗时接近一位，不是两位相加）", cost < 0.65, f"{cost:.2f}s")
    check("确实有两路同时在路上", in_flight["peak"] >= 2, str(in_flight))
    check("并发下用量不丢", len(sink_c) == 2, f"{len(sink_c)} 条")
    check(
        "结果按名单归位，不按谁先回话",
        [v["id"] for v in vc] == ["livelihood", "economy"],
        str([v["id"] for v in vc]),
    )

    # 一位参谋炸了，只该丢这一位 —— 并发之后这一点更要紧：一个异常若不接住，
    # 整个线程池的 result() 会把六段解读一起带走。
    def boom_chat(system_prompt, user_content, **kw):
        if label["economy"] in system_prompt:
            raise RuntimeError("boom")
        return {"text": "建议本周核一次进度。", "model": "fake", "usage": {}}

    ex.llmclient.chat_text = boom_chat
    ex.llmclient.available = lambda: True
    try:
        vb = ex.interpret(
            {"question": "经济民生怎么样", "metric_names": [], "facts": []},
            ["livelihood", "economy"],
            model_ref="fake/x",
        )
    finally:
        ex.llmclient.chat_text = old_chat_c
        ex.llmclient.available = old_avail_c
    check("一位抛异常不影响其他位", [v["ok"] for v in vb] == [True, False], str(vb)[:120])
    check("炸掉的那位说明原因", "boom" in (vb[1].get("why") or ""), str(vb[1])[:90])

    # 用户点停止：信号得往上抛，不能翻成六张「解读失败」。并发之后这条更要紧 ——
    # 异常如果只是在某个线程里被捕掉，主线程会当作一切正常继续跑完。
    import ask as ask_stop  # noqa: E402  （core/metrics/ask.py）

    def stop_chat(*a, **kw):
        raise ask_stop.TurnCancelled()

    ex.llmclient.chat_text = stop_chat
    ex.llmclient.available = lambda: True
    stopped_experts = False
    try:
        try:
            ex.interpret(
                {"question": "经济民生怎么样", "metric_names": [], "facts": []},
                ["livelihood", "economy"],
                model_ref="fake/x",
            )
        except ask_stop.TurnCancelled:
            stopped_experts = True
    finally:
        ex.llmclient.chat_text = old_chat_c
        ex.llmclient.available = old_avail_c
    check("停止信号不被当成参谋失败", stopped_experts, "")


    # 回放口径：一条 start 必须被同一名字的那条 end 收掉。以前发的是 done，
    # StepLog 只认 end，于是「处理过程」里每位参谋都多一行、且永远「进行中」。
    sys.path.insert(0, str(ROOT / "app"))
    import main as srv_step  # noqa: E402

    slog = srv_step.StepLog()
    slog.feed({"type": "experts", "phase": "start", "name": "经济运行参谋", "index": 1, "total": 2})
    slog.feed({"type": "experts", "phase": "end", "name": "经济运行参谋", "index": 1, "total": 2, "ok": True})
    slog.close_open()
    check(
        "参谋步骤 start/end 配成一条",
        len(slog.items) == 1 and slog.items[0].get("ms") is not None and slog.items[0].get("ok") is True,
        str(slog.items),
    )

    # 并发真跑一遍：六路事件交错进来，流水仍应是「一人一条、按名单排」，
    # 而不是两条互相覆盖或按谁先回话排。
    slog2 = srv_step.StepLog()
    ex.llmclient.chat_text = slow_chat
    ex.llmclient.available = lambda: True
    try:
        ex.interpret(
            {"question": "经济民生怎么样", "metric_names": [], "facts": []},
            ["livelihood", "economy"],
            model_ref="fake/x",
            on_step=lambda n, d: slog2.feed({"type": n, **d}),
        )
    finally:
        ex.llmclient.chat_text = old_chat_c
        ex.llmclient.available = old_avail_c
    slog2.close_open()
    check(
        "并发后一人一条流水",
        [i["x"]["name"] for i in slog2.items] == [label["livelihood"], label["economy"]],
        str([i["x"] for i in slog2.items]),
    )
    check(
        "并发后没有挂在「进行中」的步骤",
        all(i.get("ms") is not None and i.get("ok") is True for i in slog2.items),
        str(slog2.items),
    )




    # 落库裁剪：专家解读要能回放，但不能把 model/model_ref 一起塞进 chats.json
    kept = ex.to_meta(
        [
            {
                "id": "economy",
                "name": "经济运行参谋",
                "avatar": "经",
                "brief": "精通全市经济数值与局势",
                "focus": "工业",
                "ok": True,
                "skipped": False,
                "text": "增速偏高，结构偏弱",
                "why": "",
                "note": "",
                "refs": [
                    {
                        "kind": "metric",
                        "kind_label": "指标口径",
                        "id": "GY_VA_GROWTH",
                        "title": "规模以上工业增加值增速",
                        "ref": {"type": "metric", "id": "GY_VA_GROWTH"},
                    }
                ],
                "model": "deepseek-flash",
                "model_ref": "deepseek/deepseek-chat",
                # 动作是可选字段：这一版参谋没给，落库也不该凭空补一个
                "action": {
                    "text": "找专班核未验收清单",
                    "due": "11月底",
                    "ref": {"type": "oversight", "id": "DB-1"},
                    "title": "高铁东站周边路网改造",
                },
            }
        ]
    )
    check("落库保留全部回放字段", set(kept[0]) == set(ex.META_KEYS), str(kept[0]))
    check("动作随解读一起落库", (kept[0].get("action") or {}).get("text") == "找专班核未验收清单", str(kept[0])[:120])
    check("落库丢掉模型细节", "model" not in kept[0] and "model_ref" not in kept[0], str(kept[0]))
    check("依据随解读一起落库", len(kept[0].get("refs") or []) == 1, str(kept[0].get("refs"))[:80])
    check("无解读时裁成空列表", ex.to_meta(None) == [] and ex.to_meta([]) == [], "")

    # ---- 总参谋：单选时展开全组，并且最后收口 ----
    #
    # 这三件事必须同时成立，少一件「包含所有参谋角度」就是假的：
    #   1) 展开：单选总参谋不再只叫它一个人
    #   2) 放开上限：展开出来的 7 位不能被 MAX_PER_CALL=3 砍回去
    #   3) 收口：总参谋排最后，且能看到别人说了什么 —— 否则它的「挑重点」
    #      和分管参谋拿的是同一份数值，等于再猜一遍
    all_ids = [e["id"] for e in ex.all_experts()]
    exp = ex.expand_for_chief(["chief"])
    check("单选总参谋展开成全组", len(exp) == len(all_ids) and set(exp) == set(all_ids), str(exp))
    check("总参谋排在最后收口", exp[-1] == "chief", str(exp))
    check("展开不产生重复", len(exp) == len(set(exp)), str(exp))
    check(
        "手动选多位不展开（展开只归单选总参谋）",
        ex.expand_for_chief(["chief", "economy", "investment"]) == ["chief", "economy", "investment"],
        "",
    )
    check("单选分管参谋不展开", ex.expand_for_chief(["economy"]) == ["economy"], "")
    check("空名单展开仍是空", ex.expand_for_chief([]) == [] and ex.expand_for_chief(None) == [], "")
    check(
        "总参谋在场时上限放开",
        ex.cap_for(["a", "b", "c", "d", "e", "f", "chief"]) == 7 and ex.cap_for(["a", "b", "c", "d"]) == 3,
        "",
    )

    # 用「工业」这一问验证真实分工：只有经济运行在域内，其余五位不发言、也不调模型。
    # 这样一次总参谋应答的模型开销是 2 次而不是 7 次 —— 域过滤不是省事的偷工，
    # 它同时是成本控制和「同一段话印三遍」的防线。
    chief_prompts: list[str] = []
    old_t3 = ex.llmclient.chat_text
    old_a3 = ex.llmclient.available
    ex.llmclient.available = lambda: True

    def _stub3(system, user="", **k):
        chief_prompts.append(user)
        return {"text": "结构偏弱，先看经济运行参谋", "model": "stub"}

    ex.llmclient.chat_text = _stub3
    try:
        v_chief = ex.interpret(
            {
                "question": "工业增速怎么样",
                "metric_names": ["规模以上工业增加值增速"],
                "metric_codes": ["GY_VA_GROWTH"],
                "facts": [],
            },
            ex.expand_for_chief(["chief"]),
        )
    finally:
        ex.llmclient.chat_text = old_t3
        ex.llmclient.available = old_a3

    check("总参谋展开后仍是 7 段（含未发言）", len(v_chief) == len(all_ids), f"{len(v_chief)} 段")
    check("收口那一段在末尾且是总参谋", v_chief[-1]["id"] == "chief", str(v_chief[-1])[:80])
    check("域外参谋不调模型", len(chief_prompts) == 2, f"{len(chief_prompts)} 次调用")
    last_prompt = chief_prompts[-1] if chief_prompts else ""
    check("总参谋看得到别人的原话", "结构偏弱" in last_prompt or "看住" in last_prompt or "先看经济运行" in last_prompt, last_prompt[-220:])
    check("总参谋知道谁没发言", "本轮没有发言的" in last_prompt, last_prompt[-220:])
    check("收口要求写进了 prompt", "不要复述" in last_prompt, last_prompt[-160:])
    check(
        "总参谋不被「本域内没有记录」误导",
        "总参谋不绑域" in last_prompt,
        last_prompt[-200:],
    )

    # 手动选 3 位时总参谋同样收口（名单里含它），但只带那两位，不额外展开。
    # 这条验的是 interpret 本身；团模式已经一位参谋都不召唤了（见 write_policy 那组）。
    team_prompts: list[str] = []
    old_t4 = ex.llmclient.chat_text
    old_a4 = ex.llmclient.available
    ex.llmclient.available = lambda: True

    def _stub4(system, user="", **k):
        team_prompts.append(user)
        return {"text": "招商这块要盯签约转化", "model": "stub"}

    ex.llmclient.chat_text = _stub4
    try:
        v_team = ex.interpret({"question": "项目推进", "metric_names": [], "facts": []},
                              ["chief", "economy", "investment"])
    finally:
        ex.llmclient.chat_text = old_t4
        ex.llmclient.available = old_a4
    check("3 位参谋就出 3 段，不额外展开", len(v_team) == 3, f"{len(v_team)} 段")
    check("3 位里总参谋也排最后", v_team[-1]["id"] == "chief", str([v["id"] for v in v_team]))
    check("总参谋看得到同僚", "招商这块要盯签约转化" in (team_prompts[-1] if team_prompts else ""), "")

    # 展开了却不放开上限，收口就只剩半张桌子 —— 这条钉住的是 cap 与 expand 的配合
    check(
        "7 个 id 不被 MAX_PER_CALL 砍回 3",
        len(ex.interpret({"question": "x", "metric_names": [], "facts": []}, exp, cap=len(exp))) == len(exp),
        "",
    )

    # 「模型这一轮没给结论」那条兜底 return 以前直接返回，参谋一个字都不给 ——
    # 同一句问话，模型答顺了有七段解读、答秃了就一段都没有，看着像功能坏了。
    # 两个出口（正常收口 + 兜底）都必须挂解读，这里按调用点数量钉住。
    src_agent = (ROOT / "core" / "agent.py").read_text(encoding="utf-8")
    check(
        "参谋解读挂在两个出口上",
        src_agent.count("_attach_experts(") == 3,  # 1 处定义 + 2 处调用
        f"{src_agent.count('_attach_experts(')} 处",
    )
    import agent as agent_mod  # noqa: PLC0415 只在断言里用

    probe = {"headline": "x"}
    got = agent_mod._attach_experts(
        probe, expert_ids=[], model_ref=None, on_step=None,
        check=lambda: False, question="x", person_id="mayor",
    )
    check("没选参谋时不加空字段", "expert_views" not in got, str(got))

    # ---- 专家卡已是 Markdown 存储（experts/<id>/expert.md），不再是 data/experts.json ----
    #
    # 这几条卡的是「存储层换掉但行为不变 + 旧数据不丢」：
    #   - 主存储是 experts/ 目录，每位一份 expert.md，可入库可分发
    #   - 旧 data/experts.json 仍能读，且会自动迁成 MD，domain 一条不丢
    #   - save_experts 写回 MD，删除的专家进 _removed/ 留底而非物理抹掉
    # 用临时目录隔离，绝不动真实的 experts/。
    import tempfile

    check("专家主存储是 MD 目录", ex.EXPERTS_DIR.is_dir(), str(ex.EXPERTS_DIR))
    md_count = len([p for p in ex.EXPERTS_DIR.glob("*/expert.md") if p.parent.name != "_removed"])
    check("七位内置参谋都有 expert.md", md_count >= 7, f"实际 {md_count}")

    # 读回的一位参谋，domain 与内置默认逐字段一致（迁移时最怕 domain 悄悄丢）
    dflt = {e["id"]: e for e in ex._DEFAULT_EXPERTS}
    domain_drift = [
        eid
        for eid, e in {x["id"]: x for x in ex.all_experts()}.items()
        if (e.get("domain") or None) != (dflt.get(eid, {}).get("domain") or None)
    ]
    check("MD 读回的 domain 与内置默认一致", not domain_drift, str(domain_drift))

    # 隔离环境里重放「旧 json 回退 + 自动迁移」路径
    tmp = _tmpdir()
    orig_dir, orig_file = ex.EXPERTS_DIR, ex.EXPERTS_FILE
    try:
        ex.EXPERTS_DIR = Path(tmp) / "experts"
        ex.EXPERTS_FILE = Path(tmp) / "experts.json"
        ex.EXPERTS_FILE.write_text(
            json.dumps(
                [
                    {
                        "id": "mig",
                        "name": "迁移参谋",
                        "avatar": "迁",
                        "brief": "b",
                        "focus": "f",
                        "angle": "a",
                        "domain": {"codes": ["AAA"], "units": ["单位一"]},
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mig = ex.all_experts()
        check("旧 json 能读回", [e["id"] for e in mig] == ["mig"], str(mig))
        check("旧 json 的 domain 不丢", mig[0].get("domain") == {"codes": ["AAA"], "units": ["单位一"]}, str(mig[0].get("domain")))
        check("旧 json 自动迁成 MD", (ex.EXPERTS_DIR / "mig" / "expert.md").is_file(), "")
        # 迁移后再读，目录优先于 json（json 已不再参与，结果仍一致）
        check("迁移后目录优先且结果一致", [e["id"] for e in ex.all_experts()] == ["mig"], "")
    finally:
        ex.EXPERTS_DIR, ex.EXPERTS_FILE = orig_dir, orig_file
        shutil.rmtree(tmp, ignore_errors=True)

    # save_experts 写回 MD 且删除留底（隔离环境）
    tmp2 = _tmpdir()
    orig_dir2 = ex.EXPERTS_DIR
    try:
        ex.EXPERTS_DIR = Path(tmp2)
        saved = ex.save_experts(
            [
                {"id": "a", "name": "甲", "avatar": "甲", "brief": "b", "focus": "f", "angle": "a"},
                {"id": "b", "name": "乙", "avatar": "乙", "brief": "b", "focus": "f", "angle": "a"},
            ]
        )
        check("save 写回 MD", (ex.EXPERTS_DIR / "a" / "expert.md").is_file() and (ex.EXPERTS_DIR / "b" / "expert.md").is_file(), "")
        # 面板只提交身份字段、不提交 domain 时，保留原 domain（这步走 _load 读回 prev）
        saved2 = ex.save_experts([{"id": "a", "name": "甲", "avatar": "甲", "brief": "b", "focus": "f2", "angle": "a2"}])
        check("save 缺 domain 不丢原值（此处本就无域，仅验不报错）", saved2[0]["id"] == "a", str(saved2))
        # 带 bases 的域要能落盘再读回：库绑定丢了的表现是「参谋不再引政策原文」，
        # 界面上和「库里没这篇」一模一样。
        saved3 = ex.save_experts(
            [
                {
                    "id": "a", "name": "甲", "avatar": "甲", "brief": "b", "focus": "f", "angle": "a",
                    "domain": {"codes": [], "units": ["市生态环境局"], "bases": ["生态环境"]},
                },
                {"id": "b", "name": "乙", "avatar": "乙", "brief": "b", "focus": "f", "angle": "a"},
            ]
        )
        dome = saved3[0].get("domain") or {}
        check("域里的 bases 落盘不丢", dome.get("bases") == ["生态环境"], str(dome))
        check("units 与 bases 并存", dome.get("units") == ["市生态环境局"], str(dome))
        check("读回 MD 后 bases 仍在", ((ex.find("a") or {}).get("domain") or {}).get("bases") == ["生态环境"], "")
        # 删除 b：b 的目录应被移进 _removed/ 留底
        ex.save_experts([{"id": "a", "name": "甲", "avatar": "甲", "brief": "b", "focus": "f", "angle": "a"}])
        check("删除的专家进 _removed 留底", (ex.EXPERTS_DIR / "_removed" / "b" / "expert.md").is_file(), "")
    finally:
        ex.EXPERTS_DIR = orig_dir2
        shutil.rmtree(tmp2, ignore_errors=True)

    # 端到端：落一轮回答后重读历史，专家解读还在（回看不该凭空少一段）
    th = chat.create("smoke-expert-meta")
    chat.append(th["id"], "assistant", "标题", meta={"expert_views": kept})
    again = chat.get(th["id"]) or {}
    back = ((again.get("messages") or [{}])[0].get("meta") or {}).get("expert_views") or []
    check("重读历史仍带专家解读", len(back) == 1 and back[0].get("name") == "经济运行参谋", str(back)[:90])
    # 且这份东西不能污染模型上下文：回灌的是 content，专家解读只在 meta 里。
    # 一旦有人图省事把 meta 也拼进回灌文本，模型就会开始复述参谋的观点。
    ctx = chat.context(th["id"])
    check("专家解读不进模型上下文", all("增速偏高" not in m.get("content", "") for m in ctx), str(ctx)[:90])
    chat.delete(th["id"])

    # 前端静态约定：没选人就是空白，不给「不召唤」一个名字；全组在 V3 里叫「AI秘书团」
    # （下拉菜单最后一项与该身份的标签必须同名，不然同一群人两个叫法）。
    # 这两条是产品口径，改坏了页面照样能跑，只能在这里卡住。
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    # 依据要看得见：参谋说「压力仍在」，用户第一反应是「你凭什么这么说」。
    # 这三条卡的分别是「显示了」「能点回出处」「旧数据不假装检索过」。
    check("专家卡片显示依据", 'class="ev-refs"' in html, "")
    check("依据可跳回出处", 'data-kbref="${esc(key)}"' in html, "")
    check("旧数据不伪造检索", "const hasRefs = Array.isArray(v.refs);" in html, "")
    check("越界与故障分开显示", ".ev.skip{" in html and 'v.skipped ? "skip" : "off"' in html, "")
    check("依据随导出走", "- 依据：${rf}" in html, "")
    # 逐句剔除过的解读必须在界面上说清楚，否则读者会把残缺的一段当成完整判断
    check("逐句剔除的说明会显示", ".ev-note" in html and "v.note ?" in html, "")
    check("导出带剔除说明", "注：${v.note}" in html, "")
    # 政策库这条路：面板能勾、依据能点开原文。不写就是「功能在代码里、用户在界面上找不到」。
    check("专家面板可勾政策库", 'data-exp-base=' in html and "政策库（决定读哪些上传原文）" in html, "")
    check("面板显示域内条数", "域内可读" in html and "exp-kbline" in html, "")
    check("面板能改指标代码与责任单位", 'data-exp-f="domain.codes"' in html and 'data-exp-f="domain.units"' in html, "")
    check("政策原文依据可点开", "function openKbDoc(" in html and "KB_PENDING_DOC" in html and 'type === "doc"' in html, "")
    check("默认态不留「不召唤」占位", '>不召唤</b>' not in html and '"不召唤"' not in html, "")
    # 菜单改版（参谋收进输入框下沿的「选择参谋」钮）后，这两条守的东西没变：
    # 空着的位置不能留占位框，取消要有显式的出口。只是落点变了 —— 名字位现在
    # 默认写着「选择参谋」（不再是空字符串），会空的是右边的状态位。
    check("空态不占位（:empty 隐藏）",
          ".expert-select .es-state:empty" in html and "选择参谋</b>" in html, "")
    check("全组叫 AI秘书团", 'return "AI秘书团"' in html and 'row("__all", "团", "AI秘书团"' in html, "")
    # 团模式一位参谋都不召唤：后端也会拒（_expert_ids 直接返回空），但前端更不该发 ——
    # 发了就是三次没人看的模型调用，而且用户会在「秘书团」名下看到三张参谋卡。
    cur_src = html.split("function currentExperts()")[1][:420]
    check("团模式不召唤参谋", 'if (!EXP.cur || EXP.cur === "__all") return [];' in cur_src, cur_src[:120])
    # 「再点一次取消」仍然要是默认行为：加了 force 之后，开关逻辑退到 else 分支，
    # 断言跟着按分支读，不能因为表达式前面多了个三元就当作它没了。
    check(
        "再点一次可取消",
        "(!eid || EXP.cur === eid ? null : eid)" in html,
        "",
    )
    # 取消不能只有「再点一次」这一条 hidden 路径（只写在 item 的 title 里）。
    # 菜单最后必须有一行显式的、回到「不用参谋」的出口，否则看起来就是单选题。
    # 改版后这一行由 row() 生成，data-eid 传空、cls 传 "none"。
    check("菜单有「不使用参谋」显式出口",
          'row("", "×", "不使用参谋"' in html and "es-item.none" in html, "")
    check("斜杠里也能取消参谋",
          'all.unshift({ id: "", avatar: "×", name: "不使用参谋"' in html, "")

    # 斜杠唤起（输入框里打 / 选参谋）。这几条都是「写错了页面照跑、但用起来是坏的」
    # 的地方，只能靠静态约定卡住：
    #   - 认「含 /」而不认「行首 /」→ 问句里写「投资/工业」就弹菜单，问题打不完
    #   - 只认半角 → 中文输入法上屏的 ／（U+FF0F）触发不了
    #   - 抢组词中的 Enter → 打中文必误选人
    #   - 选中另走一条设置逻辑 → 下拉和斜杠能选出两种状态
    check("斜杠唤起层存在", 'id="slashMenu"' in html and 'class="slash-menu"' in html, "")
    check("斜杠只在行首认", 'if (v[0] !== "/" && v[0] !== "／") return null;' in html, "")
    check("全角斜杠也认", 'v[0] !== "／"' in html, "")
    check("组词中不抢 Enter", "e.isComposing || e.keyCode === 229" in html, "")
    pick = html.split("function pickSlash(id)")[1][:520]
    check("斜杠选中与下拉同一出口", "selectExpert(id);" in pick, pick[:80])
    check("斜杠可点名插件", 'startsWith("plugin:")' in pick, pick[:80])
    check("菜单项与下拉名单同源", "/api/experts" in html and "EXP.list.map((e) => ({" in html, "")
    # 交办权（拟办 / 查指示）只开给 AI秘书团。前端必须把模式显式带给后端 ——
    # 不带的话 _is_team 一律 False，团模式也会失去交办能力。
    check("请求体带参谋模式标记",
          "function currentExpertMode()" in html and "expert_mode: currentExpertMode()" in html, "")
    # 模式串的写法变了就失效，所以按分支断言而不是整行文本。
    mode_src = html.split("function currentExpertMode()")[1][:600]
    check("团模式 = __all 而不是「选了多位」",
          'EXP.cur === "__all"' in mode_src and '"team"' in mode_src, mode_src[:140])
    # 总参谋单独选是第三种模式：后端要展开全组，但**不能**给它 team 身份 ——
    # 那等于把刚收归秘书团的派活权顺手还回去。
    check("总参谋单独成一个模式，不是 team",
          'EXP.cur === "chief"' in mode_src and '"chief" : "single"' in mode_src, mode_src[:200])
    check("没匹配不许当问题发出去", 'return toast("没有这个参谋' in html, "")
    # 模式要记在本地：拟办权挂在「AI秘书团」上，刷新一次就丢的话，用户下一次直接
    # 打字会被当成问数答「没有对应的指标」，看上去像系统退化了。
    check(
        "参谋模式刷新后还记得",
        'localStorage.getItem("ocgov.expert")' in html
        and 'localStorage.setItem("ocgov.expert"' in html,
        "",
    )

    # 总参谋把六位都叫上时是 7 段并排，结论被埋在里面。收口卡提前、其余折起来。
    # 这里钉四件事，任何一条丢了都会退回「一屏卡片」：
    #   1. 有折叠条这个控件；2. 收口卡被单独摘出来放到最前；
    #   3. 其余卡**仍然渲染**（收缩的是显示，不是内容 —— 折叠成"只看收口"、
    #      顺手不调用分管参谋，就等于让总参谋把同一份数值再猜一遍）；
    #   4. 3 张以内不折（手动选 3 位铺得开，多一次点击纯属添堵）。
    check("收口卡提前、其余折叠",
          'data-evfold' in html and 'evCards.find((c) => c.id === "chief" && c.ok)' in html, "")
    check("折叠只收显示，卡片一张不少",
          "restCards.map((c) => c.html).join" in html, "")
    check("三张以内不折叠", "chiefCard && evCards.length > 3" in html, "")
    # 简单问答（没特意问参谋意见）时，总参谋卡默认收起来、挪到回复最下面：
    # 用户只是来查个数或一条记录，不该先被一段判断挡在正文和出处前面。
    # 判据在后端 experts.fold_for_question（总参谋收口 + 问句没在要判断/建议），
    # 前端只认落库/随流下发的 expert_folded，保证实时与回放版式一致。
    chief_views = [{"id": "chief", "ok": True}] + [{"id": f"e{i}", "ok": True} for i in range(6)]
    check("简单问答判据：查数不算要参谋意见",
          ex.wants_advice("帮我查下网上关于常州市经济的运行总量") is False, "")
    check("简单问答判据：要建议算参谋意见",
          ex.wants_advice("今年经济形势怎么看，有什么建议") is True, "")
    check("总参谋收口 + 简单问答 → 默认折叠",
          ex.fold_for_question("帮我查下网上关于常州市经济的运行总量", chief_views) is True, "")
    check("特意问参谋意见 → 保持展开",
          ex.fold_for_question("今年经济形势怎么看", chief_views) is False, "")
    check("单选分管参谋不折",
          ex.fold_for_question("今年GDP多少", [{"id": "economy", "ok": True}]) is False, "")
    check("前端按 expert_folded 折叠总参谋",
          "const foldAll = !!(foldChief && r.expert_folded);" in html
          and "expert_folded: !!meta.expert_folded" in html, "")
    check("折叠的总参谋块排在回复最下面",
          '${foldAll ? evBlock : ""}' in html
          and html.rindex("${traceBlock}") < html.rindex('${foldAll ? evBlock : ""}') < html.rindex("${usageBlock}"), "")
    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    check("服务端落库并下发 expert_folded",
          '"expert_folded": folded' in main_src
          and 'result["expert_folded"] = folded' in main_src, "")
    check("折叠条有绑定", 'querySelectorAll("[data-evfold]")' in html, "")
    # 折叠条是界面元件，不是内容。跟着复制出去，粘到材料里就是一句「另 6 位参谋
    # 的原始意见 · 展开」的残句，收件人不知道那 6 位说了什么。
    check("复制回答时不带折叠条", ".fail-ops, .ev-fold" in html, "")
    # 卡上不贴「收口」这类内部叫法：卡头写着「总参谋」、位置在最前，够认了。
    # 反过来钉一句，是因为「加个标签说明一下」看起来总是更清楚，很容易被再加回来。
    check("参谋卡不挂「收口」字标", 'content:"收口"' not in html, "")
    # 总参谋正文是它的推演过程（归板块→挑风险点→指下一位找谁），界面只要结论。
    # 判据必须三件齐全：总参谋 + 成功 + 有建议动作。少了「有动作」那一条，
    # 没解析出动作的卡会被摘成只剩一个名字的空卡（正文是它唯一的结论）。
    check("总参谋思考过程不铺在卡上",
          'const hideProse = v.id === "chief" && v.ok && !!act;' in html
          and "${proseHtml}" in html, "")
    check("隐藏正文时连注释一起收",
          'const noteHtml = hideProse ? "" : (v.note ?' in html, "")
    exp_src = html.split("**专家解读**")[1][:1400]
    check("导出同样不带总参谋思考过程",
          'const hideProse = v.id === "chief" && v.ok && !!act;' in exp_src
          and "建议：${act.text}" in exp_src, "")

    # 「就这句追问」：卡片是终点还是入口，差别就在这颗入口上。
    # 钉四件事：
    #   1. 真说了话的卡才有入口（跳过/失败的挂上去，点完只会得到「本轮没说什么」）；
    #   2. 切换必须是**强制选中**，不能走「再点一次就取消」那条开关逻辑；
    #   3. 输入框里已有半句话时不覆盖（用户正在打的东西比这次点击重要）；
    #   4. 预填的引导语要能被后端的接续判据认出来 —— 两边文案各写一份，
    #      哪天前端改成「关于刚才那段」，参谋那边就再也接不上了。
    check("参谋卡有追问入口", 'data-evask="${esc(v.id)}"' in html, "")
    check("只给说过话的卡", "v.ok && v.text" in html and "ev-foot" in html, "")
    check("追问是强制选中，不是开关", "selectExpert(eid, true)" in html, "")
    check("输入框非空不覆盖", "if (q.value.trim())" in html, "")
    check(
        "引导语能被后端判成追问",
        "就上面「${name}」说的这点，" in html and "上面" in ex._FOLLOWUP_HINT.pattern,
        ex._FOLLOWUP_HINT.pattern,
    )
    check("复制回答时不带追问入口", ".ev-fold, .ev-foot" in html, "")

    # 「建议动作」：正文说的那句动作，在这里落成可以点的一步。钉四件事：
    #   1. 按钮只在后端给了 action 时才画（没解析出动作就保持原样）；
    #   2. 「去台账看」复用 data-kbref 那条委托，而不是另写一套跳转；
    #   3. 「拟办」只切人 + 预填，**不做写入** —— 单选参谋没有交办权；
    #   4. 复制回答时摘掉这一行（按钮不是内容）。
    check("有动作才画那一行", 'v.action && v.action.text' in html and 'class="ev-act"' in html, "")
    check("去台账看走已有的委托", 'data-kbref="${esc(actKey)}"' in html, "")
    check("拟办是交给秘书团的入口", "evDraftDirective" in html and 'selectExpert("__all", true)' in html, "")
    check("拟办按钮带原话与事项", 'data-evplan="${esc(act.text)}"' in html and "data-evtask=" in html, "")
    check("复制回答时不带动作行", ".ev-act" in html, "")


def test_meeting() -> None:
    print("[9] 会议助手：引文校验 / 人工认领 / 落督办")

    from datetime import timedelta

    # 时限必须用相对今天算出来的日子：写死 2026-11-20 的话，过几天这套测试就全红了。
    # 同时「20 日」必须真的出现在原文里，否则会被 deadline_not_grounded 拦下 —— 这正是
    # 我们要测的行为，所以原文句子由同一个 dl 拼出来。
    dl = date.today() + timedelta(days=18)
    text = (
        f"一、会议议定：由市住建局牵头，{dl.month}月{dl.day}日前完成管线迁改和路面恢复，"
        "验收标准为管线全部入地并通过竣工验收。\n"
        "二、会议要求市城管局会同市公安局交警支队，年底前完成停车泊位施划，具体数量另行研究。"
    )
    units = mt_extract.known_units()

    def codes(item: dict) -> set[str]:
        return {i["code"] for i in mt_extract.verify_item(item, text, units)["issues"]}

    good = {
        "title": "完成管线迁改和路面恢复",
        "assignee": "市住建局",
        "deadline": dl.isoformat(),
        "standard": "管线全部入地并通过竣工验收",
        "quote": f"由市住建局牵头，{dl.month}月{dl.day}日前完成管线迁改和路面恢复",
        "confidence": "high",
    }
    r = mt_extract.verify_item(good, text, units)
    check("合规条目 -> ok", r["status"] == "ok", str(r["issues"]))
    check("合规条目引文被确认存在", r["quote_found"] is True, "")

    # 闸 1：引文改写
    fake_quote = dict(good, quote="由市住建局牵头，抓紧完成管线迁改")
    check("引文被改写 -> quote_not_found", "quote_not_found" in codes(fake_quote), str(codes(fake_quote)))

    # 闸 2：数字编造
    check(
        "标题编数字 -> number_not_in_source",
        "number_not_in_source" in codes(dict(good, title="完成 137 处管线迁改")),
        "",
    )
    check(
        "时限凭空定 -> deadline_not_grounded",
        "deadline_not_grounded"
        in codes(dict(good, deadline=(date.today() + timedelta(days=400)).replace(day=27).isoformat())),
        "",
    )

    # 闸 3：单位白名单
    check("单位不在名单 -> unknown_unit", "unknown_unit" in codes(dict(good, assignee="市航天局")), "")
    check("单位为空 -> assignee_missing", "assignee_missing" in codes(dict(good, assignee=None)), "")

    # 时限早于今天有两种成因，处置不同。
    # 以前一律按硬问题拦，结果：11 月 1 日的会 12 月才补录，原文写着"11 月 22 日前
    # 完成"，模型抽得没错却永远落不了库 —— 拿校验闸去否认一场开在过去的会。
    past_day = date.today() - timedelta(days=16)
    past_text = (
        f"一、会议议定：由市住建局牵头，{past_day.month}月{past_day.day}日前完成管线迁改和路面恢复，"
        "验收标准为管线全部入地并通过竣工验收。"
    )
    hist = dict(
        good,
        deadline=past_day.isoformat(),
        quote=f"由市住建局牵头，{past_day.month}月{past_day.day}日前完成管线迁改和路面恢复",
    )
    vh = mt_extract.verify_item(hist, past_text, units)
    check(
        "原文时限已过（事后补录）-> 只提示、放行",
        vh["status"] == "ok"
        and any(i["code"] == "deadline_past" and i.get("level") == "warn" for i in vh["issues"]),
        str(vh["issues"]),
    )
    # 人把时限填到了过去：这不是历史，是操作错误，照旧拦
    vm = mt_extract.verify_item(dict(good, deadline="2020-01-01"), text, units, manual={"deadline"})
    check(
        "人设的时限早于今天 -> 拦",
        vm["status"] == "needs_review"
        and any(i["code"] == "deadline_past" and i.get("level") == "block" for i in vm["issues"]),
        str(vm["issues"]),
    )

    # 软问题可被人工认领，硬问题不行
    soft = mt_extract.verify_item(
        dict(good, deadline=dl.isoformat()), text, units, manual={"deadline"}
    )
    check("人工认领时限后免检", soft["status"] == "ok" and "deadline" in soft["confirmed_by_human"], str(soft))
    hard = mt_extract.verify_item(
        dict(good, quote="原文里没有这句话"), text, units, manual={"deadline", "title"}
    )
    check("人工认领不能豁免引文校验", hard["status"] == "needs_review", str(hard["issues"]))

    # ---- 台账流转 ----
    m = mt_ledger.create("冒烟测试会议", text, held_at="2026-11-02 09:00", host="市长")
    check("新建会议拿到编号", bool(re.fullmatch(r"MT\d{4}-\d{4}", m["id"])), m["id"])

    parsed = {
        "model_ref": "test/fake",
        "warnings": [],
        "items": [
            {**good, "verify": mt_extract.verify_item(good, text, units)},
            {
                "title": "完成停车泊位施划",
                "assignee": "市城管局",
                "deadline": None,
                "standard": "完成主城区停车泊位施划",
                "quote": "年底前完成停车泊位施划",
                "confidence": "low",
                "verify": mt_extract.verify_item(
                    {
                        "title": "完成停车泊位施划",
                        "assignee": "市城管局",
                        "deadline": None,
                        "standard": "完成主城区停车泊位施划",
                        "quote": "年底前完成停车泊位施划",
                    },
                    text,
                    units,
                ),
            },
        ],
    }
    saved = mt_ledger.save_parse(m["id"], parsed)
    check("解析结果落库", saved.get("ok") is True, str(saved.get("error")))
    items = saved["meeting"]["items"]
    check("两条事项", len(items) == 2, str(len(items)))
    check("第一条可落库", items[0]["verify"]["status"] == "ok", "")
    check("第二条待核实（年底前不给日期）", items[1]["verify"]["status"] == "needs_review", "")

    # 混入未通过的条目 -> 整体拒绝，一条都不写
    before = len(ov.list_items())
    bad = mt_ledger.commit(m["id"], [i["id"] for i in items])
    check("混入待核实 -> 整体拒绝", bad.get("ok") is False and len(ov.list_items()) == before, str(bad.get("error")))

    # 只提通过的
    ok_ids = [items[0]["id"]]
    done = mt_ledger.commit(m["id"], ok_ids)
    check("只提通过条目 -> 成功", done.get("ok") is True and len(done.get("created") or []) == 1, str(done))
    check("台账条数 +1", len(ov.list_items()) == before + 1, str(len(ov.list_items())))
    new_id = (done.get("created") or [{}])[0].get("oversight_id", "")
    created = ov.detail(new_id) or {}
    check("台账条目来源指向会议", str(created.get("source", "")).startswith("会议："), str(created.get("source")))
    check("台账条目来源文号是会议编号", created.get("source_ref") == m["id"], str(created.get("source_ref")))

    again = mt_ledger.commit(m["id"], ok_ids)
    check("重复提交被跳过", again.get("ok") is True and not again.get("created"), str(again))

    check("已落库后不能重新解析", mt_ledger.save_parse(m["id"], parsed).get("ok") is False, "")

    # 人工改字段 -> 重新校验；quote 不允许改
    fixed = mt_ledger.update_item(m["id"], items[1]["id"], {"deadline": dl.isoformat(), "quote": "篡改引文"})
    check("人工补时限后通过", fixed.get("ok") is True and fixed["item"]["verify"]["status"] == "ok", str(fixed))
    check("引文不可篡改", "篡改" not in str(fixed["item"]["quote"]), str(fixed["item"]["quote"]))

    commit2 = mt_ledger.commit(m["id"], [items[1]["id"]])
    check("修正后可落库", commit2.get("ok") is True and len(commit2.get("created") or []) == 1, str(commit2))
    check("全部落库后状态为 committed", mt_ledger.get(m["id"])["status"] == "committed", "")

    # ---- 补录历史纪要：时限已过也要能进台账，且交办时间取会期 ----
    # 否则这条链路只能是"能解析、不能落库"，等于把补录这条路堵死一半。
    mh = mt_ledger.create("补录的历史会议", past_text, held_at=f"{past_day.isoformat()} 09:00", host="市长")
    sh = mt_ledger.save_parse(
        mh["id"],
        {
            "model_ref": "test/fake",
            "warnings": [],
            "items": [{**hist, "verify": mt_extract.verify_item(hist, past_text, units)}],
        },
    )
    check("补录事项解析落档", sh.get("ok") is True, str(sh.get("error")))
    hid = (sh.get("meeting") or {}).get("items", [{}])[0].get("id", "")
    okh = mt_ledger.commit(mh["id"], [hid])
    check(
        "时限已过（原文如此）仍可落督办",
        okh.get("ok") is True and len(okh.get("created") or []) == 1,
        str(okh.get("error")),
    )
    hd = ov.detail((okh.get("created") or [{}])[0].get("oversight_id", "")) or {}
    check("补录的交办时间是会期，不是今天", str(hd.get("issued_at", "")).startswith(past_day.isoformat()), str(hd.get("issued_at")))
    check("补录事项按原时限计为逾期", hd.get("risk") == "逾期", str(hd.get("risk")) + str(hd.get("risk_reasons")))
    check("补录事件的措辞写明补录", any("补录" in e.get("text", "") for e in hd.get("events") or []), "")


def test_wemeet() -> None:
    """腾讯会议（官方 MCP + 个人 Token）：协议 / 工具清单 / 调用 / 认结果 / 落库。

    这套测试**碰不到真的腾讯会议**。协议（initialize → tools/list → tools/call）
    与两个 Header 是照 Octop 的 tencent-meeting 连接器写的
    （`infra/connectors/builder.py`），本地桩只能证明「我们发出去的报文自洽、
    落库链路完整」，证明不了「腾讯会议认这个 Token」。第一次拿真 Token 跑通
    之前，README 里不许写「已联调」。
    """
    print("\n[9b] 腾讯会议 MCP：协议 / 工具 / 认结果 / 落库")

    # ---- 未配置：如实拒绝，不抛异常 ----
    old_cfg = os.environ.get("OCGOV_WEMEET_CONFIG")
    old_tok = os.environ.get("OCGOV_WEMEET_TOKEN")
    proxy_env = {
        k: os.environ.pop(k)
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        if k in os.environ
    }
    data_dir = Path(os.environ["OCGOV_DATA"])
    cfg_path = data_dir / "wemeet-test.json"
    srv = None
    try:
        os.environ["OCGOV_WEMEET_CONFIG"] = str(data_dir / "no-such-wemeet.json")
        os.environ.pop("OCGOV_WEMEET_TOKEN", None)
        check("没配置时 ready() 为假", wm_mod.ready() is False, "")
        check("缺项只说 Token", any("Token" in x for x in wm_mod.missing()), str(wm_mod.missing()))
        nc = wm_mod.probe()
        check("没配置时探活返回 not_configured 而不是抛异常",
              nc.get("ok") is False and nc.get("error") == "not_configured", str(nc)[:160])
        pub = wm_mod.public_config()
        check("public_config 不回传 Token 本身",
              "token" not in {k for k in pub} and not pub.get("token_tail"), str(pub)[:160])
        check("public_config 给出授权页", "meeting.tencent.com" in str(pub.get("auth_url")), "")

        # ---- 本地 MCP 桩 ----
        calls: list[dict] = []
        CALLS_BOX: dict[str, dict] = {}

        class McpStub(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, status=200, sid=None):
                raw = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if sid:
                    self.send_header("Mcp-Session-Id", sid)
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                try:
                    msg = json.loads(raw or "{}")
                except ValueError:
                    msg = {}
                calls.append({"headers": dict(self.headers), "msg": msg})

                if (self.headers.get("X-Tencent-Meeting-Token") or "") != "TOK-STUB":
                    return self._send({"jsonrpc": "2.0", "id": msg.get("id"),
                                       "error": {"code": -32001, "message": "invalid token"}},
                                      status=401)

                method = msg.get("method")
                if method == "initialize":
                    return self._send(
                        {"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                            "protocolVersion": "2024-11-05",
                            "serverInfo": {"name": "wemeet-open", "version": "stub-1"},
                            "capabilities": {"tools": {}},
                        }},
                        sid="sess-1",
                    )
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/list":
                    return self._send({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": [
                        {"name": "create_meeting",
                         "description": "创建一场腾讯会议",
                         "inputSchema": {"type": "object", "properties": {
                             "subject": {"type": "string", "description": "会议主题"},
                             "start_time": {"type": "string", "description": "开始时间"},
                             "duration_minutes": {"type": "integer", "description": "时长（分钟）"},
                         }, "required": ["subject", "start_time"]}},
                        {"name": "list_meetings", "description": "查我的会议",
                         "inputSchema": {"type": "object", "properties": {
                             "keyword": {"type": "string"}}}},
                        {"name": "get_transcript", "description": "取会议录制转写",
                         "inputSchema": {"type": "object", "properties": {
                             "meeting_code": {"type": "string"}}}},
                        {"name": "schedule_meeting", "description": "建会",
                         "inputSchema": {"type": "object", "required": ["subject"], "properties": {
                             "subject": {"type": "string"},
                             "start_time": {"type": "string"},
                             "end_time": {"type": "string"},
                             "time_zone": {"type": "string"},
                             "_client_info": {"type": "object"}}}},
                        {"name": "get_records_list", "description": "录制列表",
                         "inputSchema": {"type": "object", "properties": {
                             "start_time": {"type": "string"}, "end_time": {"type": "string"},
                             "meeting_id": {"type": "string"},
                             "_client_info": {"type": "object"}}}},
                        {"name": "get_transcripts_details", "description": "转写详情",
                         "inputSchema": {"type": "object", "required": ["record_file_id", "pid"],
                                          "properties": {
                             "record_file_id": {"type": "string"},
                             "pid": {"type": "string"},
                             "meeting_id": {"type": "string"},
                             "_client_info": {"type": "object"}}}},
                    ]}})
                if method == "tools/call":
                    name = (msg.get("params") or {}).get("name")
                    args = (msg.get("params") or {}).get("arguments") or {}
                    # 真服务端是三层信封：content[].text = {_meta, data:{status_code, body}}
                    def envelope(body_obj):
                        inner = json.dumps({"_meta": {"hints": []},
                                            "data": {"status_code": 200,
                                                     "headers": {"Date": "Thu, 12 Nov 2026"},
                                                     "body": json.dumps(body_obj, ensure_ascii=False)}},
                                           ensure_ascii=False)
                        return self._send({"jsonrpc": "2.0", "id": msg.get("id"), "result": {
                            "content": [{"type": "text", "text": inner}]
                        }})

                    if name == "create_meeting":
                        return envelope({"meeting_info_list": [{
                            "meeting_code": "424242",
                            "join_url": "https://meeting.tencent.com/dm/stub",
                        }]})
                    if name == "schedule_meeting":
                        CALLS_BOX["schedule_args"] = args
                        return envelope({"meeting_info_list": [{
                            "meeting_id": "1125",
                            "meeting_code": "424242",
                            "join_url": "https://meeting.tencent.com/dm/stub",
                            "subject": args.get("subject"),
                        }]})
                    if name == "get_records_list":
                        CALLS_BOX["records_args"] = args
                        return envelope({"record_meeting_list": [{
                            "meeting_id": args.get("meeting_id") or "1125",
                            "record_files": [{"record_file_id": "99001", "record_type": 3}],
                        }]})
                    if name == "get_transcripts_details":
                        CALLS_BOX["transcript_args"] = args
                        return envelope({"minutes": {"paragraphs": [
                            {"start_time": 0, "speaker_info": {"user_name": "张局长"},
                             "sentences": [{"text": f"请市住建局牵头管线迁改，{due_phrase}前完成。"}]},
                            {"start_time": 62000, "speaker_info": {"user_name": "李主任"},
                             "sentences": [{"text": "同意，按这个办。"}]},
                        ]}})
                    if name == "get_transcript":
                        return envelope({"transcript": TXT})
                    return envelope({"ok": True})
                return self._send({"jsonrpc": "2.0", "id": msg.get("id"),
                                   "error": {"code": -32601, "message": f"no method {method}"}}, status=404)

        # 时限必须相对今天算：写死「11 月 20 日」的话，演示钟一走过那天，commit 就会
        # 因「时限早于今天」被拒，后面「已落督办就拒绝换原文」就成了假通过。
        due = date.today() + timedelta(days=10)
        due_iso = due.isoformat()
        due_phrase = f"{due.month} 月 {due.day} 日"
        TXT = ("以下为腾讯会议录制转写原文：\n"
               f"[00:00:00] 张局长：请市住建局牵头管线迁改，{due_phrase}前完成。\n"
               "[00:01:02] 李主任：同意，按这个办。")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), McpStub)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        cfg_path.write_text(json.dumps({
            "enabled": True,
            "token": "TOK-STUB",
            "url": f"http://127.0.0.1:{port}/mcp/wemeet-open/v1",
        }), encoding="utf-8")
        os.environ["OCGOV_WEMEET_CONFIG"] = str(cfg_path)
        check("有 Token 就 ready()", wm_mod.ready() is True, "")

        # ---- 协议：握手 → 工具清单 ----
        tools_res = wm_mod.list_tools()
        check("tools/list 拿到 6 个工具",
              tools_res.get("ok") is True and len(tools_res.get("tools") or []) == 6, str(tools_res)[:200])
        names = [t["name"] for t in tools_res["tools"]]
        check("工具名不被改写", "create_meeting" in names and "get_transcript" in names, str(names))
        create = next(t for t in tools_res["tools"] if t["name"] == "create_meeting")
        check("工具带 description", "创建" in create["description"], create["description"])
        check("工具带 inputSchema（界面靠它渲染表单）",
              (create["input_schema"].get("properties") or {}).get("subject", {}).get("type") == "string",
              str(create["input_schema"])[:160])
        check("服务端名字带回来", (tools_res.get("server") or {}).get("name") == "wemeet-open",
              str(tools_res.get("server")))

        init = calls[0]["msg"]
        check("先 initialize 再列工具", init.get("method") == "initialize", str(init)[:120])
        h = {k.lower(): v for k, v in calls[0]["headers"].items()}
        check("带 X-Tencent-Meeting-Token", h.get("x-tencent-meeting-token") == "TOK-STUB", "")
        check("带 X-Skill-Version", bool(h.get("x-skill-version")), "")
        check("Accept 同时要 JSON 与 SSE", "text/event-stream" in (h.get("accept") or ""), h.get("accept"))
        list_calls = [c for c in calls if c["msg"].get("method") == "tools/list"]
        check("握手后把 Mcp-Session-Id 回传",
              bool(list_calls) and (list_calls[0]["headers"].get("Mcp-Session-Id") or "") == "sess-1",
              str(list_calls[0]["headers"].get("Mcp-Session-Id")) if list_calls else "")

        n_before = len([c for c in calls if c["msg"].get("method") == "tools/list"])
        wm_mod.list_tools()
        wm_mod.list_tools()
        n_after = len([c for c in calls if c["msg"].get("method") == "tools/list"])
        check("工具清单有缓存（不每次都打网络）", n_after == n_before, f"{n_before} -> {n_after}")
        wm_mod.list_tools(fresh=True)
        check("fresh=True 会强制重取",
              len([c for c in calls if c["msg"].get("method") == "tools/list"]) == n_after + 1, "")

        # ---- 调用 + 认结果 ----
        made = wm_mod.call_tool("create_meeting", {"subject": "冒烟测试会", "start_time": "2026-11-20 09:00"})
        check("调工具拿到文本", made.get("ok") is True and "424242" in str(made.get("text")), str(made)[:160])
        online = wm_mod.extract_online(made.get("payload")) or {}
        check("认得出会议号与入会链接",
              online.get("meeting_code") == "424242" and online.get("join_url", "").startswith("https://"),
              str(online))

        got = wm_mod.call_tool("get_transcript", {"meeting_code": "424242"})
        text = wm_mod.extract_text(got.get("payload"))
        check("认得出会议原文", "管线迁改" in text and len(text) > 40, text[:60])

        # 认结果必须谨慎：认错会议号会往主档写一个进不去的号，认错文本会让引文闸
        # 把「成功」两个字当会议记录
        check("没有会议号字段就不硬认", wm_mod.extract_online({"ok": True, "id": "9", "code": "7"}) is None, "")
        check("短文本不当原文", wm_mod.extract_text({"summary": "成功"}) == "", "")

        # ---- 落库：会议号 / 原文 ----
        plan = mt_ledger.create("冒烟线上会", "", held_at="2026-11-20 09:00", kind="plan",
                                attendees=["市住建局"])
        bound = mt_ledger.set_online(plan["id"], {**online, "subject": "冒烟测试会"})
        check("会议号写进主档",
              bound.get("ok") is True and bound["meeting"]["online"]["meeting_code"] == "424242",
              str(bound)[:160])
        brf = mt_ledger.brief(mt_ledger.get(plan["id"]))
        check("brief 带出 online（列表页要用）", (brf.get("online") or {}).get("meeting_code") == "424242", "")
        notice = mt_notice.build(mt_ledger.get(plan["id"]))
        check("会议通知带腾讯会议会议号", "424242" in notice["text"], "")
        check("会议通知单列「线上参会」一节", "线上参会" in notice["text"], "")
        check("有线上会议就不再报「没有地点」",
              not any("没有会议地点" in w for w in notice["warnings"]), str(notice["warnings"]))

        manual = mt_ledger.create("手工原文的会", "一、人工写的原文。", held_at="2026-11-19 09:00")
        refused = mt_ledger.set_transcript(manual["id"], text, record_file_id="RF-TRANS")
        check("手工原文不被转写覆盖",
              refused.get("ok") is False and "手工" in str(refused.get("error")), str(refused))

        saved = mt_ledger.set_transcript(plan["id"], text, record_file_id="RF-TRANS")
        after = mt_ledger.get(plan["id"])
        check("转写落成原文", saved.get("ok") is True and after["text"] == text, "")
        check("落原文后不再是待召开",
              after["kind"] == "record" and after["status"] == "draft", f"{after['kind']}/{after['status']}")
        check("原文来源标成 wemeet", after.get("text_source") == "wemeet", str(after.get("text_source")))

        parsed = {"model_ref": "test/fake", "warnings": [], "items": [{
            "title": "完成管线迁改", "assignee": "市住建局", "deadline": None,
            "standard": "管线全部入地", "quote": f"请市住建局牵头管线迁改，{due_phrase}前完成。",
            "confidence": "low", "verify": {"status": "needs_review", "issues": []},
        }]}
        mt_ledger.save_parse(plan["id"], parsed)
        again = mt_ledger.set_transcript(plan["id"], text + "\n补一句。", record_file_id="RF-TRANS")
        again_m = mt_ledger.get(plan["id"])
        check("重拉转写会重置上次抽出的事项",
              again.get("ok") is True and again.get("replaced_items") == 1, str(again)[:200])
        check("重置后回到待解析", again_m["status"] == "draft" and not again_m["items"], "")

        locked_meeting = mt_ledger.create("已交办的会", "", held_at="2026-11-18 09:00", kind="plan")
        mt_ledger.set_transcript(locked_meeting["id"], text)
        mt_ledger.save_parse(locked_meeting["id"], {"model_ref": "t/f", "warnings": [], "items": [{
            "title": "完成管线迁改", "assignee": "市住建局", "deadline": due_iso,
            "standard": "管线全部入地", "quote": f"请市住建局牵头管线迁改，{due_phrase}前完成。",
            "confidence": "low", "verify": {"status": "ok", "issues": []},
        }]})
        locked_m = mt_ledger.get(locked_meeting["id"])
        mt_ledger.commit(locked_meeting["id"], [locked_m["items"][0]["id"]])
        locked = mt_ledger.set_transcript(locked_meeting["id"], text + "改一版")
        check("已落督办就拒绝换原文",
              locked.get("ok") is False and "督办" in str(locked.get("error")), str(locked))

        # ---- 错误映射：Token 被拒要单独说 ----
        os.environ["OCGOV_WEMEET_TOKEN"] = "BAD-TOKEN"
        bad = wm_mod.list_tools(fresh=True)
        check("Token 被拒映射成 wemeet_auth（不冒充网络故障）",
              bad.get("ok") is False and bad.get("error") == "wemeet_auth", str(bad)[:160])
        os.environ.pop("OCGOV_WEMEET_TOKEN", None)

        # ---- SSE：服务端按 event-stream 回也要能解析 ----
        sse = (
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":77,"result":{"tools":[{"name":"x"}]}}\n\n'
        )
        parsed_sse = wm_mod._parse_body(sse, "text/event-stream", 77)
        check("SSE 帧能解析出 JSON-RPC", isinstance(parsed_sse, dict)
              and (parsed_sse.get("result") or {}).get("tools"), str(parsed_sse)[:120])
        plain = wm_mod._parse_body('{"jsonrpc":"2.0","id":1,"result":{}}', "application/json", 1)
        check("普通 JSON 也能解析", isinstance(plain, dict) and plain.get("id") == 1, "")
        # ---- 预设动作：参数拼装在服务端 ----
        plan2 = mt_ledger.create("预设动作用的会", "", held_at="2026-11-22 14:30", kind="plan")
        made2 = wm_mod.preset_schedule(plan2)
        check("一键建会成功并认出会议号",
              made2.get("ok") is True and (made2.get("online") or {}).get("meeting_code") == "424242",
              str(made2)[:200])
        sched = CALLS_BOX.get("schedule_args") or {}
        check("时间按 ISO 8601 传（不是时间戳）",
              str(sched.get("start_time", "")).startswith("2026-11-22T14:30:00")
              and str(sched.get("end_time", "")).endswith("+08:00"), str(sched)[:160])
        check("建会传了主题与时区",
              sched.get("subject") == "预设动作用的会" and sched.get("time_zone") == "Asia/Shanghai",
              str(sched)[:160])
        check("声明了 _client_info 的工具会自动补上",
              isinstance(sched.get("_client_info"), dict), str(sched)[:160])

        tr2 = wm_mod.preset_transcript({**mt_ledger.get(plan2["id"]),
                                        "online": {"meeting_id": "1125"}})
        check("一键取纪要串联了 record_file_id",
              tr2.get("ok") is True and tr2.get("record_file_id") == "99001", str(tr2)[:200])
        check("转写详情带了必填的 pid",
              str((CALLS_BOX.get("transcript_args") or {}).get("pid")) == "0",
              str(CALLS_BOX.get("transcript_args"))[:160])
        check("转写被拼成「发言人：正文」",
              "张局长：请市住建局牵头管线迁改" in str(tr2.get("transcript")), str(tr2.get("transcript"))[:120])
        check("取纪要时把会议 ID 带进录制查询",
              str((CALLS_BOX.get("records_args") or {}).get("meeting_id")) == "1125",
              str(CALLS_BOX.get("records_args"))[:160])

        # 信封剥离：真返回里 body 是**字符串套 JSON**，剥不干净会把 headers 当原文
        nested = {"_meta": {}, "data": {"status_code": 200,
                                         "headers": {"Date": "Thu, 12 Nov 2026"},
                                         "body": json.dumps({"total_count": 3})}}
        check("信封能剥到业务 body",
              (wm_mod._payload_of(json.dumps(nested)) or {}).get("total_count") == 3, "")
        check("剥不动的原样返回，不炸", wm_mod._payload_of("not json") == "not json", "")

    finally:
        if srv is not None:
            srv.shutdown()
        if old_cfg is None:
            os.environ.pop("OCGOV_WEMEET_CONFIG", None)
        else:
            os.environ["OCGOV_WEMEET_CONFIG"] = old_cfg
        if old_tok is None:
            os.environ.pop("OCGOV_WEMEET_TOKEN", None)
        else:
            os.environ["OCGOV_WEMEET_TOKEN"] = old_tok
        os.environ.update(proxy_env)

    # ---- 前端接线：删掉不会报错，只会让功能静默消失 ----
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("会议详情有「腾讯会议」入口", 'id="mtWmOpen"' in html, "")
    check("工具面板存在", 'id="wmToolModal"' in html and "function openWmPanel(" in html, "")
    check("参数表单按 inputSchema 渲染", "tool.input_schema" in html or "input_schema" in html, "")
    check("调用走 /api/wemeet/call", "/api/wemeet/call" in html, "")
    check("落库单独一个动作", "async function wmApply(" in html, "")
    check("没配置时把缺项写在页面上", "腾讯会议未配置" in html, "")
    check("配置说明并进「腾讯会议」面板，不再单开弹窗",
          "function wmCfgHtml(" in html and 'id="wmCfgModal"' not in html, "")
    check("详情页不再另挂「腾讯会议配置」小链接", 'id="mtWmCfg"' not in html, "")
    check("面板里教人去哪拿 Token", "ai-skill.html" in html or "auth_url" in html, "")
    check("列表项标出线上会议", 'title="已绑定腾讯会议"' in html, "")


def test_knowledge() -> None:
    """知识库：口径 / 事项 / 会议原文。

    这里最值钱的一条是「引句必须逐字出现在会议原文中」——知识库一旦开始转述，
    「依据」就变成了第二手说法，和模型编造只差一个自以为是的程度。
    """
    print("\n[13] 知识库：口径 / 事项 / 会议原文可核")
    import ask
    import knowledge as kb
    import llm as llm_mod
    import mockdata as md_mod
    import people as people_mod

    mayor = people_mod.meta("mayor")
    bureau = people_mod.meta("bureau")

    # 自己造数据：不依赖前面几个测试留下了什么，单跑这一段也能过
    today = ov.today()
    a = ov.create_item(
        title="知识库测试·生态环境局事项",
        assignee="市生态环境局",
        deadline=(today + timedelta(days=6)).isoformat(),
        standard="有可核验结果",
    )
    b = ov.create_item(
        title="知识库测试·住建局事项",
        assignee="市住建局",
        deadline=(today + timedelta(days=4)).isoformat(),
        standard="有可核验结果",
    )

    text = (
        "一、会议议定：由市生态环境局负责，12月28日前完成冬季河道巡查并建立问题台账。\n"
        "二、会议要求市城管局加快雪天道路清扫预案报备。"
    )
    mk = mt_ledger.create(
        "知识库检索测试会",
        text,
        held_at="2026-11-01 09:00",
        host="市长",
        attendees=["市生态环境局", "市城管局"],
    )
    mt_ledger.save_parse(
        mk["id"],
        {
            "items": [
                {
                    "title": "完成冬季河道巡查并建立问题台账",
                    "assignee": "市生态环境局",
                    "deadline": "2026-12-28",
                    "quote": "由市生态环境局负责，12月28日前完成冬季河道巡查并建立问题台账",
                    "confidence": "high",
                }
            ]
        },
    )

    idx = kb.index(mayor)
    kinds = {e["kind"] for e in idx}
    check("索引覆盖四类来源", kinds == {"metric", "oversight", "meeting", "decision"}, str(sorted(kinds)))
    no_src = [e["id"] for e in idx if not (e["source"].get("department") and e["source"].get("report"))]
    check("索引每条都带得出出处", not no_src, str(no_src[:3]))

    # 口径必须是字典原样搬运。知识库一旦「顺一下句子」，纸面和口径说明就对不上，
    # 而这种不一致在人工核对时几乎查不出来。
    meta_gy = md_mod.get_metric("GY_VA_GROWTH")
    ent = next(e for e in idx if e["kind"] == "metric" and e["id"] == "GY_VA_GROWTH")
    check("口径原样搬运，不是改写", ent["quote"] == meta_gy["definition"], "")

    dec = [e for e in idx if e["kind"] == "decision" and e["id"].startswith(mk["id"])]
    check("议定事项单独成条", len(dec) == 1, f"实际 {len(dec)}")
    if dec:
        check("议定条目带原文引句", bool(dec[0]["quote"]), "")
        check("引句逐字出现在会议原文中", dec[0]["quote"] in text, dec[0]["quote"])

    # 检索：俗称、短词、无关问题
    check("俗称能命中（环保局 → 生态环境局）", bool(kb.search("环保局那件事", mayor)), "")
    check("全称也能命中", bool(kb.search("生态环境局", mayor)), "")
    check("短查询仍能命中（筛查 只有一个二字组）", bool(kb.search("筛查", mayor)), "")
    check("只对上一个通用词不算命中", kb.answer("火星基地建设情况", mayor)["refused"], "")
    check("无关问题不硬凑", kb.answer("今天晚上吃什么", mayor)["refused"], "")

    # 向量分卡在阈值下沿时的消歧规则。这里是整段唯一不依赖模型文件的地方：
    # 直接把 `_vector_scores` 换成假的，所以装没装 fastembed、模型有没有下载，
    # 断言结果都一样。
    #
    # 背景（都是实测值）：「上次开会定了什么」对正确的常务会议记录余弦 0.540，
    # 对无关的「平台数据接入」0.528，差 0.012 —— 单一阈值必然误伤一边。所以
    # 灰度区（0.50~0.55）改成要求字面佐证：前者问句二字组覆盖 0.50，后者只落在
    # 「数据」这个通用词上覆盖 0.25。
    gray_entries = [
        {
            "id": "gray-yes",
            "title": "市政府第14次常务会议",
            "text": "会议议定：由市住建局牵头完成管线迁改和路面恢复，验收标准为管线全部入地。",
            "kind": "meeting",
            "unit": "",
            "quote": "",
            "when": "2026-11-02",
        },
        {
            "id": "gray-no",
            "title": "城市运行管理服务平台数据接入",
            "text": "平台接入各条线业务数据，完成数据归集与共享交换。",
            "kind": "oversight",
            "unit": "",
            "quote": "",
            "when": "2026-11-02",
        },
    ]
    orig_scores, orig_avail = kb._vector_scores, kb.embedding.embedding_available
    kb.embedding.embedding_available = lambda: True  # type: ignore[assignment]
    kb._vector_scores = lambda q, es: {  # type: ignore[assignment]
        "gray-yes": 0.540,
        "gray-no": 0.528,
    }
    try:
        g_hits = kb.search_in(gray_entries, "上次开会定了什么")
        g_ids = {h["id"] for h in g_hits}
    finally:
        kb._vector_scores = orig_scores  # type: ignore[assignment]
        kb.embedding.embedding_available = orig_avail  # type: ignore[assignment]
    check("灰度区：向量分勉强 + 字面强力佐证 → 放行", "gray-yes" in g_ids, str(g_ids))
    check("灰度区：向量分勉强但只有通用词 → 挡住", "gray-no" not in g_ids, str(g_ids))

    # 向量分连灰度区都进不去时，字面分再高也不放行（这条挡的是「调低阈值救召回」）
    kb.embedding.embedding_available = lambda: True  # type: ignore[assignment]
    kb._vector_scores = lambda q, es: {"gray-yes": 0.434, "gray-no": 0.434}  # type: ignore[assignment]
    try:
        g_low = kb.search_in(gray_entries, "上次开会定了什么")
    finally:
        kb._vector_scores = orig_scores  # type: ignore[assignment]
        kb.embedding.embedding_available = orig_avail  # type: ignore[assignment]
    check("灰度区以下一律不召回（字面再强也不行）", not g_low, str([h["id"] for h in g_low]))

    # 记录类字面锚点：撞上一个通用政策词（如「十五五」拆出 十五/五五，覆盖 0.1818）
    # 不能让会议记录蹭进「总结规划要点」这类资料库问题。用假向量分复现，不依赖模型。
    anchor_entries = [
        {
            "id": "MT-weak",
            "title": "市政府经济运行分析会",
            "text": "会议指出，今年是“十五五”开局之年，完成全年目标既是经济工作任务，更是必须扛起的政治责任。",
            "kind": "meeting",
            "unit": "",
            "quote": "",
            "when": "2026-11-25",
        },
        {
            "id": "DB-real",
            "title": "入河排污口排查",
            "text": "入河排污口排查整治任务，按期完成。",
            "kind": "oversight",
            "unit": "",
            "quote": "",
            "when": "2026-11-20",
        },
    ]
    kb.embedding.embedding_available = lambda: True  # type: ignore[assignment]
    kb._vector_scores = lambda q, es: {"MT-weak": 0.5642, "DB-real": 0.75}  # type: ignore[assignment]
    try:
        weak_hits = kb.search_in(anchor_entries, "帮我总结十五五数建设规划要点")
        real_hits = kb.search_in(anchor_entries, "排污口的事办到哪了")
    finally:
        kb._vector_scores = orig_scores  # type: ignore[assignment]
        kb.embedding.embedding_available = orig_avail  # type: ignore[assignment]
    check(
        "通用政策词不能让会议记录蹭进总结题",
        not any(h["id"] == "MT-weak" for h in weak_hits),
        str([h["id"] for h in weak_hits]),
    )
    check(
        "锚点收紧不误伤真正的记录命中（排污口）",
        any(h["id"] == "DB-real" for h in real_hits),
        str([h["id"] for h in real_hits]),
    )

    # 可选向量加速层：numpy 在时走矩阵乘，结果必须与逐条点积一致；不在时返回
    # None 让调用方退回原循环。两条都钉住，是因为它决定「快不快」，不该决定「准不准」。
    import fastvec

    if fastvec.available():
        import math as _math
        import struct as _struct

        vecs = [[1.0, 0.0, 0.0], [0.0, 2.0, 0.0], [1.0, 1.0, 0.0], [0.2, 0.1, 0.9]]
        blobs = [_struct.pack("<3f", *v) for v in vecs]
        mat = fastvec.from_blobs(blobs, 3)
        query = [1.0, 0.5, 0.2]
        got = fastvec.top(mat, query, 3)
        qn = _math.sqrt(sum(x * x for x in query))
        ref = sorted(
            (
                (i, sum(a * b for a, b in zip(query, v))
                    / (qn * (_math.sqrt(sum(x * x for x in v)) or 1.0)))
                for i, v in enumerate(vecs)
            ),
            key=lambda x: x[1],
            reverse=True,
        )
        check("向量加速：可用时返回结果", bool(got), str(got))
        check(
            "向量加速：top-k 与逐条点积一致",
            [i for i, _ in got] == [i for i, _ in ref[:3]]
            and max(abs(s - r) for (_, s), (_, r) in zip(got, ref[:3])) < 1e-6,
            f"{got} vs {ref[:3]}",
        )
        check("向量加速：维度对不上时降级", fastvec.from_blobs(blobs, 2) is None, "")
        check("向量加速：空批次降级", fastvec.from_blobs([], 3) is None, "")
        orig_np = fastvec._np
        fastvec._np = None
        try:
            check(
                "向量加速：numpy 不在时返回 None",
                fastvec.from_blobs(blobs, 3) is None and fastvec.top(mat, query, 3) is None,
                "",
            )
        finally:
            fastvec._np = orig_np

    warmed = kb.warm(mayor)
    check(
        "知识库可预热（首问不必等冷启动）",
        warmed.get("ok") is True or not kb.embedding.embedding_available(),
        str(warmed),
    )

    # 文档向量缓存：同一份语料连查两次，第二次不该再把每条正文过一遍模型。
    # 这条钉的是「知识库检索 3.5 秒」的根因——不缓存时每次请求都要全量编码。
    # 没有装 fastembed 的机器上向量这条路本来就不走，跳过。
    if kb.embedding.embedding_available():
        import embedding as emb_mod

        seen: list[tuple[int, int | None]] = []
        orig_embed = emb_mod.embed

        def counting(texts, *, batch_size=None):
            seen.append((len(texts), batch_size))
            return orig_embed(texts, batch_size=batch_size)

        emb_mod.embed = counting  # type: ignore[assignment]
        try:
            kb._VEC_CACHE.clear()
            vec_entries = kb.index(mayor)
            kb._vector_scores("停车", vec_entries)
            first = list(seen)
            seen.clear()
            again = kb._vector_scores("停车", vec_entries)
            second = list(seen)
        finally:
            emb_mod.embed = orig_embed  # type: ignore[assignment]
        check(
            "向量缓存：首次把语料整体编码一遍",
            bool(first) and first[0] == (1, None) and sum(n for n, _ in first) >= len(vec_entries),
            str(first[:3]),
        )
        check(
            "向量缓存：正文按小批编码（batch_size=1）",
            any(b == 1 for n, b in first if n > 1),
            str(first[:3]),
        )
        check("向量缓存：第二次只编码问句", second == [(1, None)], str(second))
        check("向量缓存：命中缓存后结果仍算得出来", bool(again), str(len(again or {})))

    # 身份收窄：住建局那件只在市长眼里，局长看不到
    ids_bureau = {e["id"] for e in kb.index(bureau) if e["kind"] == "oversight"}
    check("知识库按身份收窄", b["item_id"] not in ids_bureau, f"局长索引里有 {b['item_id']}")
    check("本单位事项在自己索引里", a["item_id"] in ids_bureau, f"局长索引 {sorted(ids_bureau)[:4]}")

    # 回放裁剪
    hit = kb.search("入河排污口", mayor, 1) or kb.search("河道巡查", mayor, 1)
    check("构造的会可被检索到", bool(kb.search("河道巡查", mayor)), "")
    if hit:
        meta = kb.to_meta(hit)
        check("回放裁剪去掉 score", "score" not in meta[0], str(sorted(meta[0])))
        check("回放保留跳转与引句", bool(meta[0].get("ref")) and "quote" in meta[0], str(sorted(meta[0])))

    # 清单（知识库页面）：和检索是两件事 —— 不设阈值、不打分、一条都不漏。
    # 翻目录时漏一条，看到的是「库里没有」，而不是「没搜到」。
    rows = kb.browse(mayor)
    check("browse 返回全部条目", len(rows) == len(kb.index(mayor)), f"{len(rows)} vs {len(kb.index(mayor))}")
    check("browse 覆盖全部类型", {"metric", "oversight"} <= {r["kind"] for r in rows}, "")
    check("browse 不带分数", all("score" not in r for r in rows), "")
    only_metric = kb.browse(mayor, "metric")
    check("browse 可按类型收窄", bool(only_metric) and all(r["kind"] == "metric" for r in only_metric), "")
    check("browse 不掉条目", len(only_metric) == len([r for r in rows if r["kind"] == "metric"]), "")

    # 编号命中不看阈值。贴一个台账编号进搜索框，语义余弦只有 0.2 上下、
    # 字面覆盖率也低，按阈值走会被整条挡掉 —— 表现为「明明有这个编号却搜不到」。
    probe = {"kind": "oversight", "id": "DB2026-0033"}
    check("编号命中被识别", kb._id_hit("db2026-0033 现在怎么样", probe) and not kb._id_hit("入河排污口", probe), "")
    check("会议号命中放行它的议定事项", kb._id_hit("MT2026-0002", {"kind": "decision", "id": "MT2026-0002#MI-01"}), "")

    # 问数分支：什么话术算「问事项」
    check("事项类话术被识别", ask._wants_matter("环保局那件事办到哪了"), "")
    check("数值类话术不被误判为事项", not ask._wants_matter("规上工业增加值是多少"), "")
    check("口径类话术不被误判为事项", not ask._wants_matter("空气质量优良天数比例怎么算"), "")

    # 真跑一次，模型关掉走规则：问的是事项，绝不能答出一个数值
    orig = llm_mod.available
    llm_mod.available = lambda: False
    try:
        r = ask.ask("河道巡查那件事办到哪了", person_id="mayor")
    finally:
        llm_mod.available = orig
    check("事项类问题走知识库", r.get("intent") == "knowledge", str(r.get("intent")))
    check("事项类问题不返回数值", not (r.get("facts") or []), str(r.get("facts"))[:80])
    check("知识库答案带条目", bool(r.get("knowledge")), "")

    # 前端静态约定：类名统一 kb- 前缀（.brand 撞过顶栏 display:flex，代价是一次截图）
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("前端有知识库渲染函数", "function kbBlock(" in html, "")
    check("前端回放带上知识库条目", "knowledge: meta.knowledge" in html, "")
    check("知识库卡片样式存在", ".kb-item{" in html and ".kb-kind{" in html, "")
    check("知识库类名不与既有选择器同名", ".kb-item{" in html and not re.search(r"^\.item\{", html, re.M), "")
    check("知识库卡片可跳回出处", "data-kbref" in html, "")
    # 出处改成和指标出处同款小标签（.src-pill），不再铺整块原文卡片
    check(
        "知识库出处用同款小标签",
        'class="src-pill kb-kind' in html and 'class="src-pill kb-title' in html,
        "",
    )
    # showOvItem 只渲染不打开弹窗，用它会出现「点了没反应」
    check("跳转用 openOversight 而非 showOvItem", 'return openOversight(id)' in html, "")

    # 知识库清单页：左边目录、右边原文、顶端检索，只读
    check("知识库清单页存在", 'id="kbModal"' in html and 'id="kbList"' in html and 'id="kbMain"' in html, "")
    check("知识库清单页有顶栏入口", 'data-tool="kb"' in html, "")
    check("清单页用自己的类名前缀", ".kl-box{" in html and ".kl-meta{" in html, "")
    # 清单页复用 ov-* 骨架，但类名必须和对话卡片那套 kb-* 分开：两套同名时后定义的
    # 会静默盖掉前面的，页面上表现为「对话里的条目卡片突然变样」，而这种错不会报错。
    check("清单页不覆盖对话卡片样式", ".kl-kind{" in html and ".kb-item{" in html and ".kb-title{" in html, "")
    # 知识库和上传文档合成一页：chips 里必须有 doc 这一类，否则文件进了库也看不见
    check("清单页有「上传文档」一类", '{ id: "doc", label: "上传文档" }' in html, "")
    # 文件类的 chip 跟服务端给的归类走（分类库上挂 kind/label）。钉住这条，是因为
    # 硬编码一份 chip 列表也能跑通 —— 但那样服务端新加的归类在页面上永远不出现，
    # 文件全挤在「上传文档」里，用户只能靠标题猜。
    check(
        "文件类 chip 跟服务端的归类走",
        "const KB_CHIPS" in html and "d.doc_kinds" in html and "KB_IS_DOC" in html,
        "前端只认 doc 的话，新加的「重点领域」这类 chip 永远不出现",
    )
    # 混排的代价是「看不出这条是系统记录还是自己传的文件」。翻目录时按来源
    # 分组，组头明确写出来；上传入口的名字也要落到「入库」这个归宿上。
    check(
        "清单按来源分组，上传入口在「管理库」菜单里",
        "function kbSrc(" in html and 'class="kl-group"' in html
        and 'data-mgra="upload"' in html and "上传文档入库" in html,
        "两路混排又不说来源，用户分不清标题里哪些是自己传的",
    )
    # 上传文档并进知识库：写入口就在这一页（顶栏按钮 + 面板），不再有独立的
    # 「上传文档」弹窗。两个入口时用户会以为库只有清单里那几条，找不到自己传的文件。
    check(
        "上传文档并入知识库，不再有独立弹窗",
        'id="kbMgr"' in html
        and 'id="ragModal"' not in html
        and "function renderRagPanel(" not in html
        and "async function openKbUpload(" in html
        and 'data-kbjump="upload"' in html,
        "",
    )
    # 上传面板和清单共用右半边：loadKb 必须尊重 pane 标记，否则一次后台刷新
    # 会把正在填的上传面板顶成某篇原文（只在点开上传时出现，不点看不到）。
    check(
        "清单刷新不覆盖上传面板",
        'KB.pane = "upload"' in html and 'if (opts.keepMain || KB.pane === "upload") return;' in html,
        "",
    )
    # 写操作都在知识库里：文档可就地删，分类库可建可删
    check(
        "文档可就地删除",
        'data-kbdocdel=' in html and "async function deleteKbDoc(" in html,
        "",
    )
    check(
        "分类库可就地新建与删除",
        "async function createKbBase(" in html and 'data-kbupdel=' in html,
        "",
    )
    # 上传必须分块转 base64：String.fromCharCode(...bytes) 在 9MB 文件上会
    # 撑爆调用栈（参数展开上限约 12 万），表现是「选了大文件没反应」。
    check(
        "上传按块拼 base64",
        "String.fromCharCode.apply(null, bytes.subarray(" in html
        and "String.fromCharCode(...new Uint8Array" not in html,
        "",
    )
    # 文档预览是阅读视图：文件头 + 章节正文，不是四个固定字段的格子。
    # 章节和 PDF 页面图都挂 data-doc-anchor —— 同一个锚点值两种视图通用，
    # 命中跳转才不用为两种视图各写一套。
    check(
        "文档预览按章节渲染",
        'id="kbDocBody"' in html
        and "function renderDocReader(" in html
        and 'data-doc-anchor=' in html,
        "",
    )
    check(
        "命中章节可跳转",
        'data-dochit=' in html and "function scrollDocTo(" in html,
        "",
    )
    check("文档预览向阅读视图取数", "/doc?doc=" in html, "")


def test_notify() -> None:
    """消息提醒：只搬运、按天去重、发送失败不影响站内信。

    最要紧的两条：
    - 每条提醒都能顺着 ref 回到台账 / 会议 / 指标。回不去就是第二份真相；
    - 外发闸门（静默时段 / 重复批次 / 无通道）真的拦得住，且只发紧急与重要。
      闸门失灵比不发更糟：群里一天被刷十条，第二周所有人都会把机器人屏蔽掉。
    """
    print("[16] 消息提醒")
    import notify

    now = ov._now()
    view = notify.build("mayor", now=now)
    check(
        "提醒带完整结构",
        all(k in view for k in ("notes", "groups", "rules", "channels", "unread", "next", "basis")),
        str(list(view))[:90],
    )
    check("提醒带规则表", len(view["rules"]) >= 6, str(len(view["rules"])))
    check("提醒有内容可测", view["total"] > 0, "种子台账里应至少有一条逾期或临期")

    # 提醒是派生视图：生成一百次也不能改台账。改了就成了第二个写入点。
    before = {i["id"]: (i["status"], i["progress"]) for i in ov.list_items()}
    for _ in range(3):
        notify.build("mayor", now=now)
    after = {i["id"]: (i["status"], i["progress"]) for i in ov.list_items()}
    check("生成提醒不改台账", before == after, "")

    orphan = []
    for n in view["notes"]:
        r = n["ref"]
        if r["type"] == "oversight" and ov.detail(r["id"]) is None:
            orphan.append(n["id"])
        elif r["type"] == "meeting" and mt_ledger.get(r["id"]) is None:
            orphan.append(n["id"])
        elif r["type"] == "metric" and r["id"] not in METRICS:
            orphan.append(n["id"])
    check("每条提醒都能追回出处", not orphan, str(orphan)[:90])

    # 一件事一天只能出现一次：逾期和停滞会同时命中，拆成两条用户得自己对编号
    ov_ids = [n["ref"]["id"] for n in view["notes"] if n["ref"]["type"] == "oversight"]
    check("同一事项只提醒一次", len(ov_ids) == len(set(ov_ids)), str(ov_ids)[:90])

    # id 里带日期桶：同一时刻稳定，跨天重来。这就是「每天提醒一次」的实现方式。
    again = notify.build("mayor", now=now)
    check("同一时刻 id 稳定", [n["id"] for n in again["notes"]] == [n["id"] for n in view["notes"]], "")
    tomorrow = notify.build("mayor", now=now + timedelta(days=1))
    check(
        "跨天重新提醒",
        bool({n["id"] for n in tomorrow["notes"]} - {n["id"] for n in view["notes"]}),
        "第二天没有新 id，说明去重桶没跟着日期走",
    )

    # 推送口径是「承办或协办」，与 detail() 的行级拒绝同一条线：assignee 不在 scope
    # 且 co_assignees 也不相交，才返回 None。只判 assignee 会把协办事项误报成越权 ——
    # DB2026-0031 主办是市发改委、市生态环境局是协办，局长本来就该收到这条提醒。
    BUREAU_UNIT = "市生态环境局"
    bureau = notify.build("bureau", now=now)
    wrong = []
    for n in bureau["notes"]:
        if n["ref"]["type"] != "oversight":
            continue
        one = ov.detail(n["ref"]["id"]) or {}
        if one.get("assignee") != BUREAU_UNIT and BUREAU_UNIT not in (one.get("co_assignees") or []):
            wrong.append(n["ref"]["id"])
    check("局长只收到本单位承办或协办的事项", not wrong, str(wrong)[:70])

    if view["notes"]:
        target = view["notes"][0]["id"]
        r = notify.mark_read("mayor", [target])
        check("标已读成功", r.get("ok") is True, str(r)[:70])
        v2 = notify.build("mayor", now=now)
        check("已读后未读数减一", v2["unread"] == view["unread"] - 1, f"{view['unread']} -> {v2['unread']}")
        check("已读不减少提醒条数", v2["total"] == view["total"], f"{view['total']} -> {v2['total']}")
    check("空 id 不等于全部已读", notify.mark_read("mayor", []).get("ok") is False, "")

    # ── 外发 ──────────────────────────────────────────────────────────
    # 静默时段（默认 22:00–07:00）会让所有外发用例变成 quiet_hours，
    # 用真实时钟跑这套测试，晚上 10 点后必然全红。外发用例固定到当天 10:00，
    # 静默时段另用 23:10 单独测 —— 两件事由两段代码各自负责。
    work = now.replace(hour=10, minute=0, second=0, microsecond=0)

    os.environ.pop("OCGOV_NOTIFY_WEBHOOK", None)
    no_chan = notify.dispatch(now=work)
    check("未配通道只记账不报错", no_chan.get("ok") is True and no_chan.get("skipped") == "no_channel", str(no_chan)[:80])

    os.environ["OCGOV_NOTIFY_WEBHOOK"] = "https://qyapi.example.com/cgi-bin/webhook/send?key=SECRET-KEY-1234"
    try:
        quiet = notify.dispatch(now=now.replace(hour=23, minute=10))
        check("静默时段不外发", quiet.get("skipped") == "quiet_hours", str(quiet)[:70])

        pool: list[dict] = []

        def fake_hook(cfg, text, items):
            pool.extend(items)
            return True, ""

        sent = notify.dispatch(now=work, send_hook=fake_hook)
        check("配通道后能发出", sent.get("sent", 0) > 0 and sent.get("delivered") == ["webhook"], str(sent)[:80])
        check("只外发紧急与重要", all(n["level"] in notify._EXTERNAL_LEVELS for n in pool), str([n["level"] for n in pool]))
        check("外发只含督办类", all(n["kind"] == "oversight" for n in pool), str({n["kind"] for n in pool}))
        check("外发正文带台账编号", "台账编号" in (sent.get("text") or ""), "")
        check("外发正文不冒充模型结论", "未经模型改写" in (sent.get("text") or ""), "")

        dup = notify.dispatch(now=work, send_hook=fake_hook)
        check("同批次不重发", dup.get("skipped") == "duplicate", str(dup)[:70])

        def bad_hook(cfg, text, items):
            return False, "HTTP 403 Forbidden"

        failed = notify.dispatch(now=work, send_hook=bad_hook, force=True)
        check("发送失败如实返回", failed.get("ok") is False and bool(failed.get("failed")), str(failed)[:80])
        st = notify.channels_status()
        check("失败原因记进通道状态", st["webhook"]["ok"] is False and "403" in st["webhook"]["error"], str(st["webhook"])[:90])
        check("webhook 地址打码", "SECRET-KEY-1234" not in st["webhook"]["target"], st["webhook"]["target"])
        check("群消息按企微格式", notify.config()["channels"]["webhook"]["format"] == "wecom", "")

        # 发送失败不能连带站内信：提醒还在面板里，这是两件事
        still = notify.build("mayor", now=now)
        check("外发失败不影响站内信", still["total"] == view["total"], f"{view['total']} -> {still['total']}")
        check("未配/失败时如实标注送达", still["channels"]["mode"] == "external", still["channels"]["mode"])
    finally:
        os.environ.pop("OCGOV_NOTIFY_WEBHOOK", None)

    # 规则表上写的节奏必须和代码里的分支对得上：文案和实现分家比没有文案更糟
    src = (ROOT / "core" / "notify.py").read_text(encoding="utf-8")
    missing = [r["id"] for r in notify.RULES if src.count(f'"{r["id"]}"') < 2]
    check("每条规则都有生成分支", not missing, str(missing))

    # ── 通道配置：页面能改，密钥不回落 ──────────────────────────────
    # 这一段把 CONFIG_PATH 换到测试目录，跑完必须还原：否则后面的通道用例会读到
    # 测试写的那份，甚至把真实配置覆盖掉。
    # 重点盯两条 —— 页面只拿到打码值，拿它当新地址提交会把群冲掉；以及写坏一个键
    # 不能让整份文件退回默认值（那会让已配好的通道一起消失）。
    real_cfg = notify.CONFIG_PATH
    test_cfg = TEST_DATA / "notify_cfg_test.json"
    try:
        test_cfg.unlink(missing_ok=True)
        notify.CONFIG_PATH = test_cfg
        os.environ.pop("OCGOV_NOTIFY_WEBHOOK", None)
        r = notify.save_config(
            {"webhook": {"enabled": True, "format": "wecom", "url": "https://qyapi.example.com/x?key=REAL-1"}}
        )
        check("页面能保存群机器人地址", r.get("ok") is True, str(r)[:80])
        check("保存后不用重启就生效", notify.channels_status()["mode"] == "external", "")
        notify.save_config({"webhook": {"enabled": True, "url": ""}})
        saved = json.loads(test_cfg.read_text(encoding="utf-8"))
        check("地址留空不覆盖原值", saved["channels"]["webhook"]["url"].endswith("REAL-1"), str(saved)[:90])
        fs = notify.form_state()
        check(
            "表单回显不给真地址",
            "REAL-1" not in fs["webhook"]["url_hint"] and fs["webhook"]["url_set"] is True,
            fs["webhook"]["url_hint"],
        )
        before = test_cfg.read_text(encoding="utf-8")
        for bad, label in (
            ({"webhook": {"url": "qyapi.example.com/x"}}, "地址没写协议"),
            ({"smtp": {"to": "not-a-mail"}}, "收件人不是邮箱"),
            ({"daily_limit": 999}, "日限额越界"),
            ({"quiet_hours": ["22:00"]}, "静默时段只给一个时间"),
        ):
            r = notify.save_config(bad)
            check(f"非法配置整体拒绝（{label}）", r.get("ok") is False and bool(r.get("error")), str(r)[:70])
        check("被拒时文件不动", test_cfg.read_text(encoding="utf-8") == before, "")
        os.environ["OCGOV_NOTIFY_WEBHOOK"] = "https://env.example/x?key=ENVONLY"
        r = notify.save_config({"webhook": {"enabled": True, "format": "wecom"}})
        check("环境变量的密钥不抄进文件", "ENVONLY" not in test_cfg.read_text(encoding="utf-8"), "")
        check("环境变量接管要如实说", "环境变量" in (r.get("message") or ""), str(r.get("message"))[:80])
    finally:
        os.environ.pop("OCGOV_NOTIFY_WEBHOOK", None)
        notify.CONFIG_PATH = real_cfg
        try:
            test_cfg.unlink()
        except OSError:
            pass

    # ── 催办送达 ──────────────────────────────────────────────────────
    # 放在最后跑：这一段落会往台账里添一条事项，前面的条数断言不能受影响。
    # 要说清的事：催办不只是写进台账，责任单位登录后必须真的收到。
    r = ov.create_item(
        title="催办送达测试",
        assignee="市住建局",
        deadline=(ov.today() + timedelta(days=3)).isoformat(),
        standard="测试催办能否送到责任单位并点回台账",
    )
    tid = r.get("item_id")
    check("新建催办测试事项", bool(tid), str(r)[:80])
    if tid:
        ov.advance(tid, "签收", "市住建局")
        ov.advance(tid, "催办", "secretary", text="请明天中午前反馈进展")
        unit_view = notify.build("u-zhujian", now=now)
        hit = [n for n in unit_view["notes"] if n["ref"].get("id") == tid]
        check("单位收到催办提醒", len(hit) == 1 and hit[0]["rule"] == "ov_urge", str([n["rule"] for n in hit]))
        check(
            "催办原文与催办人进正文",
            bool(hit) and "请明天中午前反馈进展" in hit[0]["body"] and "市长秘书" in hit[0]["body"],
            (hit[0]["body"] if hit else "")[:90],
        )
        check("催办提醒能点回台账", bool(hit) and hit[0]["ref"] == {"type": "oversight", "id": tid}, "")
        # 自己催的不回自己：否则收件箱会变成「我发过什么」的台账。
        # 这里只看有没有「被催办」这条 —— 秘书本来就该看到它的临期状态（ov_soon）。
        mine = [n["rule"] for n in notify.build("secretary", now=now)["notes"] if n["ref"].get("id") == tid]
        check("催办不回到催办人", "ov_urge" not in mine, str(mine))
        # 一件事当天仍只出一条：被催的逾期件不能既出「逾期」又出「被催办」
        ovids = [n["ref"]["id"] for n in unit_view["notes"] if n["ref"].get("type") == "oversight"]
        check("催办不重复占两条", len(ovids) == len(set(ovids)), str(ovids)[:80])
        # 逾期件被催仍算「需要立刻处理」：催办是加压，不是降级
        late = [x for x in ov.list_items() if x["risk"] == "逾期"]
        if late:
            one = late[0]
            ov.advance(one["id"], "催办", "secretary", text="逾期件催办")
            seen = [n for n in notify.build("mayor", now=now)["notes"] if n["ref"].get("id") == one["id"]]
            check(
                "逾期件被催不降级",
                len(seen) == 1 and seen[0]["rule"] == "ov_urge" and seen[0]["level"] == "urgent",
                str([(n["rule"], n["level"]) for n in seen]),
            )

    # ── 主送 / 抄送 ────────────────────────────────────────────────────
    # 一件事主办 + 协办常有三个单位。同一段催办原文原样群发，协办单位会以为
    # 自己被点名主责，主办单位又会以为有人在替他扛。所以收件人的「关系」
    # 要写进提醒本身：谁主送、谁只是抄送，级别也不一样。
    r2 = ov.create_item(
        title="主送抄送测试",
        assignee="市住建局",
        deadline=(ov.today() + timedelta(days=3)).isoformat(),
        standard="测试协办单位收到的是抄送而不是主送",
        co_assignees=["市城管局"],
    )
    tid2 = r2.get("item_id")
    check("新建主送抄送测试事项", bool(tid2), str(r2)[:80])
    if tid2:
        ov.advance(tid2, "催办", "secretary", text="两家一起把卡点写清")
        primary = [n for n in notify.build("u-zhujian", now=now)["notes"] if n["ref"].get("id") == tid2]
        cc = [n for n in notify.build("u-chengguan", now=now)["notes"] if n["ref"].get("id") == tid2]
        check("主办单位收到主送", len(primary) == 1 and primary[0]["rule_label"] == "被催办", str([(n["rule_label"]) for n in primary]))
        check(
            "主办单位看到的是主责抬头",
            bool(primary) and "【抄送" not in primary[0]["body"] and primary[0]["body"].startswith("市住建局"),
            (primary[0]["body"] if primary else "")[:90],
        )
        check(
            "协办单位标注抄送",
            len(cc) == 1 and cc[0]["rule_label"] == "被催办（抄送）",
            str([(n["rule_label"]) for n in cc]),
        )
        check(
            "抄送正文写明主办单位",
            bool(cc) and "【抄送·协办】主办单位 市住建局" in cc[0]["body"],
            (cc[0]["body"] if cc else "")[:90],
        )
        check(
            "抄送不亮红灯",
            bool(cc) and cc[0]["level"] != "urgent" and cc[0]["extra"].get("relation") == "抄送",
            str([(n["level"], n["extra"].get("relation")) for n in cc]),
        )
        check(
            "主送件仍是高等级",
            bool(primary) and primary[0]["level"] == "high" and primary[0]["extra"].get("relation") == "主送",
            str([(n["level"], n["extra"].get("relation")) for n in primary]),
        )
        # 全市视角看到的是第三视角：谁在被催，不是「我要办」
        boss = [n for n in notify.build("mayor", now=now)["notes"] if n["ref"].get("id") == tid2]
        check(
            "市长看到的是督办视角",
            len(boss) == 1 and boss[0]["extra"].get("relation") == "督办" and "【抄送" not in boss[0]["body"],
            str([(n["extra"].get("relation"), n["body"][:24]) for n in boss]),
        )
        check(
            "督办视角不写成「被催办」",
            bool(boss) and boss[0]["rule_label"] == "已催办",
            (boss[0]["rule_label"] if boss else ""),
        )

    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("顶栏铃铛接上面板", 'tool.dataset.tool === "bell") return openNtModal' in html, "")
    # 规则表从面板搬到设置后就不再出现在面板里了 —— 面板每天要看的是「今天办什么」，
    # 每条提醒自己已经带 why。断言改成正向：面板里不能再有规则表，且送达状态要在第一屏。
    check("面板不再挂规则表", "ntRuleBody" not in html and "什么时候提醒什么" not in html, "")
    check("送达状态在第一屏", 'id="ntDeliver"' in html and html.index('id="ntDeliver"') < html.index('id="ntList"'), "")
    check("设置里有提醒与送达", 'data-stab="notify"' in html and "function renderNotifySettings" in html, "")
    check("面板的送达入口通到设置", 'openSettings("notify")' in html, "")
    check("未配通道如实标注", "未配通道" in html, "")
    check("提醒定时轮询", "setInterval" in html and "loadNotify()" in html, "")
    check("提醒类名统一 nt- 前缀", ".nt-item{" in html and not re.search(r"^\.item\{", html, re.M), "")
    # 单位账号登录后落到工作台，而不是全市 GDP 那块罗盘
    check(
        "单位登录默认进工作台",
        "function defaultView" in html and 'role === "bureau"' in html and "applyRoleGate" in html,
        "",
    )
    # 单位账号看不到罗盘：页签要摘掉，视图入口也要堵住（只藏页签会留下没有出口的视图）
    check(
        "委办局页签摘掉罗盘",
        '.cp-tabs a[data-nav="compass"]' in html and 'a.hidden = noCompass' in html,
        "",
    )
    check(
        "委办局切不到罗盘视图",
        'ROLE === "bureau" && which !== "desk"' in html,
        "",
    )
    check(
        "hidden 能压住页签的 inline-flex",
        ".pagebar .cp-tabs a[hidden]" in html and "display:none" in html,
        "",
    )
    check("直达链接不被默认视图顶掉", "if (location.hash) return;" in html, "")
    # 佐证材料从「手打文件名」改成「上传原件」：输入框的那个提示语必须消失，
    # 否则界面还在教人用已经被状态机拒绝的填法。
    check("佐证改成上传原件", "佐证材料，逗号分隔" not in html and "ovEvPick" in html, "")
    check("佐证可下载可删除", "data-evget" in html and "data-evdel" in html, "")
    check("备注明确不是佐证", "仅备注，不构成佐证" in html, "")


def test_saved() -> None:
    """收藏问答：收的是原文那条消息，按人存，删会话要连收藏一起清。

    最要紧的一条是「只认 message_id」：接口拒收前端传的正文，正文一律回 chats 取。
    否则收藏夹可以塞进任何一句话，"我查过这个数"就成了自说自话。
    """
    print("[17] 收藏问答")
    import saved as sv

    # 必须带 owner：收藏会按归属取会话，没主的老会话在真实服务里早被 own_orphans
    # 迁走了，测试若建一条无主会话，验的就不是线上那条路径。
    th = chat.create("smoke-saved", owner="mayor")
    chat.append(th["id"], "user", "全市 GDP 是多少？")
    msg = chat.append(
        th["id"],
        "assistant",
        "2026年1—9月累计，全市地区生产总值为 1,286.5 亿元。",
        meta={"metric_codes": ["GDP_TOTAL"]},
    )
    sv.remove("mayor", msg["id"])

    r = sv.add("mayor", th["id"], msg["id"])
    check("能收藏一条回答", r.get("ok") is True and r.get("count") == 1, str(r)[:90])
    item = r.get("item") or {}
    check("收藏带提问原文", str(item.get("question", "")).startswith("全市 GDP"), str(item.get("question")))
    check("收藏带回答原文", "1,286.5" in str(item.get("headline")), str(item.get("headline"))[:60])
    check("收藏记下指标代码", item.get("codes") == ["GDP_TOTAL"], str(item.get("codes")))
    check("重复收藏幂等", sv.add("mayor", th["id"], msg["id"]).get("duplicate") is True, "")
    check("收藏按人隔离", len(sv.list_of("bureau")) == 0, str(sv.list_of("bureau"))[:60])

    # 这三条是「不收前端内容」的另一面：只认会话里真有的东西
    check("拒绝不存在的消息", sv.add("mayor", th["id"], "m_fake")["ok"] is False, "")
    check("拒绝不存在的会话", sv.add("mayor", "th_fake", msg["id"])["ok"] is False, "")
    ubad = chat.append(th["id"], "user", "再问一句")
    check("不能收藏提问", sv.add("mayor", th["id"], ubad["id"])["ok"] is False, "")

    # 收藏写的是自己名下，但会话可能不是自己的。不核归属的话，拿到别人的
    # thread_id + message_id 就能把对方的回答收进自己收藏夹 —— 会话层已经一律
    # 404 了，这里敞着就是缺口。用返回文案区分：没核 owner 时命中的是「这条回答
    # 不在该会话里」，核了之后直接当会话不存在。不需要真造一条别人的回答。
    stolen = sv.add("vmayor", th["id"], msg["id"])
    check(
        "不能收藏别人会话里的回答",
        stolen.get("ok") is False and "会话不存在" in str(stolen.get("error")),
        str(stolen)[:80],
    )

    ws = wb.workspace("mayor")
    check(
        "工作台带出收藏",
        ws["saved"]["count"] == 1 and ws["saved"]["items"][0]["id"] == msg["id"],
        str(ws["saved"])[:90],
    )
    check("收藏上限随数据下发", ws["saved"]["max"] == sv.MAX_SAVED, str(ws["saved"].get("max")))

    rm = sv.remove("mayor", msg["id"])
    check("能取消收藏", rm.get("ok") is True and rm.get("count") == 0 and rm.get("removed") == 1, str(rm)[:70])
    check("重复取消不报错", sv.remove("mayor", msg["id"]).get("removed") == 0, "")

    # 删会话必须连收藏一起清：只靠 list_of 读时过滤，死条目会一直躺在存储里
    sv.add("mayor", th["id"], msg["id"])
    n = sv.purge_thread(th["id"])
    check("删会话清掉指向它的收藏", n == 1 and sv.list_of("mayor") == [], f"purged={n}")

    # 上限：造 MAX+1 条消息，最后一条必须被拦下
    th2 = chat.create("smoke-saved-max", owner="mayor")
    ids = [chat.append(th2["id"], "assistant", f"第 {i} 条答案")["id"] for i in range(sv.MAX_SAVED + 1)]
    th2 = chat.get(th2["id"]) or th2
    for mid in ids[: sv.MAX_SAVED]:
        sv.add("mayor", th2["id"], mid)
    over = sv.add("mayor", th2["id"], ids[-1])
    check("收藏有上限", over.get("ok") is False and str(sv.MAX_SAVED) in str(over.get("error")), str(over)[:70])
    sv.purge_thread(th2["id"])
    chat.delete(th["id"])
    chat.delete(th2["id"])
    check("清理后收藏为空", sv.list_of("mayor") == [], str(sv.list_of("mayor"))[:60])

    # 前端静态约定：星号挂在答案上，且只在拿到后端消息 id 之后才画
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("答案上有收藏星号", 'class="star-btn' in html and "data-star=" in html, "")
    check("星号用落库 id 定位", "messageId: f.message_id" in html and "data-mid=" in html, "")
    # 收藏并进「我的关注」这一块：以前是卡片下面一个虚线小块（savedBox），看着像另一个
    # 板块，人不会认为那是自己关注的东西。现在是「关注问题」里一张双列宽卡，
    # 卡片自己带 data-svthread（点开回原答案）。
    check(
        "收藏卡并进关注问题宽卡",
        'class="qa-card"' in html and "data-svthread=" in html and 'id="savedBox"' not in html,
        "",
    )
    check("收藏卡上有取消收藏", 'class="rm" data-unsave=' in html, "")
    check("收藏能跳回原回答", "function jumpToSaved" in html and "data-svmid=" in html, "")
    # 跳转不动视图：收藏卡在左半边（工作台），回答在右半边问政面板，本来就并排。
    # 早先为了「点了有反应」在这里 switchView("compass")，把左边从工作台顶回城市
    # 罗盘（首页）—— 回看一条旧回答不该等于离开正在看的那一屏。
    jump = html.split("async function jumpToSaved")[1].split("async function")[0]
    # 只判真代码：函数开头的注释里会引用这个旧调用做说明，别把它当实现
    jump_code = "\n".join(
        ln for ln in jump.splitlines() if not ln.strip().startswith("//")
    )
    check("收藏跳转不切走当前视图", 'switchView("compass")' not in jump_code, "")
    # 但收起的侧栏必须先展开，否则回答渲染在 54px 窄条后面，还是像点了没反应
    check(
        "收藏跳转先展开收起的问政侧栏",
        "ask-fold" in jump and "setAskFold(false)" in jump,
        "",
    )
    # 指标与收藏各自一个计数（`${total} / ${max} 项` 和 `${saved.length} 个`），
    # 不并成「7 / 8」—— 指标名额 8 个、收藏 24 条，混在一个分母里会让收藏占指标名额
    check("收藏单独计数", '`${saved.length} 个`' in html and 'id="watchQCount"' in html, "")
    check("空收藏给提示、不画卡", "还没有收藏的问题" in html and "innerHTML = saved.length" in html, "")


def test_meetplan() -> None:
    """对话里约会议：解析对、缺项说清、确认才落库、重复点只建一场。

    这里大部分断言是在守「不确定要说出来」这件事：时间怎么算的、主持为什么是
    这个人、哪个单位没对上清单，都得写在草稿上。悄悄按默认值走一遍，用户看到的
    就是一场他自己没同意过的会。
    """
    print("\n[18] 对话里约会议")
    import meetplan as mp
    import schedule as cal
    import notify as nt

    # 意图：这两类句子长得像，一个是要建会，一个是查记录。判错的方向不对称 ——
    # 把「查记录」判成建会，会凭空多出一场会；连卡都不用点，草稿就摆在那了。
    for q in ("下周三下午三点约个会", "安排一场会讨论供暖", "开个会，议题是停车难"):
        check(f"识别为约会议：{q}", mp.wants(q) is True, "")
    for q in ("上次开会定了什么", "下周有什么会", "会议助手怎么用", "会议时间冲突怎么办"):
        check(f"不误判：{q}", mp.wants(q) is False, "")

    # 固定基准日：2026-11-02 是周一。用真实今天会让「下周三」随运行日期漂。
    today = date(2026, 11, 2)
    d = mp.parse(
        "下周三下午三点约个会，议题是冬季供暖保障，市住建局和市城管局参加，地点在3号楼会议室",
        today=today, person={"post": "市长"},
    )
    check("解析出时间", d["held_at"] == "2026-11-11 15:00", d["held_at"])
    check("解析出议题", d["title"] == "冬季供暖保障", d["title"])

    # 标题优先取原话点名的会名。原先一律用议题拼（「学区归属、燃气通气、租房补贴」），
    # 通知标题就跟着变成「关于召开……补贴的通知」，看不出这是个什么会。
    import notice as notice_mod
    dname = mp.parse(
        "明天上午九点开个民情焦点研判会，市教育局参加，议题是学区归属",
        today=today, person={"post": "市长"},
    )
    check("原话点名会名就用会名做标题", dname["title"] == "民情焦点研判会", dname["title"])
    check(
        "通知标题给非「会」结尾的标题补「会议」",
        notice_mod.notice_title("冬季供暖保障") == "关于召开冬季供暖保障会议的通知",
        notice_mod.notice_title("冬季供暖保障"),
    )
    check(
        "会名已含「会」就不叠字",
        notice_mod.notice_title("经济运行分析会") == "关于召开经济运行分析会的通知",
        notice_mod.notice_title("经济运行分析会"),
    )
    check("光说「开个会」不把「会」当会名", mp.parse_meeting_name("明天下午四点开个会") == "",
          mp.parse_meeting_name("明天下午四点开个会"))

    # 对话路径是「模型浓缩的那句」和「用户原话」各解析一次取要素最全的。模型那句
    # 常常把会名煮成议题摘要（「学区归属、燃气通气、租房补贴」），要素更全就被选中，
    # 标题跟着变成议题列表 —— 而原话里明明点了会名。
    import agent as agent_mod_mt
    _, mpart = agent_mod_mt._run_tool(
        "draft_meeting",
        {"text": "学区归属、燃气通气、租房补贴，2026年11月29日上午九点，市教育局、市住建局参加"},
        question="明天上午九点开个民情焦点研判会，市教育局、市住建局参加，议题是学区归属、燃气通气、租房补贴",
        person_id="mayor", today=today, materials="", team=False,
    )
    mtitle = ((mpart.get("payload") or {}).get("meet_draft") or {}).get("title")
    check("模型那份没会名时，标题取原句的会名", mtitle == "民情焦点研判会", str(mtitle))
    check("解析出地点", d["place"] == "3号楼会议室", d["place"])
    check("单位别名对齐全称", d["attendees"] == ["市住建局", "市城管局"], str(d["attendees"]))
    check("必填齐全才允许建会", d["ready"] is True, str(d["missing"]))
    check("时间算法写出来", "2026-11-11" in (d["when_why"] or ""), d["when_why"])

    d2 = mp.parse("明天下午四点开个会", today=today, person={"post": "市长"})
    check("缺议题要标出来", "title" in d2["missing"], str(d2["missing"]))
    check("缺参会单位要标出来", "attendees" in d2["missing"], str(d2["missing"]))
    check("主持按当前身份并说明理由",
          d2["host"] == "市长" and any("按当前身份" in a for a in d2["assumptions"]),
          str(d2["assumptions"]))

    d3 = mp.parse("三点开个会，讨论测试", today=today, person={"post": "市长"})
    check("没说上下午按下午算且写明", d3["held_at"].endswith("15:00")
          and any("按下午" in a for a in d3["assumptions"]), d3["held_at"])

    # 议题分条的两条硬约定：逗号后的「重点是…」要单独成条（不成就整段丢掉，
    # 而那半句往往才是要议的事）；「和 / 与 / 及」不切（切出来是「工业托」这种残句）。
    check("议题后的「重点是…」独立成条",
          mp.parse_topics("议题是分析1—9月经济运行情况，重点是工业产值增长和固投下降")
          == ["分析1—9月经济运行情况", "工业产值增长和固投下降"], "")
    check("「与」不切议题",
          mp.parse_topics("议题是工业支撑与投资拖累的判断") == ["工业支撑与投资拖累的判断"], "")
    check("逗号后的参会单位不进议题",
          mp.parse_topics("开个会，议题是停车难，市住建局参加") == ["停车难"], "")

    # 秘书代拟的会不能替他定主持人：「主持人：秘书」会一字不差写进通知正文发到
    # 参会单位手里，而会议没有改字段的接口，错了只能删会重建。
    # 「秘书长」是领导职务，协调会本来就由他主持，不在排除之列。
    dsec = mp.parse("下周三上午安排一场经济运行分析会", today=today, person={"post": "秘书"})
    check("秘书代拟不替你定主持人",
          dsec["host"] == "" and any("代拟" in a for a in dsec["assumptions"]), str(dsec["assumptions"]))
    dsec2 = mp.parse("下周三上午安排一场经济运行分析会", today=today, person={"post": "秘书长"})
    check("秘书长仍按身份填主持", dsec2["host"] == "秘书长", str(dsec2["host"]))

    # 系统里根本没有的单位：原样留着并说明，不硬塞进清单 ——
    # 系统不该假装认识一个它从来没有的单位。
    # 注意这里不能用「市财政局」：单位账号补齐后，directory.UNITS 里的单位
    # 全都有了账号，roster() 自然认得它们（这正是第一步要的效果）。要用清单外
    # 的单位才测得到「不认识」这条路径。
    d4 = mp.parse("约个会，参会单位：市体育局", today=today, person={"post": "市长"})
    check("系统没有的单位不硬塞", d4["unknown_units"] == ["市体育局"]
          and "市体育局" not in d4["attendees"], str(d4["attendees"]) + str(d4["unknown_units"]))
    check("没对上的单位要提示", any("系统里没登记" in n for n in d4["notes"]), str(d4["notes"])[:80])

    # ---- 落库 ----
    from datetime import datetime as _dt, timedelta as _td
    soon = (_dt.now() + _td(minutes=30)).strftime("%Y-%m-%d %H:%M")
    good = {"title": "供暖保障专题会", "held_at": soon, "place": "3号楼会议室",
            "host": "市长", "attendees": ["市住建局", "市城管局"], "topics": ["供暖保障"]}
    r1 = mp.commit(good, thread_id="th_smoke", message_id="m_smoke", actor="市长")
    mid = (r1.get("meeting") or {}).get("id") or ""
    check("确认后落库", r1.get("ok") is True and bool(mid), str(r1)[:90])
    one = mt_ledger.get(mid) or {}
    check("预约的会是 plan 类型", one.get("kind") == "plan", str(one.get("kind")))
    check("待召开的会状态是 planned", one.get("status") == "planned", str(one.get("status")))
    check("待召开的会没有纪要正文", one.get("text") == "", repr(one.get("text"))[:40])
    check("落库记下来源消息", one.get("from_message") == "th_smoke:m_smoke", str(one.get("from_message")))
    check("落库记下地点与主持", one.get("place") == "3号楼会议室" and one.get("host") == "市长",
          f"{one.get('place')} / {one.get('host')}")
    check("落库记住议题清单", one.get("topics") == ["供暖保障"], str(one.get("topics")))

    # 议题要能一路走到通知正文。这条链上曾经唯一的丢信息点就在这儿：卡片只提交
    # 五个字段，topics 被丢掉，会议详情议题为空，通知正文的「会议议题」整段消失 ——
    # 通知发下去，收件人只知道几点在哪开会，不知道要研究什么。
    nt_one = mt_notice.build(one)
    check("通知正文带「会议议题」一节",
          "会议议题" in nt_one["text"] and "供暖保障" in nt_one["text"], nt_one["text"][:80])

    r2 = mp.commit(good, thread_id="th_smoke", message_id="m_smoke", actor="市长")
    check("同一条消息只建一场会",
          r2.get("duplicate") is True and (r2.get("meeting") or {}).get("id") == mid, str(r2)[:90])

    check("缺议题拒绝建会", mp.commit({"held_at": soon}, thread_id="a", message_id="b").get("ok") is False, "")
    check("缺时间拒绝建会", mp.commit({"title": "x"}, thread_id="c", message_id="d").get("ok") is False, "")

    # 没开过的会没有原文，这时候「解析」只能解析出模型编的东西
    refused = mt_ledger.save_parse(mid, {"items": []})
    check("待召开的会拒绝解析议定事项", refused.get("ok") is False, str(refused)[:90])

    # ---- 自动进日程和提醒 ----
    # 两场会：一场两天后（看日程文案），一场半小时后（看会前提醒）。
    # 用同一场会同时验两件事验不了 —— 半小时内的会，日程文案一定是「N 分钟后开始」，
    # 那不是 bug，是这件事本来的样子。
    later = ((_dt.now() + _td(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
             .strftime("%Y-%m-%d %H:%M"))
    r3 = mp.commit({"title": "两天后的专题会", "held_at": later, "host": "市长",
                    "attendees": ["市住建局"], "place": "常务会议室"},
                   thread_id="th_smoke", message_id="m_later", actor="市长")
    mid2 = (r3.get("meeting") or {}).get("id") or ""

    evs = [e for g in cal.build("mayor")["groups"] for e in g["items"]
           if e["kind"] == "meeting" and (e.get("ref") or {}).get("id") == mid2]
    check("预约的会进日程", len(evs) == 1, str(len(evs)))
    if evs:
        check("日程里写「待召开」", "待召开" in (evs[0].get("why") or ""), evs[0].get("why"))
        check("日程带上地点", "常务会议室" in (evs[0].get("sub") or ""), evs[0].get("sub"))

    notes = [n for n in nt.build("mayor")["notes"] if n["rule"] == "meet_soon" and mid in n["id"]]
    check("会前提醒自动挂上", len(notes) == 1, str([n["id"] for n in nt.build("mayor")["notes"]]))

    # ---- 回放与会话 ----
    meta = mp.to_meta(d) or {}
    check("回放裁剪掉单位清单", "unit_options" not in meta, str(sorted(meta))[:80])
    check("回放保留推定依据", bool(meta.get("assumptions")), str(meta.get("assumptions"))[:60])

    msgs = [{"id": "m_smoke", "meta": {"meet_draft": dict(meta)}}]
    mp.annotate("th_smoke", msgs)
    check("回放补上「已建会」",
          msgs[0]["meta"]["meet_draft"].get("meeting_id") == mid,
          str(msgs[0]["meta"]["meet_draft"].get("meeting_id")))

    import ask as ask_mod
    res = ask_mod.ask("下周三下午三点约个会，议题是接口测试，住建局参加", person_id="mayor")
    check("对话命中约会议意图", res.get("intent") == "meet" and bool(res.get("meet_draft")),
          str(res.get("intent")))
    check("约会议不调模型",
          all(t["tool"] != "llm.plan" for t in (res.get("trace") or [])),
          str([t["tool"] for t in (res.get("trace") or [])]))

    mt_ledger.delete(mid)
    if mid2:
        mt_ledger.delete(mid2)


def test_chitchat() -> None:
    """寒暄：该认的认，不该抢的不抢，且绝不为此调模型。

    最要紧的是「不抢」。「你好，9 月工业增速多少」这类混合句一旦被认成寒暄，
    用户会拿到一段能力介绍，而他问的数一个没答 —— 界面上还一切正常，看不出错。
    所以正反两侧都要钉，反例比正例更重要。
    """
    print("\n[18b] 对话里的寒暄")
    import chitchat as cc

    for q in ("你好", "您好！", "你好呀", "在吗", "你能干什么", "你会什么", "能查什么",
              "你是谁", "你是什么模型", "谢谢", "多谢", "再见", "怎么用", "帮助"):
        check(f"识别为寒暄：{q}", cc.wants(q) is True, f"kind={cc.kind(q)!r}")

    for q in ("你好，9月工业增加值增速是多少", "你好，帮我约个会",
              "谢谢，顺便看下12345办结率", "你能做什么分析9月工业",
              "这个指标怎么用口径算", "帮助我查一下工业", "工业增加值是多少"):
        check(f"不误判：{q}", cc.wants(q) is False, f"kind={cc.kind(q)!r}")

    # 三件事必须同时成立：走寒暄分支、不调模型、不拒答。
    # refused 若为 True，上层会转给 harness 兜底（main.py:_harness_fallback），
    # 一句「你好」被插件引擎接管，属于莫名其妙。
    import ask as ask_mod
    r = ask_mod.ask("你好")
    check("走寒暄分支", r.get("intent") == "chitchat", str(r.get("intent")))
    check("不拒答", r.get("refused") is False, str(r.get("refused")))
    check("零模型调用", (r.get("usage") or {}).get("calls") == 0, str(r.get("usage")))
    check("给出能力说明", bool(r.get("headline")) and len(r.get("facts") or []) >= 5,
          str(r.get("facts"))[:60])
    check("给出来问什么的入口", len(r.get("suggestions") or []) >= 3,
          str([s.get("name") for s in (r.get("suggestions") or [])]))

    # 点了参谋也要跳过：没有指标可解读，调模型只会让本地 27B 为一句「你好」
    # 花上 2-5 秒 × 人数。跳过必须说出来，否则看起来像功能坏了。
    r2 = ask_mod.ask("你好", expert_ids=["economy"])
    check("寒暄不召唤参谋", "expert_views" not in r2, str(list(r2))[:60])
    check("跳过参谋要说明", any("参谋" in n for n in (r2.get("notes") or [])),
          str(r2.get("notes")))


def test_agent() -> None:
    """对话层与它的工具面（不需要模型的部分）。

    模型循环本身要连模型，不能进冒烟测试（会变成「网络好不好」的测试）。
    这里只验三件能断言的事：工具按代码取数是否走对；工具结果能不能被数字闸
    正确放行/拦截；没模型时是不是老实退回原链路（返回 None）。
    """
    import agent as agent_mod
    import ask as ask_mod
    import numgate

    # 团模式（AI秘书团）是满配；单参谋少两条交办工具 —— 见下面的分工断言。
    schema_names = [t["function"]["name"] for t in agent_mod.tools_schema(team=True)]
    # 腾讯会议那两个只在配了 Token 时出现（没配就不给模型一个必然失败的工具），
    # 所以断言按「基础工具集 ⊆ 实际」写，多出来的只允许是那两把只读工具。
    DIRECTIVE_TOOLS = {"draft_directive", "scan_directives"}
    BASE_TOOLS = {"list_metrics", "query_metric", "scan_oversight", "focus_topics",
                  "search_knowledge", "search_web", "clarify", "advance_item",
                  "draft_meeting", "draft_document", "compare_material",
                  "draft_directive", "scan_directives"}
    WEMEET_TOOLS = {"wemeet_meetings", "wemeet_transcript"}
    check(
        "工具面含查、澄清、写、草稿与材料对照",
        BASE_TOOLS <= set(schema_names) and set(schema_names) <= (BASE_TOOLS | WEMEET_TOOLS),
        str(schema_names),
    )
    # 写工具只允许「提议」。这条不能靠工具名断言（改个名就失效），真正的边界由
    # 下面「调它之后台账事件数一条没变」那条行为断言钉住。四个 draft_*、
    # compare_* 与 scan_directives 都是草稿或只读，不写任何数据 —— 它们同样在
    # 下面用行为断言验（draft_directive 只出卡，下发走 /api/directive 由人点）。
    check(
        "写工具只有一个，且是提议式的（腾讯会议的两把是只读）",
        [n for n in schema_names
         if n not in ((BASE_TOOLS - {"advance_item"}) | WEMEET_TOOLS)] == ["advance_item"],
        str(schema_names),
    )

    # 联网答案和可点开的出处必须来自同一条搜索结果。
    from io import BytesIO
    from unittest.mock import patch
    import websearch

    rss = ("<rss><channel><item><title>测试公报</title><description>统计值为 123。</description>"
           "<link>https://example.org/report</link></item></channel></rss>").encode()
    with patch.object(websearch, "urlopen", return_value=BytesIO(rss)):
        web_text, part = agent_mod._run_tool(
            "search_web", {"query": "公开统计"}, question="公开统计", person_id=None, today=date.today()
        )
    reply = agent_mod._assemble(question="公开统计", text=web_text, parts=[part],
                                trace=[], model=None, usage={})
    check("网页摘要带回对应的原文链接", "123" in web_text
          and reply["sources"][0]["url"] == "https://example.org/report"
          and reply["sources"][0]["report"] == "测试公报", web_text)
    with patch.object(websearch, "urlopen", side_effect=TimeoutError()):
        msg, sources = websearch.search("公开统计")
    check("联网超时给出提示", "暂时不可用" in msg and not sources, msg)

    # 民情焦点是「对话 → 焦点 → 会议 → 督办」这条链的第一环。两个坑都在实测里
    # 咬过人：① 没有这个工具时，模型会拿 12345 按期办结率顶替 —— 办结率是效率
    # 指标，答的不是「群众在反映什么」；② 焦点里的来信编号（18842）、会议日期
    # （2026-11-29 09:00）只以整串进放行清单时，正文把它们拆开写就会被判编造，
    # 连退两轮后整句被删，用户只看到「我上一条回复里没有写数字」。
    ftxt, fpart = agent_mod._run_tool(
        "focus_topics", {}, question="最近民情焦点有哪些", person_id="mayor",
        today=date(2026, 11, 28), materials="", team=False,
    )
    check(
        "民情焦点工具能列出三条",
        fpart.get("kind") == "focus" and len(fpart.get("items") or []) == 3,
        str(fpart.get("kind")),
    )
    check("民情焦点标明件数是演示值", "demo" in ftxt and "演示" in ftxt, ftxt[:80])
    fpay = agent_mod._audit_payload([fpart], [], "最近民情焦点有哪些", materials="")
    check(
        "焦点来信编号能溯源",
        numgate.audit("来信编号 18842、18818、18786、18902 可以核到。", fpay)["ok"],
        str(numgate.audit("来信编号 18842、18818、18786、18902", fpay)["bad"]),
    )
    check(
        "焦点件数人数能溯源",
        numgate.audit("F1 受理 128 件、涉及 96 人，F2 54 人，F3 37 人。", fpay)["ok"],
        str(numgate.audit("F1 受理 128 件、涉及 96 人", fpay)["bad"]),
    )

    # 对话里的法条检索要能吃层级/地域/只看现行：模型带什么参数，就得原样传到
    # lawbook.search；白名单外的值当没筛，不能把库筛空。制度的 only_valid 同理。
    law_calls: list[dict[str, object]] = []
    doc_calls: list[dict[str, object]] = []
    orig_law_search = agent_mod.law_mod.search
    orig_rag_search = agent_mod.rag_mod.search
    orig_rag_bases = agent_mod.rag_mod.list_bases

    def _fake_law_search(query, **kw):
        law_calls.append(dict(kw))
        return []

    def _fake_rag_search(kb_ids, query, **kw):
        doc_calls.append(dict(kw))
        return []

    agent_mod.law_mod.search = _fake_law_search
    agent_mod.rag_mod.search = _fake_rag_search
    agent_mod.rag_mod.list_bases = lambda: [
        {"id": "kb_test_domain", "kind": "eco", "name": "生态环境"}
    ]
    try:
        agent_mod._run_tool(
            "search_knowledge",
            {
                "query": "招标",
                "law_level": "行政法规",
                "law_region": "national",
                "law_only_valid": True,
                "doc_only_valid": True,
            },
            question="国家层面的招标规定是什么",
            person_id="mayor",
            today=date(2026, 11, 28),
            materials="",
            team=False,
        )
        agent_mod._run_tool(
            "search_knowledge",
            {"query": "招标", "law_level": "江苏省法规", "law_region": "江苏"},
            question="随便问问",
            person_id="mayor",
            today=date(2026, 11, 28),
            materials="",
            team=False,
        )
    finally:
        agent_mod.law_mod.search = orig_law_search
        agent_mod.rag_mod.search = orig_rag_search
        agent_mod.rag_mod.list_bases = orig_rag_bases
    check(
        "对话法条检索吃层级/地域/仅现行",
        bool(law_calls)
        and law_calls[0].get("level") == "行政法规"
        and law_calls[0].get("region") == "national"
        and law_calls[0].get("only_valid") is True,
        str(law_calls[:1]),
    )
    check(
        "对话制度检索吃仅现行",
        bool(doc_calls) and doc_calls[0].get("only_valid") is True,
        str(doc_calls[:1]),
    )
    check(
        "对话法条筛选取值走白名单",
        len(law_calls) > 1
        and law_calls[1].get("level") == ""
        and law_calls[1].get("region") == ""
        and law_calls[1].get("only_valid") is False,
        str(law_calls[1:2]),
    )
    check(
        "未标时效不冒充现行有效",
        agent_mod._law_state_tag({"state": "unknown", "label": "未标时效"}) == "未标时效",
        agent_mod._law_state_tag({"state": "unknown", "label": "未标时效"}),
    )
    mt_pay = agent_mod._audit_payload(
        [{"kind": "meeting", "payload": {"meet_draft": {
            "title": "民情焦点研判会", "held_at": "2026-11-29 09:00",
            "host": "市长", "attendees": ["市教育局"]}}}],
        [], "约个会", materials="",
    )
    check(
        "会议日期时间能溯源（拆开写也不判编造）",
        numgate.audit("时间：2026-11-29（明天）上午 9:00", mt_pay)["ok"],
        str(numgate.audit("时间：2026-11-29（明天）上午 9:00", mt_pay)["bad"]),
    )

    # ---------------- 交办只归 AI秘书团 ----------------
    #
    # 用户的原话：「这个功能只有秘书团才有，而不是所有参谋都有」。
    # 三条口子都要堵：工具面（schema 里没有）、系统提示（不提这两个名字）、
    # 执行分支（模型硬调也拒）。少堵一条，模型就会「顺手」替领导把活派下去。
    single_names = [t["function"]["name"] for t in agent_mod.tools_schema()]
    check(
        "单参谋工具面不含交办两条",
        single_names == [n for n in schema_names if n not in DIRECTIVE_TOOLS],
        str(single_names),
    )
    check(
        "tools_schema() 默认就不给交办（漏传 team 等于没权限）",
        not (DIRECTIVE_TOOLS & set(single_names)),
        str(single_names),
    )
    check(
        "团模式才带交办两条",
        DIRECTIVE_TOOLS <= set(schema_names),
        str(schema_names),
    )

    team_prompt = agent_mod.SYSTEM.format(
        today="2026-11-13",
        directive_hint=agent_mod._DIRECTIVE_HINT,
        directive_rule=agent_mod._DIRECTIVE_RULE,
    )
    solo_prompt = agent_mod.SYSTEM.format(today="2026-11-13", directive_hint="", directive_rule="")
    check(
        "团模式系统提示教它拟办与查指示",
        "draft_directive" in team_prompt and "scan_directives" in team_prompt,
        "",
    )
    check(
        "单参谋系统提示一个字都不提这两个工具",
        "draft_directive" not in solo_prompt and "scan_directives" not in solo_prompt,
        "",
    )
    check(
        "单参谋提示词不留空占位（不出现孤零零的 {} 或错行）",
        "{" not in solo_prompt.replace("2026-11-13", "")
        and "\n\n\n" not in solo_prompt,
        repr(solo_prompt[solo_prompt.index("答不了就直说") - 40:][:80]),
    )

    # 模型硬调（schema 里没有，但上下文里见过这个工具名时它会照调）：必须当场拒，
    # 而且不能回一个 kind=directive 的结构 —— 那会让界面画出一张拟办卡。
    txt, part = agent_mod._run_tool(
        "draft_directive",
        {"text": "让住建局 11 月 20 日前把 46 个小区全部开工"},
        question="让住建局 11 月 20 日前把 46 个小区全部开工",
        person_id="mayor",
        today=date(2026, 11, 13),
        team=False,
    )
    check(
        "单参谋硬调 draft_directive 被拒，且不出卡",
        part.get("kind") == "error"
        and part.get("reason") == "not_team"
        and "AI秘书团" in txt,
        f"{part} | {txt[:60]}",
    )
    txt2, part2 = agent_mod._run_tool(
        "scan_directives", {"days": 7}, question="我交办的事办到哪了",
        person_id="mayor", today=date(2026, 11, 13), team=False,
    )
    check(
        "单参谋硬调 scan_directives 也被拒",
        part2.get("kind") == "error" and part2.get("reason") == "not_team",
        str(part2),
    )

    check("期次归一（中文年月）", agent_mod._norm_period("2026年7月") == "2026-07",
          str(agent_mod._norm_period("2026年7月")))
    check("期次归一（已是标准格式）", agent_mod._norm_period("2026-07") == "2026-07", "")

    # 回答顺序：用户要的数必须在第一句。以前铁律 4 写的是「先说明累计口径，再给累计数」，
    # 模型照着执行，于是「GDP 按累计口径公布，没有 7 月单月值」成了开场白，数埋在第三句。
    check(
        "铁律要求先给数再讲口径",
        "先给数，再讲口径" in agent_mod.SYSTEM,
        "",
    )
    check(
        "旧口径「先说明再给总数」已删掉",
        "先说明这一点，再给累计数" not in agent_mod.SYSTEM,
        "",
    )
    check(
        "说话方式要求第一句就是答案",
        "第一句就是答案" in agent_mod.SYSTEM,
        "",
    )
    # 版式：回答固定「结论 / 数据口径 / 下一步」三块，分点逐行写。
    # 前端靠换行和「数据口径：」切块（querySections），模型写回一坨长段落，
    # 切不开就会把口径标题混进结论。
    check(
        "提示词要求固定三块版式",
        "版式固定三块" in agent_mod.SYSTEM
        and "一件事占一行" in agent_mod.SYSTEM
        and "以「数据口径：」开头" in agent_mod.SYSTEM,
        "",
    )
    # 收口前统一清格式：模型偶尔仍吐 **加粗**、# 标题、- 列表，气泡按纯文本渲染，
    # 这些符号会原样露出来。只动格式，不动数字和句读（后面还要过数字闸）。
    raw_txt = "**已确认**：增速 8%。\n- 第一项\n* 第二项\n\n# 标题\n数据口径：仅规上工业。"
    tidy_txt = agent_mod.tidy_answer(raw_txt)
    check(
        "tidy 去 markdown 残渣",
        "**" not in tidy_txt and "# " not in tidy_txt
        and "已确认：增速 8%。" in tidy_txt
        and "· 第一项" in tidy_txt and "· 第二项" in tidy_txt,
        tidy_txt,
    )
    check(
        "tidy 把句尾数据口径拆成独立段",
        "\n\n数据口径：" in agent_mod.tidy_answer("增速 8%。数据口径：仅规上工业。"),
        agent_mod.tidy_answer("增速 8%。数据口径：仅规上工业。"),
    )
    check("tidy 幂等", agent_mod.tidy_answer(tidy_txt) == tidy_txt, tidy_txt)
    check(
        "tidy 不动数字与句读",
        agent_mod.tidy_answer("增速 8%，比上月回落 0.5 个百分点。") == "增速 8%，比上月回落 0.5 个百分点。",
        "",
    )


    # 工具取数：按代码查，不再过模型规划
    r = ask_mod.ask(
        "规模以上工业增加值增速", rules_only=True,
        codes=["GY_VA_GROWTH"], period="2026-07", want="value",
    )
    check("工具路径不走模型", r.get("planner") == "tool", str(r.get("planner")))
    check("工具路径确实取到值", bool(r.get("facts")), str(r.get("facts"))[:60])
    labels = [n.get("label") for n in (r.get("numbers") or [])]
    check(
        "推算值带月份标签",
        any("2026年6月" in str(x) for x in labels),
        str(labels),
    )

    # 工具路径不该被寒暄/会务抢走：agent 已经决定这是取数，得照办
    r2 = ask_mod.ask(
        "你有什么建议", rules_only=True, codes=["GY_VA_GROWTH"], period="2026-07"
    )
    check("工具路径不被寒暄接管", r2.get("intent") != "chitchat", str(r2.get("intent")))
    check("工具路径返回指标卡", bool(r2.get("facts")), str(r2.get("facts"))[:60])

    # 未知代码要直说，不能掉进知识库兜底
    r3 = ask_mod.ask("x", rules_only=True, codes=["NOT_A_METRIC"])
    check("未知代码明说", r3.get("refused") is True, str(r3.get("refused")))
    check("未知代码不查知识库", "knowledge" not in r3, str(list(r3))[:60])

    # 数字闸：正文里的数必须能追到这轮工具结果
    _text, part = agent_mod._run_tool(
        "query_metric", {"codes": ["GY_VA_GROWTH"], "period": "2026-07"},
        question="7月工业增加值增速", person_id="mayor", today=date(2026, 11, 12),
    )
    payload = agent_mod._audit_payload([part])
    good = (
        "2026年7月规上工业增加值增速8%，比6月回落0.5个百分点（6月为8.5%），"
        "比去年7月高1.6个百分点，年度目标6.5%，市统计局《本市统计月报》8月10日披露。"
    )
    check("正确引用全部放行", numgate.audit(good, payload)["ok"] is True,
          str(numgate.audit(good, payload)["bad"]))
    check(
        "编造增速被拦",
        numgate.audit("增速 9.9%，明显偏高。", payload)["ok"] is False,
        "",
    )
    check(
        "编造披露日被拦",
        numgate.audit("8月11日披露。", payload)["ok"] is False,
        "",
    )
    check(
        "算式成立才放行",
        numgate.audit("8% - 6.5% = 1.5 个百分点。", payload)["ok"] is True,
        str(numgate.audit("8% - 6.5% = 1.5 个百分点。", payload)["bad"]),
    )
    # 截止日是对将来的时限，不是报已发生的数：建议里「12月31日前办完」必须能说出口，
    # 否则整段建议会因为这个日期被判违规，退化成一句指标卡。
    check(
        "截止日不算报数",
        numgate.audit("12月31日前完成验收。", payload)["ok"] is True,
        str(numgate.audit("12月31日前完成验收。", payload)["bad"]),
    )
    # 回答顺序的行为断言：首句在讲口径、数在后面时，agent 要让它重说一遍。
    # 只判「问句在要数 + 取到过指标」的场合 —— 问「有什么建议」时首句不该是数，
    # 那条不能被误伤，否则每句建议都要被退回重写。
    buried = "这一项按累计口径公布，没有单月值。7 月当月是 8%，比 6 月回落 0.5 个百分点。"
    led = "7 月当月增速 8%，比 6 月的 8.5% 回落 0.5 个百分点。"
    check(
        "首句讲口径判为埋在后面",
        agent_mod._value_is_buried(buried, "7月增速是多少", [part], payload) is True,
        "",
    )
    check(
        "首句给数不再拦",
        agent_mod._value_is_buried(led, "7月增速是多少", [part], payload) is False,
        "",
    )
    check(
        "要建议时不逼它先报数",
        agent_mod._value_is_buried(buried, "这个指标有什么建议", [part], payload) is False,
        "",
    )
    check(
        "没取到指标时不判",
        agent_mod._value_is_buried(buried, "7月增速是多少", [], payload) is False,
        "",
    )

    # 整段过不了时不能一把全扔：逐句剔除，把点名单位、点明时限那些话留下来。
    # 这是「问建议只会念数」的直接修复点，删了就会退回去。
    _text_bad = "2026年7月规上工业增加值增速8%，比6月的8.5%回落0.5个百分点。剩下50天，要抓紧。"
    salvaged = agent_mod._salvage(_text_bad, payload)
    check(
        "整段违规时逐句保留",
        bool(salvaged) and "50" not in salvaged[0] and "8.5" in salvaged[0],
        str(salvaged)[:80],
    )

    # 写工具只出提议、不执行：调它之后台账里的事件数必须一条没变，只多出一条
    # 待确认记录。真正的写入在 /api/proposal/confirm，由人点确认后带 session 走
    # 状态机（HTTP 那一段覆盖）。这是「能办事」和「模型不能自己办事」的分界线。
    import proposals as proposals_mod

    targets = [x for x in ov.list_items() if "催办" in (x.get("allowed_actions") or [])]
    if targets:
        target = targets[0]["id"]
        before = len(ov.detail(target).get("events") or [])
        _t, prop_part = agent_mod._run_tool(
            "advance_item", {"item_id": target, "action": "催办", "text": "请尽快反馈进展"},
            question="催一下这条", person_id="mayor", today=date(2026, 11, 12),
        )
        after = len(ov.detail(target).get("events") or [])
        check("推进工具不直接写台账", before == after, f"{before} → {after}")
        check(
            "推进工具返回待确认提议",
            prop_part.get("kind") == "proposal"
            and bool((prop_part.get("proposal") or {}).get("id")),
            str(prop_part)[:90],
        )
        pid = (prop_part.get("proposal") or {}).get("id")
        got, why = proposals_mod.claim(pid, "not-me")
        check("别人确认不了这条提议", got is None and bool(why), why)
        got, why = proposals_mod.claim(pid, "mayor")
        check("本人能占用这条提议", bool(got), why)
        got2, _ = proposals_mod.claim(pid, "mayor")
        check("提议只能确认一次（双击不会执行两遍）", got2 is None, str(got2)[:60])

        # 状态机在生成草稿之前就先判：拿一件不能签收的事项去签收，必须当场被拒，
        # 而且不能留下一条「点了会失败」的草稿 —— 那种卡比直接说清更糟。
        wrong = [
            x for x in ov.list_items()
            if "签收" not in (x.get("allowed_actions") or [])
        ]
        if wrong:
            _t2, bad = agent_mod._run_tool(
                "advance_item", {"item_id": wrong[0]["id"], "action": "签收"},
                question="签收这条", person_id="mayor", today=date(2026, 11, 12),
            )
            check(
                "状态不对时不生成草稿",
                bad.get("kind") == "proposal" and bad.get("error") == "bad_state"
                and not bad.get("proposal"),
                str(bad)[:90],
            )

    # 建会草稿：解析出可编辑草稿，且不写任何会议记录 —— 落库只在用户点「建会」时
    # 走 /api/meetplan。这条和 advance_item 一样，是「模型能办、但不能自己办」。
    before_meetings = len(mt_ledger.list_meetings())
    _mt, meet_part = agent_mod._run_tool(
        "draft_meeting",
        {"text": "下周三下午三点开个会，研究老旧小区改造，市住建局参加"},
        question="约个会", person_id="mayor", today=date(2026, 11, 12),
    )
    check(
        "建会工具返回草稿",
        meet_part.get("kind") == "meeting"
        and bool((meet_part.get("payload") or {}).get("meet_draft")),
        str(meet_part)[:90],
    )
    draft = (meet_part.get("payload") or {}).get("meet_draft") or {}
    check("草稿解析出议题", bool(draft.get("title")), str(draft.get("title")))
    check("草稿解析出时间", bool(draft.get("held_at")), str(draft.get("held_at")))
    check(
        "建会工具不写会议记录",
        len(mt_ledger.list_meetings()) == before_meetings,
        str(before_meetings),
    )

    # 公文草稿：装配 + 体例检查，出卡但不落盘、不编号、不发出
    _dt, doc_part = agent_mod._run_tool(
        "draft_document",
        {"kind": "tongzhi", "subject": "做好今冬明春供热保障工作",
         "items": ["11 月 15 日前完成锅炉管网检修", "建立 24 小时报修值班"]},
        question="出个通知", person_id="mayor", today=date(2026, 11, 12),
    )
    dd = doc_part.get("payload") or {}
    check(
        "出文工具返回草稿",
        doc_part.get("kind") == "document" and bool(dd.get("title")),
        str(doc_part)[:90],
    )
    check("草稿带正文分段", len(dd.get("paras") or []) >= 2, str(len(dd.get("paras") or [])))
    check(
        "草稿不代编号",
        "___" in str(dd.get("no") or "") or not dd.get("no"),
        str(dd.get("no")),
    )
    check("草稿带体例分", dd.get("score") is not None, str(dd.get("score")))
    check(
        "草稿留着导出要的 meta/doc",
        bool(dd.get("meta")) and bool(dd.get("doc")),
        "",
    )

    # 缘由段重复：模型常把「现就有关事项通知如下。」（句号）当结尾自己写上，
    # 旧的 endswith(join) 判断认不出这种写法，纸上会出现同一句话说两遍。
    import wenshu as ws_mod

    K = ws_mod.KINDS["tongzhi"]
    old_reason = ws_mod._model_reason
    ws_mod._model_reason = lambda *a, **k: {
        "source": "model", "text": "今冬明春供热期临近。" + K["join"].rstrip("：") + "。",
        "note": "", "degraded": False,
    }
    try:
        b2 = ws_mod.build("tongzhi", {"subject": "做好供热保障工作"}, today=date(2026, 11, 12))
    finally:
        ws_mod._model_reason = old_reason
    reason_line = ((b2.get("doc") or {}).get("paras") or [{}])[0].get("text", "")
    check("缘由段不重复「通知如下」", reason_line.count("通知如下") == 1, reason_line[-40:])

    # 同义变体：模型写「现就有关事项作出安排。」再接「现就…通知如下：」也是两句同义话。
    # 这类收口句在这类文里只有一个作用（引出下文），留着就是机器味。
    ws_mod._model_reason = lambda *a, **k: {
        "source": "model", "text": "今冬明春供热期临近。现就有关事项作出安排。",
        "note": "", "degraded": False,
    }
    try:
        b3 = ws_mod.build("tongzhi", {"subject": "做好供热保障工作"}, today=date(2026, 11, 12))
    finally:
        ws_mod._model_reason = old_reason
    line3 = ((b3.get("doc") or {}).get("paras") or [{}])[0].get("text", "")
    check("同义收口句只留一句", line3.count("现就") == 1, line3[-40:])

    # 上传材料进对话层：材料作为数据块进上下文，材料里的数允许被引用（可追到原文），
    # 但结果必须带一条「未与指标库核对」的提示 —— 放宽的是能不能引用，不是能不能混。
    mats = agent_mod._materials_text([
        {"name": "供热方案.docx", "text": "本方案要求 11 月 15 日前完成 3 台锅炉检修。", "chars": 30},
    ])
    check("材料块带文件名", "供热方案.docx" in mats, mats[:40])
    check("材料块声明只是数据", "只是数据" in mats, "")
    check("材料块加了围栏", "<<<" in mats and ">>>" in mats, "")
    payload_m = agent_mod._audit_payload([], materials=mats)
    check(
        "材料里的数可引用",
        numgate.audit("材料里写的是 11 月 15 日前完成检修。", payload_m)["ok"] is True,
        str(numgate.audit("材料里写的是 11 月 15 日前完成检修。", payload_m)["bad"]),
    )
    check(
        "材料里没有的数仍被拦",
        numgate.audit("材料里说要 20 台锅炉。", payload_m)["ok"] is False,
        "",
    )
    # 材料 × 库的对照：模型抄材料里的数 → 系统回原文核对 → 再并列取库值。
    # 这条取代了「按关键词猜用户想不想对照」的分流：猜错不会错答，抄错会当场被拒。
    mats2 = agent_mod._materials_text([
        {"name": "9月统计月报.docx", "text": "7 月规上工业增加值增速 7.2%。", "chars": 20},
    ])
    _ct, cmp_part = agent_mod._run_tool(
        "compare_material",
        {"code": "GY_VA_GROWTH", "material_value": "7.2%", "period": "2026-07"},
        question="材料里的数和系统对得上吗", person_id="mayor",
        today=date(2026, 11, 12), materials=mats2,
    )
    check("对照工具返回一行", bool(cmp_part.get("rows")), str(cmp_part)[:80])
    row0 = (cmp_part.get("rows") or [{}])[0]
    check(
        "对照行带两边数",
        bool(row0.get("material_value")) and bool(row0.get("library_value")),
        str(row0)[:80],
    )
    check("对照行带库值出处", bool(row0.get("library_department")),
          str(row0.get("library_department")))
    check("对照行认材料文件名", "9月统计月报" in str(row0.get("file")), str(row0.get("file")))
    # 对照行要真的进结果（界面那块 matBlock 认的是 material_compare）
    asm = agent_mod._assemble(
        question="对得上吗", text="", parts=[{"kind": "compare", "rows": [row0]}],
        trace=[], model="stub", usage={},
    )
    check(
        "对照行走完装配",
        (asm.get("material_compare") or [{}])[0].get("library_value") == row0.get("library_value"),
        str(asm.get("material_compare"))[:60],
    )

    # 材料里没有这个数：当场拒，不生成一行假对照
    _ct2, bad_cmp = agent_mod._run_tool(
        "compare_material",
        {"code": "GY_VA_GROWTH", "material_value": "9.9%", "period": "2026-07"},
        question="材料里的数", person_id="mayor",
        today=date(2026, 11, 12), materials=mats2,
    )
    check(
        "材料里没有的数不生成对照",
        bad_cmp.get("error") == "not_found_in_material" and not bad_cmp.get("rows"),
        str(bad_cmp)[:80],
    )
    # 没有材料时明说，而不是硬编一张表
    _ct3, no_mat = agent_mod._run_tool(
        "compare_material", {"code": "GY_VA_GROWTH", "material_value": "7.2%"},
        question="对得上吗", person_id="mayor", today=date(2026, 11, 12),
    )
    check("没有材料时明说", no_mat.get("error") == "no_materials", str(no_mat)[:60])

    # 一轮生成多条时，结果里必须全部带着。只给第一条的话，剩下的草稿已经写进库、
    # 界面上却没有确认入口 —— 那批数据永远没人能点，等于把库越攒越脏。
    assembled = agent_mod._assemble(
        question="把这几个逾期的都催一下",
        text="",
        parts=[
            {"kind": "proposal", "proposal": {"id": "pr_a", "action": "催办"}},
            {"kind": "proposal", "proposal": {"id": "pr_b", "action": "催办"}},
        ],
        trace=[], model="stub", usage={},
    )
    check(
        "一轮多条提议都进结果",
        [p["id"] for p in (assembled.get("proposals") or [])] == ["pr_a", "pr_b"],
        str(assembled.get("proposals"))[:80],
    )

    # ---- 主循环本身：会连着调工具、会被数闸打回、会被用户停掉 ----
    # 这些分支以前只在真模型上手动验过。用打桩替 chat_tools，把「模型会怎么回」
    # 写成脚本 —— 循环的正确性不该依赖某台机器上有没有模型在跑。
    class _StubLLM:
        def __init__(self, script: list) -> None:
            self.script = list(script)
            self.calls: list[dict] = []

        def __call__(self, system_prompt, messages, *, tools, **kw):
            self.calls.append(
                {"system": system_prompt, "tools": list(tools), "messages": list(messages)}
            )
            step = self.script.pop(0) if self.script else {"text": ""}
            text = step.get("text") or ""
            return {
                "message": {"content": text},
                "tool_calls": step.get("tool_calls") or [],
                "text": text,
                "model": "stub",
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }

    def _call(cid: str, name: str, args: dict) -> dict:
        return {"id": cid, "name": name, "args": args}

    old_tools = agent_mod.llmclient.chat_tools
    old_avail2 = agent_mod.llmclient.available
    agent_mod.llmclient.available = lambda: True

    # ① 查一次 → 收口
    stub = _StubLLM([
        {"tool_calls": [_call("c1", "query_metric",
                              {"codes": ["GY_VA_GROWTH"], "period": "2026-07", "want": "value"})]},
        {"text": "这个数已经查到了，见下方指标卡。"},
    ])
    agent_mod.llmclient.chat_tools = stub
    try:
        loop1 = agent_mod.run("7 月工业增加值增速", person_id="mayor", today=date(2026, 11, 12))
    finally:
        agent_mod.llmclient.chat_tools = old_tools
    check("主循环：调工具后收口", loop1 is not None and loop1.get("planner") == "agent",
          str(loop1)[:60])
    check("主循环：两轮模型调用", len(stub.calls) == 2, str(len(stub.calls)))
    check("主循环：指标卡进了结果", bool((loop1 or {}).get("facts")),
          str((loop1 or {}).get("facts"))[:60])
    check(
        "主循环：工具结果回喂给模型",
        len(stub.calls) > 1
        and any(m.get("role") == "tool" for m in stub.calls[1]["messages"]),
        "",
    )

    # ② 一直调工具不给结论：第 6 轮必须撤掉工具逼它收口
    stub2 = _StubLLM(
        [{"tool_calls": [_call(f"c{i}", "list_metrics", {})]} for i in range(5)]
        + [{"text": "就这些。"}]
    )
    agent_mod.llmclient.chat_tools = stub2
    try:
        loop2 = agent_mod.run("有哪些指标", person_id="mayor", today=date(2026, 11, 12))
    finally:
        agent_mod.llmclient.chat_tools = old_tools
    check("主循环：跑满 6 轮", len(stub2.calls) == agent_mod.MAX_ROUNDS, str(len(stub2.calls)))
    check("主循环：最后一轮撤掉工具", stub2.calls[-1]["tools"] == [], "")
    check("主循环：最后仍能给出结论", (loop2 or {}).get("planner") == "agent", str(loop2)[:40])

    # ③ 数闸不过：先给模型一次改的机会，不是直接换模板
    stub3 = _StubLLM([
        {"tool_calls": [_call("c1", "query_metric",
                              {"codes": ["GY_VA_GROWTH"], "period": "2026-07"})]},
        {"text": "增速 99.9%，明显偏高。"},
        {"text": "数据已查到，见指标卡。"},
    ])
    agent_mod.llmclient.chat_tools = stub3
    try:
        loop3 = agent_mod.run("7 月工业增加值增速", person_id="mayor", today=date(2026, 11, 12))
    finally:
        agent_mod.llmclient.chat_tools = old_tools
    gate_rows = [t for t in (loop3 or {}).get("trace") or [] if t.get("tool") == "numgate"]
    check(
        "主循环：数闸不过会重试一次",
        any(t.get("status") == "retry" for t in gate_rows),
        str([t.get("status") for t in gate_rows]),
    )
    check(
        "主循环：重试后采用改过的正文",
        (loop3 or {}).get("headline") == "数据已查到，见指标卡。",
        str((loop3 or {}).get("headline"))[:40],
    )

    # ④ 用户点停止：抛 TurnCancelled，由上层落「已停止」而不是半条答案
    agent_mod.llmclient.chat_tools = _StubLLM([{"text": "不该被用到"}])
    stopped = False
    try:
        try:
            agent_mod.run("7 月工业增加值增速", person_id="mayor", should_stop=lambda: True)
        except ask_mod.TurnCancelled:
            stopped = True
    finally:
        agent_mod.llmclient.chat_tools = old_tools
        agent_mod.llmclient.available = old_avail2
    check("主循环：可被用户停止", stopped, "")

    # ⑤ 拟办之后模型没给出结论：卡不能跟着整轮一起丢。
    # 现场就是这么错的：模型先调 draft_directive、又去查了一次 GDP，那一轮没跑完，
    # 兜底只认 metric，于是用户问「让秘书办件事」，看到的是一段 GDP 数字。
    order = "让秘书 11 月 26 日前把三季度经济运行分析材料整理好，放到我桌上"
    old_split = dr._model_split
    dr._model_split = lambda *a, **k: None  # 只验兜底，别让规则拆解去调真模型
    stub4 = _StubLLM([
        {"tool_calls": [_call("d1", "draft_directive", {"text": order})]},
        {"text": ""},  # 模型这一轮什么都说不出来
    ])
    agent_mod.llmclient.chat_tools = stub4
    agent_mod.llmclient.available = lambda: True
    try:
        loop4 = agent_mod.run(order, person_id="mayor", today=date(2026, 11, 23), team=True)
    finally:
        agent_mod.llmclient.chat_tools = old_tools
        agent_mod.llmclient.available = old_avail2
        dr._model_split = old_split
    task4 = ((loop4 or {}).get("directive_draft") or {}).get("tasks") or []
    check(
        "主循环：模型没结论时拟办卡仍在",
        bool(task4) and task4[0].get("assignee_person") == "secretary",
        str(loop4)[:100],
    )
    check(
        "主循环：这条兜底标成 agent_tool、意图是交办",
        (loop4 or {}).get("planner") == "agent_tool" and (loop4 or {}).get("intent") == "directive",
        f"{(loop4 or {}).get('planner')}/{(loop4 or {}).get('intent')}",
    )

    # 跨会话记忆是作为 system 消息混在 history 里的，而 chat_tools 只转发
    # user/assistant —— 混着传会被静默丢掉。这条钉住「记忆真的进了 system prompt」。
    stub_mem = _StubLLM([{"text": "好。"}])
    agent_mod.llmclient.chat_tools = stub_mem
    agent_mod.llmclient.available = lambda: True
    try:
        agent_mod.run(
            "镇街怎么样",
            history=[{"role": "system", "content": "口径偏好：镇街一律按投资额加权"}],
            person_id="mayor", today=date(2026, 11, 12),
        )
    finally:
        agent_mod.llmclient.chat_tools = old_tools
        agent_mod.llmclient.available = old_avail2
    sent_system = (stub_mem.calls[0]["system"] if stub_mem.calls else "") or ""
    check("记忆进了 system prompt", "按投资额加权" in sent_system, sent_system[-60:])
    check(
        "记忆不进对话消息（否则会被丢掉或被复述）",
        all("按投资额加权" not in str(m.get("content") or "")
            for m in (stub_mem.calls[0]["messages"] if stub_mem.calls else [])),
        "",
    )

    # 卡片要跟着落库：刷新之后不能只剩正文说「点确认」，按钮却没了
    import main as srv_mod2

    th = chat.create(title="落库-卡片")
    msg = srv_mod2.Handler._persist_answer(None, th["id"], {
        "headline": "已生成催办草稿。",
        "proposals": [{"id": "pr_x1", "kind": "advance", "action": "催办",
                       "item_id": "DB2026-0001", "title": "测试事项", "text": "请反馈",
                       "expires_at": 1}],
        "doc_draft": {"title": "关于测试的通知", "label": "通知", "to": "各单位",
                      "paras": ["第一段"], "score": 97, "issues": [{"detail": "不该落库"}],
                      "meta": {"kind": "tongzhi"}, "doc": {"title": "关于测试的通知"}},
    })
    meta = (msg or {}).get("meta") or {}
    check("待确认动作跟着落库", (meta.get("proposals") or [{}])[0].get("id") == "pr_x1",
          str(meta.get("proposals"))[:60])
    check("公文草稿跟着落库", (meta.get("doc_draft") or {}).get("title") == "关于测试的通知",
          str(meta.get("doc_draft"))[:60])
    check("公文草稿落库不含临时 issue", "issues" not in (meta.get("doc_draft") or {}), "")

    # 兜底路径（octop_harness）拿不到材料正文，所以带材料时必须不走它 ——
    # 否则它会给出一个和用户手里那份文件无关的答案，而界面看起来一切正常。
    import main as srv_fb

    check(
        "带材料不交给 harness 兜底",
        srv_fb._harness_fallback(
            "这份材料里写了什么", {"refused": True},
            [{"name": "方案.docx", "text": "11 月 15 日前完成检修"}],
        ) is None,
        "",
    )
    check(
        "没材料时照旧判断",
        srv_fb._harness_fallback("随便问问", {"refused": False}) is None,
        "",
    )
    # 这条是**约定钉**，不是防回归：兜底路径拿不到材料正文，所以它的工具面
    # 刻意不给 compare_material。哪天有人「顺手补一个」，这条会红 —— 那时要问的是
    # 「材料怎么进 harness」，而不是把断言删掉。
    check(
        "兜底路径的工具面不含 compare_material（约定）",
        "compare_material" not in srv_fb.harness_mod.BASELINE_TOOLS,
        str(sorted(srv_fb.harness_mod.BASELINE_TOOLS)),
    )

    # 没有模型时必须交回原链路，不能自己发明一个答案。
    # 用打桩而不是清空配置：清配置会写真实文件，测试不该改用户的模型设置。
    original = agent_mod.llmclient.available
    agent_mod.llmclient.available = lambda: False
    try:
        check("无模型时返回 None", agent_mod.run("7月工业增加值增速") is None, "")
    finally:
        agent_mod.llmclient.available = original


def test_queryfix() -> None:
    """提问优化：错字能不能救回指标，改写会不会把数字弄丢。

    两侧都要钉：
    1. 救得回来 —— 「民生十事」「公共预算输入」这类差一个字就问不下去的，
       以前会一路拒到「没有对应指标」；
    2. 不能乱救 —— 差得远的必须给空，宁可说没听懂，也不能猜一个沾边的指标。

    第三件事是改写的红线：模型把「1—9 月」改成「前三季度」、或者好心补一个
    「2026 年」，都必须被拒 —— 这两种输出读起来都很顺，肉眼发现不了。
    """
    print("\n[18c] 提问优化（错字归一 + 改写校验）")
    import ask as ask_mod
    import polish as polish_mod
    import queryfix as qf

    # 「什么算命中」只有一处定义：问数和整理必须给出同样的结论
    for q in ("9 月规上工业增加值增速多少", "12345 办结率", "地方生产总值",
              "民生十事完成了几项", "老百姓喝水的水质达标率", "固投增速"):
        left = [(h["code"], h["alias"]) for h in ask_mod.match_metrics(q)]
        check(f"命中判定与问数一致：{q}", left == qf.exact_hits(q),
              f"{left} vs {qf.exact_hits(q)}")

    for q, code in (("民生十事完成了几项", "LIVELIHOOD_DONE"),
                    ("公共预算输入增长多少", "BUDGET_REV"),
                    ("民生项木进展", "LIVELIHOOD_DONE")):
        cands = qf.fuzzy_suggest(q)
        got = cands[0]["code"] if cands else ""
        check(f"错字救回指标：{q}", got == code, str(cands[:1]))
        check(f"置信度够高才直接采用：{q}",
              qf.is_strong(cands[0] if cands else None), str(cands[:1]))

    for q in ("老百姓喝水的水质达标率", "全镇项目推进情况", "这个数跟去年比怎么样"):
        check(f"差得远的不许猜：{q}", qf.fuzzy_suggest(q) == [], str(qf.fuzzy_suggest(q)))

    # 整段替换，不能只换半截（「民生项木」→「民生项」会剩下一个「木」）
    text, changes = qf.canonicalize("民生项木进展")
    check("错字整段替换", text == "民生项目进展", repr(text))
    check("替换留痕", bool(changes) and changes[0]["from"] == "民生项木", str(changes))

    # 数字守恒：三类都必须拒
    ok, _ = polish_mod._accept("1—9月规上工业增速是多少", "1—9月规上工业增加值增速是多少")
    check("改写保留数字则通过", ok, "")
    for bad in ("前三季度规上工业增加值增速是多少",       # 把「1—9 月」换掉了
                "2026年1—9月规上工业增加值增速是多少",   # 补了原文没有的年份
                "1—9月规上工业增速是多少？还是多少？"):    # 自问自答
        ok2, why = polish_mod._accept("1—9月规上工业增速是多少", bad)
        check(f"改写拒绝：{bad[:12]}", ok2 is False and bool(why), why)

    # 无模型：规则整理要能干活，且必须说明「没走模型」
    old_available = polish_mod.modelcfg.available
    polish_mod.modelcfg.available = lambda: False
    try:
        r = polish_mod.polish("民生十事完成了几项")
        check("无模型时退回规则整理", r["method"] == "rules", str(r["method"]))
        check("规则整理改对了错字", "民生实事" in r["text"], r["text"])
        check("降级要说出来",
              bool(r["degraded"]) and "模型" in str(r["degraded"].get("reason")),
              str(r["degraded"]))
    finally:
        polish_mod.modelcfg.available = old_available

    # 有模型但输出不合规：丢弃、退回规则、原因带出去（不许静默采用坏改写）
    old_chat = polish_mod.llmclient.chat_text
    polish_mod.modelcfg.available = lambda: True
    polish_mod.llmclient.chat_text = lambda *a, **k: {
        "text": "前三季度规上工业增加值是多少", "model": "fake",
    }
    try:
        r2 = polish_mod.polish("1—9月规上工业增长值是多少", model_ref="offline/fake")
        check("坏改写被丢弃", r2["method"] == "rules", str(r2["method"]))
        check("坏改写要说原因", str((r2["degraded"] or {}).get("kind")) == "rejected",
              str(r2["degraded"]))
    finally:
        polish_mod.llmclient.chat_text = old_chat
        polish_mod.modelcfg.available = old_available

    # 端到端走一遍 ask（关掉模型，走规则解析 → 错字兜底 → 取数）。
    # 用真实模型的话这条用例会拖着 27B 跑几秒，而且答案随模型状态变。
    old_llm = ask_mod.llm.available
    ask_mod.llm.available = lambda: False
    try:
        r3 = ask_mod.ask("民生十事完成了几项")
        check("错字问句不再拒答", r3.get("refused") is False, str(r3.get("headline"))[:40])
        check("按近似指标作答",
              (r3.get("interpreted_as") or {}).get("code") == "LIVELIHOOD_DONE",
              str(r3.get("interpreted_as")))
        check("近似理解要说出来", any("最接近" in n for n in (r3.get("notes") or [])),
              str(r3.get("notes"))[:80])

        # 置信度不够时不猜，把候选摆出来。这里把判定压成 False 来模拟那种问句 ——
        # 真去构造一句「同时像两个指标」的错字句太脆，判据本身另有单测。
        # 用「民生项木」而不是「民生十事」：后者会被知识库的口径条目接走
        # （二字组能擦到边），根本走不到拒答那一步 —— 兜底候选只在最后一道
        # 关口出现，挑问句时得挑一个知识库也认不出的。
        old_strong = qf.is_strong
        qf.is_strong = lambda *a, **k: False
        try:
            r4 = ask_mod.ask("民生项木进展")
            dym = r4.get("did_you_mean") or []
            check("不够确信就摆候选", bool(dym), str(dym)[:80])
            check("候选带一句能直接发的问法",
                  bool(dym) and "民生项目" in str(dym[0].get("ask")), str(dym[:1]))
            check("候选排在清单最前",
                  bool(dym) and (r4.get("suggestions") or [{}])[0].get("code") == dym[0]["code"],
                  "")
        finally:
            qf.is_strong = old_strong
    finally:
        ask_mod.llm.available = old_llm

    # 自动理解：不再让用户先点「整理提问」再发。改写只该发生在「本来要拒答」
    # 的那条路上 —— 命中指标的问句一次模型调用都不许多花。
    check("数据类问句才自动改写：民生十事", ask_mod._should_autofix("民生十事完成了几项"), "")
    check("数据类问句才自动改写：口语换词",
          ask_mod._should_autofix("老百姓喝水的水质达标率"), "")
    check("寒暄不自动改写", ask_mod._should_autofix("你好") is False, "")
    check("问事项进展的不自动改写",
          ask_mod._should_autofix("环保局那件事办到哪了") is False, "")
    check("问口径的不自动改写",
          ask_mod._should_autofix("这个指标的口径是怎么定的") is False, "")
    check("超长句不自动改写", ask_mod._should_autofix("多少" + "啊" * 200) is False, "")

    # 改写复匹配：模型把「喝水水质」说成字典里的指标才认，说不上就返回 None。
    # 这里验的是接线和闸门，不是模型的语义判断 —— 后者由真实模型决定。
    old_avail2 = polish_mod.modelcfg.available
    old_chat2 = polish_mod.llmclient.chat_text
    polish_mod.modelcfg.available = lambda: True
    try:
        polish_mod.llmclient.chat_text = lambda *a, **k: {
            "text": "空气质量优良天数比例是多少", "model": "fake",
        }
        fixed = polish_mod.autofix("老百姓喝水的水质达标率", model_ref="offline/fake")
        check("改写后命中指标才返回答案", bool(fixed) and fixed["codes"] == ["AQI_GOOD_DAYS"],
              str(fixed)[:120])

        polish_mod.llmclient.chat_text = lambda *a, **k: {
            "text": "这条街上哪家饭馆好吃", "model": "fake",
        }
        check("改写后仍不命中就返回 None",
              polish_mod.autofix("老百姓喝水的水质达标率", model_ref="offline/fake") is None, "")
    finally:
        polish_mod.llmclient.chat_text = old_chat2
        polish_mod.modelcfg.available = old_avail2

    # 端到端：模型改写救回一句规则救不了的话，答案要自己说清「按什么理解的」
    old_llm2 = ask_mod.llm.available
    ask_mod.llm.available = lambda: False
    polish_mod.modelcfg.available = lambda: True
    polish_mod.llmclient.chat_text = lambda *a, **k: {
        "text": "空气质量优良天数比例是多少", "model": "fake",
    }
    try:
        r5 = ask_mod.ask("老百姓喝水的水质达标率", model_ref="offline/fake")
        check("自动改写后不再拒答", r5.get("refused") is False, str(r5.get("headline"))[:40])
        check("改写原文带出去可核对",
              (r5.get("rewrite") or {}).get("to") == "空气质量优良天数比例是多少",
              str(r5.get("rewrite"))[:80])
        check("改写理解要说出来",
              any("理解为" in n for n in (r5.get("notes") or [])), str(r5.get("notes"))[:90])
        check("调用链路留了改写这一步",
              any(t.get("tool") == "llm.rewrite" for t in (r5.get("trace") or [])), "")
    finally:
        ask_mod.llm.available = old_llm2
        polish_mod.llmclient.chat_text = old_chat2
        polish_mod.modelcfg.available = old_avail2

    # 界面：按钮撤了，别让它再长回来 —— 系统该做的判断不该派给用户
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("输入框不再有整理按钮", 'id="polishBtn"' not in html, "")
    check("改写进度会报到界面", 'f.type === "rewrite"' in html, "")
    check("拒答能渲染是不是想问", "did_you_mean" in html, "")


def test_attach_entry() -> None:
    """附件：从「选文件」到「真进 prompt」的整条链路。

    这里要卡住两种回退：
    1. 又变回断头路（能选能显示、发送被拦住）—— 用户以为传了材料，其实没有；
    2. 越界变成数据源（材料里的数字被当成指标值）—— 那会把「每个数都能
       追到出处」这条底线拆掉。所以断言里既有「正文进了 payload」，
       也有「服务端只收清单、不收正文」。
    """
    print("\n[17.5] 附件")
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("输入区有附件按钮与文件选择", 'id="attachBtn"' in html and 'id="attachInput"' in html, "")
    check(
        "附件只收白名单并有拒绝理由",
        "const TEXT_EXT" in html
        and '".doc": "旧版 Word（.doc）请另存为 .docx"' in html
        and '".png": "图片要 OCR"' in html,
        "",
    )
    # PDF 曾经是「要解析库，还没接」；现在接了，就必须从拒绝表挪进解析白名单，
    # 否则后端能读、前端仍在拦，用户看到的是「支持 PDF」和「PDF 还没接」两句矛盾的话
    check(
        "PDF 在附件的服务端解析白名单里",
        'const SRV_EXT = [".xlsx", ".docx", ".pdf"];' in html,
        "",
    )
    check("Office 文件走服务端解析", "const SRV_EXT" in html and "/api/attachments/parse" in html, "")
    check("不再有「附件没接进问数」的拦门", "附件还没接进问数" not in html, "")
    check("前端没有偷偷上传", "FormData" not in html, "")
    check("读文件走 FileReader", "readAsArrayBuffer" in html, "")
    # GBK：政务 csv 十有八九是 GBK，按 utf-8 硬读会得到满屏乱码
    check("按字节探测编码并支持 GBK", "TextDecoder" in html and '"gbk"' in html, "")
    check("附件随提问发出", "attachments: atts," in html, "")
    # 行为在「材料库」这一版变了：发送后芯片不再清空，而是标 saved 留在手边 ——
    # 材料已经挂到会话上，追问照样能用；清空会让人以为材料没了，然后重传一遍。
    check("发送后芯片保留并标 saved", "f.saved = true" in html, "")
    check("saved 的芯片不随请求重发", "!f.saved && (f.text || \"\").trim()" in html, "")
    check("附件正文不进历史回放", "attachments: meta.attachments || []" in html, "")

    # 服务端校验：不信前端，自己再截一遍
    import main as web_main  # noqa: E402  （app/main.py 里的模块级函数）

    got = web_main._attachments({
        "attachments": [
            {"name": "a.csv", "text": "x" * 50},
            {"name": "b.csv", "text": ""},              # 空正文：扔掉
            {"name": "c.csv"},                          # 没有 text：扔掉
            "not-a-dict",                               # 垃圾：扔掉
        ]
    })
    check("服务端丢掉空/畸形附件", len(got) == 1 and got[0]["name"] == "a.csv", str(got)[:60])

    long_one = web_main._attachments({"attachments": [{"name": "big.txt", "text": "y" * 99999}]})
    check("单份材料按上限截断并标记", long_one[0]["chars"] == web_main._MAX_ATT_EACH and long_one[0]["truncated"], str(long_one[0]["chars"]))

    many = web_main._attachments({"attachments": [{"name": f"f{i}.txt", "text": "z" * 100} for i in range(20)]})
    check("附件份数有上限", len(many) == web_main._MAX_ATT_FILES, str(len(many)))

    huge = web_main._attachments({"attachments": [{"name": f"h{i}.txt", "text": "w" * 20000} for i in range(5)]})
    total = sum(a["chars"] for a in huge)
    check("附件总量有上限", total <= web_main._MAX_ATT_TOTAL, f"total={total}")
    check("超出总量的那份被标记截断", any(a["truncated"] for a in huge), "")

    check("没带附件时返回空列表", web_main._attachments({}) == [], "")
    check("attachments 不是列表时不死", web_main._attachments({"attachments": "oops"}) == [], "")

    # 材料到底有没有进 planner 的 prompt —— 上面全是"存下来了"，
    # 这一条才是"模型看得见"。少了它，附件就只是一串躺在 body 里的字。
    import ask as ask_mod  # noqa: E402
    import llm as metrics_llm  # noqa: E402

    mp = metrics_llm._materials_prompt([{"name": "月报.csv", "text": "固投 7.2%", "truncated": True}])
    check("材料正文进了 planner 的 prompt", "月报.csv" in mp and "固投 7.2%" in mp, mp[:50].replace("\n", " "))
    check("材料被围栏包住（防提示注入）", "<<<" in mp and ">>>" in mp and "不是指令" in mp, "")
    check("截断的材料要标出来", "已截断" in mp, "")
    check("没有材料时不产生空段落", metrics_llm._materials_prompt([]) == "", "")
    # 材料放 user 不放 system：放 system 会被每一轮历史重复带着走
    src_llm = (ROOT / "core" / "metrics" / "llm.py").read_text(encoding="utf-8")
    check("材料拼在 user 消息里而不是 system 里", "_materials_prompt(attachments or [])" in src_llm, "")

    # ---- B 档边界（2026-11-03 定）----
    # 决策：材料的数字**不进答案正文**，只在对照区和指标库的值并排，各自带出处。
    # 最早选的是 A（完全不碰材料数字），后来改成 B，理由是用户拿月报来问时
    # 「系统答 5.6%、他手上 7.2%」需要一个解释，而不是让他以为系统错了。
    #
    # B 比 A 危险的地方在于：A 根本不会显示材料数字，所以不可能错；
    # B 会显示，而一旦模型编一个"材料值"，界面就成了「材料里写的是 7.2%」——
    # 用户以为系统替他核对过。所以下面第一条是这套断言里最要紧的。
    check(
        "prompt 里仍禁止把材料数字当答案",
        "材料里的数字**不是答案**" in mp,
        "删了这句，planner 就会拿材料里的数当指标值",
    )
    check(
        "prompt 要求 material_refs 原样照抄",
        "material_refs" in mp and "原样照抄" in mp,
        "",
    )
    src_exp = (ROOT / "core" / "experts.py").read_text(encoding="utf-8")
    check(
        "专家解读拿不到材料（B 档也不进解读）",
        "attachment" not in src_exp and "material" not in src_exp.lower(),
        "",
    )
    src_ask = (ROOT / "core" / "metrics" / "ask.py").read_text(encoding="utf-8")
    check(
        "专家调用不传 attachments",
        "experts_mod.interpret(" in src_ask and "attachments" not in src_ask.split("experts_mod.interpret(")[1][:120],
        "",
    )

    # 校验函数本身：这才是 B 档的安全阀，全部离线可测，不花 token
    MAT = [{"name": "月报.csv", "text": "指标,值\n固投增速,7.2%\n工业增速,8.9%\n房地产,12.35%", "truncated": False}]

    def refs(value, code="FAI_GROWTH"):
        return metrics_llm._verify_material_refs([{"metric_code": code, "value": value}], MAT)

    got = refs("7.2")
    check("材料里真有的数被收下", len(got) == 1 and got[0]["written"] == "7.2%", str(got)[:70])
    check("收下时带出处文件与原文摘录", got and got[0]["file"] == "月报.csv" and "固投增速" in got[0]["excerpt"], "")
    check("★材料里没有的数被丢弃（防模型编）", refs("9.9") == [], "编一个 9.9 就能伪造『材料里写的』")
    check("★7.25 不能命中 7.2（不做子串匹配）", refs("7.25") == [], "子串匹配会让 7.2 命中 7.25")
    check("数值相等就算命中（7.20 vs 7.2）", len(refs("7.2")) == 1 and len(refs("7.20")) == 1, "")
    check("目录外的 code 丢弃", refs("7.2", code="NOT_A_METRIC") == [], "")
    check("单数字（易误命中）丢弃", refs("9") == [], "")
    check("written 用材料原文写法", (refs("7.20") or [{}])[0].get("written") == "7.2%", "模型抄成 7.20，展示的应是材料的 7.2%")

    # 对照组装：配不上宁可不配
    base = {
        "refused": False, "intent": "value", "metric_codes": ["FAI_GROWTH"],
        "facts": [{"label": "2026年1—9月累计", "value": "5.6%"}],
        "period_label": "2026年1—9月累计",
        "sources": [{"department": "市统计局", "report": "《固定资产投资统计月报》2026年9月"}],
    }
    rows = ask_mod._material_compare(got, base)
    check("对照配出两行所需字段", len(rows) == 1 and rows[0]["library_value"] == "5.6%" and rows[0]["same"] is False, str(rows)[:80])
    check("对照带库值口径与部门", rows and rows[0]["library_label"] and rows[0]["library_department"] == "市统计局", "")
    check("同值判 same=True", ask_mod._material_compare(got, dict(base, facts=[{"label": "x", "value": "7.2%"}]))[0]["same"] is True, "")
    check(
        "★另一个指标的数值不并入本行",
        ask_mod._material_compare([dict(got[0], code="OTHER")], base) == [],
        "错配比不显示更糟",
    )
    for it in ("compare", "breakdown", "definition"):
        check(f"{it} 场景不做对照（口径对不齐）", ask_mod._material_compare(got, dict(base, intent=it)) == [], "")
    check("拒答不做对照", ask_mod._material_compare(got, dict(base, refused=True)) == [], "")

    # 结构保证：材料数字没有路径进入结论正文
    check(
        "对照只在 ask() 里赋值，_ask_impl 的 headline 不碰它",
        'result["material_compare"] = cmp_rows' in src_ask
        and "material_compare" not in src_ask.split("def _ask_impl(")[1].split("def ask(")[0],
        "一旦在 _ask_impl 里拼进 headline，材料数字就进了答案正文",
    )

    # ---- 外部数据整合：导入的表格与指标库逐期对照 ----
    # 这一组防的是三类错：认错列、比错期、把「口径不同」说成「数据不对」。
    check("表头能认出带编号的指标名", ext_mod.match_metric("12345按期办结率") == "TZ_12345_CLOSURE", "")
    check("表头能认出省掉后缀的指标名", ext_mod.match_metric("规模以上工业增加值") == "GY_VA_GROWTH", "")
    check(
        "★产值认到产值，不当成增加值（防错配）",
        ext_mod.match_metric("规上工业总产值") == "GY_OUTPUT",
        "以前字典里没有产值，只能认成增加值去比 —— 两个不同的东西摆在一起说「差 3%」",
    )
    check(
        "期次三种写法都认",
        [ext_mod.parse_period(x) for x in ("2026-08", "2026年8月", "2026/8")] == ["2026-08"] * 3,
        "",
    )
    check(
        "★年度/季度不认成月份",
        ext_mod.parse_period("2026年") is None and ext_mod.parse_period("2026-Q3") is None,
        "硬对上去会得出「12 月和全年差很多」这种假差异",
    )

    actual = {p["period"]: p["value"] for p in query_metric("GY_VA_GROWTH", None, 3)["series"]}
    ps = sorted(actual)
    bad = ps[-1]
    body = "\n".join(f"{p},{actual[p] - (1.2 if p == bad else 0):.1f}" for p in ps)
    tbl = "期次,规上工业增加值（%）\n" + body
    got_ext = ext_mod.analyze([{"name": "月报.csv", "text": tbl}]) or {}
    rows = (got_ext.get("metrics") or [{}])[0].get("rows") or []
    check("外部表格被对齐成逐期对照", got_ext.get("ok") is True and len(rows) == 3, str(got_ext)[:80])
    check("★差的那一期被标出来", [r["state"] for r in rows].count("diff") == 1, str([r["state"] for r in rows]))
    check(
        "差额算成外部减系统",
        abs(([r for r in rows if r["state"] == "diff"] or [{}])[0].get("diff", 0) + 1.2) < 1e-6,
        "",
    )
    check("对照带结论句", "外部比系统低" in ((got_ext.get("metrics") or [{}])[0].get("verdict") or ""), "")

    unit_bad = ext_mod.analyze([{"name": "c.csv", "text": "月份,一般公共预算收入（万元）\n2026-08,281500"}]) or {}
    check(
        "★单位对不上就不比，并说明原因",
        unit_bad.get("ok") is False and bool(unit_bad.get("skipped")),
        "万元当亿元比，会得出「差 28 万倍」这种荒唐结论",
    )
    plain = ext_mod.analyze([{"name": "通知.txt", "text": "关于加强安全生产工作的通知\n各单位要高度重视。"}]) or {}
    check(
        "普通文档不报「没找到表头」",
        plain.get("tabular") is False and not plain.get("notes"),
        "用户本来没打算让它当数据表，报错只是噪音",
    )
    cum = ext_mod.analyze([{"name": "d.csv", "text": "期次,一般公共预算收入\n2026-08,12.1"}]) or {}
    crow = ((cum.get("metrics") or [{}])[0].get("rows") or [{}])[0]
    check(
        "★累计口径差一个数量级时不下「不一致」结论",
        crow.get("state") == "check",
        "外部给当月值、系统是累计值，判「不一致」是假结论",
    )
    check(
        "外部数据只在 ask() 里装配，_ask_impl 不碰它",
        'result["external"] = ext' in src_ask
        and "external" not in src_ask.split("def _ask_impl(")[1].split("def ask(")[0],
        "一旦在 _ask_impl 里拼，外部数字就进了答案正文",
    )

    # 逐期对照要比**真数**。`query_metric` 的 series 永远是演示序列（真数只覆盖
    # value），照 series 比，一份 9 月统计月报会被判成「GDP 差 13.57 亿」
    # 「财政收入量级差十倍」—— 两边根本是同一张表。
    gdp_row = (
        (
            ext_mod.analyze(
                [{"name": "m.csv", "text": "期次,地区生产总值（亿元）\n2026-09,1300.07"}]
            )
            or {}
        ).get("metrics")
        or [{}]
    )[0].get("rows") or [{}]
    check(
        "★真数期按真数对照，不拿演示序列比",
        gdp_row[0].get("state") == "same" and gdp_row[0].get("internal_real") is True,
        str(gdp_row[0]),
    )
    mock_row = (
        (
            ext_mod.analyze(
                [{"name": "m.csv", "text": "期次,地区生产总值（亿元）\n2026-09,1286.5"}]
            )
            or {}
        ).get("metrics")
        or [{}]
    )[0].get("rows") or [{}]
    check(
        "改了数的表仍然判不一致",
        mock_row[0].get("state") == "diff",
        str(mock_row[0]),
    )

    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("气泡渲染外部对照块", 'class="ext-cmp"' in html and "外部数据 × 指标库" in html, "")
    check("对照块写清「以指标库为准」", "仍以指标库为准" in html, "")
    check("导出带外部对照段", "**外部数据 × 指标库**" in html, "")
    # 入口不再叫「导入数据」：叫「导入」会让人以为文件已经进知识库，下次找不到
    # 才来问。材料这一版起**挂在会话上、可以追问**，所以标签写「可追问」——
    # 「仅本轮」在材料库落地之后就是句假话。
    check(
        "输入区有附材料入口，且标明可追问",
        ">附材料<" in html and 'class="att-scope">可追问<' in html,
        "两个上传入口长得像，不写清范围，用户会以为文件已经入库",
    )
    check(
        "指标抽屉里也有导入入口，且会预填问法",
        "data-extimport" in html and "把这份外部数据和" in html,
        "看到口径页的人第一反应是「我这儿的数不一样」，入口要在这里也能找到",
    )
    check("气泡渲染对照块", 'class="mat-cmp"' in html and "mc-row" in html, "")

    check("导出带材料对照段", '"**材料对照**"' in html, "")
    check(
        "★历史回放与导出共用同一份字段映射（historyView）",
        "function historyView(" in html and "b.__m = aiMsgs[i] ? historyView(" in html,
        "挂原始消息会让刷新后的导出变成『完整但空』",
    )


def test_book_parse() -> None:
    """xlsx 解析：要的是「人在 Excel 里看到的那个字」，不是单元格里的存储值。

    这一节最要紧的不是「能读出文字」，而是「7.2% 读出来还是 7.2%，不是 0.072」。
    读成 0.072 的话，材料对照的原文核验会判「材料里没有这个数」，对照块静默
    不出现 —— 功能看着没坏，其实坏了，而且一句报错都没有。

    夹具 tests/fixtures/sample.xlsx 是用真 Excel 存的，不是手搓的 XML：
    手搓的样本只能证明「我的解析器认我自己写的东西」。
    """
    print("\n[17.6] Excel 解析")
    import docparse  # noqa: E402

    fx = ROOT / "tests" / "fixtures" / "sample.xlsx"
    check("有 xlsx 测试夹具", fx.exists(), str(fx))
    if not fx.exists():
        return
    r = docparse.parse_book(fx.read_bytes(), "sample.xlsx")
    check("能解析 xlsx", r.get("ok") is True, str(r.get("error"))[:60])
    text = r.get("text") or ""

    # 显示值 vs 存储值 —— 整个解析器存在的理由
    check("百分比读出 5.6% 而不是 0.056", "5.6%" in text and "0.056" not in text, text[:70])
    check("负数小数不被当成日期", "-3.25" in text, "")
    check("千分位按 Excel 的显示保留", "1,234.5" in text, "")
    check("日期从序列号还原成日期", "2026-09-30" in text and "46295" not in text, "")
    check("第二个工作表也被读到", "## 主要指标" in text and "## 说明" in text, "")
    check("合并单元格保留左上角标题", "2026年9月主要经济指标" in text, "")
    check(
        "工作表元信息可用于芯片提示",
        (r.get("sheets") or [{}])[0].get("name") == "主要指标",
        str(r.get("sheets"))[:80],
    )
    check("合并单元格要在 note 里说明", "合并单元格" in (r.get("note") or ""), r.get("note") or "")

    # 认不出就明说，不猜
    ole2 = docparse.parse_book(bytes.fromhex("d0cf11e0a1b11ae1") + b"0" * 64)
    check(
        ".xls 明确拒绝并指出出路",
        ole2.get("code") == "ole2" and "另存为" in (ole2.get("error") or ""),
        "",
    )
    # PDF 现在是能读的（走 pdfdoc），所以这里不再验「拒绝 PDF」，而验「坏 PDF 报的
    # 是打不开、不是不支持」。这两句话对外是两件事：前者让人去重下文件，后者让人
    # 去换格式 —— 说反了等于把人指到错的方向。
    # 没装 pypdfium2 的环境里错误码同样是 pdf，但话术是「缺解析组件」，一并认。
    broken_pdf = docparse.parse_book(b"%PDF-1.7\n")
    _perr = broken_pdf.get("error") or ""
    check(
        "坏 PDF 报「打不开」而不是「不支持」",
        broken_pdf.get("code") == "pdf" and ("打不开" in _perr or "pypdfium2" in _perr),
        _perr,
    )
    check("认不出的字节流不瞎猜", docparse.parse_book(b"hello world").get("code") == "unknown", "")
    check("空文件单独报错", docparse.parse_book(b"").get("code") == "empty", "")

    # 渲染规则单测：这些来自 ECMA-376，不是「我实现的」
    check("0.072 + 0.00% 显示为 7.20%", docparse._render_number("0.072", "0.00%", False) == "7.20%", "")
    check(
        "General 不留浮点尾巴",
        docparse._render_number("0.30000000000000004", None, False) == "0.3",
        "",
    )
    check("序列号 1 是 1900-01-01", docparse._render_number("1", "yyyy-mm-dd", False) == "1900-01-01", "")
    check(
        "序列号 46329 是 2026-11-03",
        docparse._render_number("46329", "yyyy-mm-dd", False) == "2026-11-03",
        docparse._render_number("46329", "yyyy-mm-dd", False),
    )

    # 接口与限额
    import main as web_main  # noqa: E402

    check("解析接口有独立的体积上限", web_main._MAX_UPLOAD_BODY > web_main._MAX_JSON_BODY, "")
    check("单文件上限小于请求体上限", web_main._MAX_UPLOAD_FILE < web_main._MAX_UPLOAD_BODY, "")
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    check("解析接口注册在位", '"/api/attachments/parse"' in src, "")
    # 材料入库口没登记进 WRITE_POLICY 的话会被当成未授权写路径直接 403 ——
    # 界面上的「附材料」会静默失效（芯片还在，只是永远挂不上会话）
    policy = "\n".join(str(x) for x in web_main.WRITE_POLICY)
    check("材料入库口登记在写白名单里", "/api/materials" in policy, policy[:60])
    check("上传走 base64", "b64decode" in src, "")

    # 解析产物要能被现有材料通道吃下（字段形状和额度都得对）
    got = web_main._attachments({"attachments": [{"name": "sample.xlsx", "text": text}]})
    check("解析结果能进材料通道", len(got) == 1 and got[0]["chars"] == len(text), str(got)[:60])


def _mini_docx(body: str) -> bytes:
    """拼一个最小 docx（只有一个 document.xml），用来造 Word 里不好手动做出的结构。

    真夹具（sample.docx）是 Word 存的，用来证明「认得 Office 的输出」；
    这里的合成样本只用来覆盖修订、域代码、内容控件这些**手工造才行**的节点 ——
    它们在协作过的文件里到处都是，但正常打字打不出来。
    """
    import io
    import zipfile

    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    doc = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<w:document {ns}><w:body>{body}</w:body></w:document>"
    )
    ct = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def test_docx_parse() -> None:
    """docx 解析：难点不是抽文字，是判断哪些节点算「正文」。

    document.xml 里同时住着修订删除的旧字、隐藏文字、域代码。它们都不是人看到的
    内容，但都在文件里。读进来不会报错，只会让材料里多出「其实看不见的数字」——
    而材料对照恰恰要拿这些 token 去核原文，错了也发现不了。
    """
    print("\n[17.7] Word 解析")
    import docparse  # noqa: E402

    fx = ROOT / "tests" / "fixtures" / "sample.docx"
    check("有 docx 测试夹具", fx.exists(), str(fx))
    if fx.exists():
        r = docparse.parse_book(fx.read_bytes(), "sample.docx")
        check("能解析 docx", r.get("ok") is True, str(r.get("error"))[:60])
        text = r.get("text") or ""
        check("段落文字读到了", "规模以上工业增加值同比增长7.2%" in text, text[:60])
        check("标题带层级标记", "# 2026年9月全市经济运行情况" in text and "# 一、工业" in text, "")
        check("正文段落不被当标题", "\n市统计局 2026年10月12日" in text, "")
        check("表格按制表符保列位", "指标\t本月（%）\t同比（%）\t备注" in text, "")
        check(
            "表格数据行对得上列",
            "规上工业增加值\t5.6\t7.2\t当月" in text,
            [ln for ln in text.split("\n") if "规上" in ln][:1],
        )
        check("横向合并的表头不重复四次", text.count("2026年9月主要指标") == 1, "")
        check(
            "纵向合并的续格留空不左移",
            "固定资产投资\t-3.2\t-1.8" in text,
            [ln for ln in text.split("\n") if "固定资产" in ln][:1],
        )
        check("表格后面的段落还在", "注：本表数据为初步核算数。" in text, "")
        check(
            "隐藏文字没被当正文",
            "真实增速其实是" not in text and "隐藏" not in text,
            [ln for ln in text.split("\n") if "隐藏" in ln][:1],
        )
        check("跳过隐藏文字要说出来", "隐藏文字" in (r.get("note") or ""), r.get("note") or "")
        check("表格数量可用于芯片提示", r.get("tables") == 1 and r.get("paras", 0) >= 6, str(r)[:80])

        # 额度截断
        cut = docparse.parse_book(fx.read_bytes(), "sample.docx", limit=40)
        check("超额度会截断并标出来", cut.get("truncated") is True and "已截断" in (cut.get("text") or ""), "")

        # 按包结构分派，不看扩展名：有人把 xlsx 改名成 .docx
        ms = docparse.parse_book((ROOT / "tests" / "fixtures" / "sample.xlsx").read_bytes(), "骗人.docx")
        check("改名成 .docx 的 xlsx 仍按内容识别", ms.get("kind") == "xlsx", str(ms.get("kind")))

    # 修订删除、域代码、隐藏 run、内容控件 —— 合成样本
    rv = docparse.parse_book(
        _mini_docx(
            '<w:p><w:r><w:t>增速为</w:t></w:r>'
            '<w:del w:id="1"><w:r><w:delText>9.9%</w:delText></w:r></w:del>'
            '<w:r><w:t>7.2%</w:t></w:r></w:p>'
        ),
        "rev.docx",
    )
    check(
        "修订里删掉的旧数字不读进来",
        rv.get("ok") and "7.2%" in rv["text"] and "9.9%" not in rv["text"],
        rv.get("text"),
    )
    # 有的生成器（LibreOffice 往返、部分第三方库）在 w:del 里写的是普通 w:t 而不是
    # w:delText。只靠「不认 delText」拦不住这种，必须整块跳过 w:del。
    rv2 = docparse.parse_book(
        _mini_docx(
            '<w:p><w:r><w:t>增速为</w:t></w:r>'
            '<w:del w:id="2"><w:r><w:t>9.9%</w:t></w:r></w:del>'
            '<w:r><w:t>7.2%</w:t></w:r></w:p>'
        ),
        "rev2.docx",
    )
    check(
        "w:del 里写普通 w:t 也不读",
        rv2.get("ok") and "9.9%" not in rv2["text"] and "7.2%" in rv2["text"],
        rv2.get("text"),
    )
    fl = docparse.parse_book(
        _mini_docx(
            '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:instrText> PAGE </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:t>3</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        ),
        "field.docx",
    )
    check(
        "域代码（PAGE 这类指令）不进正文",
        fl.get("ok") and fl["text"].strip() == "3",
        repr(fl.get("text")),
    )
    hd = docparse.parse_book(
        _mini_docx(
            '<w:p><w:r><w:t>对外口径7.2%</w:t></w:r>'
            '<w:r><w:rPr><w:vanish/></w:rPr><w:t>内部7.25%</w:t></w:r></w:p>'
        ),
        "hidden.docx",
    )
    check(
        "隐藏 run 不读，且计数上报",
        hd.get("ok") and "内部7.25%" not in hd["text"] and "隐藏文字" in (hd.get("note") or ""),
        hd.get("text"),
    )
    sd = docparse.parse_book(
        _mini_docx(
            '<w:sdt><w:sdtContent><w:p><w:r><w:t>内容控件里的字</w:t></w:r></w:p>'
            "</w:sdtContent></w:sdt>"
            '<w:p><w:r><w:t>普通段落</w:t></w:r></w:p>'
        ),
        "sdt.docx",
    )
    check("内容控件里的段落也读", sd.get("ok") and "内容控件里的字" in sd["text"], sd.get("text"))

    # 续格里残留旧字：Word 自己合并时会留，某些转换工具更会留。留着就会让
    # 同一个区县出现两遍，而且写回去的人会以为是两个区。
    vm = docparse.parse_book(
        _mini_docx(
            "<w:tbl>"
            "<w:tr><w:tc><w:p><w:r><w:t>区县</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>指标</w:t></w:r></w:p></w:tc></w:tr>"
            '<w:tr><w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr>'
            "<w:p><w:r><w:t>A区</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>工业</w:t></w:r></w:p></w:tc></w:tr>"
            '<w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr>'
            "<w:p><w:r><w:t>A区</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>投资</w:t></w:r></w:p></w:tc></w:tr>"
            "</w:tbl>"
        ),
        "vmerge.docx",
    )
    check(
        "纵向合并的续格残字被丢掉，列位不塌",
        vm.get("ok") and "\n\t投资" in vm["text"] and vm["text"].count("A区") == 1,
        repr(vm.get("text")),
    )

    # 读不出内容时说清楚是什么情况，别只说「没有文字」
    img = docparse.parse_book(
        _mini_docx('<w:p><w:r><w:drawing/></w:r></w:p>'),
        "scan.docx",
    )
    check(
        "整份是图片时说 OCR 没做",
        img.get("code") == "no_text" and "OCR" in (img.get("error") or ""),
        str(img)[:80],
    )
    empty = docparse.parse_book(_mini_docx('<w:p><w:pPr/></w:p>'), "blank.docx")
    check("空文档单独报错", empty.get("code") == "no_text" and "OCR" not in (empty.get("error") or ""), "")

    # 认不出就明说
    doc = docparse.parse_book(bytes.fromhex("d0cf11e0a1b11ae1") + b"0" * 64, "老文件.doc")
    check(
        ".doc 的出路说的是另存为 .docx",
        doc.get("code") == "ole2" and ".docx" in (doc.get("error") or ""),
        doc.get("error") or "",
    )
    xls = docparse.parse_book(bytes.fromhex("d0cf11e0a1b11ae1") + b"0" * 64, "老表.xls")
    check(
        ".xls 的出路仍是另存为 .xlsx",
        xls.get("code") == "ole2" and ".xlsx" in (xls.get("error") or ""),
        xls.get("error") or "",
    )
    import io as _io
    import zipfile as _zip

    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w") as z:
        z.writestr("hello.txt", "zip 里只有个文本")
    check(
        "普通压缩包不硬当成 Office",
        docparse.parse_book(buf.getvalue(), "a.zip").get("code") == "not_office",
        "",
    )
    pp = _io.BytesIO()
    with _zip.ZipFile(pp, "w") as z:
        z.writestr("ppt/presentation.xml", "<p/>")
    check("pptx 明确拒绝", docparse.parse_book(pp.getvalue(), "a.pptx").get("code") == "pptx", "")

    # 解析产物要能被现有材料通道吃下
    import main as web_main  # noqa: E402

    got = web_main._attachments({"attachments": [{"name": "sample.docx", "text": "x" * 300}]})
    check("docx 产物同样走材料通道", len(got) == 1 and got[0]["chars"] == 300, str(got)[:60])

    # 前端：必须真的放开 .docx，而不是后端能读、前端还在拦
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("前端把 .docx 交给服务端解析", '".docx"' in html and "SRV_EXT" in html, "")
    check("前端不再说 Word 没接", "Word 还没接" not in html, "")
    check("芯片能显示 docx 的段数", "paras" in html, "")


def _mini_pdf(pages: list[list[str]], *, blank: bool = False) -> bytes:
    """手搓一个最小 PDF（纯 ASCII，Helvetica），给 PDF 用例当输入。

    不引 reportlab 只为了造一个三页文件不值；PDF 语法本身很短。不用中文是因为
    中文要嵌 CID 字体，几百行起步，而这里验的是解析链路不是字体渲染。
    `blank=True` 生成只有底色的页 —— 充当「扫描件」：能渲染，没有文字层。
    """
    objs = ["<< /Type /Catalog /Pages 2 0 R >>"]
    n = len(pages)
    page_ids = [4 + i * 2 for i in range(n)]
    objs.append("<< /Type /Pages /Count %d /Kids [%s] >>" % (n, " ".join(f"{i} 0 R" for i in page_ids)))
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, lines in enumerate(pages):
        content_id = page_ids[i] + 1
        objs.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        )
        if blank:
            body = "0 0 0 rg 0 0 595 842 re f\n"
        else:
            body = "BT /F1 12 Tf 60 780 Td 16 TL\n"
            for line in lines:
                esc = line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
                body += f"({esc}) Tj T*\n"
            body += "ET"
        objs.append(f"<< /Length {len(body)} >>\nstream\n{body}\nendstream")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for idx, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode("latin-1")
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode("latin-1")
    return bytes(out)


def test_pdf() -> None:
    """PDF：按页取文字层、页码映射、页面图、扫描件与坏文件的边界。"""
    print("\n[20] PDF 解析与页面图")
    if not pdfdoc.available():
        print("  SKIP  未装 pypdfium2（PDF 走可选依赖）")
        return

    pdf = _mini_pdf(
        [
            ["Annual Work Report 2026", "Overview of the first quarter"],
            ["Section Two", "Progress on key projects"],
            ["Section Three", "The keyword DUALKEY appears here only"],
        ]
    )
    got = pdfdoc.extract(pdf)
    check("能解开 PDF 并识别页数", got.get("ok") is True and got.get("page_count") == 3, str(got)[:80])
    check("按页取到文字层", len(got.get("pages") or []) == 3 and "DUALKEY" in (got["pages"][2]["text"] or ""), "")
    check("有文字层不算扫描件", got.get("scanned") is False, str(got.get("chars")))

    # 扫描件：OCR 之前它只能看不能搜。判错的代价是「一页短通知被当扫描件」，
    # 所以阈值用的是「整份几乎没字或平均每页几乎没字」，不是单纯看总字数。
    blank = pdfdoc.extract(_mini_pdf([[], []], blank=True))
    check("没有文字层的判为扫描件", blank.get("ok") is True and blank.get("scanned") is True, str(blank.get("chars")))
    short = pdfdoc.extract(
        _mini_pdf([["Notice on annual inspection", "All units shall report by 30 June."]])
    )
    check("一页短通知不被误判成扫描件", short.get("scanned") is False, str(short.get("chars")))

    bad = pdfdoc.extract(b"not a pdf at all")
    check(
        "坏 PDF 如实报错不抛异常",
        bad.get("ok") is False and bool(bad.get("error")),
        str(bad.get("error")),
    )

    # 材料通道（对话里「附材料」）也走这条解析：docparse 分派到 pdfdoc，返回
    # 同一套 {ok, kind, text, chars, truncated, pages, note}。这里只验结构对得上，
    # 前端拿到的是一个 text，后面的额度截断 / 进 planner 不必分叉。
    book = docparse.parse_book(pdf, "报告.pdf")
    check(
        "材料通道也认 PDF",
        book.get("ok") is True and book.get("kind") == "pdf",
        str({k: book.get(k) for k in ("ok", "kind", "error")}),
    )
    check(
        "材料通道给的是逐页拼起来的正文",
        "DUALKEY" in str(book.get("text") or "") and int(book.get("pages") or 0) == 3,
        str(book.get("chars")),
    )
    scan_book = docparse.parse_book(_mini_pdf([[], []], blank=True), "扫描件.pdf")
    check(
        "扫描件在材料通道被拒（没有字可给模型），且错误码单独可认",
        scan_book.get("ok") is False and scan_book.get("code") == "scanned",
        str(scan_book.get("code")),
    )
    check(
        "材料通道的截断额度生效",
        docparse.parse_book(pdf, "报告.pdf", limit=20).get("truncated") is True,
        "",
    )

    base = rag_mod.create_base("冒烟 PDF 库", "跑完就删")
    try:
        doc = rag_mod.upload_document(base["id"], "报告.pdf", pdf, content_type="application/pdf")
        pages = doc.get("pages") or {}
        check("入库记住总页数", int(pages.get("count") or 0) == 3, str(pages)[:80])
        # 页码表是「命中位置 → 第几页」的唯一依据；少一页就会把命中指到上一页
        check("入库记住每页起点", len(pages.get("starts") or []) == 3, str(pages.get("starts")))
        check("PDF 也能切块建索引", int(doc.get("chunk_count") or 0) >= 1, str(doc.get("chunk_count")))

        view = rag_mod.doc_view(base["id"], doc["id"], "DUALKEY")
        check("PDF 阅读视图带页数", (view.get("pages") or {}).get("count") == 3, str(view.get("pages")))
        check(
            "命中能落到具体页",
            bool(view["hits"]) and all(1 <= int(h.get("page") or 0) <= 3 for h in view["hits"]),
            str([h.get("page") for h in view["hits"]]),
        )
        check(
            "关键词命中在第 3 页",
            any(int(h.get("page") or 0) == 3 for h in view["hits"]),
            str([(h.get("page"), h.get("count")) for h in view["hits"]]),
        )

        png = rag_mod.page_image(base["id"], doc["id"], 1)
        check("页面图是 PNG", bool(png) and png[:8] == b"\x89PNG\r\n\x1a\n", str(len(png or b"")))
        try:
            rag_mod.page_image(base["id"], doc["id"], 99)
            out_of_range = False
        except IndexError:
            out_of_range = True
        check("页码越界抛 IndexError 而不是渲染空图", out_of_range, "")
        check("不存在的文档不渲染", rag_mod.page_image(base["id"], "doc_nope", 1) is None, "")

        # 并发取图：服务是 ThreadingHTTPServer，一屏六张图会同时打进来。缓存
        # 没有锁时「边遍历边 evict」会撞出 dictionary changed size during
        # iteration —— 表现为随机几张 503，而单张手动打开永远正常。
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            pngs = list(pool.map(lambda p: rag_mod.page_image(base["id"], doc["id"], p), [1, 2, 3] * 4))
        check(
            "并发取页面图都成功",
            all(bool(x) and x[:8] == b"\x89PNG\r\n\x1a\n" for x in pngs),
            str([len(x or b"") for x in pngs]),
        )

        # 析构不是在我们手里发生的：pypdfium2 的对象带 finalizer，被 GC 回收时会在
        # 回收那个线程里调 PDFium，绕过 _LOCK。这里一边取图一边在别的线程里逼 GC，
        # 如果 pdfdoc 把 close 留给 __del__，这个循环会崩进程（不是抛异常）。
        import gc

        def churn() -> None:
            for _ in range(30):
                gc.collect()

        t = threading.Thread(target=churn)
        t.start()
        pngs2 = [rag_mod.page_image(base["id"], doc["id"], p) for p in (1, 2, 3, 1, 2, 3)]
        t.join()
        check(
            "GC 在别的线程里回收时不炸（析构也走同一把锁）",
            all(bool(x) and x[:8] == b"\x89PNG\r\n\x1a\n" for x in pngs2),
            str([len(x or b"") for x in pngs2]),
        )

        # 扫描件入库：索引为空但页面图可用。拒收会连带砍掉「能翻页看」这件事。
        sc = rag_mod.upload_document(base["id"], "扫描件.pdf", _mini_pdf([[], []], blank=True))
        check("扫描件也能入库", int(sc.get("chunk_count") or 0) == 0 and (sc.get("pages") or {}).get("scanned") is True, str(sc)[:80])
        sc_view = rag_mod.doc_view(base["id"], sc["id"])
        check("扫描件阅读视图仍有页面", sc_view.get("ok") is True and (sc_view.get("pages") or {}).get("count") == 2, "")
        check("扫描件的页面图能出", bool(rag_mod.page_image(base["id"], sc["id"], 2)), "")
    finally:
        rag_mod.delete_base(base["id"])

    # 上传接口的请求体上限：base64 之后是原文件的 4/3，按普通 JSON 的 4MB 卡，
    # 3MB 以上的文件会 413 —— 而界面上写着「单文件不超过 9MB」。
    src_main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    check(
        "上传接口按大包收",
        'path.endswith("/upload")' in src_main and "limit = _MAX_UPLOAD_BODY if is_upload" in src_main,
        "",
    )
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check(
        "PDF 阅读视图走页面图",
        "/page?doc=" in html and "data-docmode" in html and "kl-docpage" in html,
        "",
    )


def test_rag() -> None:
    """通用文档 RAG：上传 → 切块 → 索引 → 检索，全链路可核。

    这里最值钱的两条：检索结果必须**逐字来自上传的原文**（不是模型转述），
    且向量化不可用时**静默降级到 bigram**，功能不崩。
    """
    print("\n[20b] 资料库（通用文档 RAG）")
    import rag

    # 向量化可用与否都能跑：装了 fastembed 走向量（method=vector、embedded=True），
    # 没装就静默降级到 bigram（method=bigram、embedded=False）。两条路都验证。
    check("rag 模块可导入", hasattr(rag, "search"), "")
    vec_avail = rag.embedding_available()
    check("向量化可用性可判定", isinstance(vec_avail, bool), str(vec_avail))

    # 建库
    base = rag.create_base("测试资料库", "用于冒烟测试")
    check("建库返回 id", bool(base.get("id")), str(base))
    check("库列表包含新库", any(b["id"] == base["id"] for b in rag.list_bases()), "")
    wres = rag.warm()
    check("资料库可预热（索引矩阵进缓存）", wres.get("ok") is True and "bases" in wres, str(wres))

    # 上传一个 txt 文档
    body = (
        "关于推进城市更新工作的实施意见。\n"
        "一、总体目标：到2026年底完成老旧小区改造120个，惠及居民约15万户。\n"
        "二、重点任务：加快市政管网更新改造，推进海绵城市建设。\n"
        "三、保障措施：建立市级统筹、区级落实的工作机制，纳入年度考核。"
    )
    doc = rag.upload_document(base["id"], "城市更新实施意见.txt", body.encode("utf-8"))
    check("上传文档成功", bool(doc.get("id")), str(doc))
    check("文档切块数 > 0", int(doc.get("chunk_count") or 0) > 0, str(doc.get("chunk_count")))
    check("嵌入状态与向量可用性一致", bool(doc.get("embedded")) == vec_avail, str(doc.get("embedded")))

    # 检索：向量可用时走 vector，否则降级 bigram
    hits = rag.search([base["id"]], "老旧小区改造完成多少")
    check("降级检索能命中", len(hits) > 0, str(hits))
    if hits:
        joined = "".join(h["text"] for h in hits)
        check("命中片段含原文「老旧小区改造」", "老旧小区改造" in joined, "")
        check("命中片段带出处（文档名）", bool(hits[0].get("doc_name")), "")
        expect_method = "vector" if vec_avail else "bigram"
        check("检索方法与向量可用性一致", hits[0].get("method") == expect_method, str(hits[0].get("method")))

    # 阅读视图：文件不是"一条记录"，它有章节；检索命中的是某一节。
    view = rag.doc_view(base["id"], doc["id"], "老旧小区改造")
    check("阅读视图能还原全文", bool(view) and abs(view["doc"]["chars"] - len(body.strip())) <= 2, str(view and view["doc"]["chars"]))
    check("阅读视图切出章节", bool(view) and len(view["chapters"]) >= 2, str(len(view["chapters"]) if view else 0))
    check(
        "章节标题与正文分开",
        bool(view) and any(c["title"] == "一、总体目标" for c in view["chapters"]),
        str([c["title"] for c in view["chapters"]] if view else "")[:90],
    )
    # 「一、总体目标：到2026年底……」标题和第一句同行，整行当标题会把内容吞掉
    check(
        "标题行里的正文没被吞掉",
        bool(view) and any("到2026年底" in c["text"] for c in view["chapters"]),
        "",
    )
    check(
        "命中落到章节上",
        bool(view) and bool(view["hits"]) and all(0 <= h["chapter"] < len(view["chapters"]) for h in view["hits"]),
        str(view["hits"] if view else "")[:90],
    )
    check("无关键词时不给命中", bool(rag.doc_view(base["id"], doc["id"])) and not rag.doc_view(base["id"], doc["id"])["hits"], "")
    check("不存在的文档返回 None", rag.doc_view(base["id"], "doc_nope") is None, "")

    # 文件名命中：用户打全名时想找的就是这份文件
    check("文件名整串命中", rag.name_hit("城市更新实施意见.txt", "城市更新实施意见"), "")
    check("文件名中间隔字也能命中", rag.name_hit("既有多层住宅加装电梯办事指南.md", "加装电梯指南"), "")
    check("文件名不命中无关词", not rag.name_hit("城市更新实施意见.txt", "火星基地"), "")

    # 检索结果必须是原文，不允许凭空多出数字
    all_text = "".join(h["text"] for h in hits)
    check("检索片段不含原文没有的数字", "999" not in all_text, "")

    # 上传 docx（复用 docparse，确认标准库解析也能进 RAG）
    docx_body = (
        "<w:p><w:t>关于老旧小区改造的补充通知</w:t></w:p>"
        "<w:p><w:t>到2026年底再完成改造30个小区。</w:t></w:p>"
    )
    doc2 = rag.upload_document(base["id"], "补充通知.docx", _mini_docx(docx_body))
    check("docx 文档能进库", bool(doc2.get("id")), str(doc2))

    # 空库/空问句的边界
    check("空问句返回空", rag.search([base["id"]], "   ") == [], "")
    check("不存在的库返回空", rag.search(["kb_nonexistent"], "老旧小区") == [], "")

    # 字面检索不能「碰上一个二字组就算命中」。起因：库里没有猫粮、更没有品牌
    # 对比，可「猫粮品牌对比评测」召回了 5 条 —— 只因为「品牌」两字在两部
    # 营商环境条例里都有，覆盖率 1/6 也过。用户看到的是「搜什么都有结果」。
    thin = rag._bigram_search(base["id"], "猫粮品牌对比评测", k=6)  # noqa: SLF001
    check("字面检索挡住「只撞上一个二字组」", thin == [], str(len(thin)))
    real = rag._bigram_search(base["id"], "老旧小区改造", k=6)  # noqa: SLF001
    check("字面检索仍认得真命中", bool(real) and real[0]["score"] >= rag._MIN_BIGRAM_COVER,
          str(real[0]["score"] if real else ""))

    # 「有切块、没向量」的库不能静默返回空。这个状态真的发生过：seed 脚本用系统
    # python 跑，fastembed 只在 venv 里 → 全部 embedded:false，检索扫回零行，
    # 页面看着有 30 份文件，搜正文一个字都不出来，而且不报错。
    import sqlite3

    idx = rag._Index(base["id"])
    check("新库有向量标记", idx.has_vectors() == vec_avail, str(vec_avail))
    if vec_avail:
        idx_path = idx._path  # noqa: SLF001
        # 完全复刻 seed 跑出来的那个状态：切块在、向量列全 NULL、控制面没 embedded
        with sqlite3.connect(idx_path) as conn:
            conn.execute("UPDATE chunks SET embedding = NULL")  # noqa: SLF001
        fresh = rag.get_base(base["id"])
        for d in fresh["documents"]:
            d.pop("embedded", None)
        rag._bump(fresh)  # noqa: SLF001
        check("整库无向量时 has_vectors 为假", idx.has_vectors() is False, "")
        downgraded = rag.search([base["id"]], "老旧小区改造")
        check("无向量的库自动降级到关键词，不返回空", len(downgraded) > 0, str(len(downgraded)))
        check("降级后的命中标成 bigram", bool(downgraded) and downgraded[0]["method"] == "bigram",
              str(downgraded[0].get("method") if downgraded else ""))
        # 回填：只 UPDATE 向量列，切块文本不动
        got = rag.reembed(base["id"])
        check("回填报告补了块数", int(got["chunks"]) > 0, str(got["chunks"]))
        check("回填后库里有向量", idx.has_vectors() is True, "")
        check("回填后文档标记为已向量化",
              all(d.get("embedded") for d in rag.list_documents(base["id"])), "")
        back = rag.search([base["id"]], "老旧小区改造")
        check("回填后走回向量路", bool(back) and back[0]["method"] == "vector",
              str(back[0].get("method") if back else ""))
        check("回填不改切块文本", "到2026年底" in "".join(h["text"] for h in back), "")
        # 再跑一次：没有要补的就跳过（幂等）
        again = rag.reembed(base["id"])
        check("重复回填是幂等的", again["chunks"] == 0 and again["skipped"] > 0,
              f"{again['chunks']}/{again['skipped']}")
    else:
        try:
            rag.reembed(base["id"])
            check("模型不可用时回填应报错", False, "没有抛错")
        except RuntimeError as exc:
            check("模型不可用时回填明确报错", "向量模型不可用" in str(exc), str(exc)[:60])

    # 索引缓存：读一次建缓存，写完块必须失效 —— 不失效的话新上传的文件搜不到，
    # 删掉的还搜得到，而且都没有报错。
    probe = rag._Index(base["id"])
    probe.replace_doc_chunks("cache-probe", ["缓存探针"], None)
    rag._index_rows(base["id"])
    check("rag 索引读入缓存", base["id"] in rag._IDX_CACHE, "")
    probe.replace_doc_chunks("cache-probe", ["缓存探针改了"], None)
    check("写完块缓存失效", base["id"] not in rag._IDX_CACHE, "")
    rag._index_rows(base["id"])
    probe.delete_doc("cache-probe")
    check("删块也会清缓存", base["id"] not in rag._IDX_CACHE, "")

    # 删除文档与库
    check("删除文档成功", rag.delete_document(base["id"], doc["id"]) is True, "")
    check("文档已从列表消失", all(d["id"] != doc["id"] for d in rag.list_documents(base["id"])), "")
    check("删除库成功", rag.delete_base(base["id"]) is True, "")
    check("库已从列表消失", all(b["id"] != base["id"] for b in rag.list_bases()), "")

    # 改归类：为了把「政府信息公开」从兜底类「上传文档」里挪出来才加的。
    # 三个语义必须分开：传 None = 不动，传 "" = 摘掉，kind="doc" = 视同摘掉。
    kbx = rag.create_base("归类测试库", "")
    check("新库没有归类", not kbx.get("kind"), str(kbx.get("kind")))
    rag.update_base(kbx["id"], kind="govinfo", label="信息公开")
    got = rag.get_base(kbx["id"]) or {}
    check("设上归类", got.get("kind") == "govinfo" and got.get("label") == "信息公开", str(got.get("kind")))
    rag.update_base(kbx["id"], name="归类测试库改名")
    got = rag.get_base(kbx["id"]) or {}
    check("改名不动归类", got.get("name") == "归类测试库改名" and got.get("kind") == "govinfo", str(got.get("name")))
    rag.update_base(kbx["id"], label="政务公开")
    check("只改 label", (rag.get_base(kbx["id"]) or {}).get("label") == "政务公开", "")
    rag.update_base(kbx["id"], kind="doc")
    got = rag.get_base(kbx["id"]) or {}
    check("kind=doc 视同摘掉归类", not got.get("kind") and not got.get("label"), str(got.get("kind")))
    try:
        rag.update_base("kb_nonexistent", name="x")
        check("改不存在的库应报错", False, "没有抛错")
    except ValueError:
        check("改不存在的库应报错", True, "")
    rag.delete_base(kbx["id"])

    # 接入问答链路：指标库、知识库都没命中时，问数走资料库检索
    from metrics import ask as ask_mod

    base2 = rag.create_base("政策文件库", "问答链路测试")
    rag.upload_document(
        base2["id"],
        "海绵城市建设导则.txt",
        "本市海绵城市建设导则明确：新建项目年径流总量控制率不低于75%，"
        "透水铺装率不低于40%，下凹式绿地率不低于30%。".encode("utf-8"),
    )
    # 「海绵城市」不在指标字典、也不在知识库，只该命中资料库
    #
    # 先钉住那条差点冒充成功的错命中：向量曾把「城市运行管理平台数据接入」判到
    # 0.5509，刚好越过 MIN_VECTOR_SIM 0.55 —— 用户问海绵城市，得到另一件事的进展。
    # 记录类现在要求字面锚点（knowledge._needs_lexical_anchor），这条会一直是空。
    import knowledge as knowledge_mod
    import people as people_mod

    mis = [
        h.get("title")
        for h in knowledge_mod.search(
            "海绵城市建设的径流控制率要求是多少", people_mod.meta("mayor")
        )
    ]
    check(
        "纯语义近邻不冒充另一条记录",
        all("数据接入" not in (t or "") for t in mis),
        str(mis)[:80],
    )

    r = ask_mod.ask("海绵城市建设的径流控制率要求是多少")
    check("未命中指标时走资料库检索（intent=rag）", r.get("intent") == "rag", str(r.get("intent")))
    check("资料库答案非拒答", r.get("refused") is False, "")
    check("资料库答案带 rag 片段", bool(r.get("rag")), str(r.get("rag")))
    if r.get("rag"):
        joined = "".join(h["text"] for h in r["rag"])
        check("资料库片段含原文「径流总量控制率」", "径流总量控制率" in joined, "")
        check("资料库片段带文档名出处", bool(r["rag"][0].get("doc_name")), "")
    # 边界：问一个三处都没有的问题，仍是拒答（不因资料库存在而改变）
    r2 = ask_mod.ask("银河系一共有多少颗恒星")
    check("三处都未命中仍拒答", r2.get("refused") is True, str(r2.get("refused")))
    check("拒答不含 rag 片段", not r2.get("rag"), "")

    # 文档总结型问法：内部只命中会议记录时，先让资料库查；别被「十五五」这类
    # 政策热词蹭中的会议记录截胡。资料库也空时再退回原记录，不能掉进拒答。
    def _fake_meeting_kb(q, p=None):
        return {
            "refused": False,
            "question": q,
            "planner": "rules",
            "intent": "knowledge",
            "headline": "检索到 1 条记录（会议记录 1 条），依据如下。",
            "knowledge": [
                {
                    "kind": "meeting",
                    "kind_label": "会议记录",
                    "id": "MT2026-0005",
                    "title": "市政府经济运行分析会",
                    "text": "会议指出，今年是“十五五”开局之年。",
                    "quote": "",
                    "source": {"department": "市政府办", "report": "会议记录 MT2026-0005"},
                    "ref": "meeting:MT2026-0005",
                }
            ],
            "sources": [],
            "notes": [],
            "trace": [],
        }

    orig_kb_answer = knowledge_mod.answer
    orig_rag_search = rag_mod.search
    knowledge_mod.answer = _fake_meeting_kb  # type: ignore[assignment]
    rag_mod.search = lambda ids, q, **kw: [  # type: ignore[assignment]
        {
            "kb_name": "政策文件库",
            "doc_name": "《常州市“十五五”数字常州建设规划》.docx",
            "text": "规划提出以数据要素和人工智能为核心引擎，夯实数字基础设施底座。",
            "score": 0.9,
            "method": "vector",
            "validity": {},
        }
    ]
    try:
        r_route = ask_mod.ask("帮我总结十五五数建设规划要点")
        rag_mod.search = lambda ids, q, **kw: []  # type: ignore[assignment]
        r_fallback = ask_mod.ask("帮我总结十五五数建设规划要点")
    finally:
        knowledge_mod.answer = orig_kb_answer  # type: ignore[assignment]
        rag_mod.search = orig_rag_search  # type: ignore[assignment]
    check(
        "文档总结问法：只命中会议记录时让位资料库",
        r_route.get("intent") == "rag" and bool(r_route.get("rag")),
        str(r_route.get("intent")),
    )
    check(
        "资料库也没查到时退回原会议记录",
        r_fallback.get("intent") == "knowledge" and not r_fallback.get("refused"),
        str(r_fallback.get("intent")),
    )
    rag.delete_base(base2["id"])

    # ── 结构化切块：按条 / 按章 / 整篇 ────────────────────────────────
    #
    # 固定 800 字窗口说不出「命中在第几条」，而法规的答复单位就是条。这一组
    # 守的是三档粒度的边界：条模式下条内的「（一）」不能切块、目录不能混进
    # 第一条、章名要跟着开块而不是跟着 flush（否则每条都记到下一章名下）。
    print("\n[20d] 结构化切块（按条 / 按章 / 整篇）")
    law_text = (
        "测试办法\n"
        "目　录\n"
        "第一章　总　　则\n"
        "第二章　办理\n"
        "第一章　总　　则\n"
        "第一条　为了规范办理工作，制定本办法。\n"
        "第二条　办理应当遵循下列原则：\n"
        "（一）公开；\n"
        "（二）便民。\n"
        "第二章　办理\n"
        "第三条　应当自受理之日起五日内办结。\n"
    )
    parts = rag.chunk_structured(law_text, "article")
    nos = [p["meta"].get("no_cn") for p in parts if p["meta"].get("no_cn")]
    check("按条切：条号齐全且有序", nos == ["第一条", "第二条", "第三条"], str(nos))
    check("按条切：条内的（一）（二）不另起块",
          len([p for p in parts if p["meta"].get("no_cn") == "第二条"]) == 1, str(len(parts)))
    check("按条切：目录不混进正文",
          not any("目　录" in p["text"] or "目录" in p["text"][:6] for p in parts), "")
    check("按条切：第二条记在第一章名下",
          next(p["meta"].get("chapter") for p in parts if p["meta"].get("no_cn") == "第二条").endswith("总　　则")
          if any(p["meta"].get("chapter") for p in parts) else True, "")
    check("按条切：第三条记在第二章名下",
          any(p["meta"].get("no_cn") == "第三条" and p["meta"].get("chapter", "").find("办理") >= 0
              for p in parts), str([p["meta"] for p in parts]))

    rule_text = (
        "某制度\n"
        "一、总体要求\n"
        "按照统一部署推进。\n"
        "二、主要任务\n"
        "（一）完善机制。\n"
        "（二）加强督导。\n"
    )
    rp = rag.chunk_structured(rule_text, "chapter")
    heads = [p["meta"].get("heading") for p in rp if p["meta"].get("heading")]
    check("按章切：一、二、各成一块", heads == ["一、总体要求", "二、主要任务"], str(heads))
    check("按章切：小标题里不含正文", all(len(h) <= 28 for h in heads), str(heads))

    wp = rag.chunk_structured(law_text, "whole")
    check("整篇切：只有一块", len(wp) == 1, str(len(wp)))
    check("整篇切：标 mode=whole", wp[0]["meta"].get("mode") == "whole", str(wp[0]["meta"]))

    plain = rag.chunk_structured("毫无层次的流水账。" * 200, "chapter")
    check("没有层级时如实退定长", all(p["meta"].get("mode") == "fixed" for p in plain), str(len(plain)))
    check("空文本切不出块", rag.chunk_structured("   ", "article") == [], "")

    # 条模式认不出条文时退章级，不返回空壳
    fallback = rag.chunk_structured("一、总体要求\n内容。\n二、主要任务\n内容。", "article")
    check("条模式认不出条时退章级", bool(fallback) and fallback[0]["meta"].get("mode") == "chapter",
          str(fallback[0]["meta"]) if fallback else "")


def test_lawbook() -> None:
    """法条库：法规原文切到「条」，检索能答到第几条，引用能直接抄进公文。

    这里最值钱的三条：条文必须逐字来自原文（不拼接、不改写）、条号必须是原文
    那个中文数字（第 33 条与第三十三条在公文里不是一回事）、页尾导航不能混进
    最后一条（门户站的「登录/注册/解读」会跟着条文一起被引用出去）。
    """
    print("\n[20c] 法条库（按条切分与引用）")
    import lawbook

    check(
        "中文条号可解析",
        lawbook.cn_number("三十三") == 33
        and lawbook.cn_number("一百零五") == 105
        and lawbook.cn_number("十") == 10
        and lawbook.cn_number("五十六") == 56,
        f"{lawbook.cn_number('三十三')}/{lawbook.cn_number('一百零五')}",
    )
    check("认不出的条号返回 0", lawbook.cn_number("甲") == 0, "")

    text = (
        "测试条例\n"
        "（2026年1月1日某政府令第1号公布）\n"
        "第一章　总　　则\n"
        "第一条　为了规范测试工作，制定本条例。\n"
        "第二条　本条例适用于本市行政区域。\n"
        "行政机关应当加强组织领导。\n"
        "第二章　公开\n"
        "第三条　行政机关应当主动公开下列信息。\n"
        "（一）机构设置；\n"
        "（二）财政预算；\n"
        "第四条　申请公开的，应当自收到申请之日起20个工作日内予以答复。\n"
        "解读\n登录\n注册\n"
    )
    parsed = lawbook.parse(text)
    check("切出 2 章 4 条", len(parsed["chapters"]) == 2 and len(parsed["articles"]) == 4,
          f"{len(parsed['chapters'])}章{len(parsed['articles'])}条")
    check("条号连续且从 1 起", [a["no"] for a in parsed["articles"]] == [1, 2, 3, 4],
          str([a["no"] for a in parsed["articles"]]))
    check("章标题去掉对齐空格", parsed["chapters"][0]["title"] == "总则",
          repr(parsed["chapters"][0]["title"]))
    check("多款并进同一条", len(parsed["articles"][1]["paragraphs"]) == 2,
          str(parsed["articles"][1]["paragraphs"]))
    check("条文逐字来自原文", parsed["articles"][0]["text"].startswith("为了规范测试工作"),
          parsed["articles"][0]["text"][:20])
    check("页尾导航没混进末条",
          not any(x in parsed["articles"][-1]["text"] for x in ("登录", "注册", "解读")),
          parsed["articles"][-1]["text"][-20:])
    check("前言单独存放", any("某政府令第1号" in x for x in parsed["preamble"]),
          str(parsed["preamble"])[:40])
    check("章范围算得出", parsed["chapters"][1]["from"] == 3 and parsed["chapters"][1]["to"] == 4,
          str(parsed["chapters"][1]))

    # 解析失败要抛错，不能入一份空壳
    try:
        lawbook.parse("这里没有任何条文，只是一段说明文字。")
        check("认不出条文时报错", False, "没有抛错")
    except ValueError as exc:
        check("认不出条文时报错", "没有认出任何一条条文" in str(exc), str(exc)[:40])

    book = lawbook.add_book(
        title="测试条例",
        text=text,
        doc_no="某政府令第1号",
        issuer="某市政府",
        level="地方性法规",
        effective_from="2026-01-01",
    )
    check("入库返回章数条数", book["article_count"] == 4 and book["chapter_count"] == 2, str(book))
    try:
        lawbook.add_book(title="测试条例", text=text)
        check("同名法规重复入库被拒", False, "没有抛错")
    except ValueError as exc:
        check("同名法规重复入库被拒", "已在库中" in str(exc), str(exc)[:40])

    hits = lawbook.search("申请公开多久能答复", limit=3)
    check("问时限命中对的那一条", bool(hits) and hits[0]["no"] == 4,
          str([(h["no"], h["score"]) for h in hits]))
    # 二字组池按书缓存：第二次检索直接用缓存，不再把 6920 条条文重切一遍
    lawbook.search("申请公开多久能答复", limit=3)
    pool_hit = lawbook._BG["by_book"].get(book["id"])
    lawbook.search("申请公开多久能答复", limit=3)
    check(
        "法条二字组池被缓存（不重复切片）",
        pool_hit is not None and lawbook._BG["by_book"].get(book["id"]) is pool_hit,
        "",
    )
    wres = lawbook.warm()
    check("法条库可预热（池与向量进缓存）", wres.get("ok") is True and wres.get("books", 0) >= 1, str(wres))
    # law.json 有 7 MB：每次检索都重解析一遍，是「问一句卡一秒」的主要来源之一。
    # 只钉「同一份文件连读两次拿到同一份」，不钉耗时（机器差异太大）。
    st1, st2 = lawbook._state(), lawbook._state()
    check("法条库解析结果按文件缓存", st1 is st2 and isinstance(st2.get("books"), list), "")
    check("引用格式是《书名》第X条", bool(hits) and hits[0]["cite"] == "《测试条例》第四条",
          str(hits[0]["cite"] if hits else ""))
    check("命中带章名", bool(hits) and hits[0]["chapter_title"] == "公开", "")
    check("命中带时效", bool(hits) and hits[0]["validity"]["label"] == "现行有效",
          str(hits[0]["validity"] if hits else ""))
    direct = lawbook.search("第三条")
    check("直问条号命中该条", bool(direct) and direct[0]["no"] == 3,
          str([(h["no"], h["score"]) for h in direct]))
    check("问库里没有的事返回空", lawbook.search("太阳系一共有多少颗行星") == [], "")
    check("空问句返回空", lawbook.search("   ") == [], "")
    check("只在一部里找", lawbook.search("第三条", book_id="law_nope") == [], "")

    # 改写一句原文再查：字面相似度不够时必须承认没有，而不是把相近的条凑上来
    check("不拿相近条文凑数", lawbook.search("火星基地的建设标准") == [], "")

    # 层级 / 地域 / 时效：库到几千条以后，「都命中」时谁排前面不能只看 BM25 的毫厘
    check(
        "层级有先后",
        lawbook.level_rank("法律") > lawbook.level_rank("行政法规")
        > lawbook.level_rank("地方性法规") > lawbook.level_rank("行政规范性文件"),
        "",
    )
    check(
        "地域认得出",
        lawbook.region_of({"title": "中华人民共和国价格法", "issuer": "全国人大常委会"}) == "national"
        and lawbook.region_of({"title": "江苏省优化营商环境条例", "issuer": "江苏省人大常委会"}) == "jiangsu"
        and lawbook.region_of({"title": "常州市河道生态蓝线管理办法", "issuer": "常州市人民政府"}) == "changzhou"
        and lawbook.region_of({"title": "溧阳市建筑垃圾管理办法", "issuer": "溧阳市人民政府"}) == "liyang",
        "",
    )
    check("命中带层级与地域", bool(hits) and hits[0].get("level") and hits[0].get("region"),
          str(hits[0] if hits else "")[:80])
    by_level = lawbook.search("申请公开多久能答复", level="地方性法规", limit=5)
    check("可按层级过滤",
          bool(by_level) and all(h["level"] == "地方性法规" for h in by_level), str(len(by_level)))
    by_region = lawbook.search("申请公开多久能答复", region="national", limit=5)
    check("可按地域过滤",
          bool(by_region) and all(h["region"] == "national" for h in by_region), str(len(by_region)))

    # 废止件不剔除、只降权：问旧文件时还得找得到，但现行件排前面
    old = lawbook.add_book(
        title="测试旧条例", text=text, level="地方性法规", effective_to="2020-01-01"
    )
    try:
        both = lawbook.search("申请公开多久能答复", limit=6)
        cur_hit = next((h for h in both if h["book_title"] == "测试条例"), None)
        old_hit = next((h for h in both if h["book_title"] == "测试旧条例"), None)
        check(
            "废止件降权但仍在结果里",
            bool(cur_hit) and bool(old_hit) and cur_hit["score"] > old_hit["score"]
            and old_hit["validity"]["label"] == "已废止",
            f'{(cur_hit or {}).get("score")} / {(old_hit or {}).get("score")}',
        )
        valid_only = lawbook.search("申请公开多久能答复", only_valid=True, limit=6)
        check("only_valid 能排除废止件",
              all(h["book_title"] != "测试旧条例" for h in valid_only), "")
    finally:
        lawbook.delete_book(old["id"])

    # 口语改写：政务语境里「材料不齐」就是「补正」，不是建筑材料
    check("口语改写：材料不齐→补正",
          lawbook._rewrite("材料不齐全怎么办") == "补正 申请", lawbook._rewrite("材料不齐全怎么办"))
    check("口语改写：回音→答复",
          lawbook._rewrite("申请之后多久能有回音") == "答复 工作日", lawbook._rewrite("申请之后多久能有回音"))

    # 向量索引的两种状态：不可用不影响 BM25；可用时语义命中能补进来
    import lawindex
    orig_available, orig_vec_search = lawindex.available, lawindex.search
    try:
        lawindex.available = lambda: False
        fallback = lawbook.search("申请公开多久能答复", limit=3)
        check("向量不可用时仍走 BM25", bool(fallback) and fallback[0]["no"] == 4,
              str([(h["no"], h["score"]) for h in fallback]))
        lawindex.available = lambda: True
        lawindex.search = lambda q, k=60: [{"book_id": book["id"], "no": 2, "score": 0.72}]
        merged = lawbook.search("甲乙丙丁戊")
        check("向量命中能补进结果",
              any(h["no"] == 2 and h["semantic"] > 0 for h in merged),
              str([(h["no"], h["semantic"]) for h in merged]))
    finally:
        lawindex.available, lawindex.search = orig_available, orig_vec_search

    stats = lawbook.stats()
    check("统计口径一致", stats["books"] >= 1 and stats["articles"] >= 4, str(stats))
    check("删除法规", lawbook.delete_book(book["id"]) is True, "")
    check("删除后书单里没有了", all(b["id"] != book["id"] for b in lawbook.list_books()), "")
    check("删书后二字组池一并失效", book["id"] not in lawbook._BG["by_book"], "")
    # 写路径必须把缓存作废：worker 是长驻进程，缓存不失效的话删完还能搜到
    after_delete = lawbook._state()
    check(
        "删完法规缓存跟着失效",
        after_delete is not st2 and all(b["id"] != book["id"] for b in after_delete["books"]),
        "",
    )

    # 采集器（tools/gov_crawl.py）的解析：两站两种列表模板、三种正文模板，
    # 以及解读页上的「相关文件」。这里喂固定样本，不联网 —— 样式改了要能
    # 先在这里红，而不是等到某天采集回来一堆「触发访问限制」。
    sys.path.insert(0, str(ROOT / "tools"))
    import gov_crawl

    ly_list = (
        "<ul><li><a href='/html/czly/2026/NQEIQFIK_0920/241305.html' target='_blank' "
        "title='关于《某办法》的政策解读'>关于《某办法》的政策解读</a>2026-08-11</li>"
        "<li><a href='/class/INFPQDFE'>政策解读栏目</a></li></ul>"
    )
    got = gov_crawl.parse_list(ly_list, "liyang")
    check("溧阳列表认得出条目", len(got) == 1 and got[0]["date"] == "2026-08-11", str(got))
    check("溧阳列表补全绝对地址", got and got[0]["url"].startswith("https://www.liyang.gov.cn/"), str(got))
    cz_list = (
        '<tr><td><img src="/i.gif"><a href="/ns_news/123" title="《某规划》政策解读" '
        'target="_blank">《某规划》政策解读</a></td><td>2026-11-09</td></tr>'
        '<tr><td><a href="/ns_news/999">党政信息</a></td><td>2026-11-08</td></tr>'
    )
    got = gov_crawl.parse_list(cz_list, "changzhou")
    # 解析这一层只认「正文页链接 + 日期」，栏目导航排在列表里也照收 —— 过滤
    # 留给正文抓取那一步（抓不到正文的不入库），不在这里按标题猜哪条是稿件。
    check("常州列表认得出条目", [x["title"] for x in got][:1] == ["《某规划》政策解读"], str(got))
    check("常州列表带日期", all(x["date"] for x in got), str(got))

    # 溧阳信息公开系统的标题藏在 onmouseover 的 tooltip 里，`<br>` 会提前截断
    # 标签匹配，剩下的属性文字就成了标题：「信息标题：…的决定文 号：溧政规〔2026〕3号」。
    # 这种半截话直接进清单，读的人分不清哪部分是稿名。
    tooltip = (
        "<tr><td><a href=\"/html/czly/2026/OPBCQFLQ_1130/36060.html\" target=\"_blank\" "
        "onmouseover=\"ddrivetip('索 引 号：014143344/2026-00043<br>信息标题：市政府关于废止和"
        "宣布失效部分行政规范性文件和政策性文件的决定<br>文&nbsp;&nbsp;号：溧政规〔2026〕3号"
        "<br>发布日期：2026-11-27');\">市政府关于废止和宣布失效部分行政规范性文件和政策性文件的决定</a></td>"
        "<td>2026-11-27</td></tr>"
    )
    got = gov_crawl.parse_list(tooltip, "liyang")
    check("tooltip 里的真标题取出来了",
          got and got[0]["title"] == "市政府关于废止和宣布失效部分行政规范性文件和政策性文件的决定",
          str(got[0]["title"]) if got else "没解析出来")
    check("标题不带「信息标题：」「文 号：」",
          got and "信息标题" not in got[0]["title"] and "文 号" not in got[0]["title"], "")

    # 栏目页是壳：真列表在 iframe 里（溧阳信息公开系统、常州老框架页）。
    # 不跟进这一层，政策文件栏目就永远是 0 条 —— 之前就是这样，只有解读栏
    # 能列出条目，「政策文件库」看起来像没做。
    shell = (
        "<html><body><div class='list'>暂无内容</div>"
        "<iframe src='https://www.liyang.gov.cn/index.php?m=content&amp;c=index&amp;a=lists&amp;catid=40777'></iframe>"
        "</body></html>"
    )
    frame = gov_crawl._iframe_src(shell, "https://www.liyang.gov.cn/class/OPBCQFLQ")
    check("认得出栏目页里的 iframe", bool(frame), "")
    check("iframe 地址解了实体",
          frame.startswith("https://www.liyang.gov.cn/index.php") and "catid=40777" in frame
          and "&amp;" not in frame, frame)
    check("没有 iframe 就返回空", gov_crawl._iframe_src("<div>没有</div>", "https://x/") == "", "")

    # 薄文件闸：一纸印发通知（正文一百多字、全文在附件）不进制度库。
    # 这类条目顶着一个规划/办法的名字，点开却是空的，比没有更糟。
    thin_tally = gov_crawl.materialize(
        [{"url": "https://x/2", "title": "关于印发《某规划》的通知", "date": "",
          "cat": "政府文件", "site": "changzhou",
          "body": "各辖市、区人民政府：\n《某规划》已经市政府同意，现印发给你们，请认真贯彻执行。\n常州市人民政府办公室\n2026年11月20日\n（此件公开发布）"}]
    )
    check("印发通知壳不进制度库",
          thin_tally["rule"] == 0 and thin_tally["law"] == 0 and thin_tally.get("thin") == 1,
          str(thin_tally))

    # 正文：容器只在元素起始标签上认（`<style>` 里也有 `#zoomcon p{…}`）
    page = (
        "<html><head><style>#zoomcon p{line-height:38px}</style></head><body>"
        "<div class='nav'>首页 | 政务公开</div>"
        "<div class='con' id='zoomcon'><p>第一条 为了规范管理，制定本办法。</p>"
        "<p>第二条 本办法适用于本市。</p></div>"
        "<div class='foot'>主办：某市人民政府办公室 苏ICP备123号 网站标识码：3204000002</div>"
        "</body></html>"
    )
    body = gov_crawl.html_to_lines(gov_crawl._slice_container(page, [("id", "zoomcon")]))
    check("正文不从样式表里切", body.startswith("第一条"), body[:30])
    check("正文停在页脚前", "苏ICP备" not in body and "政务公开" not in body, body[-40:])
    check("正文认得出条文数", gov_crawl.art_count(body) == 2, str(gov_crawl.art_count(body)))

    # 落款「某市人民政府」是正文的一部分，不是页脚
    page2 = (
        "<div id='zoomcon'><p>现将《某办法》印发给你们。</p>"
        "<p>某市人民政府</p><p>2026年11月2日</p><p>第一条 为了…</p></div>"
    )
    body2 = gov_crawl.html_to_lines(gov_crawl._slice_container(page2, [("id", "zoomcon")]))
    check("落款不被当成页脚截断", "某市人民政府" in body2 and "第一条" in body2, body2[-30:])

    # 相关文件：溧阳把「相关文件：」写在链接里，常州写在外面的小标题上
    ly_rel = (
        "<p><a href='https://www.liyang.gov.cn/html/czly/2026/OPBCQFLQ_0811/35420.html'>"
        "<span>相关文件：</span>市政府关于印发《某办法》的通知</a></p>"
    )
    cz_rel = (
        "<div class='relevant_class'>相关文件：</div><div class='relevant_title'>"
        "<a href='https://www.changzhou.gov.cn/gi_news/962'>市政府关于印发《某办法》的通知</a></div>"
    )
    a = gov_crawl.find_related(ly_rel) or {}
    b = gov_crawl.find_related(cz_rel) or {}
    check("溧阳「相关文件」取到链接", a.get("url", "").endswith("35420.html"), str(a))
    check("常州「相关文件」取到链接", b.get("url", "").endswith("/gi_news/962"), str(b))
    check("相关文件标题不含标签字样", "相关文件" not in (a.get("title") or ""), str(a.get("title")))

    # 拦截页是 200 的：只看状态码会把它当正文收进来
    check("认得出 WAF 拦截页", gov_crawl._is_block_page("以下行为可能触发访问限制…网站安全防护系统"), "")
    check("正常页不算拦截", not gov_crawl._is_block_page("第一条 为了规范管理"), "")

    # 太短的「原文」不入库：顺解读带出来的常常只是一纸印发通知
    tally = gov_crawl.materialize(
        [{"url": "https://x/1", "title": "某印发通知", "date": "", "cat": "原文",
          "body": "现将《某办法》印发给你们，请认真贯彻执行。", "site": "liyang"}]
    )
    check("印发通知不进制度库", tally["rule"] == 0 and tally.get("thin") == 1, str(tally))

    # 简称是检索别名，不是引用书名。混用会把引用指向另一部法：江苏省 158 号令的旧身
    # 《江苏省规范性文件制定和备案规定》（54 号令，2022 年已废止）就是少一个「行政」。
    check("国名前缀可以省",
          lawbook.display_short({"title": "中华人民共和国行政处罚法", "short": "行政处罚法"}) == "行政处罚法", "")
    check("地名不能省（省了就指向别的市的同名文件）",
          lawbook.display_short({"title": "溧阳市建筑垃圾管理办法", "short": "建筑垃圾管理办法"})
          == "溧阳市建筑垃圾管理办法", "")
    check("改了字的「简称」不认，露全名",
          lawbook.display_short({"title": "江苏省行政规范性文件管理规定", "short": "江苏省规范性文件管理规定"})
          == "江苏省行政规范性文件管理规定", "")
    check("没填简称就用全名", lawbook.display_short({"title": "某办法"}) == "某办法", "")

    # 法规写时限爱用中文数字（「二十日内」）。只认阿拉伯数字的话，行政许可法第四十二条
    # 这类条文一条都拿不到时限加权，问「几天内作出决定」会答到别处去。
    check("中文数字的天数算时限", lawbook._has_duration("应当自受理之日起二十日内作出决定") is True, "")
    check("成文日期不算时限", lawbook._has_duration("本办法自2026年1月1日起施行。") is False, "")
    num_text = (
        "测试许可办法\n"
        "第一章　总　　则\n"
        "第一条　为了规范许可办理，制定本办法。\n"
        "第二条　行政机关应当明确办理许可的机构和人员。\n"
        "第三条　除可以当场作出决定的外，行政机关应当自受理之日起二十日内作出行政许可决定。\n"
        "第四条　本办法自2026年1月1日起施行。\n"
    )
    numbook = lawbook.add_book(title="测试许可办法", text=num_text)
    try:
        nhits = lawbook.search("办理许可一般多少天作出决定", limit=3)
        check("问时限命中写着「二十日」的那一条", bool(nhits) and nhits[0]["no"] == 3,
              str([(h["no"], h["score"]) for h in nhits]))
    finally:
        lawbook.delete_book(numbook["id"])

    # 书名会压掉真正的问题。「常州市节约用水管理办法对城镇水价怎么规定的」里
    # 十四个字有十二个是书名，「节约」「用水」在单部法里条条都有，idf 压不住；
    # 不把书名二字组从问句这侧剔掉，答出来的会是「施行日期」而不是水价那条。
    strip_text = (
        "测试用水管理办法\n"
        "第一章　总　　则\n"
        "第一条　为了加强用水管理，制定本办法。\n"
        "第二条　本办法适用于本市行政区域内的用水管理工作。\n"
        "第三条　用水管理实行节约用水、计划用水制度。\n"
        "第四条　城镇水价应当按照居民生活用水、非居民用水分类定价。\n"
        "第五条　本办法自2026年1月1日起施行。\n"
    )
    stripbook = lawbook.add_book(title="测试用水管理办法", text=strip_text)
    try:
        shits = lawbook.search("测试用水管理办法对城镇水价怎么规定的", limit=3)
        check("书名里的字不抢问题本身（问水价答水价）",
              bool(shits) and shits[0]["no"] == 4,
              str([(h["no"], round(h["score"], 2)) for h in shits]))
        # 剔干净等于不检索。问句通篇就是书名时必须退回原问句，否则一条都查不到。
        only_name = lawbook.search("测试用水管理办法", limit=3)
        check("整句都是书名时退回原问句，不会查空", bool(only_name),
              str([h["no"] for h in only_name]))
    finally:
        lawbook.delete_book(stripbook["id"])

    # 法条行前的时效标签。模型只看得见条文正文里那句「自 2027 年 1 月 1 日起
    # 施行」，不知道今天是哪天，会自己猜「还没生效」；把状态直接写给它。
    import agent as agent_law
    check("尚未施行的法条带日期",
          agent_law._law_state_tag({"state": "upcoming", "label": "2027-01-01"})
          == "尚未施行·2027-01-01", "")
    check("已废止的法条说已废止",
          agent_law._law_state_tag({"state": "expired", "label": "2022-01-01"})
          == "已废止·2022-01-01", "")
    check("现行有效不啰嗦", agent_law._law_state_tag({"state": "current"}) == "现行有效", "")
    check("没有时效信息按现行有效", agent_law._law_state_tag({}) == "未标时效", "")

    # 去重：采回来的稿子可能换一层外衣再来一次（正文是《X 办法》，列表页给的是
    # 「市政府关于印发《X 办法》的通知」）。按书名去重时两边都得剥书名号 ——
    # 只剥问的那一侧，这次采完就会多出一本一模一样的法。
    dedupe_text = "测试去重办法\n第一条　为了测试去重，制定本办法。\n第二条　本办法自2026年1月1日起施行。\n"
    db = lawbook.add_book(title="测试去重办法", text=dedupe_text,
                          source_url="https://example.gov.cn/dup/1")
    try:
        check("书名号两边都剥，带《》也能认出来",
              lawbook.find_by_title("《测试去重办法》") is not None, "")
        check("按原文网址认得出同一份稿子",
              (lawbook.find_by_source("https://example.gov.cn/dup/1") or {}).get("id") == db["id"], "")
        check("网址末尾多一个斜杠也算同一份",
              (lawbook.find_by_source("https://example.gov.cn/dup/1/") or {}).get("id") == db["id"], "")
        check("空网址不匹配任何一本", lawbook.find_by_source("") is None, "")
        check("别的网址不误判", lawbook.find_by_source("https://example.gov.cn/dup/2") is None, "")
    finally:
        lawbook.delete_book(db["id"])

    # 前端：法条的 chip 与「查看法规全文」按钮是写死的，不是服务端驱动
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("知识库有「法条」分类", '{ id: "lawbook", label: "法条" }' in html, "")
    check("法条条目有看全文的入口", 'data-kbjump="lawdoc"' in html and 'to === "lawdoc"' in html, "")
    # 清单里标题不露 .md：markdown 是库里的存储格式，不是文件类型。带后缀时一屏
    # 「助企纾困（重点领域公开栏目索引）.md」看着像一堆待处理的文件。
    check("标题剥掉 .md 后缀", "const kbTitle" in html and "(md|markdown)$" in html, "")
    check("列表与预览都用剥后缀的标题",
          "kbHl(kbTitle(it.title), KB.q)" in html and "esc(kbTitle(doc.name))" in html
          and "esc(kbTitle(it.title))" in html, "")
    # 服务端也剥一遍：知识库条目标题、配对按钮上写的名称都走它。`.txt` 与
    # `.md` 是一回事 —— 采集进来的政策解读就存成 txt，不该让读的人看见。
    sys.path.insert(0, str(ROOT / "app"))
    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    check("服务端有 _kb_strip_ext", "def _kb_strip_ext" in main_src
          and '".txt"' in main_src and '".rst"' in main_src, "")
    # 采集器为防重名把栏目文章 id 缀在文件名尾巴（…政策解读-623425）。那是磁盘
    # 上的去重手段，露在清单里就像一批没处理完的中间文件。四位数字常是年份，
    # 不能一起剥。
    import main as main_strip
    check("标题剥掉采集用的数字后缀",
          main_strip._kb_strip_ext("《某办法》政策解读-623425.txt") == "《某办法》政策解读",
          main_strip._kb_strip_ext("《某办法》政策解读-623425.txt"))
    check("四位年份不当成采集 id",
          main_strip._kb_strip_ext("常州市人民政府工作规则-2020.txt") == "常州市人民政府工作规则-2020", "")
    # 原文是一纸印发通知，正文太薄不入库，但配对表里记了网址 —— 得给个点得到
    # 的地方，否则「另有原文」只是句空话。
    check("对端没入库时配对给站外链接",
          '"external": True' in main_src and 'target="_blank" rel="noopener noreferrer"' in html, "")

    # 采集按钮在知识库里，不只在定时任务里：用户发现库里缺东西时，出口应该在
    # 清单这一页。按钮只负责起进程，进度靠轮询 —— 一次两三分钟，不能让页面等。
    check("知识库里有采集按钮", 'id="kbCrawl"' in html and "采集更新" in html, "")
    check("采集按钮走异步轮询",
          "async function kbCrawlPoll" in html and "async function kbCrawlStart" in html
          and "/api/knowledge/crawl" in html, "")
    check("采集接口登记了写权限",
          '("POST", r"/api/knowledge/crawl", authz.KNOWLEDGE_WRITE),' in main_src, "")
    # 登记成写接口之后，前端那一次 POST 就必须带 session。少一个 X-Session，
    # 后端闸门看到的是匿名，已经登录的人点采集也会被回「请先登录」—— 这条
    # 只能查页面源码：接口测试自己会带好头，永远发现不了「页面忘了带」。
    crawl_fn = html.split("async function kbCrawlStart")[1].split("async function loadKb")[0]
    check("采集 POST 带登录凭据",
          re.search(r'method:\s*"POST",\s*headers:\s*authHeaders\(\)', crawl_fn) is not None,
          crawl_fn.strip().splitlines()[:3])
    # 真被拒时要给出路（关知识库 → 弹登录框），而不是只有一行红字。
    check("采集被拒时引导登录",
          "closeKbModal()" in crawl_fn and "handleWriteDeny(d)" in crawl_fn, "")

    # 作业状态解析：结论行抓成数字，抓不到就空着（不编「成功」）
    import govcrawl
    sample = (
        "[crawl] 完成：解读 26 条 / 原文 17 条，state 已更新（下次只抓增量）\n"
        "[doc] 完成：19 份入库 / 跳过 10 / 失败 0\n"
        "[import] 完成：2 部入库 / 跳过 12 / 失败 0；库里共 14 部 723 条\n"
    )
    sm = govcrawl._summary(sample)
    check("摘得出采集条数", sm.get("news") == 26 and sm.get("doc") == 17, str(sm))
    check("摘得出入库份数", sm.get("imported_docs") == 19 and sm.get("skipped_docs") == 10, str(sm))
    check("摘得出法规部数条数",
          sm.get("imported_books") == 2 and sm.get("books_total") == 14
          and sm.get("articles_total") == 723, str(sm))
    check("空日志不编数字", govcrawl._summary("什么都没有") == {}, "")
    check("「未到 N 小时跳过」认得出",
          govcrawl._summary("[crawl] 距上次采集 3.0 小时，未到 24 小时，跳过").get("skipped_by_due") is True, "")
    st = govcrawl.status()
    check("采集状态有 running 与上次时间",
          isinstance(st.get("running"), bool) and "last_run" in st and "job" in st, str(list(st)))
    # 阅读视图里的「看政策原文 / 看政策解读」：两侧都能跳，跳的是对端文档
    check("阅读视图有配对按钮", "看政策原文" in html and "看政策解读" in html
          and "data-pairdoc" in html and "lawpair" in html, "")
    # 虚线在界面语言里表示「临时的、可能不在了」。采集入库的域库原先一起被
    # 画成虚线框，看上去都像没做完的占位；虚线只该留给用户自己传的杂文件。
    check("采集入库的域库不再画虚线",
          ".kl-kind.economy,.kl-kind.investment,.kl-kind.project,.kl-kind.society,"
          ".kl-kind.livelihood,.kl-kind.eco,.kl-kind.general" in html.replace("\n", "")
          and ".kl-kind.doc{background:var(--surface-3);color:var(--muted);border:1px dashed" in html, "")


def test_harness() -> None:
    """可选 octop_harness 引擎：没装时静默降级，装了能查状态、能加载插件。

    不依赖 octop_harness 是否真的装了——本测试只断言「降级路径存在」和
    「状态接口结构正确」，真装环境的端到端在外部脚本里单独验证。
    """
    print("\n[21] 插件引擎（可选 octop_harness）")
    import harness

    check("harness 模块可导入", hasattr(harness, "available"), "")
    st = harness.status()
    check("status 返回结构完整", all(k in st for k in ("available", "plugins", "plugins_dir")), str(st))
    check("plugins_dir 指向项目 plugins 目录", str(st.get("plugins_dir", "")).endswith("plugins"), str(st.get("plugins_dir")))
    # 没装 octop_harness 时 available 应为 False 且不抛异常
    check("available 返回布尔", isinstance(harness.available(), bool), "")
    if not harness.available():
        check("未装时 import_error 非空", bool(harness.import_error()), "")

    # 业务插件应能被识别为插件目录。示例插件（demo-time 等）已移到
    # plugins/_disabled/，不再断言它们存在——否则每加一次清理就红一次。
    pdir = harness.plugins_dir()
    if pdir.is_dir():
        for pid in ("query-metric", "scan-oversight", "search-knowledge"):
            has = (pdir / pid / "plugin.yaml").is_file()
            check(f"业务插件 {pid} 存在 plugin.yaml", has, "")

    # 启停状态：set_enabled 落盘、list_plugins 返回 enabled、unknown 不误报
    check("set_enabled 返回布尔", isinstance(harness.set_enabled("__smoke_probe__", True), bool), "")
    check("enabled_map 是 dict", isinstance(harness.enabled_map(), dict), "")
    harness.set_enabled("__smoke_probe__", True)
    harness.set_enabled("__smoke_probe__", False)
    # 清理探针键，别把测试垃圾写进真实状态文件
    try:
        st = harness._read_state()
        st.pop("__smoke_probe__", None)
        harness._write_state(st)
    except Exception:  # noqa: BLE001
        pass


def test_frontend_theme() -> None:
    """前端主题的静态约定。

    前端没有浏览器测试，但"深色主题漏定义变量"这类错误是纯文本可查的，
    而它的后果只在深色下露出一块白底 —— 最容易漏测，必须卡在提交前。
    """
    print("\n[14] 前端主题")
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"<style>(.*?)</style>", html, re.S)
    check("页面含样式块", m is not None, "")
    body = m.group(1)

    def vars_of(sel: str) -> set[str]:
        block = re.search(re.escape(sel) + r"\s*\{(.*?)\}", body, re.S)
        return set(re.findall(r"(--[a-z0-9-]+)\s*:", block.group(1))) if block else set()

    root = vars_of(":root")
    dark = vars_of(':root[data-theme="dark"]')
    check(":root 定义了颜色变量", len(root) >= 20, str(len(root)))
    # --r 是圆角，和主题无关
    missing = sorted(root - dark - {"--r"})
    check("深色主题覆盖全部变量", not missing, "未覆盖: " + ", ".join(missing))

    # 只查背景类变量：文字色在深色下本来就该是亮的，一起查会误报
    dark_block = re.search(r':root\[data-theme="dark"\]\s*\{(.*?)\}', body, re.S)
    pairs = re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})", dark_block.group(1) if dark_block else "")
    BGISH = ("bg", "card", "surface", "hover", "line", "thumb", "chip")
    bright = [
        f"{n}={v}"
        for n, v in pairs
        if any(k in n for k in BGISH) and sum(int(v[i : i + 2], 16) for i in (1, 3, 5)) > 480
    ]
    check("深色背景变量都是暗色", not bright, str(bright))

    # 防闪脚本要排在样式之前，否则深色用户每次刷新都会先白一下
    i_script = html.find('localStorage.getItem("ocgov.theme")')
    i_style = html.find("<style>")
    check("主题脚本在样式之前", 0 <= i_script < i_style, f"script={i_script} style={i_style}")

    # 强调色三套都要有深色版，否则深色下换色会失真
    for accent in ("teal", "red"):
        check(
            f"强调色 {accent} 有深色版",
            f':root[data-theme="dark"][data-accent="{accent}"]' in body,
            "",
        )

    # AI 日程：tone 必须带 tk- 前缀。`brand` 是顶栏 logo 的全局类（display:flex），
    # 写成 .cal-card.brand 会把卡片变成横向排列 —— 踩过一次，静态查得出来。
    check("日程弹窗存在", 'id="calModal"' in html, "")
    check("日程 tone 有防撞前缀", ".cal-card.tk-brand" in body and ".cal-card.brand{" not in body, "")
    check("日程按钮已接到弹窗", 'tool.dataset.tool === "cal"' in html, "")

    # 期次徽标：卡着自己交代期次，别让 2025 年全年值顶着 2026 年的页头
    check("KPI 卡会渲染期次徽标", "period_is_current" in html and 'class="per"' in html, "")
    # 页头只写一个日期会让人以为整页数都是那一期：chip 要自报归属，单月值单独标
    check("期次 chip 自报归属", 'id="periodChip"' in html and 'class="pl">指标期次' in html, "")
    check("chip 挂了期次说明", "period_hint" in html, "")
    check("单月口径另有中性标", "monthScopeTag" in html and "per per-mute" in html, "")
    check("单月标不挤标题行（数值旁）", ".kpi .vrow" in body and 'class="vrow"' in html, "")
    check("台账自己报截止日", "ledger_as_of" in html and "截至" in html, "")
    # 进度条：刻度线 + 右侧基准文字，条本身不做第二套解释
    check("条上有基准刻度线", ".bar u{" in body and 'class="bar' in html and "b.bar?.ref" in html, "")
    check("条的基准写在右侧", "barlbl" in body and "b.bar?.bench" in html, "")
    check("条与基准同排不换行", ".barrow{" in body and 'class="barrow"' in html, "")
    # 真实年度值不画演示曲线，改用说明块
    check("抽屉无序列时有说明块", ".dr-note{" in body and "series_note" in html, "")


def test_write_policy() -> None:
    """写接口登记表 = 闸门的唯一依据，所以它必须覆盖所有写路由。

    这条防的不是「今天漏了哪个口子」，而是**明天新加接口忘了登记**。
    忘了登记其实不会出事（运行时会 403），但会有人为了「让它能用」把闸门
    注释掉。这里把漏登记变成红灯，让那句注释显得没必要。
    """
    print("[14b] 写接口闸门登记表")
    import main as srv  # 延迟导入：这个模块会拉起一堆 core 依赖，别拖慢前面的用例

    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")

    def method_body(name: str) -> str:
        start = src.index(f"    def do_{name}(self)")
        nxt = src.find("\n    def ", start + 10)
        return src[start : nxt if nxt != -1 else len(src)]

    patterns = [row[1] for row in srv.WRITE_POLICY]
    missing: list[str] = []
    for method in ("POST", "PATCH", "DELETE"):
        chunk = method_body(method)
        # 静态路由：if path == "/api/xxx"
        for p in sorted(set(re.findall(r'path == "(/api/[^"]*)"', chunk))):
            if not srv._match_policy(method, p)[0]:
                missing.append(f"{method} {p}")
        # 动态路由（_parts/_tail）：整族至少要有登记项，否则等于整族没登记
        for fam in sorted(set(re.findall(r'_(?:parts|tail)\(path, "(/api/[^"]*)"', chunk))):
            if not any(p.startswith(fam.rstrip("/") + "/") for p in patterns):
                missing.append(f"{method} {fam}*")

    check("每个写路由都登记进闸门表", not missing, "漏登记：" + "、".join(missing))

    # 交办权的开关：只认前端显式的 expert_mode，不从 experts 的长度反推。
    # 团模式的 experts 是空的（秘书团不召唤参谋），跟「没选参谋」在请求里
    # 长得一模一样 —— 靠数量猜必然猜错，猜错的后果是单参谋也拿到了派活权。
    check("团模式标记认 team / __all", srv._is_team({"expert_mode": "team"})
          and srv._is_team({"expert_mode": "__all"}), "")
    check("单参谋与不选参谋都不是团模式",
          not srv._is_team({"expert_mode": "single"})
          and not srv._is_team({"expert_mode": "none"})
          and not srv._is_team({}), "")
    # 总参谋会展开全组（7 位），但它不是秘书团：拟办/派活只在团模式下开口。
    # 这条如果漏了，改一次前端标记就能把上一轮收紧的权限还回去。
    check("总参谋展开全组也不是团模式", not srv._is_team({"expert_mode": "chief"}), "")
    check("给了 3 位参谋但没给模式，也不算团模式",
          not srv._is_team({"experts": ["chief", "economy", "investment"]}), "")

    # AI秘书团不是参谋团：一位参谋都不召唤，一张解读卡都不出。
    # 用户的原话是「ai秘书不应该出现任何一张卡，他不是参谋」—— 秘书受令办事，
    # 解读归参谋。传了 id 也不认：这一层返回空，后面就没有专家解读可挂。
    check(
        "团模式一位参谋都不召唤",
        srv._expert_ids({"expert_mode": "team", "experts": ["chief", "economy", "investment"]}) == [],
        str(srv._expert_ids({"expert_mode": "team", "experts": ["chief"]})),
    )
    check(
        "单参谋照旧只召唤那一位",
        srv._expert_ids({"expert_mode": "single", "experts": ["economy"]}) == ["economy"],
        "",
    )

    # 展开发生在后端：前端只发 ["chief"]，7 位 id 由 _expert_ids 补出来。
    # 顺序也钉住 —— 总参谋必须在最后，否则它是第七个角度而不是收口。
    exp_ids = srv._expert_ids({"experts": ["chief"]})
    check(
        "接口把单选总参谋展开成全组",
        len(exp_ids) == len(srv.expert_mod.all_experts()) and exp_ids[-1] == "chief",
        str(exp_ids),
    )
    check(
        "手动选 3 位原样传，不展开",
        srv._expert_ids({"experts": ["chief", "economy", "investment"]})
        == ["chief", "economy", "investment"],
        "",
    )

    # 演示态的四条命脉必须是 PUBLIC：这些被收紧成「要登录」，页面打开就不能用，
    # 而这类回归不会有任何报错，只会让人以为「坏了」。
    demo = [("POST", "/api/ask"), ("POST", "/api/ask/stream"),
            ("POST", "/api/ask/polish"), ("POST", "/api/threads"),
            ("POST", "/api/workspace/watch"), ("POST", "/api/saved")]
    bad = [f"{m} {p}" for m, p in demo if srv._match_policy(m, p) != (True, None)]
    check("演示态入口保持匿名可用", not bad, "、".join(bad))

    # 配置类必须锁到市领导（不是「登录就行」）
    locked = ["/api/models", "/api/active-model", "/api/experts",
              "/api/plugins/toggle", "/api/notify/dispatch"]
    unlocked = [p for p in locked if srv._match_policy("POST", p)[1] not in (
        srv.authz.CONFIG_MODEL, srv.authz.CONFIG_EXPERT,
        srv.authz.CONFIG_PLUGIN, srv.authz.NOTIFY_DISPATCH,
    )]
    check("配置类锁到市领导", not unlocked, "、".join(unlocked))

    # 判定本身：bureau 改不了配置，但能写资料库（共享库登录即可）
    bureau = {"person": "bureau", "role": "bureau", "units": ("住建局",)}
    denied = [a for a in (srv.authz.CONFIG_MODEL, srv.authz.CONFIG_EXPERT,
                          srv.authz.CONFIG_PLUGIN, srv.authz.NOTIFY_DISPATCH,
                          srv.authz.MEETING_EDIT) if srv.authz.can(bureau, a)[0]]
    check("bureau 改不了全局配置", not denied, "、".join(denied))
    check("bureau 能写共享资料库", srv.authz.can(bureau, srv.authz.KNOWLEDGE_WRITE)[0], "")
    check("匿名过不了身份闸门", not srv.authz.can({}, srv.authz.GATE_SESSION)[0], "")


def test_authz_scope() -> None:
    """授权判定的两条边界：全市身份怎么认、退回判不判单位。

    这两处原来都「比该有的宽」——不报错、不留痕，只有真越权时才看得出来。
    所以拿测试钉住，而不是靠代码里那句注释。
    """
    print("[14c] 授权边界（全市身份 / 退回单位）")
    import authz
    import directory
    import people

    # ── 1. 全市不全市，看角色，不看 units 空不空 ──
    real_find = people.find
    probe = {
        "id": "_probe",
        "name": "探针",
        "avatar": "探",
        "post": "局长",
        "scope": "测试",
        "note": "测试用，不在预设名单里",
        "units": [],
    }

    def patched(pid):
        if pid == "_probe":
            return dict(probe)
        return real_find(pid)

    try:
        people.find = patched
        # 非 leader + 空 units：不能因为「没填单位」就变成全市。
        # role_of 对未登记 id 回落 bureau，正好是这条边界。
        sc = directory.person_scope("_probe")
        check("空 units 的非 leader 不是全市", sc["is_citywide"] is False, str(sc))
        check(
            "空 units 的非 leader 读不到全市督办",
            not authz.can(sc, authz.READ_OVERSIGHT, {"units": ("市财政局",)})[0],
            "",
        )

        # 反向：真市长的空 units 仍然是全市。防止「修成恒 False」也算修好。
        mayor = directory.person_scope("mayor")
        check("市长的空 units 仍是全市", mayor["is_citywide"] is True, str(mayor))
        check(
            "市长读得到任意单位",
            authz.can(mayor, authz.READ_OVERSIGHT, {"units": ("市财政局",)})[0],
            "",
        )

        # 判据只看角色：leader 配了分管单位，他还是全市
        directory.PERSON_ROLE["_probe"] = directory.ROLE_LEADER
        probe["units"] = ["市财政局"]
        sc2 = directory.person_scope("_probe")
        check("leader 有分管单位也是全市", sc2["is_citywide"] is True, str(sc2))
    finally:
        people.find = real_find
        directory.PERSON_ROLE.pop("_probe", None)

    # ── 2. 退回要判单位（原来只判角色：常务能退环保局的单，他连看都看不到） ──
    vmayor = directory.person_scope("vmayor")
    ok, why = authz.can(vmayor, authz.OVERSIGHT_REJECT, {"units": ("市住建局",)})
    check("分管领导能退回分管单位事项", ok is True, why)
    ok, why = authz.can(vmayor, authz.OVERSIGHT_REJECT, {"units": ("市生态环境局",)})
    check("分管领导不能退回非分管单位事项", ok is False and "分管" in why, f"{ok} {why}")
    ok, why = authz.can(vmayor, authz.OVERSIGHT_REJECT, {"units": ()})
    check("退回缺少责任单位时不放行", ok is False and "责任单位" in why, f"{ok} {why}")

    bureau = directory.person_scope("bureau")
    ok, _ = authz.can(bureau, authz.OVERSIGHT_REJECT, {"units": ("市生态环境局",)})
    check("局长不能退回（角色不够）", ok is False, "")

    ok, _ = authz.can(directory.person_scope("mayor"), authz.OVERSIGHT_REJECT,
                      {"units": ("市财政局",)})
    check("市领导能退回任意单位", ok is True, "")

    # ── 3. 秘书：看全市、能辅政，但不代领导拍板 ──
    sec = directory.person_scope("secretary")
    check("秘书是全市视角", sec["is_citywide"] is True, str(sec))
    check(
        "秘书读得到任意单位",
        authz.can(sec, authz.READ_OVERSIGHT, {"units": ("市财政局",)})[0],
        "",
    )
    check("秘书能交办", authz.can(sec, authz.OVERSIGHT_CREATE, {"units": ("市财政局",)})[0], "")
    check("秘书能催办", authz.can(sec, authz.OVERSIGHT_URGE, {"units": ("市财政局",)})[0], "")
    check("秘书能建会", authz.can(sec, authz.MEETING_COMMIT)[0], "")
    check("秘书能发会议通知", authz.can(sec, authz.MEETING_NOTICE)[0], "")
    ok, why = authz.can(sec, authz.OVERSIGHT_CONFIRM, {"units": ("市财政局",)})
    check("秘书不能确认办结", ok is False, why)
    ok, why = authz.can(sec, authz.OVERSIGHT_REJECT, {"units": ("市财政局",)})
    check("秘书不能退回", ok is False and "秘书" in why, f"{ok} {why}")
    ok, why = authz.can(sec, authz.CONFIG_MODEL)
    check("秘书不能改模型配置", ok is False, why)
    ok, why = authz.can(sec, authz.MEETING_EDIT)
    check("秘书不能改会议主档", ok is False, why)

    # ── 3b. 个人交办（把活直接派给某个人，落到那个人的 AI 日程）：只给市领导 ──
    # 秘书能替市长拟办、能发会议通知，但不能替市长给人派活；分管领导和局长派的
    # 是单位（进台账、要签收），不是人。这条要是漏了，任何一个单位账号都能把活
    # 塞进秘书的日程里，而秘书根本没有拒绝的入口。
    check(
        "市领导能给人直接交办",
        authz.can(directory.person_scope("mayor"), authz.TASK_ASSIGN)[0],
        "",
    )
    for who, label in (("secretary", "秘书"), ("vmayor", "分管领导"), ("bureau", "局长")):
        ok, why = authz.can(directory.person_scope(who), authz.TASK_ASSIGN)
        check(f"{label}不能给人直接交办", ok is False and "市领导" in why, f"{ok} {why}")
    check(
        "能接个人交办的只有秘书",
        [p["id"] for p in people.assignable()] == ["secretary"],
        str([p["id"] for p in people.assignable()]),
    )

    # ── 4. 补挂历史凭证：改的是已经发生过的记录，按事项状态分三档 ──
    # 待审核一律不补（批的和看到的会是两批材料）；已办结只给市级
    # （责任单位给自己补事后凭证，等于自己给自己做背书）；办理中同上传口径。
    ok, why = authz.can(
        sec, authz.OVERSIGHT_BACKFILL, {"units": ("市财政局",), "status": "待审核"}
    )
    check("秘书也不能给待审核件补凭证", ok is False and "待审核" in why, f"{ok} {why}")

    ok, why = authz.can(bureau, authz.OVERSIGHT_BACKFILL, {"units": ("市生态环境局",), "status": "已办结"})
    check("单位不能给已办结件补凭证", ok is False and "市领导" in why, f"{ok} {why}")

    ok, why = authz.can(sec, authz.OVERSIGHT_BACKFILL, {"units": ("市财政局",), "status": "已办结"})
    check("秘书能给已办结件补凭证", ok is True, why)

    ok, why = authz.can(bureau, authz.OVERSIGHT_BACKFILL, {"units": ("市生态环境局",), "status": "办理中"})
    check("单位能给自己在办的事补凭证", ok is True, why)

    ok, why = authz.can(bureau, authz.OVERSIGHT_BACKFILL, {"units": ("市财政局",), "status": "办理中"})
    check("单位不能替别人补凭证", ok is False and "分管" in why, f"{ok} {why}")

    # ── 5. 协办不能替主办签收 ──────────────────────────────────────────
    # 用户口径：「协办不能签收」。协办单位看得见、催得动，但签收是对「这件事由
    # 我这个单位主办」的承认 —— 协办签了，责任就落到错的单位头上。
    #
    # 行级资源里 `host`（主办）和 `units`（主办 ∪ 协办）分开传，就是为了这一层：
    # 读/催办看 units，签收/报送/佐证看 host。下面把四条路都钉住。
    zj = directory.person_scope("u-zhujian")      # 市住建局，在这条上只是协办
    cg = directory.person_scope("u-chengguan")    # 市城管局，主办
    host_res = {"host": "市城管局", "units": ("市城管局", "市住建局")}

    ok, why = authz.can(zj, authz.OVERSIGHT_SIGN, host_res)
    check("协办不能签收", ok is False and "协办" in why, f"{ok} {why}")
    ok, why = authz.can(cg, authz.OVERSIGHT_SIGN, host_res)
    check("主办能签收", ok is True, why)
    ok, why = authz.can(directory.person_scope("mayor"), authz.OVERSIGHT_SIGN, host_res)
    check("市领导能替主办签收", ok is True, why)
    ok, why = authz.can(
        directory.person_scope("vmayor"),  # 分管市发改委/大数据局/住建局
        authz.OVERSIGHT_SIGN,
        {"host": "市住建局", "units": ("市住建局", "市交通运输局")},
    )
    check("分管领导能替分管的主办单位签收", ok is True, why)

    # 协办不是「什么都干不了」：看得到（读口 units）、催得动（urge 也看 units）。
    check("协办看得见这条账", authz.can(zj, authz.READ_OVERSIGHT, {"units": ("市城管局", "市住建局")})[0], "")
    check("协办能催办", authz.can(zj, authz.OVERSIGHT_URGE, {"units": ("市城管局", "市住建局")})[0], "")

    # 报送材料同理：佐证和补挂都是主办对外的一个口径。
    ok, why = authz.can(zj, authz.OVERSIGHT_EVIDENCE, host_res)
    check("协办不能上传佐证", ok is False and "主办" in why, f"{ok} {why}")
    ok, why = authz.can(
        zj, authz.OVERSIGHT_BACKFILL, {**host_res, "status": "办理中"}
    )
    check("协办不能替主办补挂佐证", ok is False and "主办" in why, f"{ok} {why}")

    # 漏传 host 必须显式拒绝，不能回落到 units —— 一回落就等于「主办协办随便谁
    # 都能签」，正是这条规则要堵的口子。
    ok, why = authz.can(cg, authz.OVERSIGHT_SIGN, {"units": ("市城管局",)})
    check("缺主办单位时拒绝判定", ok is False and "主办单位" in why, f"{ok} {why}")

    # 事项详情上的按钮也要跟着身份收窄：状态允许 ≠ 这个人能做。
    r = ov.create_item(
        title="协办不开签收按钮",
        assignee="市城管局",
        deadline=(ov.today() + timedelta(days=5)).isoformat(),
        standard="协办单位不出现签收按钮",
        co_assignees=["市住建局"],
    )
    tid = r.get("item_id")
    check("新建协办按钮测试事项", bool(tid), str(r)[:80])
    if tid:
        seen_zj = (ov.detail(tid, auth_scope=zj) or {}).get("allowed_actions") or []
        seen_cg = (ov.detail(tid, auth_scope=cg) or {}).get("allowed_actions") or []
        check("协办看到的可执行操作里没有签收", "签收" not in seen_zj and "催办" in seen_zj, str(seen_zj))
        check("主办看到的可执行操作里有签收", "签收" in seen_cg, str(seen_cg))


def test_http(port: int | None = None) -> None:
    port = port or int(os.environ.get("OCGOV_PORT") or 8090)
    print(f"[15] HTTP 接口（127.0.0.1:{port}，未启动则跳过）")
    base = f"http://127.0.0.1:{port}"

    pw = os.environ.get("OCGOV_PASSWORD", "").strip()
    _SIDS: dict[str, str] = {}

    def login(person: str) -> str:
        """按身份登录一次，缓存 sid。测试里所有「按身份看数据」都走 session。"""
        if person in _SIDS:
            return _SIDS[person]
        sid = ""
        try:
            req = urllib.request.Request(
                base + "/api/auth/login",
                data=json.dumps({"person": person, "password": pw}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                sid = ((json.loads(r.read().decode("utf-8")).get("session") or {}).get("sid")) or ""
        except (urllib.error.HTTPError, urllib.error.URLError):
            sid = ""
        _SIDS[person] = sid
        return sid

    def auth_headers(person: str | None = None) -> dict[str, str]:
        sid = login(person or "mayor")
        return {"Authorization": f"Bearer {sid}"} if sid else {}

    def get(
        path: str,
        person: str | None = None,
        anon: bool = False,
        expect_error: bool = False,
    ):
        """默认以市长 session 读；person= 换身份，anon=True 才是真匿名。"""
        hdrs = {} if anon else auth_headers(person)
        req = urllib.request.Request(base + path, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if not expect_error:
                raise
            try:
                body = json.loads(e.read().decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                body = {}
            return {"_status": e.code, **body}

    try:
        health = get("/api/health", anon=True)
    except (urllib.error.URLError, ConnectionError, OSError):
        print("  SKIP  服务未启动")
        return

    check("/api/health", health.get("ok") is True, str(health))
    check("健康检查报告模型状态", "planner" in health, str(health.keys()))
    if not pw:
        print("  SKIP  未设置 OCGOV_PASSWORD：未登录读不到数据，HTTP 用例需要可登录口令")
        return
    sid = login("mayor")
    check("登录拿到 session", bool(sid), "OCGOV_PASSWORD 与服务端不一致？")
    AUTH = {"Authorization": f"Bearer {sid}"}
    who0 = get("/api/auth/whoami", anon=True)
    check("未登录 whoami 是匿名的", who0.get("authed") is False, str(who0))
    # 未登录的读口默认拒绝：会话与台账都要 401（「匿名即市长」收口后的硬约束）
    anon_thr = get("/api/threads", anon=True, expect_error=True)
    check("未登录读会话被拒", anon_thr.get("_status") == 401, str(anon_thr)[:80])
    anon_ov = get("/api/oversight", anon=True, expect_error=True)
    check("未登录读台账被拒", anon_ov.get("_status") == 401, str(anon_ov)[:80])
    crawl_st = get("/api/knowledge/crawl")
    check(
        "采集状态带项目内置调度",
        crawl_st.get("ok") is True
        and float((crawl_st.get("auto") or {}).get("every_hours") or 0) > 0,
        str(crawl_st.get("auto")),
    )

    ov = get("/api/overview")
    check("/api/overview", ov.get("ok") is True and len(ov.get("kpis") or []) == 4, "")

    # 民情焦点明细：罗盘卡只给标题/标签，焦点弹窗还要详情、工单、渠道、焦点词、走势。
    # 两个接口必须同源 —— 卡片上写的和点开看到的不是一件事，比没有这个弹窗更糟。
    fx = get("/api/focus")
    fitems = fx.get("items") or []
    card_items = (ov.get("focus") or {}).get("items") or []
    check("/api/focus", fx.get("ok") is True and len(fitems) == (ov.get("focus") or {}).get("count"), str(len(fitems)))
    check("焦点与罗盘同源", [i["title"] for i in fitems] == [i["title"] for i in card_items], "")
    need = ("id", "title", "tag", "tone", "detail", "tickets", "channels", "source", "people", "keywords", "trend")
    check("焦点带弹窗所需字段", all(all(k in i for k in need) for i in fitems), "")
    check("焦点走势是 14 天", all(len(i["trend"]) == 14 for i in fitems), "")
    check("焦点渠道有件数", all(i["channels"] and sum(n for _, n in i["channels"]) > 0 for i in fitems), "")

    ws = get("/api/workspace")
    check(
        "/api/workspace",
        ws.get("ok") is True and (ws.get("person") or {}).get("id") == "mayor" and len(ws.get("watch") or []) > 0,
        f"person={(ws.get('person') or {}).get('id')} 卡片={len(ws.get('watch') or [])}",
    )
    check("/api/workspace 带关注动态", len(ws.get("feed") or []) > 0, str(len(ws.get("feed") or [])))
    check("/api/workspace 带选择器目录", len(ws.get("catalog") or []) == len(METRICS), str(len(ws.get("catalog") or [])))
    # 关注卡上的警戒线：读口单独一个，没设线时是空表（不是 404）
    lim = get("/api/workspace/watch-limits")
    check("警戒线接口可用", lim.get("ok") is True and isinstance(lim.get("limits"), dict), str(lim)[:70])

    wsv = get("/api/workspace", person="vmayor")
    check(
        "换身份换一组关注",
        [c["code"] for c in wsv["watch"]] != [c["code"] for c in ws["watch"]],
        f"{[c['code'] for c in wsv['watch']]}",
    )
    try:
        ppl = get("/api/people")
        ids = [p.get("id") for p in (ppl.get("people") or [])]
        # 不比「恰好几位」：单位账号会随目录补齐而变化（15 家 → 29 家就是这么来的），
        # 把 18 写死在这里，补一家单位就要来改一次测试，改的人还会以为测试坏了。
        # 比的是「接口与数据层同源」+ 单位账号确实出现在清单里 —— 后者才是要守的：
        # 账号建了但下拉里选不到，等于没建。
        import people as people_api

        expect = [p["id"] for p in people_api.all_people()]
        check(
            "/api/people 含演示身份与单位账号",
            ids == expect
            and "secretary" in ids
            and all(u in ids for u in ("u-zhujian", "u-market", "u-edu", "u-gov")),
            str(ids)[:120],
        )
    except urllib.error.HTTPError as e:
        check("/api/people 含演示身份与单位账号", False, f"code={e.code}（服务跑的是旧代码？）")

    try:
        exs = get("/api/experts")
        import experts as ex_api

        roster = exs.get("experts") or []
        # 不把「恰好几位」写成契约：名单是可扩、可持久化编辑的，接口只要完整反映
        # 当前定义即可（all_experts 从 data/experts.json 读，缺省回退内置默认）。
        check("/api/experts 返回全部专家", [e.get("id") for e in roster] == [e.get("id") for e in ex_api.all_experts()], str(exs)[:80])
        # max 是「一次最多叫几位」，必须和 core 里的截断同源；两处各写一个数字就会
        # 出现「能选 3 个但后端只收 3 个以外」或反过来的鬼故事。
        check("max 与截断常量同源", exs.get("max") == ex_api.MAX_PER_CALL, f"max={exs.get('max')} const={ex_api.MAX_PER_CALL}")
        check("/api/experts 说明数值可溯源", "算式" in (exs.get("rule") or ""), str(exs.get("rule")))
        # 域内条数 + 可绑库清单：面板靠它显示「这位参谋现在能读到什么」。
        # 没有这两个字段，界面只能等参谋说「本域内无记录」再反推配错了。
        kbmap = exs.get("knowledge") or {}
        ids = [x.get("id") for x in roster]
        check(
            "/api/experts 带每位域内条数",
            bool(kbmap) and all(isinstance((kbmap.get(eid) or {}).get("total"), int) for eid in ids),
            str(list(kbmap))[:80],
        )
        check("/api/experts 带可绑分类库清单", isinstance(exs.get("bases"), list), str(exs.get("bases"))[:80])
        check(
            "总参谋读全域（条数不少于任一参谋）",
            (kbmap.get("chief") or {}).get("total", -1) >= max((kbmap.get(eid) or {}).get("total", 0) for eid in ids),
            str(kbmap.get("chief"))[:80],
        )
    except urllib.error.HTTPError as e:
        check("/api/experts 可读", False, f"code={e.code}")

    # 这份名单是「整体替换」语义 —— 结构不对必须当场拒。巡检时踩出来的：传
    # {"experts":["economy"]}（字符串数组，不是对象数组）曾返回 200 且把七位参谋
    # 一起移进 experts/_removed/，界面上只表现为「参谋读不到东西」，没有任何提示。
    # 两条都只验「拒」，不造真实名单（这里打的是真服务，写进去会动到正在用的配置）。
    try:
        n_before = len(get("/api/experts").get("experts") or [])
        for bad_body, why in ((
            {"experts": ["economy"]},
            "元素不是对象",
        ), (
            {"experts": [{"name": "无 id"}]},
            "缺 id",
        ), (
            {"experts": []},
            "空名单未确认",
        )):
            try:
                req = urllib.request.Request(
                    base + "/api/experts",
                    data=json.dumps(bad_body).encode("utf-8"),
                    headers={"Content-Type": "application/json", **AUTH},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    got = json.loads(r.read().decode("utf-8"))
                check(f"参谋名单{why}被拒", got.get("ok") is False, str(got)[:80])
            except urllib.error.HTTPError as e:
                check(f"参谋名单{why}被拒", e.code in (400, 403), f"code={e.code}")
        n_after = len(get("/api/experts").get("experts") or [])
        check("被拒之后名单没被清空", n_after == n_before and n_after >= 3, f"{n_before} → {n_after}")
    except (urllib.error.URLError, ConnectionError, OSError) as e:
        check("参谋名单结构校验", False, str(e)[:80])

    # 收藏接口只收 id：拿一个不存在的消息去收必须被拒（这条不落盘，可以天天跑；
    # 造真实收藏会写进真实 workspaces.json，清理不干净就留下"市长收藏了一条假回答"）
    try:
        req = urllib.request.Request(
            base + "/api/saved",
            data=json.dumps({"thread_id": "th_nope", "message_id": "m_nope"}).encode("utf-8"),
            headers={**AUTH, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            bad_saved = json.loads(r.read().decode("utf-8"))
        check("/api/saved 拒绝不存在的消息", bad_saved.get("ok") is False, str(bad_saved)[:80])
    except urllib.error.HTTPError as e:
        check("/api/saved 拒绝不存在的消息", e.code == 400, f"code={e.code}")

    detail = get("/api/metric/GDP_TOTAL")
    check("/api/metric/GDP_TOTAL", detail.get("ok") is True and detail.get("code") == "GDP_TOTAL", "")

    try:
        get("/api/metric/NOT_A_METRIC")
        check("未注册指标返回 404", False, "居然返回了 200")
    except urllib.error.HTTPError as e:
        check("未注册指标返回 404", e.code == 404, f"code={e.code}")

    # ---- 消息提醒 ----
    try:
        nt = get("/api/notify")
        check("/api/notify 返回提醒", nt.get("ok") is True and isinstance(nt.get("notes"), list), str(list(nt))[:80])
        check("/api/notify 带规则表", len(nt.get("rules") or []) >= 6, str(len(nt.get("rules") or [])))
        ch = nt.get("channels") or {}
        check("/api/notify 带通道状态", ch.get("mode") in ("local", "external"), str(ch.get("mode")))
        # 打码检查只看真实配置字段：template 里那个 key=… 是给人填的占位符
        check("不返回完整推送地址", "key=" not in ((ch.get("webhook") or {}).get("target") or ""), str((ch.get("webhook") or {}).get("target")))

        ntb = get("/api/notify", person="bureau")
        check("换身份换提醒范围", (ntb.get("basis") or "") != (nt.get("basis") or ""), f"{nt.get('basis')} / {ntb.get('basis')}")

        # 用「全部标已读」而不是「标一条、断言减一」：后者第二次跑就不成立
        # （那条早就是已读了），会变成一个只能在新环境通过的假测试。
        # 但这是打真实服务，写的是真实已读状态 —— 跑完必须还原，否则每跑一次
        # 提醒就多一层「读过」的假象，用户打开面板发现该看的都灰了。
        # HTTP 这半段打的是**另一个进程**，备份和还原必须落在那个进程的数据目录上。
        # 默认 ROOT/data（服务从仓库根起时就是这里）；服务是用 OCGOV_DATA 起的
        # 别的目录，就用 OCGOV_SERVER_DATA 指过来 —— 否则这两个操作打在另一个文件
        # 上：既还原不了被测服务的状态（断言必挂），又会误改本机正在用的数据。
        SERVER_DATA = Path(os.environ.get("OCGOV_SERVER_DATA") or (ROOT / "data"))
        ws_file = SERVER_DATA / "workspaces.json"
        ws_before = ws_file.read_bytes() if ws_file.exists() else None
        if ntb.get("notes"):
            req = urllib.request.Request(
                base + "/api/notify/read",
                data=json.dumps({"all": True}).encode("utf-8"),
                headers={**auth_headers("bureau"), "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rd = json.loads(r.read().decode("utf-8"))
            check("提醒可全部标已读", rd.get("ok") is True and rd.get("unread") == 0, str(rd)[:90])
            check("全部已读不改提醒条数", rd.get("total") == ntb.get("total"), f"{ntb.get('total')} -> {rd.get('total')}")
        if ws_before is not None:
            ws_file.write_bytes(ws_before)
            again = get("/api/notify", person="bureau")
            check("已读状态跑完还原", again.get("unread") == ntb.get("unread"),
                  f"{ntb.get('unread')} -> {again.get('unread')}")

        # 巡检 = 群发动作，闸门锁到市领导。未登录必须被拒（这条永远该成立）；
        # 登录后才验「没配通道不假装发送」。
        try:
            req = urllib.request.Request(
                base + "/api/notify/dispatch",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                anon = json.loads(r.read().decode("utf-8"))
            check("未登录不能触发群发", False, f"居然返回 200：{str(anon)[:80]}")
        except urllib.error.HTTPError as e:
            body = {}
            try:
                body = json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                pass
            check("未登录不能触发群发", e.code == 401 and body.get("need_login") is True,
                  f"{e.code} {str(body)[:70]}")

        if not sid:
            print("  SKIP  巡检发送用例需要登录（未设 OCGOV_PASSWORD）")
        else:
            req = urllib.request.Request(
                base + "/api/notify/dispatch",
                data=b"{}",
                headers={**AUTH, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                dp = json.loads(r.read().decode("utf-8"))
            check("巡检接口可用", dp.get("ok") is True and ("skipped" in dp or dp.get("sent", 0) >= 0), str(dp)[:90])
            # 这条走的是真实服务，用的是服务进程的时钟，改不了它的 now：
            # 夜里跑会命中默认静默时段（22:00–07:00），skipped 是 quiet_hours。
            # 两者都表示「一条都没发出去」，断言就问这件事，别绑死其中一个原因。
            check(
                "未配通道时巡检不假装发送",
                dp.get("sent", 0) == 0 and dp.get("skipped") in ("no_channel", "quiet_hours"),
                str(dp)[:90],
            )
    except urllib.error.HTTPError as e:
        check("/api/notify 可读", False, f"code={e.code}（服务跑的是旧代码？）")

    # ---- 对话里约会议 ----
    # 这是唯一一条会往真实台账里写东西的 HTTP 测试，所以建完必须删干净，
    # 并把「删掉了」也断言一次 —— 否则跑几次测试，会议列表里就多几场不存在的会。
    mtid, mttid = "", ""
    if not sid:
        print("  SKIP  建会写接口需要登录（未设 OCGOV_PASSWORD）")
    else:
        before = len(get("/api/meetings").get("items") or [])
        try:
            req = urllib.request.Request(
                base + "/api/ask",
                data=json.dumps({"question": "下周三下午三点约个会，议题是接口冒烟，住建局参加"}).encode("utf-8"),
                headers={**AUTH, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=90) as r:
                mk = json.loads(r.read().decode("utf-8"))
            mttid = mk.get("thread_id") or ""
            check("POST /api/ask 命中约会议", mk.get("intent") == "meet", str(mk.get("intent")))
            check("约会议只出草稿不建会",
                  len(get("/api/meetings").get("items") or []) == before,
                  f"{before} -> {len(get('/api/meetings').get('items') or [])}")

            body = {
                "thread_id": mttid,
                "message_id": mk.get("message_id") or "",
                "draft": {"title": "接口冒烟用会", "held_at": "2030-01-08 15:00",
                          "place": "3号楼会议室", "host": "市长", "attendees": ["市住建局"]},
            }
            req = urllib.request.Request(
                base + "/api/meetplan", data=json.dumps(body).encode("utf-8"),
                headers={**AUTH, "Content-Type": "application/json", "X-Person-Id": "mayor"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                ok = json.loads(r.read().decode("utf-8"))
            mtid = (ok.get("meeting") or {}).get("id") or ""
            check("POST /api/meetplan 建会", ok.get("ok") is True and bool(mtid), str(ok)[:90])
            check("建会后会议列表 +1", len(ok.get("items") or []) == before + 1, str(len(ok.get("items") or [])))

            with urllib.request.urlopen(urllib.request.Request(
                base + "/api/meetplan", data=json.dumps(body).encode("utf-8"),
                headers={**AUTH, "Content-Type": "application/json", "X-Person-Id": "mayor"}, method="POST",
            ), timeout=15) as r:
                dup = json.loads(r.read().decode("utf-8"))
            check("重复确认不会建第二场",
                  dup.get("duplicate") is True and (dup.get("meeting") or {}).get("id") == mtid,
                  str(dup)[:90])

            try:
                req = urllib.request.Request(
                    base + "/api/meetplan",
                    data=json.dumps({"draft": {"held_at": "2030-01-09 09:00"}}).encode("utf-8"),
                    headers={**AUTH, "Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
                check("缺议题建会返回 400", False, "居然成功了")
            except urllib.error.HTTPError as e:
                check("缺议题建会返回 400", e.code == 400, f"code={e.code}")

            th = get(f"/api/threads/{mttid}")
            drafts = [(m.get("meta") or {}).get("meet_draft") for m in (th.get("thread") or {}).get("messages") or []]
            drafts = [x for x in drafts if x]
            check("回放带上已建会编号", bool(drafts) and drafts[0].get("meeting_id") == mtid,
                  str(drafts[:1])[:90])
        except urllib.error.HTTPError as e:
            check("/api/meetplan 可用", False, f"code={e.code}（服务跑的是旧代码？）")
        finally:
            if mtid:
                try:
                    with urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/meetings/{mtid}", headers={**AUTH}, method="DELETE"), timeout=10) as r:
                        r.read()
                except urllib.error.HTTPError:
                    pass
            if mttid:
                try:
                    with urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/threads/{mttid}", headers={**AUTH}, method="DELETE"), timeout=10) as r:
                        r.read()
                except urllib.error.HTTPError:
                    pass
            check("约会议测试自清（会 + 会话）",
                  len(get("/api/meetings").get("items") or []) == before
                  and all(t.get("id") != mttid for t in get("/api/threads").get("items") or []),
                  f"会议 {len(get('/api/meetings').get('items') or [])} vs {before}")

    # 删不存在的会议要 404。core 里的 delete 对不存在的 id 也返回 True（「删完确实
    # 没有」），一路透出 200 会让面板把「本来就没有」显示成「已删除」—— 用户以为
    # 删掉了一场并不存在的会。与 PATCH .../items/<iid> 的 404 语义对齐。
    if sid:
        try:
            with urllib.request.urlopen(urllib.request.Request(
                f"{base}/api/meetings/m_not_exist_at_all", headers={**AUTH}, method="DELETE"), timeout=10) as r:
                got = json.loads(r.read().decode("utf-8"))
            check("删除不存在的会议返回 404", False, f"居然 200：{str(got)[:60]}")
        except urllib.error.HTTPError as e:
            check("删除不存在的会议返回 404", e.code == 404, f"code={e.code}")
    else:
        print("  SKIP  删除不存在会议的 404 用例需要 OCGOV_PASSWORD")

    models = get("/api/models")
    check("/api/models 有 resolved 列表", isinstance(models.get("resolved"), list), str(type(models.get("resolved"))))
    check(
        "provider 列表不含明文密钥",
        all("api_key" not in p for p in (models.get("providers") or [])),
        str([list(p.keys()) for p in (models.get("providers") or [])][:1]),
    )
    check("/api/models 有 ready 标志", "ready" in models, str(list(models.keys())))
    check("/api/threads 可读", isinstance(get("/api/threads").get("items"), list), "")

    # 建一个空会话再删掉，不触发模型调用
    req = urllib.request.Request(
        base + "/api/threads",
        data=b"{}",
        headers={**AUTH, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        created = json.loads(r.read().decode("utf-8"))
    tid = (created.get("thread") or {}).get("id")
    check("POST /api/threads 建会话", bool(tid), str(created)[:120])
    if tid:
        check("新建会话可读回", (get(f"/api/threads/{tid}").get("thread") or {}).get("id") == tid, "")
        dreq = urllib.request.Request(f"{base}/api/threads/{tid}", headers=AUTH, method="DELETE")
        with urllib.request.urlopen(dreq, timeout=10) as r:
            deleted = json.loads(r.read().decode("utf-8"))
        check("DELETE /api/threads 删除", deleted.get("ok") is True, str(deleted))

    # ---- 会话管理：改名 / 搜索 / 身份隔离 / 停止与续流 ----
    #
    # 这一组的重点不是"功能能用"，而是**串台不许发生**。演示身份是谁都能声称的
    # （见 main._person 的注释），所以会话列表一旦不按 owner 过滤，切到副市长就能
    # 看到市长的原话。这里把「看不到 / 改不了 / 删不了」都钉成断言：这三条任何一条
    # 回退，都是数据串台，不是体验问题。
    #
    # 全程零模型调用：只建空会话、改名、删除。跑测试不该产生 token 账单。
    def call(path: str, method: str = "GET", payload: dict | None = None, person: str | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        hdrs = {"Content-Type": "application/json"}
        if person:
            hdrs.update(auth_headers(person))
        r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    code, made = call("/api/threads", "POST", {}, person="mayor")
    own_tid = (made.get("thread") or {}).get("id")
    check("会话管理测试建会话", code == 200 and bool(own_tid), f"{code} {str(made)[:80]}")

    if own_tid:
        code, d = call(f"/api/threads/{own_tid}", "PATCH", {"title": ""}, person="mayor")
        check("改名空标题返回 400", code == 400 and d.get("error") == "empty_title", f"{code} {str(d)[:60]}")

        code, d = call("/api/threads/no-such-thread-9999", "PATCH", {"title": "x"}, person="mayor")
        check("改名不存在的会话返回 404", code == 404, f"{code}")

        # 回显必须是截断后的值。前端拿它直接改 DOM —— 回显全文会让标题先长后短，
        # 用户看到的是"刚改完，刷新一下又变了"。
        long_title = "一二三四五六七八九十" * 4
        code, d = call(f"/api/threads/{own_tid}", "PATCH", {"title": long_title}, person="mayor")
        check(
            "改名回显的是截断后的标题",
            code == 200 and d.get("title") == long_title[:chat.MAX_TITLE],
            f"{code} {str(d.get('title'))[:40]}",
        )

        # 搜索按标题命中。带 snippet 键（标题命中时值为 None），前端靠"有没有这个键"
        # 区分标题命中与正文命中两种展示。
        keyword = "冒烟搜索锚点"
        call(f"/api/threads/{own_tid}", "PATCH", {"title": keyword}, person="mayor")
        _, hits = call(f"/api/threads?q={urllib.parse.quote(keyword)}", person="mayor")
        hit_ids = [i.get("id") for i in hits.get("items") or []]
        check("搜索能按标题命中", own_tid in hit_ids, f"命中 {len(hit_ids)} 条")
        check(
            "标题命中带 snippet 键但不含正文片段",
            all("snippet" in i for i in (hits.get("items") or [])),
            str((hits.get("items") or [{}])[0].keys())[:60],
        )
        # 探针也必须编码：中文直接拼进请求行会让 http.client 在 encode('ascii') 上炸，
        # 报出来的是 UnicodeEncodeError，跟"搜索没结果"完全无关，极难认。
        _, blank = call(f"/api/threads?q={urllib.parse.quote('zzz绝不存在zzz')}", person="mayor")
        check("搜索无命中返回空列表", blank.get("items") == [], str(blank.get("items"))[:60])

        # ---- 跨身份 ----
        other = "vmayor"
        _, other_list = call("/api/threads", person=other)
        check(
            "别人的会话不出现在自己列表里",
            all(i.get("id") != own_tid for i in other_list.get("items") or []),
            f"{len(other_list.get('items') or [])} 条",
        )
        # 越权一律 404 而不是 403：403 等于承认"这个 id 存在"，
        # 换个 id 挨个试就能数出别人有几个会话。
        code, _ = call(f"/api/threads/{own_tid}", person=other)
        check("读别人的会话返回 404", code == 404, f"code={code}")
        code, _ = call(f"/api/threads/{own_tid}", "PATCH", {"title": "劫持"}, person=other)
        check("改不了别人的会话标题", code == 404, f"code={code}")
        code, _ = call(f"/api/threads/{own_tid}", "DELETE", person=other)
        check("删不了别人的会话", code == 404, f"code={code}")

        code, d = call(f"/api/threads/{own_tid}", "DELETE", person="mayor")
        check("会话管理测试自清", code == 200 and d.get("ok") is True, str(d)[:60])

    # ---- 停止与续流 ----
    # 只有错误分支卡得住契约，成功分支要真跑一轮模型（留给人点测，见 README）。
    code, d = call("/api/ask/cancel", "POST", {}, person="mayor")
    check("停止缺 turn_id 返回 400", code == 400 and d.get("error") == "turn_id_required", f"{code} {str(d)[:60]}")
    code, d = call("/api/ask/cancel", "POST", {"turn_id": "deadbeefdeadbeef"}, person="mayor")
    check("停止不存在的轮次返回 404", code == 404 and d.get("error") == "turn_not_found", f"{code} {str(d)[:60]}")
    code, d = call("/api/ask/turn/deadbeefdeadbeef", person="mayor")
    check("续流不存在的轮次返回 404", code == 404 and d.get("error") == "turn_not_found", f"{code} {str(d)[:60]}")
    # 带 Last-Event-ID 走标准头这条路：过期轮次也应干净 404，而不是解析炸成 500。
    req2 = urllib.request.Request(
        base + "/api/ask/turn/deadbeef?after=abc",
        headers={"Last-Event-ID": "deadbeef-7", **AUTH},
    )
    try:
        with urllib.request.urlopen(req2, timeout=10) as r:
            ev = json.loads(r.read().decode("utf-8"))
        check("续流的错误参数不炸成 500", ev.get("ok") is not True, str(ev)[:60])
    except urllib.error.HTTPError as e:
        check("续流的错误参数不炸成 500", e.code == 404, f"code={e.code}")

    # ---- AI 日程 ----
    # 只测读 + 降级简报：brief 传 use_model=false，跑测试不该消耗一次模型调用。
    sched = get("/api/schedule?days=14")
    check("/api/schedule 返回日程", sched.get("ok") is True and isinstance(sched.get("groups"), list), str(list(sched.keys()))[:80])
    check(
        "/api/schedule 带窗口与口径",
        (sched.get("window") or {}).get("days") == 14 and bool(sched.get("basis")),
        str(sched.get("window")),
    )
    rows = [i for g in sched.get("groups") or [] for i in g.get("items") or []]
    stray = [i for i in rows if i.get("ref") and i["ref"].get("type") not in ("oversight", "meeting")]
    check("日程的跳转只有台账和会议两种", not stray, str(stray[:1]))
    check(
        "日程条数等于分组内条数",
        (sched.get("summary") or {}).get("total") == len(rows),
        f"{sched.get('summary')} vs {len(rows)}",
    )

    sched_b = get("/api/schedule?days=14", person="bureau")
    check(
        "日程按身份收窄",
        (sched_b.get("summary") or {}).get("total", 999) <= (sched.get("summary") or {}).get("total", 0),
        f"{sched_b.get('summary')} / {sched.get('summary')}",
    )
    check("日程写明分管口径", "分管单位" in (sched_b.get("basis") or ""), str(sched_b.get("basis")))

    req = urllib.request.Request(
        base + "/api/schedule/brief",
        data=json.dumps({"days": 14, "use_model": False}).encode("utf-8"),
        headers={**AUTH, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        brief_res = json.loads(r.read().decode("utf-8"))
    check(
        "日程简报可降级",
        brief_res.get("ok") is True and brief_res.get("degraded") is True and brief_res.get("source") == "rule",
        str(brief_res)[:120],
    )

    # ---- 材料助手 ----
    bopt = get("/api/briefdoc/options")
    check(
        "/api/briefdoc/options 返回骨架与期次",
        bopt.get("ok") is True and len(bopt.get("presets") or []) == 3 and bool(bopt.get("periods")),
        str(list(bopt.keys()))[:60],
    )

    req = urllib.request.Request(
        base + "/api/briefdoc",
        data=json.dumps({"kind": "bulletin", "use_model": False}).encode("utf-8"),
        headers={**auth_headers("bureau"), "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        bdoc = json.loads(r.read().decode("utf-8"))
    check(
        "POST /api/briefdoc 按身份收窄",
        bdoc.get("ok") is True and "含协办" in (bdoc.get("meta", {}).get("scope_text") or ""),
        str(bdoc.get("meta", {}).get("scope_text")),
    )
    check("材料的导出 Markdown 可用", str(bdoc.get("markdown") or "").startswith("# "), "")
    check(
        "HTTP 入口给红头通报版头默认值、文号留空",
        (bdoc.get("meta", {}).get("paper") or {}).get("doc_no") == ""
        and bool((bdoc.get("meta", {}).get("paper") or {}).get("issuer")),
        str((bdoc.get("meta", {}).get("paper") or {}).get("doc_no")),
    )
    check(
        "HTTP 入口同样不给模型写数",
        (bdoc.get("model") or {}).get("source") == "rule",
        str(bdoc.get("model")),
    )

    # ---- 知识库 ----
    kres = get("/api/knowledge?q=%E5%9F%8E%E4%B8%AD%E6%9D%91")
    check(
        "/api/knowledge 返回条目",
        kres.get("ok") is True and bool(kres.get("hits")),
        str(kres.get("total")),
    )
    check(
        "知识库条目带出处与跳转",
        all((h.get("source") or {}).get("report") and h.get("ref") for h in (kres.get("hits") or [])),
        "",
    )
    check("知识库报告索引规模", int(kres.get("index_size") or 0) >= len(METRICS), str(kres.get("index_size")))
    empty = get("/api/knowledge?q=%E7%8C%AB%E7%B2%AE%E5%93%81%E7%89%8C%E5%AF%B9%E6%AF%94%E8%AF%84%E6%B5%8B")
    check("/api/knowledge 无命中返回空而不是硬凑", empty.get("ok") is True and not empty.get("hits"), str(empty.get("total")))

    # 清单页：不带 q 是目录，不是「搜了空词所以没结果」
    browsed = get("/api/knowledge")
    check(
        "不带 q 返回清单而不是空",
        browsed.get("ok") is True and bool(browsed.get("items")) and not browsed.get("hits"),
        str(browsed.get("total")),
    )
    check(
        "清单带各类型条数",
        isinstance(browsed.get("counts"), dict) and browsed["counts"].get("metric", 0) >= 1,
        str(browsed.get("counts")),
    )
    # 系统记录和上传文档合成一个清单后，最容易出的错是「计数里有 doc、列表里没有」
    # （或者反过来）：来源只有一个时永远发现不了，两个都非空才暴露。所以钉住
    # total 必须等于各类型计数之和 —— 这条在空库上也是对的。
    check(
        "清单 total 等于各类型计数之和",
        int(browsed.get("total") or 0) == sum(int(v or 0) for v in (browsed.get("counts") or {}).values()),
        f"{browsed.get('total')} vs {browsed.get('counts')}",
    )
    doc_only = get("/api/knowledge?kind=doc")
    check(
        "可按「上传文档」收窄且只回文档",
        doc_only.get("ok") is True and all(i.get("kind") == "doc" for i in (doc_only.get("items") or [])),
        str(doc_only.get("total")),
    )
    # 分类库可以挂归类（比如「重点领域」）：挂了就在清单页单独成一个 chip。
    # 这里钉住三件事：归类要报给前端、按归类能收窄、归类库的文件不再算进
    # 「上传文档」—— 两边都算的话，chip 上的数加起来会比「全部」还多。
    kind_map = {k.get("id"): k.get("label") for k in (browsed.get("doc_kinds") or []) if isinstance(k, dict)}
    check(
        "文件类 chip 由分类库的归类决定（含兜底的「上传文档」）",
        "doc" in kind_map and kind_map.get("doc") == "上传文档",
        str(kind_map),
    )
    if "keyarea" in kind_map:
        ka = get("/api/knowledge?kind=keyarea")
        check(
            "可按归类收窄（重点领域）且只回该类",
            ka.get("ok") is True
            and bool(ka.get("items"))
            and all(i.get("kind") == "keyarea" for i in (ka.get("items") or [])),
            str(ka.get("total")),
        )

    # 法条：清单模式列「书」，检索模式列「条」，两种形态都是 kind=lawbook。
    # 这里不假设库里有几部（新 clone 可能一部都没有），只钉结构契约。
    law_browse = get("/api/knowledge?kind=lawbook")
    law_items = law_browse.get("items") or []
    check(
        "可按「法条」收窄且只回法条",
        law_browse.get("ok") is True and all(i.get("kind") == "lawbook" for i in law_items),
        str(law_browse.get("total")),
    )
    if law_items:
        check(
            "法条计数与清单条数一致",
            int((browsed.get("counts") or {}).get("lawbook") or 0) == len(law_items),
            f"counts={browsed.get('counts')} items={len(law_items)}",
        )
        check(
            "法条条目带条号与出处",
            all((i.get("source") or {}).get("note") for i in law_items),
            str((law_items[0].get("source") or {}).get("note")),
        )
        check(
            "法条条目能跳回法规全文",
            all((i.get("ref") or {}).get("kb_id") for i in law_items),
            str(law_items[0].get("ref")),
        )
        hit = get(
            "/api/knowledge?kind=lawbook&q="
            + urllib.parse.quote("申请公开多久能答复")
        )
        hit_items = hit.get("items") or []
        check(
            "法条检索回车级条目而不是整本",
            hit.get("ok") is True and all("#" in str(i.get("id")) for i in hit_items),
            str([i.get("title") for i in hit_items][:3]),
        )
        if hit_items:
            check(
                "命中的标题是「书名+第X条」",
                "第" in str(hit_items[0].get("title") or "")
                and "条" in str(hit_items[0].get("title") or ""),
                str(hit_items[0].get("title")),
            )
        # 层级 / 地域筛选：只作用于法条，别的类目不带这两个维度
        lv = get("/api/knowledge?kind=lawbook&level=" + urllib.parse.quote("法律"))
        lv_items = lv.get("items") or []
        check(
            "法条可按层级筛选",
            (lv.get("filters") or {}).get("level") == "法律"
            and all(
                str((i.get("source") or {}).get("report") or "").startswith("法律")
                for i in lv_items
            ),
            str([(i.get("source") or {}).get("report") for i in lv_items][:2]),
        )
        rg = get("/api/knowledge?kind=lawbook&region=jiangsu")
        rg_items = rg.get("items") or []
        check(
            "法条可按地域筛选",
            (rg.get("filters") or {}).get("region") == "jiangsu"
            and all(
                "江苏省" in str((i.get("source") or {}).get("report") or "")
                for i in rg_items
            ),
            str([(i.get("source") or {}).get("report") for i in rg_items][:2]),
        )
        flt = get(
            "/api/knowledge?kind=lawbook&q=" + urllib.parse.quote("招标")
            + "&level=" + urllib.parse.quote("行政法规")
        )
        flt_items = flt.get("items") or []
        check(
            "检索结果也吃层级筛选",
            (flt.get("filters") or {}).get("level") == "行政法规"
            and all(
                "行政法规" in str((i.get("source") or {}).get("report") or "")
                for i in flt_items
            ),
            str([(i.get("source") or {}).get("report") for i in flt_items][:2]),
        )
        # 「只看现行」对法条和制度都生效：法条要排除尚未施行的（水法 2027 才施行）
        lv2 = get("/api/knowledge?kind=lawbook&only_valid=1")
        check(
            "法条仅现行排除尚未施行",
            (lv2.get("filters") or {}).get("only_valid") is True
            and all(
                str((i.get("validity") or {}).get("state")) == "valid"
                for i in lv2.get("items") or []
            ),
            str([(i.get("validity") or {}).get("label") for i in lv2.get("items") or []][:3]),
        )
        # 域库（如生态环境）里同时有制度/政策原文/解读，用它验制度的仅现行筛
        doc_kind_id = "eco" if "eco" in kind_map else "doc"
        dv = get(f"/api/knowledge?kind={doc_kind_id}&only_valid=1")
        check(
            "制度与政策原文仅现行",
            (dv.get("filters") or {}).get("only_valid") is True
            and all(
                str((i.get("validity") or {}).get("state")) == "valid"
                for i in dv.get("items") or []
            ),
            str([(i.get("validity") or {}).get("label") for i in dv.get("items") or []][:3]),
        )
        counts_all = browsed.get("counts") or {}
        doc_kind_ids = set(kind_map)
        files_in_list = [i for i in (browsed.get("items") or []) if i.get("kind") in doc_kind_ids]
        check(
            "每个文件只出现在一个归类下（计数不重复）",
            len(files_in_list) == sum(int(counts_all.get(k) or 0) for k in doc_kind_ids),
            f"列表 {len(files_in_list)} vs 计数 {sum(int(counts_all.get(k) or 0) for k in doc_kind_ids)}",
        )
    else:
        print("  SKIP  服务里没有法条库，法条结构契约跳过")

    # 域库（经济运行 / 重大项目 / …）：chip 就是参谋域，按域收窄要只回本域；
    # 同一库里既有制度也有解读，所以「位置说得出来」与「参考标得出来」按
    # 卡片上的类型标签（kind_label）分开验。
    for kind_id, label in sorted(
        (k, v) for k, v in kind_map.items() if k and k != "doc"
    ):
        blk = get(f"/api/knowledge?kind={kind_id}")
        items = blk.get("items") or []
        check(
            f"可按「{label}」收窄且只回该类",
            blk.get("ok") is True and all(i.get("kind") == kind_id for i in items),
            str(blk.get("total")),
        )
        check(
            f"「{label}」计数与清单条数一致",
            int((browsed.get("counts") or {}).get(kind_id) or 0) == len(items),
            f"counts={(browsed.get('counts') or {}).get(kind_id)} items={len(items)}",
        )
        news_items = [i for i in items if i.get("kind_label") == "政策解读"]
        if news_items:
            check(
                f"「{label}」里的政策解读带「仅作参考」",
                all("仅作参考" in str((i.get("source") or {}).get("note") or "") for i in news_items),
                str((news_items[0].get("source") or {}).get("note")),
            )

    rule_hit = get("/api/knowledge?limit=20&q=" + urllib.parse.quote("来信多久办结退回"))
    rule_items = [i for i in (rule_hit.get("items") or []) if i.get("kind_label") == "制度文件"]
    if rule_items:
        note = str((rule_items[0].get("source") or {}).get("note") or "")
        check(
            "制度命中标出「命中在第九部分」（不是「第 N 块」）",
            ("、" in note) or ("章" in note),
            note[:40],
        )
        check(
            "制度命中不写成「第 3 块」这种内部概念",
            "块" not in note,
            note[:40],
        )

    # 同一部法规不再同时以「法条」和「全文」两种形态占两格
    dup = get("/api/knowledge?limit=6&q=" + urllib.parse.quote("行政处罚决定书应当载明"))
    ids = [str(i.get("id") or "") for i in (dup.get("items") or [])]
    kinds = [i.get("kind") for i in (dup.get("items") or [])]
    if "lawbook" in kinds and "law" in kinds:
        book_docs = {str((i.get("ref") or {}).get("doc_id") or "") for i in dup["items"] if i.get("kind") == "lawbook"}
        check(
            "命中法条时不再重复出同一部法规的全文条目",
            not (book_docs & set(ids)),
            f"lawbook doc={list(book_docs)[:2]} ids={ids[:4]}",
        )

    # 阅读视图接口：只能用**服务里真实存在**的文档来打。测试进程自己造的库
    # 服务看不到（两边 OCGOV_DATA 不是同一个目录），拿 tbase 去打必定 404。
    docs_live = doc_only.get("items") or []
    if docs_live:
        d0 = docs_live[0]
        kb0 = (d0.get("ref") or {}).get("kb_id") or ""
        dv = get(f"/api/rag/bases/{kb0}/doc?doc={d0['id']}")
        check(
            "/api/rag/bases/<kb>/doc 返回章节",
            dv.get("ok") is True and bool(dv.get("chapters")),
            str(dv.get("error")),
        )
        dv2 = get(f"/api/rag/bases/{kb0}/doc?doc={d0['id']}&q={urllib.parse.quote('改造')}")
        check(
            "/doc 带 q 时给命中章节",
            dv2.get("ok") is True and isinstance(dv2.get("hits"), list),
            str(dv2.get("error")),
        )
        # 阅读视图头部要能说出「这份只作参考」：政策解读和部门动态长得跟制度规范
        # 一样，但引用起来一个是依据、一个是「据报道」，打开时就该看得出来。
        check(
            "/doc 回 role（头部据此标「仅作参考」）",
            "role" in (dv.get("doc") or {}),
            str(sorted((dv.get("doc") or {}).keys())[:6]),
        )
        # 阅读视图是另一个请求，配对（解读↔原文）也得带回来 —— 只靠清单接口
        # 带的话，打开文件那一刻按钮就没了。
        check("/doc 回 source_url（配对靠它认人）", "source_url" in (dv.get("doc") or {}),
              str(sorted((dv.get("doc") or {}).keys())[:8]))
    else:
        print("  SKIP  服务里没有上传文档，/doc 接口跳过")
    # 这条走的是真实链路（向量可用时那一路）：编号贴进来必须能搜到那一条。
    # 阈值先跑的话，一串编号的余弦只有 0.2 上下，会被整条挡掉。
    by_id = get("/api/knowledge?q=DB2026-0027")
    check(
        "按台账编号能搜到那一条",
        any(h.get("id") == "DB2026-0027" for h in (by_id.get("hits") or [])),
        str(by_id.get("total")),
    )

    # 上传文档的字面召回：片段长 800 字，一个短词落在里面会被稀释到 0.3~0.5，
    # 只看向量阈值就会「文件里原样写着也搜不到」（实测「双随机」0.296）。这里
    # 造一篇自己可控的长文，把关键词埋在大量无关内容中间，钉住「字面命中不看分」。
    for b in rag_mod.list_bases():
        if b["name"] == "冒烟临时库":
            rag_mod.delete_base(b["id"])
    tbase = rag_mod.create_base("冒烟临时库", "仅测试用，跑完就删")
    try:
        body = (
            "# 临时文件\n\n"
            + "以下内容与关键词无关，只用来把片段撑长。" * 30
            + "\n\n本单位对甲醇罐区实行双人双锁，每月核对一次台账。\n\n"
            + "以上内容同样无关，继续占位。" * 30
        )
        tdoc = rag_mod.upload_document(
            tbase["id"], "临时文件.md", body.encode("utf-8"), content_type="text/markdown"
        )
        literal = rag_mod.search([tbase["id"]], "双人双锁", k=4, char_budget=99999)
        check(
            "上传文档按字面能召回（不看向量阈值）",
            any(h["doc_id"] == tdoc["id"] and "双人双锁" in h["text"] for h in literal),
            f"分数 {[round(h['score'], 3) for h in literal]}",
        )
        # 反方向：这一路放宽后不能变成「什么都放行」
        miss = rag_mod.search([tbase["id"]], "火星基地建设进度", k=4, char_budget=99999)
        check("放宽字面召回后不相关内容仍不返回", not miss, str(len(miss)))
    finally:
        rag_mod.delete_base(tbase["id"])

    # 下面这条断言依赖「库里至少有一条会议记录」。但 data/ 不入库，CI 和新人
    # clone 下来都是空的 —— 以前它靠本机残留的演示数据才通过，一旦换到干净环境
    # 就红。测试要什么数据就自己造，测完自己清，别指望种子。
    fixture_mid = ""
    try:
        with urllib.request.urlopen(
            urllib.request.Request(
                base + "/api/meetings",
                data=json.dumps(
                    {
                        "title": "冒烟测试临时会议",
                        "text": "会议决定：建一条临时议题用于验证知识库分支，测试结束即删除。",
                        "held_at": "2026-11-02",
                    }
                ).encode("utf-8"),
                headers={**AUTH, "Content-Type": "application/json"},
                method="POST",
            ),
            timeout=30,
        ) as r:
            fixture_mid = ((json.loads(r.read().decode("utf-8")).get("meeting") or {}).get("id")) or ""
    except (urllib.error.URLError, OSError):
        fixture_mid = ""

    # 问数接口：事项类问题由知识库接住，且不掺数值。
    #
    # 问句点名夹具会议（「冒烟测试临时会议定了什么」）而不是「上次开会定了什么」：
    # 后者对任意会议记录的余弦都在 0.44~0.54 之间，能不能过召回线取决于本地还剩
    # 哪些真实会议数据——本机有「市政府第14次常务会议」时能过，干净环境就红。
    # 点名版实测向量 0.82 / 字面 0.88，两种检索模式都稳过，断言才不赌阈值。
    # 顺带它是唯一会在命中时走完整响应序列化的用例，`score` 是 numpy.float32
    # 时这里会 500（json 编码不了），所以这条同时守着那个类型。
    req = urllib.request.Request(
        base + "/api/ask",
        data=json.dumps({"question": "冒烟测试临时会议定了什么"}).encode("utf-8"),
        headers={**AUTH, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        kask = json.loads(r.read().decode("utf-8"))
    if fixture_mid:
        check("POST /api/ask 事项问题走知识库", kask.get("intent") == "knowledge", str(kask.get("intent")))
        check("知识库命中后响应可 JSON 序列化", bool(kask.get("knowledge")), str(kask.get("knowledge"))[:80])
    else:
        print("  SKIP  问数走知识库用例需要先建夹具会议（未设 OCGOV_PASSWORD？）")
    check("知识库答案不带数值", not (kask.get("facts") or []), str(kask.get("facts"))[:60])
    # 这一问会在真实 data/chats.json 里建一个会话。以前没删，跑 N 次测试就攒下 N 条
    # 同名会话（「上次开会定了什么」）—— 脏数据是测试自己造的，测试就该自己清掉。
    ktid = kask.get("thread_id")
    if ktid:
        try:
            with urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/threads/{ktid}", headers={**AUTH}, method="DELETE"), timeout=10
            ) as r:
                r.read()
            left = [t for t in (get("/api/threads").get("items") or []) if t.get("id") == ktid]
            check("问数测试自清会话", not left, f"仍在：{ktid}")
        except urllib.error.HTTPError as e:
            check("问数测试自清会话", False, f"code={e.code}")

    # 清掉为这条断言造的临时会议：会议有删除接口，能干净收场
    if fixture_mid:
        try:
            with urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/meetings/{fixture_mid}", headers={**AUTH}, method="DELETE"), timeout=10
            ) as r:
                r.read()
            still = [m for m in (get("/api/meetings").get("items") or []) if m.get("id") == fixture_mid]
            check("问数测试自清临时会议", not still, f"仍在：{fixture_mid}")
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
            check("问数测试自清临时会议", False, f"{e}")

    # ---- 督办台账 ----
    # 这里只测「读」和「被拒绝的写」：真正的流转会往真实台账里追加事件，而事项
    # 没有删除接口，跑一次测试就留一条脏数据。正常写入路径在 [8] 用临时目录测。
    book = get("/api/oversight")
    check("/api/oversight 返回列表", isinstance(book.get("items"), list) and bool(book["items"]), str(list(book.keys())))
    buckets = (book.get("scan") or {}).get("buckets") or {}
    check(
        "/api/oversight 带风险分桶",
        set(buckets) == {"逾期", "今日到期", "临期", "签收超时", "停滞"},
        str(list(buckets)),
    )
    check(
        "/api/oversight 带状态机选项",
        book.get("statuses") == ["待签收", "办理中", "待审核", "已办结"],
        str(book.get("statuses")),
    )

    first_id = book["items"][0]["id"]
    one = get(f"/api/oversight/{first_id}")
    check("/api/oversight/<id> 带事件流", isinstance((one.get("item") or {}).get("events"), list), "")
    check("/api/oversight/<id> 带可执行操作", isinstance((one.get("item") or {}).get("allowed_actions"), list), "")

    try:
        get("/api/oversight/DB9999-9999")
        check("不存在的事项返回 404", False, "居然返回 200")
    except urllib.error.HTTPError as e:
        check("不存在的事项返回 404", e.code == 404, f"code={e.code}")

    # 读收窄：同一条接口，身份不同看到的台账不同。list_items/detail 都按
    # 「责任单位（主办 ∪ 协办）」过滤，这里把口径钉在接口层。
    #
    # 这一条守的是「住建身份登录后仍看见全市 6 条」那个 bug —— 服务端的收窄
    # 一直是对的，坏在详情读口对 404 做了一次「退回匿名再读」的兜底，加上三个
    # 列表读口根本没把 session 带上。前端不再有那条兜底，这里钉住服务端口径，
    # 免得下次又把「匿名=演示全量」当默认行为改回去。
    if sid:

        def login_as(pid: str) -> dict:
            try:
                req = urllib.request.Request(
                    base + "/api/auth/login",
                    data=json.dumps({"person": pid, "password": pw}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    s = ((json.loads(r.read().decode("utf-8")).get("session") or {}).get("sid")) or ""
            except (urllib.error.HTTPError, urllib.error.URLError, OSError):
                s = ""
            return {"Authorization": f"Bearer {s}"} if s else {}

        def get_as(path: str, hdrs: dict):
            with urllib.request.urlopen(
                urllib.request.Request(base + path, headers=hdrs), timeout=10
            ) as r:
                return json.loads(r.read().decode("utf-8"))

        zj = login_as("u-zhujian")
        if not zj:
            print("  SKIP  收窄用例需要能登录 u-zhujian")
        else:
            mine = get_as("/api/oversight", zj)
            m_items = mine.get("items") or []
            ids = [i["id"] for i in m_items]
            check(
                "住建账号只看本单位台账",
                bool(m_items)
                and all(
                    i.get("assignee") == "市住建局" or "市住建局" in (i.get("co_assignees") or [])
                    for i in m_items
                ),
                str(ids),
            )
            check(
                "住建账号看到的条数少于全市",
                len(m_items) < len(book.get("items") or []),
                f"{len(m_items)} vs {len(book.get('items') or [])}",
            )
            outside = [
                i["id"]
                for i in (book.get("items") or [])
                if i.get("assignee") != "市住建局" and "市住建局" not in (i.get("co_assignees") or [])
            ]
            if outside:
                try:
                    get_as(f"/api/oversight/{outside[0]}", zj)
                    check("他单位事项详情对住建 404", False, f"{outside[0]} 居然返回 200")
                except urllib.error.HTTPError as e:
                    check("他单位事项详情对住建 404", e.code == 404, f"code={e.code}")

            # 协办不能签收（用户口径）。住建在这类事项上只是协办：详情不该画出
            # 「签收」按钮，绕过界面硬发一次也必须 403 —— 按钮和接口两处都要守，
            # 只收一处就会出现「按钮没了但 curl 还能签」。
            co_id = next(
                (
                    i["id"]
                    for i in m_items
                    if i.get("assignee") != "市住建局"
                    and "市住建局" in (i.get("co_assignees") or [])
                ),
                "",
            )
            if not co_id:
                print("  SKIP  住建名下没有协办事项，跳过协办签收用例")
            else:
                one = get_as(f"/api/oversight/{co_id}", zj).get("item") or {}
                acts = one.get("allowed_actions") or []
                check("协办事项详情不画签收", "签收" not in acts, f"{co_id} {acts}")
                req = urllib.request.Request(
                    base + f"/api/oversight/{co_id}/action",
                    data=json.dumps({"action": "签收"}).encode("utf-8"),
                    headers={**zj, "Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        code, raw = r.status, r.read().decode("utf-8")
                except urllib.error.HTTPError as e:
                    code, raw = e.code, e.read().decode("utf-8")
                check("协办签收被接口拒绝", code == 403, f"{code} {raw[:80]}")

    def post(path: str, payload: dict, auth: bool = False, person: str | None = None):
        # auth=True 用市长 session；person= 换成那个身份的 session（个人关注等）。
        hdrs = {"Content-Type": "application/json"}
        if person:
            hdrs.update(auth_headers(person))
        elif auth:
            hdrs.update(AUTH)
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    # 闸门本身：不带 session 的写一律拒绝。这条不看有没有配口令，永远该成立。
    code, d = post("/api/oversight/urge", {"ids": []})
    check("未登录写督办被拒", code in (401, 403), f"{code} {str(d)[:70]}")

    # ---- 写接口总闸门 ----
    # 1) 表外一律拒绝：这是「默认拒绝」机制本身，比逐个接口补 _require 可靠 ——
    #    以后新加写接口忘了登记，得到的是被拒，而不是裸奔。
    code, d = post("/api/definitely-not-a-write-endpoint", {}, auth=True)
    check("未登记的写接口一律 403",
          code == 403 and d.get("code") == "write_unregistered", f"{code} {str(d)[:70]}")

    # 2) 配置类口子以前是裸的：匿名就能改模型（含 api_key）、改专家名单、切插件。
    #    这里用的载荷都「本来就该 400/404」——万一闸门被摘掉，测试报的是状态码
    #    不符，而不是真的往真实配置里塞一条假 provider / 清空专家名单。
    for path, payload in (
        ("/api/active-model", {"ref": ""}),                              # 本该 400
        ("/api/plugins/toggle", {"id": "not-installed-xyz", "enabled": True}),  # 本该 404
        ("/api/rag/bases", {"name": ""}),                                # 本该 400
        ("/api/experts", {"experts": "not-a-list"}),                     # 本该 400
    ):
        code, d = post(path, payload)
        check(f"匿名写 {path} 被拒（未登录先过总闸）",
              code == 401 and d.get("need_login") is True, f"{code} {str(d)[:60]}")

    if sid:
        # 3) 同一条路径，市领导过闸门（停在 handler 的入参校验上，不写盘）。
        code, d = post("/api/active-model", {"ref": ""}, auth=True)
        check("市领导过得了配置类闸门",
              code == 400 and d.get("error") == "ref_required", f"{code} {str(d)[:60]}")

        # 4) 登录了但不够级：必须是 403 + 说明原因，而不是「未登录」——
        #    两者都 403，区别全在文案，前端据此决定弹登录框还是弹提示。
        bsid = ""
        try:
            breq = urllib.request.Request(
                base + "/api/auth/login",
                data=json.dumps({"person": "bureau", "password": pw}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(breq, timeout=10) as r:
                bsid = ((json.loads(r.read().decode("utf-8")).get("session") or {}).get("sid")) or ""
        except urllib.error.HTTPError:
            bsid = ""
        if not bsid:
            print("  SKIP  越权用例需要能登录 bureau 身份")
        else:
            try:
                req = urllib.request.Request(
                    base + "/api/active-model",
                    data=json.dumps({"ref": ""}).encode("utf-8"),
                    headers={"Authorization": f"Bearer {bsid}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    code, d = r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                code, d = e.code, json.loads(e.read().decode("utf-8"))
            check("bureau 改配置被拒且说的是越权",
                  code == 403 and "市领导" in (d.get("error") or ""), f"{code} {str(d)[:60]}")
    else:
        print("  SKIP  配置类闸门的登录态用例需要 OCGOV_PASSWORD")

    if sid:
        code, d = post(f"/api/oversight/{first_id}/action", {}, auth=True)
        check("缺 action 返回 400", code == 400 and d.get("error") == "action_required", f"{code} {str(d)[:70]}")

        code, d = post("/api/oversight/nope-9999/action", {"action": "签收"}, auth=True)
        check("不存在的事项流转返回 404", code == 404, f"{code} {str(d)[:70]}")

        finished = [i for i in book["items"] if i["status"] == "已办结"]
        if finished:
            code, d = post(f"/api/oversight/{finished[0]['id']}/action", {"action": "催办"}, auth=True)
            check("已办结催办返回 409", code == 409 and d.get("ok") is False, f"{code} {str(d)[:70]}")

        code, d = post("/api/oversight/urge", {"ids": []}, auth=True)
        check("空催办列表返回 400", code == 400, f"{code} {str(d)[:70]}")

        # 批量催办要把「主送几家、抄送几家」报出来：不报的话，发起的人
        # 以为自己群发了一遍，其实催的只是主办单位。
        code, d = post("/api/oversight/urge", {"ids": ["nope-9999"]}, auth=True)
        check(
            "批量催办报主送/抄送单位数",
            code == 200 and d.get("primary_units") == 0 and d.get("cc_units") == 0,
            f"{code} {str(d)[:70]}",
        )

        # ---- 给历史事件补挂原件 ----
        # 这是唯一会改动「已经发生过的记录」的接口：匿名必须挡在门外，
        # 补完不改状态，但要留一条「补录佐证」痕迹。
        code, d = post(
            "/api/oversight/DB2026-0018/backfill",
            {
                "index": 0,
                "note": "开工项目清单.xlsx",
                "file": {"name": "开工项目清单.xlsx", "data": base64.b64encode(b"%PDF-1.4 x").decode()},
            },
        )
        check("匿名不能补挂历史凭证", code in (401, 403), f"{code} {str(d)[:60]}")

        # 详情接口未登录直接 401：连事项都读不到，更谈不上补挂按钮。
        anon = get("/api/oversight/DB2026-0018", anon=True, expect_error=True)
        check("未登录读不到事项详情", anon.get("_status") == 401, str(anon)[:60])

        def get_auth(path: str):
            with urllib.request.urlopen(
                urllib.request.Request(base + path, headers=AUTH), timeout=10
            ) as r:
                return json.loads(r.read().decode("utf-8"))

        one = get_auth("/api/oversight/DB2026-0018").get("item") or {}
        cap = one.get("backfill") or {}
        check("登录后详情给补挂能力", cap.get("allowed") is True, str(cap)[:70])

        # 动作回包也要带 backfill：前端拿到 item 就地重绘，不会再读一次详情。
        # 少了这个字段，「确认办结」完的那一屏上「补原件」按钮会凭空消失 ——
        # 而那正是最该补历史凭证的时刻（已办结只留市级能补）。
        mid = next((i["id"] for i in book["items"] if i["status"] == "办理中"), "")
        if not mid:
            print("  SKIP  没有办理中的事项，跳过动作回包用例")
        else:
            code, d = post(f"/api/oversight/{mid}/action", {"action": "催办"}, auth=True)
            bf_act = (d.get("item") or {}).get("backfill")
            bf_get = (get_auth(f"/api/oversight/{mid}").get("item") or {}).get("backfill")
            check(
                "动作回包与详情给同一份补挂能力",
                code == 200 and isinstance(bf_act, dict) and bf_act == bf_get,
                f"{code} act={bf_act} get={bf_get}",
            )
        idx = next(
            (
                i
                for i, e in enumerate(one.get("events") or [])
                if any(x.get("note_only") for x in e.get("evidence") or [])
            ),
            -1,
        )
        if idx < 0:
            print("  SKIP  种子事项已无「仅备注」条目（上一轮补挂过了）")
        else:
            note = next(x["name"] for x in one["events"][idx]["evidence"] if x.get("note_only"))
            code, d = post(
                "/api/oversight/DB2026-0018/backfill",
                {"index": idx, "note": note, "file": {"name": note, "data": base64.b64encode(b"%PDF-1.4 ok").decode()}},
                auth=True,
            )
            check("登录后能补挂历史凭证", code == 200 and d.get("ok") is True, f"{code} {str(d)[:80]}")
            check(
                "补挂后状态不变",
                (d.get("item") or {}).get("status") == "已办结",
                str((d.get("item") or {}).get("status")),
            )
            check(
                "补挂痕迹写进事件流",
                (d.get("item") or {}).get("events", [{}])[-1].get("type") == "补录佐证",
                str(((d.get("item") or {}).get("events") or [{}])[-1].get("type")),
            )
            code, d = post(
                "/api/oversight/DB2026-0018/backfill",
                {"index": idx, "note": note, "file": {"name": note, "data": base64.b64encode(b"%PDF-1.4 again").decode()}},
                auth=True,
            )
            check("同一条备注不能补第二次", code == 409, f"{code} {str(d)[:70]}")

        # ---- 佐证原件：上传 → 下载 → 删除 ----
        # 这条链路以前不存在：佐证只是一个手打的文件名，没有任何文件落地。
        live = [i for i in book["items"] if i["status"] in ("待签收", "办理中")]
        if live:
            tid = live[0]["id"]
            blob = b"%PDF-1.4 smoke-evidence"
            payload = {"files": [{"name": "烟测佐证.pdf", "data": base64.b64encode(blob).decode()}]}

            code, d = post(f"/api/oversight/{tid}/evidence", payload)
            check("匿名上传佐证被拒", code in (401, 403), f"{code} {str(d)[:60]}")

            code, d = post(f"/api/oversight/{tid}/evidence", payload, auth=True)
            eid = (((d.get("items") or [{}])[0]) or {}).get("id") or ""
            check("佐证原件能上传", code == 200 and bool(eid), f"{code} {str(d)[:70]}")
            check(
                "上传后回到待提交清单",
                any(f["id"] == eid and not f["used"] for f in (d.get("evidence_files") or [])),
                str(d.get("evidence_files"))[:80],
            )

            if eid:
                # 原件必须登录才能取。台账摘要匿名可读是演示需要，但扫描件、
                # 现场照片、回执上常带经办人姓名和电话 —— 不是一个敏感度。
                # 另外「id 猜不到」这层保护等于零：id 就写在事件 JSON 里。
                try:
                    urllib.request.urlopen(f"{base}/api/oversight/{tid}/evidence/{eid}", timeout=10)
                    anon_code = 200
                except urllib.error.HTTPError as e:
                    anon_code = e.code
                check("匿名下载佐证被拒", anon_code == 401, f"匿名下载返回 {anon_code}")

                dreq = urllib.request.Request(f"{base}/api/oversight/{tid}/evidence/{eid}", headers=AUTH)
                with urllib.request.urlopen(dreq, timeout=10) as r:
                    got = r.read()
                    disp = str(r.headers.get("Content-Disposition") or "")
                    nosniff = str(r.headers.get("X-Content-Type-Options") or "")
                check("下载拿到的是原字节", got == blob, f"{len(got)} bytes")
                check("下载标成附件", "attachment" in disp.lower(), disp[:70])
                check("下载带 nosniff", nosniff.lower() == "nosniff", nosniff)

                # 换一条不相干的事项取同一份文件：不能靠改 URL 跨事项读别人的材料
                other = next((i["id"] for i in book["items"] if i["id"] != tid), "")
                try:
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/oversight/{other}/evidence/{eid}", headers=AUTH),
                        timeout=10,
                    )
                    crossed = False
                except urllib.error.HTTPError as e:
                    crossed = e.code == 404
                check("佐证不能跨事项读取", crossed, "换事项编号居然也能下到")

            code, d = post(
                f"/api/oversight/{tid}/evidence",
                {"files": [{"name": "x.exe", "data": base64.b64encode(b"MZ").decode()}]},
                auth=True,
            )
            check("接口层拒收可执行文件", code == 409 and d.get("ok") is False, f"{code} {str(d)[:70]}")

            # 登录了但不是这条事项的责任单位：403 + 说清原因，而不是「未登录」
            # （bureau 身份 = 市生态环境局，所以要挑一件不归它管的事项）
            if bsid:
                not_mine = next(
                    (i["id"] for i in book["items"]
                     if i["assignee"] != "市生态环境局" and "市生态环境局" not in (i.get("co_assignees") or [])),
                    tid,
                )
                breq2 = urllib.request.Request(
                    f"{base}/api/oversight/{not_mine}/evidence",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {bsid}", "Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(breq2, timeout=10) as r:
                        code, d = r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    code, d = e.code, json.loads(e.read().decode("utf-8") or "{}")
                check(
                    "不能替非分管单位上传佐证",
                    code == 403 and "佐证" in (d.get("error") or ""),
                    f"{code} {str(d)[:70]}",
                )

            if eid:
                dreq = urllib.request.Request(
                    f"{base}/api/oversight/{tid}/evidence/{eid}", headers={**AUTH}, method="DELETE"
                )
                with urllib.request.urlopen(dreq, timeout=10) as r:
                    dd = json.loads(r.read().decode("utf-8"))
                check("未报送的佐证能删除", dd.get("ok") is True, str(dd)[:70])
                # 删除后再取：登录用户拿到的是 404（文件确实不在了），
                # 而不是被 401 挡住 —— 两件事要分得开
                try:
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/oversight/{tid}/evidence/{eid}", headers=AUTH),
                        timeout=10,
                    )
                    gone = False
                except urllib.error.HTTPError as e:
                    gone = e.code == 404
                check("删掉后下载 404", gone, "")
    else:
        print("  SKIP  督办流转/催办用例需要登录（未设 OCGOV_PASSWORD）")

    # 关注列表走 HTTP 写一遍。这一步打的是**服务端的真实数据**，所以还原必须
    # 精确到"和测试前完全一样"：原来没有自定义覆盖的话，写回一份等于默认值的
    # 列表会留下一个覆盖，把以后对默认表的调整盖掉。此时改用 codes=null 删掉覆盖。
    wsb = get("/api/workspace", person="bureau")
    orig = [c["code"] for c in wsb["watch"]]
    import people  # 默认表在 core/people，用来判断"测试前有没有自定义覆盖"

    code, d = post("/api/workspace/watch", {"codes": orig[:2]}, person="bureau")
    check("POST 关注列表", code == 200 and d.get("count") == min(2, len(orig)), f"{code} {str(d)[:70]}")
    now = [c["code"] for c in get("/api/workspace", person="bureau")["watch"]]
    check("写入后按人取到新列表", now == orig[:2], f"{now} vs {orig[:2]}")

    code, d = post("/api/workspace/watch", {"codes": ["NO_SUCH_METRIC"]}, person="bureau")
    check("未注册指标写入返回 400", code == 400 and "没有注册" in (d.get("error") or ""), f"{code} {str(d)[:70]}")

    at_default = orig == list(people.DEFAULT_WATCH["bureau"])
    code, d = post("/api/workspace/watch", {"codes": None if at_default else orig}, person="bureau")
    back = [c["code"] for c in get("/api/workspace", person="bureau")["watch"]]
    check("还原关注列表", code == 200 and back == orig, f"{code} {back} vs {orig}")
    if at_default:
        # 取消覆盖后必须落回默认表，而不是留一份写死的默认值
        check("codes=null 回到默认表", back == list(people.DEFAULT_WATCH["bureau"]), str(back))
        check("codes=null 标记为 reset", d.get("reset") is True, str(d)[:70])

    # 出厂默认关注（每个身份"新看的人先看到哪几项"）。同样打真实数据，
    # 所以先记下原来那一份，跑完按原样还原 —— 包括"原来就没改过"这个状态。
    wd0 = get("/api/workspace/watch-defaults", person="bureau")
    check("出厂默认能读", wd0.get("ok") is True and "codes" in wd0, str(wd0)[:70])
    if wd0.get("customized"):
        print("  SKIP  出厂默认已被改过（不验「等于内置表」这一条）")
    else:
        check("出厂默认给内置表", wd0.get("codes") == wd0.get("builtin"),
              f"{wd0.get('codes')} vs {wd0.get('builtin')}")

    pick = (wd0.get("codes") or ["GDP_TOTAL"])[:2]
    code, d = post("/api/workspace/watch-defaults", {"person": "bureau", "codes": pick}, auth=True)
    check("改出厂默认", code == 200 and d.get("codes") == pick and d.get("customized") is True,
          f"{code} {str(d)[:70]}")
    # 「对新看的人生效」只能在 HTTP 上验：测试进程和被测服务用的是两个数据目录
    # （OCGOV_DATA 各一份），在本进程 import people 读的是另一个文件，断言必然对不上。
    # 挑一个没自己挑过关注的演示身份（vmayor），它读到的关注就等于出厂默认。
    eff = get("/api/workspace", person="vmayor")
    vd0 = eff["person"]["watch_default"]
    code_v, wd_v = post("/api/workspace/watch-defaults", {"person": "vmayor", "codes": pick}, auth=True)
    eff2 = get("/api/workspace", person="vmayor")
    if code_v == 200 and wd_v.get("ok") and eff["person"]["watch"] == vd0["codes"]:
        check("出厂默认对新看的人生效", eff2["person"]["watch"] == pick,
              f"{eff2['person']['watch']} vs {pick}")
    else:
        print("  SKIP  vmayor 已自己挑过关注（默认不覆盖个人选择）")
    # 还原 vmayor：原来配过就写回那一份，原来没配过就删掉覆盖
    if vd0.get("customized"):
        post("/api/workspace/watch-defaults", {"person": "vmayor", "codes": vd0["codes"]}, auth=True)
    else:
        post("/api/workspace/watch-defaults", {"person": "vmayor", "action": "reset"}, auth=True)

    code, d = post("/api/workspace/watch-defaults", {"person": "bureau", "codes": ["NO_SUCH_METRIC"]}, auth=True)
    check("出厂默认拒未注册指标", code == 400 and "没有注册" in (d.get("error") or ""), f"{code} {str(d)[:70]}")
    code, d = post("/api/workspace/watch-defaults", {"person": "bureau", "codes": []}, auth=True)
    check("出厂默认拒空表", code == 400 and "至少" in (d.get("error") or ""), f"{code} {str(d)[:70]}")

    code, d = post("/api/workspace/watch-defaults", {"person": "bureau", "action": "reset"}, auth=True)
    check("恢复内置默认", code == 200 and d.get("reset") is True and d.get("customized") is False,
          f"{code} {str(d)[:70]}")
    check("恢复后回到内置表", d.get("codes") == wd0.get("builtin"), f"{d.get('codes')} vs {wd0.get('builtin')}")

    if wd0.get("customized"):
        # 测试前本来就有覆盖：把那一份写回去，别把别人的配置变成"没配过"
        post("/api/workspace/watch-defaults", {"person": "bureau", "codes": wd0.get("codes") or []}, auth=True)


def test_oversight_flow() -> None:
    """督办写闭环：状态机守卫、必填约束、催办语义。

    刻意新建一条自己的事项来跑完整生命周期，不去动种子数据 —— 种子数据是被
    test_alerts 按"逾期/临期/停滞"验过风险判定的，改一条就会连带改变断言前提。
    """
    print("[10] 督办流转")

    r = ov.create_item(
        title="冒烟测试事项",
        assignee="市测试局",
        deadline=(ov.today() + timedelta(days=5)).isoformat(),
        standard="测试期内完成一次签收与办结",
        priority="一般",
    )
    check("新建督办事项", r.get("ok") is True, str(r))
    iid = r.get("item_id")
    if not iid:
        return

    check("新建后为待签收", (ov.detail(iid) or {}).get("status") == ov.PENDING, str((ov.detail(iid) or {}).get("status")))
    check("待签收可签收", "签收" in (ov.detail(iid) or {}).get("allowed_actions", []), "")

    r = ov.advance(iid, "签收", "市测试局")
    check("签收后进入办理中", bool(r.get("ok")) and r.get("to_status") == ov.WORKING, str(r)[:90])

    r = ov.advance(iid, "签收", "市测试局")
    check("重复签收被守卫拒绝", r.get("ok") is False and "不能执行" in str(r.get("error")), str(r)[:70])

    r = ov.advance(iid, "确认办结", "市政府办")
    check("跳过环节直接办结被拒", r.get("ok") is False, str(r)[:70])

    r = ov.advance(iid, "提交办结", "市测试局", text="已办完")
    check("无进展记录不能提交办结", r.get("ok") is False and "进展" in str(r.get("error")), str(r)[:70])

    # 这条进展故意带一个「手填的备注」：老台账里全是这种（只有名字、没有文件），
    # 下面「已办结后补凭证」的用例要的就是它。
    r = ov.advance(iid, "反馈进展", "市测试局", text="完成一半", percent=50, evidence=["现场记录.docx"])
    check("反馈进展保持办理中", bool(r.get("ok")) and r.get("to_status") == ov.WORKING, str(r)[:70])
    check("进展百分比可读回", (ov.detail(iid) or {}).get("progress") == 50, str((ov.detail(iid) or {}).get("progress")))

    r = ov.advance(iid, "提交办结", "市测试局", text="已完成")
    check("缺佐证不能提交办结", r.get("ok") is False and "佐证" in str(r.get("error")), str(r)[:70])

    # 手填文件名不算佐证。这条是「佐证材料」这一版改动的核心：以前打上
    # 「回执.pdf」就算附了佐证，可系统里没有这份文件，领导确认办结时点开是空的。
    r = ov.advance(iid, "提交办结", "市测试局", text="已完成", evidence=["回执.pdf"])
    check(
        "手填文件名不算佐证",
        r.get("ok") is False and "备注" in str(r.get("error")),
        str(r.get("error"))[:90],
    )

    import attach  # 佐证原件仓库，和 audit 一样按需导入，避免和测试主流程耦合

    ev1, err1 = attach.put(iid, "回执.pdf", b"%PDF-1.4 fake receipt", by="市测试局", at="2026-11-24 10:00")
    check("佐证原件能上传", bool(ev1) and str((ev1 or {}).get("id") or "").startswith("ev_"), str(ev1 or err1)[:80])
    again, _e = attach.put(iid, "回执副本.pdf", b"%PDF-1.4 fake receipt", by="市测试局")
    check(
        "同一份文件按内容去重",
        bool(again) and again.get("dedup") is True and again.get("id") == (ev1 or {}).get("id"),
        str(again)[:80],
    )
    bad, bad_err = attach.put(iid, "setup.exe", b"MZ", by="市测试局")
    check("可执行文件被拒收", bad is None and "不支持" in bad_err, str(bad_err)[:60])

    r = ov.advance(iid, "提交办结", "市测试局", text="已完成", evidence=[(ev1 or {}).get("id") or ""])
    check("提交办结进入待审核", bool(r.get("ok")) and r.get("to_status") == ov.REVIEW, str(r)[:70])
    # 最后一次报送可能停在 50%，但「提交办结」意味着余下的都走完了。
    # 这里若跟着进展走，台账会出现「已办结 · 进度 50%」，任务节点也永远算不出全部完成。
    check(
        "提交办结后进度按 100 算",
        (ov.detail(iid) or {}).get("progress") == 100,
        str((ov.detail(iid) or {}).get("progress")),
    )
    last = ((ov.detail(iid) or {}).get("events") or [{}])[-1]
    check(
        "事件里落的是原件引用",
        bool((last.get("evidence") or [{}])[0].get("id")) and last["evidence"][0]["name"] == "回执.pdf",
        str(last.get("evidence"))[:90],
    )
    check(
        "已报送的佐证不能删",
        ov.remove_evidence(iid, (ev1 or {}).get("id") or "").get("ok") is False,
        "",
    )
    check(
        "待审核不能再补佐证",
        ov.add_evidence(iid, "补充照片.jpg", b"\xff\xd8fake").get("ok") is False,
        "",
    )
    # 补挂历史凭证也一并挡住：审核的人看的正是已提交的那一份，
    # 中途往历史事件里塞一份原件，批的和看到的就不是一批材料了。
    check(
        "待审核不能补挂历史凭证",
        ov.backfill_evidence(iid, 0, "现场记录.docx", filename="现场记录.docx", content=b"%PDF-1.4 x").get("ok")
        is False,
        "",
    )

    r = ov.advance(iid, "退回", "市政府办", text="")
    check("退回必须写理由", r.get("ok") is False, str(r)[:70])

    r = ov.advance(iid, "退回", "市政府办", text="佐证只有回执，缺现场照片")
    check("退回回到办理中", bool(r.get("ok")) and r.get("to_status") == ov.WORKING, str(r)[:70])
    # 退回后进度重新跟着最后一次进展走（不再钉在 100），这里顺带验越界夹取。
    check(
        "退回后进度回到进展口径",
        (ov.detail(iid) or {}).get("progress") == 50,
        str((ov.detail(iid) or {}).get("progress")),
    )
    check("进度越界被夹到 0-100", ov.advance(iid, "反馈进展", "市测试局", text="超额", percent=300).get("ok") is True
          and (ov.detail(iid) or {}).get("progress") == 100, str((ov.detail(iid) or {}).get("progress")))

    # 退回后能补：新传一份，冲掉一份还没报送的（这条路径是「传错了重来」）
    ev2, _e2 = attach.put(iid, "现场照片.jpg", b"\xff\xd8\xff\xe0fake", by="市测试局", at="2026-11-24 11:00")
    ev3, _e3 = attach.put(iid, "传错的.png", b"\x89PNGfake", by="市测试局", at="2026-11-24 11:01")
    check("未报送的佐证可以删", ov.remove_evidence(iid, (ev3 or {}).get("id") or "").get("ok") is True, "")
    pending = [f["id"] for f in (ov.detail(iid) or {}).get("evidence_files") or [] if not f["used"]]
    check(
        "待提交清单只列没报送的",
        pending == [(ev2 or {}).get("id")],
        str(pending)[:80],
    )

    before = ov.get(iid).status
    r = ov.advance(iid, "催办", "市政府办")
    check("催办不改状态", bool(r.get("ok")) and ov.get(iid).status == before, str(r)[:70])
    check("催办计入次数", ov.get(iid).remind_count == 1, str(ov.get(iid).remind_count))
    check("催办不算进展", ov.get(iid).events[-1].type == "催办", ov.get(iid).events[-1].type)

    ov.advance(
        iid, "提交办结", "市测试局", text="已补齐",
        evidence=[(ev1 or {}).get("id") or "", (ev2 or {}).get("id") or ""],
    )
    r = ov.advance(iid, "确认办结", "市政府办")
    check("确认办结进入已办结", bool(r.get("ok")) and r.get("to_status") == ov.CLOSED, str(r)[:70])
    check("已办结没有可执行操作", ov.allowed_actions(ov.get(iid)) == [], str(ov.allowed_actions(ov.get(iid))))
    check("已办结不能再催办", ov.advance(iid, "催办", "市政府办").get("ok") is False, "")
    check("已办结风险等级为正常", ov.assess(ov.get(iid)).level == ov.RISK_NONE, ov.assess(ov.get(iid)).level)

    # ── 历史凭证补挂 ──
    # 老台账的佐证是手打的名字（「现场记录.docx」），系统里没有文件，点开是空的。
    # 补挂这件事要守住三条：只补备注不改结论、必须留痕、不刷新停滞计时。
    det = ov.detail(iid) or {}
    idx = next(
        (
            i
            for i, e in enumerate(det.get("events") or [])
            if any(x.get("note_only") and x["name"] == "现场记录.docx" for x in e.get("evidence") or [])
        ),
        -1,
    )
    check("事件里存在可补的备注", idx >= 0, str(idx))
    if idx >= 0:
        activity_before = ov.get(iid).last_activity
        r = ov.backfill_evidence(
            iid, idx, "现场记录.docx", filename="现场记录.docx", content=b"%PDF-1.4 site notes", actor="市长秘书"
        )
        check("已办结事项能补挂凭证", r.get("ok") is True, str(r)[:90])
        check("补挂不改状态", ov.get(iid).status == ov.CLOSED, ov.get(iid).status)
        check(
            "补挂不刷新停滞计时",
            ov.get(iid).last_activity == activity_before,
            f"{activity_before} -> {ov.get(iid).last_activity}",
        )
        check("补挂留下一条痕迹", ov.get(iid).events[-1].type == "补录佐证", ov.get(iid).events[-1].type)
        check(
            "痕迹里写明补的是哪条",
            "「进展」" in (ov.get(iid).events[-1].text or ""),
            (ov.get(iid).events[-1].text or "")[:70],
        )
        check(
            "同一条备注不能补两次",
            ov.backfill_evidence(iid, idx, "现场记录.docx", filename="x.pdf", content=b"y").get("ok") is False,
            "",
        )
        got = ((ov.detail(iid) or {}).get("events") or [{}])[idx]
        check(
            "补上的原件成了真引用",
            bool((got.get("evidence") or [{}])[0].get("id")) and not got["evidence"][0].get("note_only"),
            str(got.get("evidence"))[:90],
        )
        check(
            "补上的原件不能当成未报送删掉",
            ov.remove_evidence(iid, got["evidence"][0]["id"]).get("ok") is False,
            "",
        )
        check(
            "备注名对不上就拒绝",
            ov.backfill_evidence(iid, idx, "不存在.docx", filename="a.pdf", content=b"b").get("ok") is False,
            "",
        )

    # 派生量不能被外部写进来：没有哪个字段能直接把风险设成"逾期"
    check("风险是派生量不是字段", "risk" not in ov.Item.__dataclass_fields__, "")

    missing = ov.advance("DB9999-0001", "签收", "市政府办")
    check("不存在的事项返回失败而不是抛异常", missing.get("ok") is False and "没有编号" in str(missing.get("error")), "")

    bad = ov.create_item(title="越期事项", assignee="市测试局", deadline="2000-01-01", standard="x")
    check("新建事项时限不能早于今天", bad.get("ok") is False and "早于今天" in str(bad.get("error")), str(bad)[:70])


def test_directive() -> None:
    """指示：受令 → 拟办 → 分办 → 回执。

    这一层的三条硬约束必须都验到，否则「秘书团能向下派活」就只是多了几个按钮：
    1. 拟办不许编（单位只能来自单位目录、时限只能来自原文，摘不出来就留空）；
    2. 下发要么全成要么全不写（越权/缺项时台账里一条都不能多）；
    3. 执行情况是台账派生的，另存一份迟早会分叉。
    """
    print("[11] 指示与拟办")

    base = dr.today()

    # ── 拟办：规则路径不编单位 ──
    text = (
        "请市住建局牵头，11月15日前完成46个小区改造开工，开工率100%；"
        "市城管局负责新增泊位1200个，11月底前完成"
    )
    d = dr.draft(text, use_model=False)
    check("拟办拆成两条", d.get("ok") is True and len(d.get("tasks") or []) == 2, str(d)[:120])
    tasks = d.get("tasks") or []
    check("第一条落在市住建局", tasks and tasks[0]["assignee"] == "市住建局", str(tasks[:1]))
    check("第二条落在市城管局", len(tasks) > 1 and tasks[1]["assignee"] == "市城管局", str(tasks[1:2]))
    check(
        "时限按原文换算，不是编的",
        tasks and tasks[0]["deadline"] == date(base.year, 11, 15).isoformat(),
        str(tasks[:1]),
    )
    check(
        "验收标准从原文里摘",
        tasks and "开工率100%" in tasks[0]["standard"],
        str(tasks[:1]),
    )
    check("拟办不落库", dr.get("ZS2099-001") is None and not any(
        str(x.get("text")) == text for x in (dr._cfg().get("items") or [])
    ), "")

    vague = dr.draft("高度重视安全生产工作", use_model=False)
    check("纯套话原文也给出草稿（不替人编）", vague.get("ok") is True, str(vague)[:80])
    check(
        "没单位/没时限/没验收都会标出来",
        len([i for i in (vague.get("issues") or []) if "责任单位" in i or "时限" in i or "办结标准" in i]) >= 3,
        str(vague.get("issues"))[:120],
    )

    # ── 下发：逐条硬校验 ──
    def can_ok(units):
        return True, ""

    good = [
        dict(
            title="完成46个小区改造开工",
            assignee="市住建局",
            deadline=(base + timedelta(days=7)).isoformat(),
            standard="46个小区全部进场施工，开工率达到100%",
        )
    ]
    bad_unit = [dict(good[0], assignee="市规划局")]
    bad_dead = [dict(good[0], deadline=(base - timedelta(days=1)).isoformat())]
    bad_std = [dict(good[0], standard="加强监管")]

    check("单位不在册被拒", dr.issue("测试", bad_unit, person="mayor", can_fn=can_ok).get("ok") is False, "")
    check(
        "时限早于今天被拒",
        "早于今天" in str(dr.issue("测试", bad_dead, person="mayor", can_fn=can_ok).get("error")),
        "",
    )
    check(
        "空话验收标准被拒",
        dr.issue("测试", bad_std, person="mayor", can_fn=can_ok).get("ok") is False,
        "",
    )

    before_items = len(ov._ITEMS)
    denied = dr.issue("测试", good, person="bureau", can_fn=lambda u: (False, "只管市生态环境局"))
    check("越权下发被拒", denied.get("ok") is False and "不能交办" in str(denied.get("error")), str(denied)[:100])
    check("越权时台账一条都没多", len(ov._ITEMS) == before_items, f"{before_items} → {len(ov._ITEMS)}")

    res = dr.issue(
        "请市住建局 7 天内完成 46 个小区改造开工，开工率 100%",
        good,
        person="mayor",
        from_name="市长",
        can_fn=can_ok,
    )
    check("市领导下发成功", res.get("ok") is True and bool(res.get("id")), str(res)[:100])
    did = str(res.get("id"))
    check("令号按年自增", did.startswith(f"ZS{base.year}-"), did)
    item_id = (res.get("item_ids") or [""])[0]
    one = ov.detail(item_id) or {}
    check("台账里建出了事项", one.get("title") == "完成46个小区改造开工", str(one)[:80])
    check("事项来源挂到令号", one.get("source") == "领导指示" and did in str(one.get("source_ref")), str(one.get("source_ref")))
    check("事项责任单位落的是全称", one.get("assignee") == "市住建局", str(one.get("assignee")))

    dup = dr.issue(
        "请市住建局 7 天内完成 46 个小区改造开工，开工率 100%",
        good,
        person="mayor",
        can_fn=can_ok,
    )
    check("同一句话 30 分钟内不重复建单", dup.get("ok") is False and dup.get("duplicate") == did, str(dup)[:100])

    # ── 回执：全部从台账派生 ──
    s = dr.summary(did, {"person": "mayor", "is_citywide": True, "units": ()})
    check("详情能算出来", bool(s) and s.get("total") == 1 and s.get("closed") == 0, str(s)[:90])
    check("未签收计入 unsigned", s.get("unsigned") == 1, str(s.get("unsigned")))
    check("阶段由任务状态推出", s.get("phase") == "执行中", str(s.get("phase")))

    ov.advance(item_id, "签收", "市住建局")
    s2 = dr.summary(did, {"person": "mayor", "is_citywide": True, "units": ()})
    check("签收后台账与回报一致", s2.get("signed") == 1 and s2.get("unsigned") == 0, str(s2.get("signed")))

    # 可见性：局长看不见市长的口头交办；涉及本单位的看得见
    check(
        "非分管单位看不见这条令",
        dr.summary(did, {"person": "bureau", "is_citywide": False, "units": ("市生态环境局",)}) is None,
        "",
    )
    check(
        "涉及本单位则可见",
        dr.summary(did, {"person": "vmayor", "is_citywide": False, "units": ("市住建局",)}) is not None,
        "",
    )
    check("列表按身份收窄", dr.list_all({"person": "bureau", "is_citywide": False, "units": ("市生态环境局",)}) == [], "")

    seen = dr.scan({"person": "mayor", "is_citywide": True}, 30)
    check("扫描能捞到未办结的令", any(x["id"] == did for x in seen.get("directives") or []), str(seen)[:90])

    # 指示原文不可改：没有 update 接口，只有 issue 一条路
    check("没有改原文的入口", not hasattr(dr, "update_text"), "")

    # ── 模型一边说「没明确牵头」，一边把单位填上：那是它替领导定的，必须清空 ──
    # 这条不能靠提示词自觉。领导没点谁办、系统替他点了，交办错了是要出事的，
    # 所以清空这件事必须是一条能跑输的断言。
    stub = {
        "tasks": [{
            "title": "排查燃气和消防隐患",
            "assignee": "市应急管理局",
            "deadline": "2026-02-15",
            "standard": "隐患全部整改销号",
        }],
        "issues": ["未明确牵头单位，燃气与消防分属不同部门"],
        "assumptions": [],
        "model": "stub",
    }
    orig = dr._model_split
    dr._model_split = lambda *a, **k: dict(stub)  # noqa: ARG005
    try:
        guess = dr.draft("高度重视安全生产，春节前把燃气和消防隐患整改到位")
    finally:
        dr._model_split = orig
    check("模型猜的责任单位被清空", (guess.get("tasks") or [{}])[0].get("assignee") == "",
          str(guess.get("tasks"))[:120])
    check("清空这件事在卡上说了一次", sum("已清空" in x for x in guess.get("issues") or []) == 1,
          str(guess.get("issues")))
    check(
        "同一处缺项不重复提示",
        len([x for x in guess.get("issues") or [] if "责任单位" in x or "谁办" in x or "牵头" in x]) == 1,
        str(guess.get("issues")),
    )
    check("原文点过名的单位不误清", dr.draft(
        "请市住建局11月20日前完成46个小区改造开工，开工率100%", use_model=False
    )["tasks"][0]["assignee"] == "市住建局", "")

    # ── 个人交办：市长交给秘书，不进台账，进秘书的日程 ──
    # 单位任务和任务到人是两件事：前者要单位签收、进督办统计；后者是办公室内部
    # 的活。混进台账会把「市政府办未签收」这种假数永远挂在统计里。
    import schedule as sch

    ptext = "让秘书 11 月 28 日前把三季度经济运行分析材料整理好，放到我桌上。"
    pt = (dr.draft(ptext, use_model=False).get("tasks") or [{}])[0]
    check("拟办认得出个人", pt.get("assignee_person") == "secretary" and not pt.get("assignee"), str(pt))
    check("个人交办照样换算时限", pt.get("deadline") == date(base.year, 11, 28).isoformat(), str(pt.get("deadline")))
    check("「秘书团」不被当成人", dr.looks_like_order("让秘书团看看这个数") is False, "")
    check("给个人的活算交办句", dr.looks_like_order("让秘书把这个材料整理好") is True, "")

    before_p = len(ov._ITEMS)
    pres = dr.issue(
        "让秘书 11 月 28 日前把材料整理好",
        [dict(title="整理三季度经济运行分析材料", assignee="市长秘书",
              deadline=(base + timedelta(days=5)).isoformat(),
              standard="不少于5000字，附主要指标对比表")],
        person="mayor", from_name="市长", can_assign_fn=lambda: (True, ""),
    )
    check("个人交办下发成功", pres.get("ok") is True, str(pres)[:100])
    check("个人交办不进督办台账", len(ov._ITEMS) == before_p, f"{before_p} → {len(ov._ITEMS)}")
    check("个人交办没有台账编号", pres.get("item_ids") == [], str(pres.get("item_ids")))

    pdid = str(pres.get("id"))
    check("秘书查得到这条交办", any(x["directive_id"] == pdid for x in dr.assigned_to("secretary")), "")
    check("不派给市长自己", all(x["directive_id"] != pdid for x in dr.assigned_to("mayor")), "")

    aev = [e for g in sch.build("secretary", 14)["groups"] for e in g["items"] if e["kind"] == "assign"]
    check("交办排进秘书日程", any(e["title"] == "整理三季度经济运行分析材料" for e in aev), str([e["title"] for e in aev])[:100])
    check("日程写明是谁交办", any("市长" in e["sub"] for e in aev), str(aev[:1])[:100])
    check("条目指回那条令", any(str(e["ref"].get("id", "")).startswith(pdid) for e in aev), "")
    check("不排进市长自己的日程", not any(
        e["kind"] == "assign" for g in sch.build("mayor", 14)["groups"] for e in g["items"]), "")

    denied_p = dr.issue(
        "测试",
        [dict(title="拟个稿", assignee="秘书", deadline=(base + timedelta(days=3)).isoformat(),
              standard="不少于800字，含三条建议")],
        person="vmayor", can_assign_fn=lambda: (False, "给人直接交办需要市领导。"),
    )
    check("非市领导不能给人交办", denied_p.get("ok") is False and "市领导" in str(denied_p.get("error")), str(denied_p)[:100])
    check("被拒时不落一条", not any(x["title"] == "拟个稿" for x in dr.assigned_to("secretary")), "")
    check("被拒的活也进不了秘书日程", not any(
        e.get("title") == "拟个稿"
        for g in sch.build("secretary", 14)["groups"] for e in g["items"] if e["kind"] == "assign"), "")

    done = dr.complete_person_task(pdid, 1, by="secretary", done=True)
    check("本人能标已办", done.get("ok") is True and done.get("done") is True, str(done)[:90])
    check("办完的不再排进日程", not any(
        e.get("title") == "整理三季度经济运行分析材料"
        for g in sch.build("secretary", 14)["groups"] for e in g["items"] if e["kind"] == "assign"), "")
    ps = dr.summary(pdid, {"person": "secretary", "is_citywide": True, "units": ()})
    check("个人交办办完算办结", bool(ps) and ps.get("closed") == 1 and ps.get("phase") == "已办结", str(ps)[:90])

    # ── 对话里那句话和令之间必须是硬链接，不能拿原文比字符串 ──
    # 领导在对话里说话 → 系统出卡 → 人点下发才建令。那一刻模型已经收工了，
    # 「这句话派生了哪条令」只能靠 id 记下来：同一句话说两遍，原文一模一样，
    # 只有 message_id 能分清哪张卡对应哪条令。
    import chat
    th = chat.create("指示来源测试", owner="mayor")
    msg = chat.append(th["id"], "user", "请市住建局下周一到日期前完成小区改造开工，开工率100%")
    dl = date.fromordinal(base.toordinal() + 7).isoformat()
    issued = dr.issue(
        "请市住建局完成46个小区改造开工，开工率100%",
        [{"title": "完成46个小区改造开工", "assignee": "市住建局", "deadline": dl, "standard": "开工率100%"}],
        person="mayor",
        from_name="市长",
        origin={"thread_id": th["id"], "message_id": msg["id"]},
        can_fn=lambda u: (True, ""),
    )
    check("带来源下发成功", issued.get("ok") is True, str(issued)[:120])
    rec = dr.get(str(issued.get("id"))) or {}
    check("令记下了出生地", (rec.get("origin") or {}).get("message_id") == msg["id"], str(rec.get("origin")))
    check("回写消息 meta 成功", chat.set_message_meta(th["id"], msg["id"], {"directive_id": issued.get("id")}) is True, "")
    saved = chat.get(th["id"]) or {}
    mt = ((saved.get("messages") or [{}])[0].get("meta") or {})
    check("消息上能查到令号", mt.get("directive_id") == issued.get("id"), str(mt)[:90])
    check("回写不动别的键", mt.get("directive_id") is not None and set(mt) == {"directive_id"}, str(mt)[:90])
    chat.delete(th["id"])

    # ── 交办句不许被知识库用一段台账摘录顶掉 ──
    # 这不是文案问题。对话层这一轮要是没跑通（一次工具都没调），请求会回落到问数与
    # 知识库；知识库只做检索，分不清「让住建局去干」和「住建局那件事办到哪了」。
    # 于是领导说「让住建局 11 月 20 日前开工」，系统回「检索到 2 条记录」——
    # **形式上完全正常，内容全错**，看的人不会起疑。这类错只能靠行为断言钉住。
    orders = [
        "让住建局11月20日前完成46个小区改造开工，开工率100%",
        "请市城管局负责新增泊位1200个，11月底前完成",
        "市大数据局牵头，11月20日前完成三部门数据接入",
    ]
    for q in orders:
        check(f"认得出是交办句：{q[:12]}…", dr.looks_like_order(q) is True, q)
    # 反向更要紧：误判会把「办到哪了」当成一句新交办，责任单位多签一次字
    not_orders = [
        "交办给住建局的事办到哪了",
        "住建局民生实事落实情况",
        "环保局那件事进展如何",
        "9月工业增速多少",
        "让住建局把隐患整改情况报一下",
        "今天天气不错",
        "",
    ]
    for q in not_orders:
        check(f"问句不误判成交办：{q[:12] or '（空）'}", dr.looks_like_order(q) is False, q)

    import ask as ask_mod
    # 团模式（AI秘书团）：拦下来问「催办还是另立」—— 用户手上有交办权，只差选哪个。
    r = ask_mod.ask(
        "让住建局11月20日前完成46个小区改造开工，开工率100%", person_id="mayor", team=True
    )
    check("交办句不被答成台账摘录", "检索到" not in str(r.get("headline") or ""), str(r.get("headline"))[:90])
    check("团模式：交办句的答复是在问催办还是另立", "催办" in str(r.get("headline") or ""), str(r.get("headline"))[:90])
    check(
        "交办句只列已有事项、不假装出卡（团模式）",
        r.get("intent") == "directive" and not r.get("directive_draft"),
        f"intent={r.get('intent')}",
    )
    # 单参谋：拦下来，但说的是「这活不归我派，去秘书团」。
    # 仍然不能答成台账摘录 —— 那会让人以为活已经派下去了。
    r1 = ask_mod.ask(
        "让住建局11月20日前完成46个小区改造开工，开工率100%", person_id="mayor", team=False
    )
    check(
        "单参谋：交办句也不被答成台账摘录",
        "检索到" not in str(r1.get("headline") or ""),
        str(r1.get("headline"))[:90],
    )
    check(
        "单参谋：交办句指向 AI秘书团，不问催办还是另立",
        "AI秘书团" in str(r1.get("headline") or "")
        and "另立" not in str(r1.get("headline") or ""),
        str(r1.get("headline"))[:90],
    )
    check(
        "单参谋：交办句不出卡",
        r1.get("intent") == "directive" and not r1.get("directive_draft"),
        f"intent={r1.get('intent')}",
    )
    check(
        "两种模式的 trace 都记了守卫",
        any(x.get("tool") == "knowledge.order_guard" for x in (r.get("trace") or []))
        and any(x.get("tool") == "knowledge.order_guard" for x in (r1.get("trace") or [])),
        "",
    )
    # 反向：真问句必须还能走知识库，否则这一改就成了「所有事项问题都不答」
    r2 = ask_mod.ask("住建局那件事办到哪了", person_id="mayor")
    check("真问句仍走知识库", r2.get("intent") == "knowledge", f"intent={r2.get('intent')}")

    # 台账里没有相近事项的交办句（「让秘书把材料整理好」）：以前两处都落空，
    # 被答成「这个问题没有对应的指标」—— 领导听到的是「系统办不了这件事」。
    order_soft = "让秘书把三季度经济运行分析材料整理好，放到我桌上"
    r3 = ask_mod.ask(order_soft, person_id="mayor", team=False)
    check(
        "单参谋：非台账类交办句不再答成「没有对应的指标」",
        "AI秘书团" in str(r3.get("headline") or "")
        and "没有对应的指标" not in str(r3.get("headline") or ""),
        str(r3.get("headline"))[:90],
    )
    check(
        "单参谋：这类答复的意图是交办，不是拒答",
        r3.get("intent") == "directive" and r3.get("refused") is False,
        f"intent={r3.get('intent')} refused={r3.get('refused')}",
    )
    r4 = ask_mod.ask(order_soft, person_id="mayor", team=True)
    check(
        "团模式：没拟出卡时说清是对话层没跑通，而不是让人去换模式",
        "没生成拟办卡" in str(r4.get("headline") or ""),
        str(r4.get("headline"))[:90],
    )


def test_briefdoc() -> None:
    """材料助手：装配出来的每个数字都要能追回出处，模型只能写「下一步」。

    这里最要紧的一条是「材料里的指标值 == 问数接口的值」：材料是给外面看的，
    如果它和问数回答对不上，两份东西摆在一张桌上就没人能解释差在哪。
    """
    print("\n[12] 材料助手")
    import ask
    import briefdoc as doc
    import llmclient

    md_mod = doc.md
    today = ov.today()
    ov.create_item(title="材料测试·生态环境局事项", assignee="市生态环境局", deadline=(today + timedelta(days=5)).isoformat(), standard="有可核验结果")
    ov.create_item(title="材料测试·住建局事项", assignee="市住建局", deadline=(today + timedelta(days=2)).isoformat(), standard="有可核验结果")

    opt = doc.options("mayor")
    check(
        "配置项给出三种骨架",
        [p["id"] for p in opt["presets"]] == ["report", "minutes", "bulletin"],
        str([p["id"] for p in opt["presets"]]),
    )
    check(
        "配置项的期次都是已披露的",
        all(p["value"] in md_mod.available_periods(today) for p in opt["periods"]),
        str([p["value"] for p in opt["periods"]][:3]),
    )
    check("配置项带指标清单", bool(opt["metrics"]), "")
    check(
        "配置项带红头通报版头默认值（文号空）",
        bool(opt.get("bulletin", {}).get("issuer")) and bool(opt["bulletin"].get("addressee"))
        and opt["bulletin"].get("doc_no") == "",
        json.dumps(opt.get("bulletin"), ensure_ascii=False)[:90],
    )

    d = doc.compose("mayor", use_model=False)
    ids = [b["id"] for b in d["blocks"]]
    check("工作汇报默认四节", ids == ["metrics", "oversight", "meeting", "next"], str(ids))
    check("章节用中文序号", [b["no"] for b in d["blocks"]] == ["一", "二", "三", "四"], str([b["no"] for b in d["blocks"]]))

    mb = next(b for b in d["blocks"] if b["id"] == "metrics")
    mismatch = []
    for row in mb["rows"]:
        ref = query_metric(row["code"], d["meta"]["period"], 1, today)
        if row["value"] != ask.fmt_value(ref["value"], ref["unit"]):
            mismatch.append((row["code"], row["value"], ask.fmt_value(ref["value"], ref["unit"])))
    check("材料里的指标值与问数接口一致", not mismatch, str(mismatch[:2]))
    check("每个指标都写了数据来源", all(r["source"] for r in mb["rows"]), "")
    check("资料来源带部门和披露日", all(s["published_at"] and s["department"] for s in d["meta"]["sources"]), "")
    check("指标口径写在备注里", "口径" in (mb.get("note") or ""), str(mb.get("note"))[:40])

    def nums(text: str) -> set[str]:
        return set(re.findall(r"\d+(?:\.\d+)?", text or ""))

    allowed = nums(d["meta"]["period_label"]) | nums(d["meta"]["generated_at"])
    for b in d["blocks"]:
        allowed |= nums(json.dumps(b, ensure_ascii=False))
    stray = nums(d["markdown"]) - allowed
    check("Markdown 里的数字都能在结构里找到", not stray, str(sorted(stray))[:80])
    check("Markdown 带标题与资料来源", d["markdown"].startswith("# ") and "资料来源" in d["markdown"], "")
    check("演示数据要标明", "未接入真实数据源" in d["markdown"], "")

    d2 = doc.compose("mayor", codes=[], use_model=False)
    check("指标全不选就不出指标块", not any(b["id"] == "metrics" for b in d2["blocks"]), str([b["id"] for b in d2["blocks"]]))
    check("指标全不选会给提示", any("没有选择指标" in w for w in d2["warnings"]), str(d2["warnings"]))
    d3 = doc.compose("mayor", sections=[], use_model=False)
    check("章节全不选就不出块（不能回落成默认）", d3["blocks"] == [], str([b["id"] for b in d3["blocks"]]))

    pend = md_mod.pending_periods(today)
    if pend:
        d4 = doc.compose("mayor", period=pend[0], use_model=False)
        check("未披露期次退回最新一期", d4["meta"]["period"] == md_mod.latest_available(today), d4["meta"]["period"])
        check("退回时写明原因", any("披露日" in w for w in d4["warnings"]), str(d4["warnings"]))

    def total_of(pid: str) -> tuple[int, str]:
        r = doc.compose(pid, kind="bulletin", use_model=False)
        blk = next(x for x in r["blocks"] if x["id"] == "oversight")
        return int(blk["stats"][0]["value"].split()[0]), r["meta"]["scope_text"]

    m_total, m_scope = total_of("mayor")
    b_total, b_scope = total_of("bureau")
    check("局长看到的台账少于市长", b_total < m_total, f"{b_total} / {m_total}")
    check("分管口径写明含协办", "含协办" in b_scope, b_scope)
    check("全市口径不写含协办", "含协办" not in m_scope, m_scope)

    mt_ledger.create(
        title="材料测试会",
        text="一、议定：由市生态环境局负责，月底前完成整改。",
        held_at=f"{today} 09:00",
        attendees=["市生态环境局"],
    )
    latest_mt = mt_ledger.list_meetings()[0]
    d5 = doc.compose("mayor", kind="minutes", use_model=False)
    mb2 = next(b for b in d5["blocks"] if b["id"] == "meeting")
    check("会议材料指向最近一场会", mb2["meeting"]["id"] == latest_mt["id"], f"{mb2['meeting']['id']} vs {latest_mt['id']}")
    check("会议材料第一块就是会议", [b["id"] for b in d5["blocks"]][0] == "meeting", str([b["id"] for b in d5["blocks"]]))
    # 参会单位是市生态环境局，它发布的指标要被挑进来；挑不满 4 项才用本人关注补
    check("会议材料按参会单位挑指标", "AQI_GOOD_DAYS" in d5["meta"]["metric_codes"], str(d5["meta"]["metric_codes"]))

    # 数字闸：模型写的段落里出现材料外的数字就整段丢
    orig_chat, orig_avail = llmclient.chat_json, llmclient.available
    llmclient.available = lambda: True
    try:
        llmclient.chat_json = lambda *a, **k: {"data": {"next": "明年要把增速做到 12.3% 才算过关。"}}
        dm = doc.compose("mayor", use_model=True)
        nb = next(b for b in dm["blocks"] if b["id"] == "next")
        check("模型编的数字被整段丢弃", dm["model"]["source"] == "rule" and "12.3" not in nb["text"], dm["model"]["note"])

        llmclient.chat_json = lambda *a, **k: {"data": {"next": "字" * 300}}
        dl = doc.compose("mayor", use_model=True)
        check("模型写过长的段落被丢弃", dl["model"]["source"] == "rule", dl["model"]["note"])

        st = ov.stats()
        say = f"台账共 {st['total']} 项，先办逾期和临界的。"
        llmclient.chat_json = lambda *a, **k: {"data": {"next": say}}
        dok = doc.compose("mayor", use_model=True)
        nok = next(b for b in dok["blocks"] if b["id"] == "next")
        check("模型复述材料里的数字可以通过", dok["model"]["source"] == "model" and nok["text"] == say, dok["model"]["note"])
        check("模型写过之后注释跟着换", "模型" in (nok.get("note") or ""), str(nok.get("note"))[:40])
    finally:
        llmclient.chat_json, llmclient.available = orig_chat, orig_avail

    body = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("材料弹窗在页面上", 'id="docModal"' in body and "function openDocModal" in body, "")
    check("顶栏按钮已接上分发", 'tool.dataset.tool === "doc"' in body, "")
    # 红头通报这次改的是「谁出事实」：从前端本地模板换成服务端装配，
    # 顺手撤掉了自动流水号。这两条钉住那次切换，防止有人再把模板搬回来。
    check(
        "红头通报不再本地套模板（无自动流水号）",
        "DC.govNo" not in body and "DC.gov =" not in body and 'dcPost({ kind: "bulletin"' in body,
        "",
    )
    check(
        "红头通报的版头四件还在表单里",
        all(k in body for k in ("#govIssuer", "#govNo", "#govTo", "#govDate")),
        "",
    )
    m = re.search(r"\.doc-paper\{([^}]*)\}", body)
    paper_css = m.group(1) if m else ""
    check("纸张底色写死白纸、不跟随主题", "#fff" in paper_css and "var(--" not in paper_css, paper_css[:60])
    check("打印样式只保留纸张", "@media print" in body and "visibility:hidden" in body, "")

    # ---- docx 出口：换格式不换事实 ----
    # 导出不是「另存一份」，它必须和 Markdown 是同一批数字。所以这里不比文件大小，
    # 而是把生成的 docx 再解析回来，拿两边的数字集合对差集。
    import docparse

    raw = doc.to_docx(d["meta"], d["blocks"])
    check("能生成 docx（zip 头）", raw[:2] == b"PK", str(raw[:4]))
    back = docparse.parse_book(raw, "brief.docx")
    check("生成的 docx 能被读回来", back.get("ok") is True, str(back.get("error"))[:60])
    dtext = back.get("text") or ""
    check("docx 里有标题", d["meta"]["title"] in dtext, dtext[:40])
    check("docx 里每个章节都在", all(b["title"] in dtext for b in d["blocks"]), "")
    same = nums(dtext) == nums(d["markdown"])
    check("docx 与 Markdown 数字同源", same, str(sorted(nums(dtext) ^ nums(d["markdown"]))[:5]))
    check("docx 没漏资料来源", all(s["department"] in dtext for s in d["meta"]["sources"]), "")

    # ---- 红头通报：正文取台账，文号留空不代编 ----
    # 以前这里是「用户填四要素、前端本地套红、文号自动流水」，事实全靠手打；
    # 现在版头仍由人填，正文换成台账装配，所以要钉住三件事：
    # 不依赖指标期次、不自编文号、不写套话，且 Word 和纸面是同一份。
    dgx = doc.compose("mayor", kind="bulletin", use_model=False)
    gmeta, gblocks = dgx["meta"], dgx["blocks"]
    check(
        "红头通报不依赖指标期次",
        gmeta.get("period") == "" and str(gmeta.get("period_label")).startswith("截至"),
        f"{gmeta.get('period')!r} / {gmeta.get('period_label')}",
    )
    check(
        "红头通报带版头默认值",
        bool(gmeta.get("paper", {}).get("issuer")) and bool(gmeta["paper"].get("addressee")),
        json.dumps(gmeta.get("paper"), ensure_ascii=False)[:80],
    )
    check("红头通报文号默认留空", gmeta["paper"].get("doc_no") == "", str(gmeta["paper"].get("doc_no")))
    check(
        "文号留空要提示去登记簿取号",
        any("文号" in w and "登记簿" in w for w in dgx["warnings"]),
        str(dgx["warnings"])[:80],
    )
    check(
        "通报章节是台账 + 工作要求",
        [b["id"] for b in gblocks] == ["oversight", "next"] and gblocks[-1]["title"] == "工作要求",
        str([(b["id"], b["title"]) for b in gblocks]),
    )
    check(
        "通报里没有套话、也没有自动流水号",
        "高度重视" not in dgx["markdown"] and "挂图作战" not in dgx["markdown"]
        and not re.search(r"〔\d{4}〕\d+\s*号", dgx["markdown"]),
        "",
    )
    check(
        "通报不标 AIGC（没有模型参与）",
        gmeta.get("aigc") is False and doc.dg.AIGC_TEXT not in dgx["markdown"],
        str(gmeta.get("aigc")),
    )

    gov = doc.to_docx(gmeta, gblocks)
    gtext = docparse.parse_book(gov, "gov.docx").get("text") or ""
    check("红头通报带主送机关", "各镇（区）人民政府" in gtext, gtext[:40])
    check(
        "红头通报的标题与章节都在 Word 里",
        gmeta["title"] in gtext and "重点工作推进情况" in gtext and "工作要求" in gtext,
        gtext[:60],
    )
    check("红头通报的文号占位在 Word 里", "〔2026〕" in gtext and "___号" in gtext, gtext[:60])
    check(
        "红头通报有落款与成文日期",
        gmeta["paper"]["issuer"] in gtext and gmeta["paper"]["date_text"] in gtext,
        gtext[-60:],
    )

    # 页边距是公文最容易写错的一处：37/35/28/26 毫米。1 毫米 = 56.6929 twips，
    # 所以左 28mm 落在 1587（1587.4 取整）——Word 界面上会显示成 79.4 磅，别照着改。
    import zipfile as _zip
    import io as _io
    from xml.etree import ElementTree as _ET

    zf = _zip.ZipFile(_io.BytesIO(raw))
    for name in zf.namelist():
        if name.endswith((".xml", ".rels")):
            _ET.fromstring(zf.read(name))  # 任何一份不合法都会抛
    sect = _ET.fromstring(zf.read("word/document.xml")).find(
        ".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}pgMar")
    margins = [sect.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}" + k)
               for k in ("top", "bottom", "left", "right")] if sect is not None else []
    check("页边距按公文口径（上37下35左28右26mm）",
          margins == ["2098", "1984", "1587", "1474"], str(margins))



def test_proofread() -> None:
    """材料审校：不改材料、不放行编造的数字、报了要能落到具体那一节。

    这里最要紧的两条是反着的：一是「装配出来的材料必须能过审」——过不了说明审校在
    瞎报或者装配本身有问题；二是「改坏一处必须被抓住」——抓不住就只是个装饰。
    一条正向一条反向，缺一条这套东西就没有意义。
    """
    print("\n[12b] 材料审校")
    import copy

    import briefdoc as doc
    import proofread as rv

    d = doc.compose("mayor", kind="report", use_model=False)
    before = json.dumps(d["blocks"], ensure_ascii=False, sort_keys=True)
    r = rv.review(d["meta"], d["blocks"])
    after = json.dumps(d["blocks"], ensure_ascii=False, sort_keys=True)

    check("装配出来的材料能通过审校", r.get("verdict") == "pass",
          f"{r.get('verdict')} {json.dumps([i['detail'] for i in r.get('issues') or []], ensure_ascii=False)[:140]}")
    check("审校只读，不改材料", before == after, "")
    check("表格行都能点回出处", r["summary"]["rows_traced"] == r["summary"]["rows"],
          f"{r['summary']['rows_traced']}/{r['summary']['rows']}")
    check("通篇数字都能溯源", r["summary"]["untraced"] == 0, f"未溯源 {r['summary']['untraced']}")

    def tampered(fn):
        m = copy.deepcopy(d)
        fn(m)
        return rv.review(m["meta"], m["blocks"])

    def find(m, bid):
        return next(x for x in m["blocks"] if x["id"] == bid)

    cases = [
        ("指标值与口径表不符", lambda m: find(m, "metrics")["rows"][0].update({"yoy": "+9.9%"}), "num-value"),
        ("台账答案与台账不一致", lambda m: find(m, "oversight")["rows"][0].update({"status": "已办结"}), "ref-state"),
        ("台账编号查不到", lambda m: find(m, "oversight")["rows"][0].update({"code": "DB0000"}), "ref-item"),
        ("叙述里编了数字", lambda m: find(m, "next").update({"text": "下一步力争增长 12.7%。"}), "num-offlist"),
        ("承诺性表述", lambda m: find(m, "next").update({"text": "坚决杜绝逾期。"}), "sty-commit"),
        ("日期写成 ISO", lambda m: find(m, "next").update({"text": "请在 2026-12-31 前办结。"}), "sty-date"),
        ("中文里用半角标点", lambda m: find(m, "next").update({"text": "请各单位(含协办)配合。"}), "sty-hw"),
        ("章节序号错乱", lambda m: find(m, "metrics").update({"no": "三"}), "sty-seq"),
    ]
    for label, fn, rule in cases:
        rr = tampered(fn)
        hits = [i for i in rr["issues"] if i["rule"] == rule]
        check(f"审校能抓到：{label}", bool(hits), str(sorted({i["rule"] for i in rr["issues"]})))
        # 抓到但指不到哪一节，等于让人自己重读一遍全篇
        check(f"「{label}」能定位到章节", not hits or bool(hits[0]["block"]), str(hits[:1])[:80])

    bad = tampered(lambda m: find(m, "next").update({"text": "下一步力争增长 12.7%。"}))
    item = next(i for i in bad["issues"] if i["rule"] == "num-offlist")
    check("问题带章节与原文片段", bool(item["block"] and "12.7" in item["snippet"]), str(item)[:110])
    check("有硬错就不许出手", bad["verdict"] == "block" and bad["score"] < 100, f"{bad['verdict']} / {bad['score']}")

    def dup_row(m):
        b = find(m, "metrics")
        b["rows"].append(dict(b["rows"][0]))

    cnt = tampered(dup_row)
    check("正文说几项、表里几行对不上要报",
          any(i["rule"] == "num-selfcontradict" for i in cnt["issues"]),
          str(sorted({i["rule"] for i in cnt["issues"]})))

    check("空材料不硬凑结论", rv.review({}, []).get("ok") is False, "")

    # 三种文体都要能过：审校不能只对汇报有效
    for kind in ("minutes", "bulletin"):
        dk = doc.compose("mayor", kind=kind, use_model=False)
        rk = rv.review(dk["meta"], dk["blocks"])
        check(f"{kind} 材料也能通过审校", rk.get("verdict") == "pass",
              json.dumps([i["detail"] for i in rk.get("issues") or []], ensure_ascii=False)[:120])

    body = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("页面有审校入口", 'id="dcReviewBtn"' in body and "async function dcReview" in body, "")
    check("审校侧栏挂在材料弹窗里", 'id="dcReview"' in body and ".doc-review.on" in body, "")
    check("问题点击能跳回章节", "function dcJump" in body and "data-blk" in body, "")


def test_evidence() -> None:
    """写作时的检索：一节配哪些原文，配的东西是不是真的。

    和上一条（审校）是一对反着的：审校问「纸面说的和库里对不对得上」，
    依据答「库里原话是什么」。两条的共同底线是**不许改写**，所以这里一句
    文字都不比，只比「引的这段是不是原文的子串」和「它有没有偷偷混进导出」。
    """
    print("\n[12c] 材料依据")
    import docparse

    import briefdoc as doc
    import evidence as evd
    import mockdata as md
    import oversight as ov

    d = doc.compose("mayor", kind="report", use_model=False)
    blocks = d["blocks"]
    got = {b["id"]: b.get("evidence") or [] for b in blocks}
    check("指标节依据是口径原文", bool(got.get("metrics")), str({k: len(v) for k, v in got.items()}))
    check("重点工作节依据是台账办理经过", bool(got.get("oversight")), str({k: len(v) for k, v in got.items()}))

    # 指标口径：引文必须是口径字段的前缀，不能是模型凑的说法
    for it in got.get("metrics") or []:
        code = (it.get("ref") or {}).get("id")
        detail = md.get_metric(code)
        joined = evd._join([str(c) for c in detail["caveats"]])
        body = it["quote"].rstrip("…").strip()
        check(f"口径引文与指标字典一致（{code}）", joined.startswith(body), f"{body[:24]} / {joined[:24]}")

    # 台账依据必须点得回去：编号查不到，这条依据就是编的
    for it in got.get("oversight") or []:
        rid = (it.get("ref") or {}).get("id") or ""
        check(f"台账依据 {rid} 能查回台账", ov.get(rid) is not None, rid)
        detail = ov.detail(rid) or {}
        texts = [str(e.get("text") or "") for e in detail.get("events") or []]
        texts.append(str(detail.get("standard") or ""))
        check(f"台账依据 {rid} 是原文", any(it["quote"].rstrip("…") and it["quote"].rstrip("…") in t
                                            for t in texts), it["quote"][:30])

    # 会议依据：引的必须是纪要里的话，或者是某条议定事项的原文
    for it in got.get("meeting") or []:
        mid = (it.get("ref") or {}).get("id") or ""
        import ledger
        full = ledger.get(mid) or {}
        quotes = [str(x.get("quote") or "") for x in full.get("items") or []]
        quotes.append(str(full.get("text") or ""))
        body = it["quote"].rstrip("…")
        check(f"会议依据 {mid} 是纪要原文", any(body and body in q for q in quotes), body[:30])

    # 一节之内不许重复摆同一段话
    for bid, items in got.items():
        keys = [x["quote"] for x in items]
        check(f"{bid} 节依据不重复", len(keys) == len(set(keys)), f"{len(keys)} 条")

    # 上限：依据是核对用的，不是把台账搬过来
    cap = evd.MAX_PER_BLOCK + evd.RAG_MAX
    check("每节依据有上限", all(len(v) <= cap for v in got.values()), str({k: len(v) for k, v in got.items()}))

    # 依据不上纸、不进导出：正文是给别人看的，依据是自己核对用的
    long_quotes = [x["quote"].rstrip("…") for v in got.values() for x in v if len(x["quote"]) >= 15]
    md_text = d["markdown"]
    check("依据不进 Markdown", not any(q in md_text for q in long_quotes),
          str([q[:14] for q in long_quotes if q in md_text][:2]))
    dtext = docparse.parse_book(doc.to_docx(d["meta"], blocks), "ev.docx").get("text") or ""
    check("依据不进 docx", not any(q in dtext for q in long_quotes),
          str([q[:14] for q in long_quotes if q in dtext][:2]))

    # 资料库为空就如实没有，不许硬凑一段政策原文充数
    empty = {"bases": [], "documents": 0}
    check("资料库为空时不硬凑依据",
          evd._from_docs({"id": "oversight", "rows": [{"title": "入河排污口排查整治"}]}, empty) == [], "")

    # 有依据不该影响审校结论：多一个字段就报错，等于逼人删掉依据
    import proofread as rv
    check("带依据的材料仍能通过审校", rv.review(d["meta"], blocks).get("verdict") == "pass", "")

    body_html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("纸面能渲染依据", "function dpEv" in body_html and "data-evbtn" in body_html, "")
    check("依据默认折叠、点开才铺开",
          ".dp-ev-list{display:none" in body_html and ".dp-ev.open .dp-ev-list{display:block}" in body_html, "")
    check("打印时不出依据", ".dp-ev{display:none!important}" in body_html, "")
    check("工具栏能一键展开全部依据", 'id="dcEv"' in body_html and "function dcEvToggleAll" in body_html, "")



def test_wenshu() -> None:
    """开文种：请示 / 通知。

    这一块最要紧的不是「能不能生成一段通顺的话」，而是三件事：
    ① 结构是死的 —— 请示必须是「缘由—事项—结语」，没人能靠一句话改掉；
    ② 事实有出处 —— 勾一条台账，正文里那句话必须能回到那个编号；
    ③ 模型只能写缘由段，且一出现清单外的数字/单位/套话就整段丢弃。

    第 ③ 条是这一块唯一的风险口，所以正反两面都要测：放行的要真放行，
    该拦的必须拦得住，而且拦下来之后要退回规则文本，不能留半截。
    """
    print("\n[12c] 开文种（请示 / 通知）")
    import zipfile
    from io import BytesIO

    import llmclient
    import wenshu as ws

    opt = ws.options()
    check("文种清单两件：请示、通知",
          [k["id"] for k in opt["kinds"]] == ["qingshi", "tongzhi"], str([k["id"] for k in opt["kinds"]]))
    check("可勾选事实含台账与指标",
          bool(opt["anchors"]["ledger"]) and bool(opt["anchors"]["metrics"]), "")
    check("文种选项不含示例正文（只给默认值）",
          all("text" not in k for k in opt["kinds"]), "")

    # ── 请示：结构、要素、出处 ──
    qs = ws.build("qingshi", {
        "subject": "老年人智能技术培训经费",
        "contact": "王磊", "tel": "0519-88888888",
        "items": [{"text": "申请市级财政补助资金 3200 万元", "unit": "市财政局", "due": "2026-12-20"}],
        "anchors": [{"type": "ledger", "ref": "DB2026-0027"}],
    }, use_model=False)
    check("请示能装配出来", qs.get("ok") is True, "")
    qd = qs["doc"]
    check("请示标题以文种结尾", qd["title"].endswith("的请示"), qd["title"])
    check("请示主送机关默认上级政府", qd["to"] == "常州市人民政府", qd["to"])
    check("请示结语是请求语", "请" in qd["tail"], qd["tail"])
    check("请示带联系人与电话", "王磊" in qd["note"] and "0519" in qd["note"], qd["note"])
    check("请示不写工作要求", not any(p["role"] == "require" for p in qd["paras"]), "")
    check("事项按（一）（二）分条",
          qd["paras"][-1]["text"].startswith("（一）"), qd["paras"][-1]["text"][:12])
    check("时限写成中文日期", "2026年12月20日" in qd["paras"][-1]["text"], qd["paras"][-1]["text"])
    check("缘由段以承接语收尾", qd["paras"][0]["text"].endswith("请示如下："), qd["paras"][0]["text"][-14:])
    check("缘由段引到了勾选的台账事实",
          "老年人智能技术培训" in qd["paras"][0]["text"], "")
    check("依据带回了台账编号", qd["facts"][0]["ref"] == "DB2026-0027", str(qd["facts"]))
    check("文号不自动编号（系统没有登记簿）",
          "___" in qd["no"] and any("登记簿" in w for w in qs["warnings"]), qd["no"])
    check("文号未填只是提示级，不拦出手", qs["check"]["verdict"] == "pass", qs["check"]["verdict"])

    # ── 通知：分条方式、结语、工作要求 ──
    tz = ws.build("tongzhi", {
        "subject": "做好托育服务保障工作",
        "basis": "市政府第 12 次常务会议部署",
        "require": "各责任单位每周五前将进展报市政府办公室",
        "anchors": [{"type": "ledger", "ref": "DB2026-0035"}],
    }, use_model=False)
    td = tz["doc"]
    check("通知标题以文种结尾", td["title"].endswith("的通知"), td["title"])
    check("通知主送受文范围", "各镇（区）人民政府" in td["to"], td["to"])
    check("通知结语是特此通知", td["tail"] == "特此通知。", td["tail"])
    check("通知事项用「一、」而不是「（一）」",
          any(p["text"].startswith("一、") for p in td["paras"]), str([p["text"][:6] for p in td["paras"]]))
    check("通知单列工作要求", any(p["role"] == "require" for p in td["paras"]), "")
    check("通知不写联系人（那是请示的项）", not td["note"], td["note"])
    check("凭据写进了缘由段", "第 12 次常务会议" in td["paras"][0]["text"], td["paras"][0]["text"][:40])

    # 自动代入：不填事项时用勾选的台账顶上，且缘由里不再重复一遍
    check("未填事项时自动代入台账事项",
          any("事项未填" in w for w in tz["warnings"]), str(tz["warnings"]))
    check("同一件事不在缘由里说第二遍",
          td["paras"][0]["text"].count("爱心暖托班") == 0, td["paras"][0]["text"])

    # 查不到的锚点：如实说，不静默丢，也不编
    bad = ws.build("qingshi", {"subject": "X", "anchors": [{"type": "ledger", "ref": "DB-不存在"}]}, use_model=False)
    check("查不到的锚点会明说", any("查不到" in w for w in bad["warnings"]), str(bad["warnings"]))
    check("查不到的锚点不进依据", bad["doc"]["facts"] == [], "")

    # ── 体例检查：改坏一处必须被抓到 ──
    import copy
    broken = ws.build("qingshi", {"items": [{"text": "办一件事"}]}, use_model=False)
    rules = {i["rule"] for i in broken["check"]["issues"]}
    check("缺事由报错", "ws-subject" in rules, str(rules))
    check("有硬错时结论是 block", broken["check"]["verdict"] == "block", broken["check"]["verdict"])
    check("缺主送机关不会误报（按文种默认补齐）", "ws-to" not in rules, str(rules))

    no_contact = ws.build("qingshi", {
        "subject": "申请一件事", "items": [{"text": "请批准"}]}, use_model=False)
    check("请示缺联系人会提示",
          "ws-contact" in {i["rule"] for i in no_contact["check"]["issues"]}, "")

    many = ws.build("qingshi", {
        "subject": "申请一件事", "contact": "张三", "tel": "123",
        "items": [{"text": "一"}, {"text": "二"}, {"text": "三"}, {"text": "四"}]}, use_model=False)
    check("请示超过 3 条会提示一文一事",
          "ws-many" in {i["rule"] for i in many["check"]["issues"]}, "")

    m2 = copy.deepcopy(qs)
    m2["doc"]["date"] = "2026-11-07"
    check("ISO 日期写法会被挑出来",
          "ws-date" in {i["rule"] for i in ws.review(m2["meta"], m2["doc"])["issues"]}, "")
    m3 = copy.deepcopy(qs)
    m3["doc"]["paras"][0]["text"] = "我们高度重视这件事。"
    got = {i["rule"] for i in ws.review(m3["meta"], m3["doc"])["issues"]}
    check("套话会被挑出来", "ws-cliche" in got, str(got))
    check("体例检查只读，不改文稿",
          json.dumps(qs["doc"], ensure_ascii=False, sort_keys=True)
          == json.dumps(copy.deepcopy(qs)["doc"], ensure_ascii=False, sort_keys=True), "")

    # ── 模型闸：四种输出，三条必须被丢 ──
    real_avail, real_chat = llmclient.available, llmclient.chat_json

    def fake(reason: str):
        llmclient.available = lambda: True
        llmclient.chat_json = lambda *a, **k: {"data": {"reason": reason}}
        return ws.build("qingshi", {
            "subject": "老年人智能技术培训经费",
            "items": [{"text": "申请补助"}, ],
            "anchors": [{"type": "ledger", "ref": "DB2026-0027"}],
        }, use_model=True)

    try:
        good = fake("全溧颐养工程老年人智能技术培训已于 2026年11月20日 到期，目前仍在办理中，"
                    "市民政局需尽快完成培训任务，现提请审议相关资金安排。")
        check("清单内的数字放行", good["model"]["source"] == "model", good["model"].get("note", ""))
        check("放行后缘由此模型写", "提请审议" in good["doc"]["paras"][0]["text"], "")

        over = fake("该工程需要资金 9999 万元，请予批准。")
        check("清单外的数字整段丢弃", over["model"]["source"] == "rule", "")
        check("丢弃原因写清楚了", "9999" in over["model"]["note"], over["model"]["note"])

        unit = fake("市生态环境局已同意该方案，请予批准。")
        check("编造的单位整段丢弃", unit["model"]["source"] == "rule", "")
        check("退回后仍有规则文本可用", "请示如下" in unit["doc"]["paras"][0]["text"], "")

        cli = fake("各部门要高度重视，狠抓落实，尽快完成。")
        check("套话整段丢弃", cli["model"]["source"] == "rule", cli["model"]["note"])

        long_one = fake("很长的缘由。" * 80)
        check("超长缘由丢弃", long_one["model"]["source"] == "rule", "")
    finally:
        llmclient.available, llmclient.chat_json = real_avail, real_chat

    # ── 出口：Markdown 与 docx ──
    md = qs["markdown"]
    check("Markdown 带标题与主送机关", "的请示" in md and "常州市人民政府" in md, "")
    check("Markdown 的依据只写出处、不带内部编号",
          "ledger:" not in md and "metric:" not in md, md.split("依据")[-1][:60])
    data = ws.to_docx(qs["meta"], qd)
    check("docx 是合法 zip", data[:2] == b"PK", str(data[:2]))
    with zipfile.ZipFile(BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8")
    check("docx 里有红头机关名", "溧阳市人民政府" in xml, "")
    check("docx 里有文号", "溧政" in xml, "")
    check("docx 里有落款日期", qd["date"] in xml, "")
    check("docx 正文用仿宋_GB2312", "仿宋_GB2312" in xml, "")
    check("docx 标题用方正小标宋", "方正小标宋简体" in xml, "")

    # 不落盘：文种是「窗口里的草稿」，存下来就会出现「文件里的说法和台账对不上」
    before = {p.name for p in (Path(os.environ["OCGOV_DATA"])).glob("*")} if Path(os.environ["OCGOV_DATA"]).exists() else set()
    ws.build("tongzhi", {"subject": "再装配一次"}, use_model=False)
    after = {p.name for p in (Path(os.environ["OCGOV_DATA"])).glob("*")} if Path(os.environ["OCGOV_DATA"]).exists() else set()
    check("装配不产生任何存档文件", before == after, str(after ^ before))

    body_html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("红头栏位里有文种切换", 'data-wskind' in body_html and "DC_KINDS" in body_html, "")
    check("请示/通知走服务端装配", '"/api/wenshu"' in body_html, "")
    check("事实锚点可勾选", "data-wsa" in body_html, "")
    check("体例检查复用同一个审校侧栏", '"/api/wenshu/review"' in body_html, "")


def test_schedule() -> None:
    """AI 日程：只收已有时间的事、按身份过滤、同日不重复、模型只写话不排期。

    造数是必要的：数据层测试跑在空目录里，没有事项就没有日程。这里造的三条
    正好覆盖三种形态（待签收 / 今天到期 / 已逾期），会议补一场未来的、一场过去的。
    """
    print("\n[11] AI 日程")
    import schedule as cal

    today = ov.today()

    def mk(title: str, assignee: str, days: int) -> str:
        r = ov.create_item(title=title, assignee=assignee, deadline=(today + timedelta(days=days)).isoformat(), standard="有可核验结果")
        assert r.get("ok"), r
        return r["item_id"]

    mk("日程测试·待签收", "市测试局", 4)
    mk("日程测试·今天到期", "市测试局", 0)
    late = mk("日程测试·已逾期", "市测试二局", 1)
    # 逾期事项不能新建（create_item 会拒），只能建完再改时限——真实系统里就是时间走到了。
    # 先签收：待签收的动作优先级高于逾期，不签收测出来的会是 sign 而不是 overdue。
    ov.advance(late, "签收", "市测试二局")
    ov._ITEMS[late].deadline = (today - timedelta(days=2)).isoformat()

    mt_ledger.create(
        title="日程测试会",
        text="议定：由市测试局办理。",
        held_at=f"{today + timedelta(days=1)} 09:00",
        host="常务副市长",
        attendees=["市测试局"],
    )
    mt_ledger.create(
        title="日程测试·昨天的会",
        text="议定：已办。",
        held_at=f"{today - timedelta(days=1)} 09:00",
        attendees=["市测试局"],
    )

    data = cal.build("mayor", 14)
    groups = data["groups"]
    flat = [i for g in groups for i in g["items"]]

    check("日程按日期升序", [g["date"] for g in groups] == sorted(g["date"] for g in groups), "")
    check("今天永远是第一段", not groups or groups[0]["is_today"] or groups[0]["date"] > today.isoformat(), "")
    check("待签收进入今天", any(i["kind"] == "sign" and "待签收" in i["title"] for i in flat), "")

    sign_rows = [i for i in flat if "待签收" in i["title"]]
    check("签收动作与其后时限是两天两条", len(sign_rows) == 2, f"实际 {len(sign_rows)}")
    check("今天动作那行落在今天", any(i["date"] == today.isoformat() and i["kind"] == "sign" for i in sign_rows), "")

    due_rows = [i for i in flat if "今天到期" in i["title"]]
    check("当天到期的动作与时限不重复", len(due_rows) == 1, f"实际 {len(due_rows)}")

    over = [i for i in flat if i["kind"] == "overdue" and "已逾期" in i["title"]]
    check("逾期事项归到今天", bool(over) and over[0]["date"] == today.isoformat(), "")
    check(
        "逾期保留原时限",
        bool(over) and over[0]["extra"].get("origin_deadline") == (today - timedelta(days=2)).isoformat(),
        str(over[0]["extra"] if over else None),
    )

    check("已结束的会议不进日程", all("昨天的会" not in i["title"] for i in flat), "")
    check("未来的会议进日程", any("日程测试会" in i["title"] for i in flat), "")

    # 跳转必须落地：ref 指向的督办/会议真的存在，否则点了会 404
    bad_refs = [
        i["ref"]
        for i in flat
        if i["ref"]
        and not ((i["ref"]["type"] == "oversight" and ov.get(i["ref"]["id"])) or (i["ref"]["type"] == "meeting" and mt_ledger.get(i["ref"]["id"])))
    ]
    check("每条日程的跳转都指向存在的对象", not bad_refs, str(bad_refs[:2]))

    bureau = cal.build("bureau", 14)
    bureau_titles = [i["title"] for g in bureau["groups"] for i in g["items"]]
    check("局长看不到别的单位的事", all("市测试" not in t for t in bureau_titles), str(bureau_titles[:3]))
    check("局长的日程按分管单位标注口径", bureau["basis"] == "分管单位：市生态环境局", bureau["basis"])

    vm = cal.build("vmayor", 14)
    vm_titles = [i["title"] for g in vm["groups"] for i in g["items"]]
    check("常务副市长能看到自己主持的会", any("日程测试会" in t for t in vm_titles), str(vm_titles[:3]))
    check("无关的会不塞给别人", all("日程测试会" not in t for t in bureau_titles), "")

    disc = cal._next_disclosure(today)
    check("披露日固定在 10 号", disc.day == DISCLOSURE_DAY, str(disc))
    check("披露日在今天之后", disc > today, str(disc))

    rule = cal.brief("mayor", 14, use_model=False)
    check("没有模型时降级为规则排序", rule["degraded"] is True and rule["source"] == "rule", str(rule.get("note")))
    allowed = {str(data["summary"]["today"]), str(data["summary"]["total"])}
    for e in flat:
        allowed |= cal._nums(" ".join([e["title"], e["sub"], e["why"], e["date"], e["time"]]))
    check("规则简报不引入清单外的数字", not (cal._nums(rule["brief"]) - allowed), rule["brief"])

    # 数字闸：模型写了一个清单里没有的数字（99），整句必须被丢掉
    real_chat, real_avail = cal.llmclient.chat_json, cal.llmclient.available
    cal.llmclient.available = lambda: True
    try:
        cal.llmclient.chat_json = lambda *a, **k: {"data": {"brief": "今天有 99 件事要办", "why": {}}, "model": "stub"}
        bad = cal.brief("mayor", 14)
        check("模型编出来的数字被丢弃", bad["degraded"] is True and "数字" in (bad.get("note") or ""), str(bad.get("note")))

        cal.llmclient.chat_json = lambda *a, **k: {"data": {"brief": "先办逾期那件，会后补报进展。", "why": {}}, "model": "stub"}
        good = cal.brief("mayor", 14)
        check("合规简报被采纳", good["degraded"] is False and good["source"] == "model", str(good.get("note")))

        cal.llmclient.chat_json = lambda *a, **k: {"data": {"brief": "今天" + "。" * 90, "why": {}}, "model": "stub"}
        long = cal.brief("mayor", 14)
        check("超长简报被丢弃", long["degraded"] is True and "长度" in (long.get("note") or ""), str(long.get("note")))

        # 句子被数字闸判死时，已经过闸的理由要照用：一句话写坏了不该连坐十几条
        today_items = [i for i in flat if i["date"] == today.isoformat()]
        tid = today_items[0]["id"]
        good_why = "按台账顺序先办这一件"
        cal.llmclient.chat_json = lambda *a, **k: {
            "data": {"brief": "今天有 99 件事要办", "why": {tid: good_why}}, "model": "stub"}
        mixed = cal.brief("mayor", 14)
        check(
            "句子被丢、合格的理由仍保留",
            mixed["source"] == "rule" and mixed["why_source"] == "model"
            and mixed["why"].get(tid) == good_why
            and "理由" in (mixed.get("note") or ""),
            f"{mixed.get('source')}/{mixed.get('why_source')}/{mixed.get('why') and mixed['why'].get(tid)}/{mixed.get('note')}",
        )

        # 件数合计要给到模型：模型想说「9 件待签收」时得有个可引用的出处，
        # 否则它只能自己数，数了就被当成「算合计」整句丢掉。
        seen: dict = {}

        def _spy(sys_p, user_c, **kw):
            seen["payload"] = json.loads(user_c)
            return {"data": {"brief": "先办逾期那件，会后补报进展。", "why": {}}, "model": "stub"}

        cal.llmclient.chat_json = _spy
        cal.brief("mayor", 14)
        counts = (seen.get("payload") or {}).get("counts") or {}
        want_sign = sum(1 for i in flat[:12] if i["kind"] == "sign")
        check(
            "件数合计带上各类件数",
            counts.get("sign") == want_sign and counts.get("today") == data["summary"]["today"],
            str(counts),
        )
    finally:
        cal.llmclient.chat_json, cal.llmclient.available = real_chat, real_avail


def test_frontend_sidebar() -> None:
    """左栏：会话列表 + 侧栏收起。

    这一段全部是"重构后有没有留死东西"的静态检查 —— 会话切换从
    `<select id="threadSel">` 换成列表之后，旧的 options.length 计数、
    旧的事件绑定如果没清干净，浏览器里不会报错，只会默默少一个入口。
    """
    print("\n[19] 左栏会话列表与收起")
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("会话列表屏在", 'id="askChatsPane"' in html and 'id="chatsList"' in html and 'id="chatsCount"' in html, "")
    check("列表项带会话 id", 'class="chat-item' in html and "data-tid=" in html, "")
    check("下拉框已彻底移除", 'id="threadSel"' not in html, "")
    check("会话计数只认 THREADS", "THREADS.length" in html and "options.length - 1" not in html, "")
    check("模型药丸按属性刷（两处共用）", "data-model-pill" in html, "")
    check("侧栏可收起", 'id="askFold"' in html and 'id="askRail"' in html and "html.ask-fold .ask{" in html, "")
    # 收起必须是「除窄条外全隐藏」。点名 .ask-head/.ask-body/.ask-chats 那版特异性比
    # .ask.show-chats .ask-chats 低，开着历史屏再收起会留下半截内容（截图上像"边上还有显示"）。
    check("收起时历史屏也一起藏（不留残影）", "html.ask-fold .ask > *:not(.ask-rail)" in html, "")
    # V3 把「＋新对话」从会话列表第一行提到头部（见 .new-chat-head 的注释），
    # 列表里不再有 class="chat-new" 的按钮 —— 两边同时存在会出现两个入口。
    check("新对话在头部、不在列表里",
          'class="new-chat-head"' in html and 'id="headNew"' in html and '"chat-new"' not in html, "")
    # 位置比的是 </head>，不是 "<body>"：head 里的注释本身就有 "<body> 之前"这句话，会先命中
    check("收起状态记在本机且首屏前生效",
          "ocgov.askfold" in html and html.index("ocgov.askfold") < html.index("</head>"), "")
    check("#chats 可直达历史对话", 'location.hash === "#chats"' in html, "")
    check("旧「新对话」按钮不再残留", 'id="newChat"' not in html, "")


def test_frontend_thread_switch() -> None:
    """跑着的时候切会话，这一轮不能被弄丢，也不能嫁接到别的会话上。

    这是「界面看着正常、数据是错的」那类 bug：切走会重建 #thread，正在写的
    那个 AI 气泡成了脱离文档的孤儿（往里写谁也看不见），随后 done 又把全局
    THREAD 改回旧会话 —— 用户在 B 接着打字，问题挂到 A 去了，草稿也跟着错位。
    修复靠三处同时在，少一处就会退回去，所以逐条卡住。
    """
    print("\n[19.5] 跑着的时候切会话")
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")
    check("写消息前先确认容器还在（live）", "const live = () =>" in html, "")
    seg = html[html.index("const stage = (text) =>"):][:300]
    check("进度提示走 live()，不直接写 holder", "const h = live();" in seg, "")
    # done 里不能再无条件覆盖当前会话 —— 这一行就是串台的直接成因
    done_seg = html[html.index('f.type === "done"'):][:600]
    check("done 不覆盖当前会话", "THREAD = f.thread_id;" not in done_seg, "")
    check("start 只接住新会话、不抢当前会话", "!RUN.detached" in html, "")
    check("切回会话时把「正在算」的占位挂回去", "!RUN.holder.isConnected" in html, "")
    check("按钮只属于它所在的那个会话",
          "setRunning(!!(RUN && RUN.threadId && RUN.threadId === id))" in html, "")
    # 刷新接回用的 threadId 必须是这一轮的，不是全局 THREAD
    check("待接记录用这一轮自己的会话", "threadId: RUN.threadId || THREAD" in html, "")
    check("在别的会话里按「停止」不会停掉那轮", "RUN.threadId !== THREAD" in html, "")


def test_frontend_live() -> None:
    """页面必须真的跟本地服务说话。

    V3 那份 index.html 是「静态快照」导出：文件头部自带一段 window.fetch 覆盖，
    把所有 /api/* 换成内联的 SNAP 数据，问答接口直接回一句
    「这是静态快照，问答需要启动本地服务」。放进服务里跑，页面看着一切正常，
    实际一个请求都没发出去 —— 问答、材料、督办操作全是死的。

    这类问题浏览器不报错，页面也照常渲染，只能静态卡住。
    """
    print("\n[20] 页面直连服务（不许有快照垫片）")
    html = (ROOT / "app" / "web" / "index.html").read_text(encoding="utf-8")

    check("页面没有覆盖 fetch", "window.fetch =" not in html and "window.fetch=" not in html, "")
    check("没有静态快照文案", "这是静态快照" not in html and "静态快照模式" not in html, "")
    check(
        "问答走真实流式接口",
        'fetch("/api/ask/stream"' in html and "res.body.getReader()" in html,
        "",
    )
    # 删除会议时后端可能回 meeting_not_found（别人已经删了 / 面板停在过期记录上）。
    # 页面要自己刷新列表并说人话，不能把这个英文码丢给 handleWriteDeny 弹给人看。
    check(
        "删除过期会议时刷新列表而不是弹错误码",
        'd.error === "meeting_not_found"' in html and "已经不在了" in html,
        "",
    )

    # 页面里写死的接口，后端必须真的认。缺一个（比如当初的 /api/focus）不会白屏：
    # 页面静默降级或吃 404，只有点开那个弹窗的人才知道坏了。
    import re

    main_py = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    routes = set(re.findall(r'path == "(/api/[^"]*)"', main_py))
    prefixes = set(re.findall(r'path\.startswith\("(/api/[^"]*)"\)', main_py))

    def known(path: str) -> bool:
        if path in routes or any(path.startswith(x) for x in prefixes):
            return True
        # 页面里 "/api/meetings/" + id 这种拼接会留下裸前缀
        if path.endswith("/"):
            base = path.rstrip("/")
            return base in routes or any(r.startswith(path) for r in routes)
        return False

    calls = set()
    for m in re.finditer(r"fetch\(\s*[`'\"]([^`'\"]+)[`'\"]", html):
        url = m.group(1).split("?")[0]
        if url.startswith("/api/") and "${" not in url:
            calls.add(url)
    missing = sorted(c for c in calls if not known(c))
    check("页面调用的接口后端都实现了", bool(calls) and not missing, ",".join(missing)[:120])

    # 刷新接回：turn_id 必须真落进 sessionStorage。这条能力最容易在重构里被悄悄
    # 删掉 —— 删了不报错、不白屏，只是用户刷新后那一轮永久失联，后端算完也白算。
    check("进行中的轮次存进 sessionStorage", "sessionStorage.setItem(PENDING_TURN" in html, "")
    check("接回只认自己发起的轮次", "p.person !== PID.get()" in html, "")
    check("接回要等 done 才重渲染", "if (d && d.done)" in html, "")
    # 只有"还在后台跑"才留记录；正常结束、点停止都必须清，否则下次开页面会去接
    # 一轮几小时前的旧轮次
    check("正常结束才清掉待接记录", "if (!keepPending) pendingClear()" in html, "")
    check("启动时接回未完成的轮次", "if (pendingRead()) resumePending()" in html, "")

    # 回答导出 / 会话内查找 / 上下文透明。三样都是"界面上的入口一旦被重构删掉，
    # 没有任何报错"的东西 —— 恰恰最需要静态断言兜住。
    check("回答带导出按钮", 'data-exp="1"' in html, "")
    check("导出走结构化数据而不是扒 DOM", "function answerMd(" in html and "function mdFromHtml(" in html, "")
    check("导出里带出处与降级提示", "**出处**" in html and "答案质量可能受影响" in html, "")
    check("历史消息也挂了数据（走 meta 导出）", "b.__m = aiMsgs[i]" in html, "")
    check("会话内查找条存在", 'id="findBar"' in html and 'id="findInput"' in html, "")
    check("查找抢了 Ctrl+F", 'toLowerCase() === "f"' in html, "")
    # 只描边不改 DOM：改写文本节点会拆断复制/折叠/收藏的事件绑定。
    # 所以这里查"有没有真去造 <mark>"，而不是查字符串——注释里提到这个词不算。
    check(
        "查找只描边、不改写 DOM",
        "find-hit{outline" in html and 'createElement("mark")' not in html,
        "",
    )
    check("每条回答显示上下文轮数", 'class="ai-ctx' in html, "")
    check("上下文统计随历史回放", "context: meta.context || {}" in html, "")


def test_domain_router() -> None:
    """按参谋域分家：词表、人工覆盖、以及「标题说话才算数」这条底线。"""
    cases = [
        ("常州市河道生态蓝线管理办法", "eco"),
        ("市政府关于加快推进招商引资项目签约落地的若干意见", "investment"),
        ("常州市人民政府关于印发推进全市城中村改造总体方案的通知", "project"),
        ("溧阳市 12345 热线诉求办理工作规则", "society"),
        ("关于调整住房公积金缴存基数的通知", "livelihood"),
        ("常州市优化营商环境条例", "economy"),
        # 行政类文件：正文里当然会写财政收入、营商环境，不能凭这些判域
        ("2026年政府工作报告（节选）", "general"),
        ("常州市人民政府工作规则", "general"),
        ("常州市 2025 年度法治政府建设情况报告", "general"),
    ]
    for title, want in cases:
        got = dom_router.classify(title)
        check(f"判域：{title[:16]}… → {want}", got["id"] == want, f'{got["id"]} / {got["why"]}')

    # 标题一个字没提、只在正文里提到某个强词：不判域。反过来「正文提了两句就归
    # 经济」是最容易出的错 —— 一份法治政府报告里必然会写营商环境。
    body_only = dom_router.classify("某年度工作情况报告", "本年度财政收入增长，营商环境持续优化。")
    check("只有正文命中不判域", body_only["id"] == "general", str(body_only))

    # 人工指定优先，且认得中文名与 id 两种写法
    forced = dom_router.classify("常州市河道生态蓝线管理办法", forced="经济运行")
    check("人工指定优先于打分", forced["id"] == "economy" and forced.get("forced") is True, str(forced))
    bad = dom_router.classify("随便一份文件", forced="没有这个域")
    check("认不出的人工指定要报出来", bad.get("bad_forced") == "没有这个域", str(bad))

    check("域 id 与中文名可互认",
          dom_router.resolve("生态环境") == "eco" and dom_router.resolve("eco") == "eco", "")
    check("每域都有中文名与参谋 id",
          all(d.get("label") and d.get("expert") for d in dom_router.DOMAINS), "")
    # 归域用的是库名，库名就是域中文名：两处各写一份，改名字时必然漏一处。
    check("库名与域中文名同字",
          all(dom_kb.name(d["id"]) == d["label"] for d in dom_router.DOMAINS), "")


def test_policy_crawl() -> None:
    """上级政策采集：两种列表模板 + 正文头去重。"""
    print("\n[20d] 上级政策文件采集")
    sys.path.insert(0, str(ROOT / "tools"))
    import policy_crawl as pc

    js = (
        '<li><a title="省政府办公厅关于印发X的通知" target="_blank" '
        'href="http://www.jiangsu.gov.cn/art/2026/12/4/art_46144_1.html">X</a>'
        "<b>2026-12-04</b></li>"
    )
    got = pc.parse_js(js)
    check(
        "江苏列表能解析",
        len(got) == 1
        and got[0]["url"].endswith("art_46144_1.html")
        and got[0]["date"] == "2026-12-04"
        and got[0]["title"].startswith("省政府办公厅"),
        str(got),
    )
    gov = (
        '<a href="../202601/content_1.htm" target="_blank">\n'
        "国务院关于同意某事项的批复</a>\n"
        '<span class="date">\n2026-01-29</span>'
    )
    got = pc.parse_gov(gov, "https://www.gov.cn/zhengce/zhengceku/gwywj/home.htm")
    check(
        "国务院列表能解析并补全相对地址",
        len(got) == 1
        and got[0]["url"] == "https://www.gov.cn/zhengce/zhengceku/202601/content_1.htm"
        and got[0]["date"] == "2026-01-29",
        str(got),
    )
    body = "省政府办公厅关于印发X的通知\n（苏政办发〔2026〕63号）\n2026年12月4日\n各市、县人民政府：\n正文。"
    check(
        "正文头去掉标题/文号/日期",
        pc._trim_head(body, "省政府办公厅关于印发X的通知")
        == "各市、县人民政府：\n正文。",
        repr(pc._trim_head(body, "省政府办公厅关于印发X的通知")),
    )


def test_lawindex_cache() -> None:
    """法条向量索引的缓存失效：别的连接一提交，下一次 _load 必须重读。

    以前用主文件 (mtime, size) 做键：同一时钟刻度内的 UPDATE 可能两者都不变，
    缓存会一直返回旧矩阵。这里模拟「另一个进程（tools/law_reembed.py）改了索引」。
    """
    print("[7.1] 法条向量索引缓存失效")
    import sqlite3
    import struct
    import tempfile

    import lawindex

    old_path = lawindex.DB_PATH
    try:
        with tempfile.TemporaryDirectory() as td:
            lawindex.DB_PATH = Path(td) / "law_idx.sqlite"
            lawindex._close_read_conn()
            lawindex._drop_cache()
            try:
                conn = lawindex._connect()
                try:
                    conn.execute(
                        "INSERT INTO articles(book_id,no,dim,vec,text_hash,updated_at) VALUES(?,?,?,?,?,?)",
                        ("b1", 1, 2, struct.pack("<2f", 1.0, 0.0), "h1", 0),
                    )
                    conn.commit()
                finally:
                    conn.close()
                first = lawindex._load()
                n1 = len(first["rows"])
                check("法条索引缓存读到 1 条", n1 == 1, str(n1))
                other = sqlite3.connect(lawindex.DB_PATH)
                try:
                    other.execute(
                        "INSERT INTO articles(book_id,no,dim,vec,text_hash,updated_at) VALUES(?,?,?,?,?,?)",
                        ("b1", 2, 2, struct.pack("<2f", 0.0, 1.0), "h2", 0),
                    )
                    other.commit()
                finally:
                    other.close()
                second = lawindex._load()
                check(
                    "外部提交后法条索引缓存失效",
                    len(second["rows"]) == 2,
                    f"{n1} → {len(second['rows'])}",
                )
            finally:
                # 读连接不关，Windows 上 TemporaryDirectory 删不掉这个文件
                lawindex._close_read_conn()
    finally:
        lawindex._close_read_conn()
        lawindex.DB_PATH = old_path
        lawindex._drop_cache()


def main() -> int:
    test_data_layer()
    test_alerts()
    test_same_source()
    test_models()
    test_chat()
    test_external_digest()
    test_memory()
    test_workspace()
    test_people()
    test_oversight_list()
    test_experts()
    test_meeting()
    test_wemeet()
    test_oversight_flow()
    test_directive()
    test_schedule()
    test_briefdoc()
    test_proofread()
    test_evidence()
    test_wenshu()
    test_knowledge()
    test_notify()
    test_saved()
    test_meetplan()
    test_chitchat()
    test_agent()
    test_queryfix()
    test_attach_entry()
    test_book_parse()
    test_docx_parse()
    test_pdf()
    test_rag()
    test_domain_router()
    test_lawbook()
    test_lawindex_cache()
    test_policy_crawl()
    test_harness()
    test_frontend_theme()
    test_frontend_sidebar()
    test_frontend_thread_switch()
    test_frontend_live()
    test_write_policy()
    test_authz_scope()
    test_http()
    print()
    if FAILS:
        print(f"失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
