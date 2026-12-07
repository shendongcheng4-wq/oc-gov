"""城市罗盘的阈值规则 —— 每个板块「拿什么当基准、落后多少算越线」。

为什么要单独一个模块，而不是把常量留在 workbench.py 里：

1. 存储要原子写（`store.update` 一把锁），判定逻辑不该知道 JSON 长什么样；
2. 校验规则（关注线必须比预警线窄）要能脱离服务单测，起一个 HTTP 服务只为了
   试一个数字不值得；
3. 前端要同时读到「当前值」和「默认值」，两者从这里一起派生 —— 各写一份的话，
   以后改默认值，界面上「恢复默认」按下去会没反应。

**规则只调判定，不改数。** 每条规则描述的是「线画在哪」和「落后多少算关注/预警」，
实际值仍来自指标字典与当期进度。规则放得再宽，也不能把 8.9% 说成 9.5%。

存储形状（data/compass_rules.json）：

    {"updated_at": "...", "updated_by": "mayor",
     "rules": {"economy": {"bench": "target", "bench_value": null,
                           "watch_gap": 0.0, "warn_gap": 3.0}, ...}}

只存**改过的**也行：`load()` 会按 key 与默认值合并，缺的键走默认。
"""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

import store

STORE_NAME = "compass_rules"

# 基准的三种来源。顺序就是界面下拉的顺序：越靠前越常用。
BENCH_TARGET = "target"      # 年度目标（指标字典里的 target）
BENCH_PROGRESS = "progress"  # 时序进度（月份 / 12 × 100）
BENCH_FIXED = "fixed"        # 自己填一条固定的线
BENCH_MODES: tuple[str, ...] = (BENCH_TARGET, BENCH_PROGRESS, BENCH_FIXED)
MODE_LABELS: dict[str, str] = {
    BENCH_TARGET: "全年目标",
    BENCH_PROGRESS: "时间进度",
    BENCH_FIXED: "自己定一条线",
}

# 两条线允许的取值范围（单位：百分点）。
# 上限 50 是「再宽也不该宽到把预警变成摆设」：落后 50 pct 还叫正常的话，
# 这张卡就不必挂了。下限 0 表示「一落后就报」。
MAX_GAP = 50.0

# 板块元信息。key 与 `workbench.boards()` 里的一致，改一边必须改另一边 ——
# 这里有断言兜底（见 tests/smoke.py「阈值规则」段）。
BOARDS: tuple[dict[str, Any], ...] = (
    {
        "key": "economy", "title": "经济运行", "code": "GY_VA_GROWTH",
        "kind": "达标度", "unit": "%", "bench_word": "全年目标",
        # 增速对目标：基准只能是年度目标或自定线，「时序进度」在这张卡上
        # 没有意义（增速本身不是完成率，不随月份摊薄）。
        "modes": (BENCH_TARGET, BENCH_FIXED),
    },
    {
        "key": "invest", "title": "招商引资", "code": "INVEST_SIGNED",
        "kind": "完成率", "unit": "个", "bench_word": "时间进度",
        "modes": (BENCH_PROGRESS, BENCH_TARGET, BENCH_FIXED),
    },
    {
        "key": "project", "title": "重大项目", "code": "FAI_PROGRESS",
        "kind": "完成率", "unit": "%", "bench_word": "时间进度",
        "modes": (BENCH_PROGRESS, BENCH_TARGET, BENCH_FIXED),
    },
    {
        "key": "society", "title": "社会治理", "code": "TZ_12345_CLOSURE",
        "kind": "当期水平", "unit": "%", "bench_word": "考核线",
        # 办结率是当期水平，没有「年度目标」这一说；默认就是一条固定的考核线。
        "modes": (BENCH_FIXED, BENCH_PROGRESS),
    },
    {
        "key": "livelihood", "title": "民生保障", "code": "LIVELIHOOD_DONE",
        "kind": "完成率", "unit": "项", "bench_word": "时间进度",
        "modes": (BENCH_PROGRESS, BENCH_TARGET, BENCH_FIXED),
    },
)

DEFAULT_RULES: dict[str, dict[str, Any]] = {
    "economy": {"bench": BENCH_TARGET, "bench_value": None, "watch_gap": 0.0, "warn_gap": 3.0},
    "invest": {"bench": BENCH_PROGRESS, "bench_value": None, "watch_gap": 0.0, "warn_gap": 3.0},
    "project": {"bench": BENCH_PROGRESS, "bench_value": None, "watch_gap": 0.0, "warn_gap": 3.0},
    # 95% 是 12345 按期办结率的市级考核基准线，原来硬编码在 workbench.boards() 里
    "society": {"bench": BENCH_FIXED, "bench_value": 95.0, "watch_gap": 0.0, "warn_gap": 3.0},
    "livelihood": {"bench": BENCH_PROGRESS, "bench_value": None, "watch_gap": 0.0, "warn_gap": 3.0},
}

# `watch_gap`（关注线）界面已不再让人填：0 就是「一落后就记关注」，五张卡从没
# 被改成别的值，摆个 0 的输入框只会让人先问一句「0 是什么意思」。字段和两级判定
# 都还在 —— 老数据照旧生效，脚本也还能按需写它；界面上只留「落后几个 pct 算预警」。

# 默认值也必须守自己的校验：写错一条默认，整页判定都是错的，而且没人会去查。
assert set(DEFAULT_RULES) == {b["key"] for b in BOARDS}, "默认规则与板块清单不一致"
for _k, _r in DEFAULT_RULES.items():
    assert _r["watch_gap"] < _r["warn_gap"] <= MAX_GAP, f"默认阈值不合法：{_k}"


def _board(key: str) -> dict[str, Any]:
    for b in BOARDS:
        if b["key"] == key:
            return b
    raise KeyError(key)


def board_meta(key: str) -> dict[str, Any]:
    """板块元信息（标题、指标 code、轴口径、可选基准模式）。"""
    return _board(key)


def defaults() -> dict[str, dict[str, Any]]:
    """默认规则的一份深拷贝 —— 调用方改了也不该污染模块常量。"""
    return copy.deepcopy(DEFAULT_RULES)


def _stored() -> dict[str, Any]:
    doc = store.read(STORE_NAME, {}) or {}
    return doc if isinstance(doc, dict) else {}


def load() -> dict[str, dict[str, Any]]:
    """当前生效的规则：默认值打底，存过的逐字段覆盖。

    逐字段而不是逐条：以后给规则加字段（比如「连续几期越线才报」）时，
    老文件里没有那个字段，直接按条覆盖会让整条规则退回默认，用户改过的线白改。
    """
    rules = defaults()
    stored = _stored().get("rules")
    if isinstance(stored, dict):
        for key, raw in stored.items():
            if key in rules and isinstance(raw, dict):
                for field in ("bench", "bench_value", "watch_gap", "warn_gap"):
                    if field in raw:
                        rules[key][field] = raw[field]
    # 存储被手改坏时不能让页面起不来：非法的字段按默认值走
    for key, rule in rules.items():
        if rule["bench"] not in _board(key)["modes"]:
            rule["bench"] = DEFAULT_RULES[key]["bench"]
        if rule["bench"] == BENCH_FIXED and not _is_num(rule["bench_value"]):
            # 文件被手改成「自定义」却没填数：整条退回默认基准，而不是拿 0 去比 ——
            # 拿 0 比的话任何数都「正常」，页面看着没事，实际上是判定失效。
            rule["bench"] = DEFAULT_RULES[key]["bench"]
            rule["bench_value"] = DEFAULT_RULES[key]["bench_value"]
        if not (_is_num(rule["watch_gap"]) and _is_num(rule["warn_gap"])) or not (
            0 <= float(rule["watch_gap"]) < float(rule["warn_gap"]) <= MAX_GAP
        ):
            rule["watch_gap"] = DEFAULT_RULES[key]["watch_gap"]
            rule["warn_gap"] = DEFAULT_RULES[key]["warn_gap"]
    return rules


def get(key: str) -> dict[str, Any]:
    return load().get(key) or copy.deepcopy(DEFAULT_RULES[key])


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _clean_one(key: str, raw: Any, base: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """校验并规整一条规则。返回 (规则, 错误)。错误是要直接给人看的中文。"""
    board = _board(key)
    if not isinstance(raw, dict):
        return None, f"{board['title']}：规则必须是对象。"

    rule = dict(base)

    bench = raw.get("bench", rule["bench"])
    if bench not in board["modes"]:
        allowed = "、".join(MODE_LABELS[m] for m in board["modes"])
        return None, f"{board['title']}：跟什么比只能选 {allowed}。"
    rule["bench"] = bench

    if bench == BENCH_FIXED:
        value = raw.get("bench_value", rule.get("bench_value"))
        if not _is_num(value):
            return None, f"{board['title']}：选了自己定一条线，得填一个数。"
        value = float(value)
        if not (0 < value <= 1000):
            return None, f"{board['title']}：这条线要在 0—1000 之间。"
        rule["bench_value"] = round(value, 2)
    else:
        # 非自定义模式下 bench_value 不参与判定，存 null 免得读的人以为它有用
        rule["bench_value"] = None

    watch = raw.get("watch_gap", rule["watch_gap"])
    warn = raw.get("warn_gap", rule["warn_gap"])
    if not _is_num(watch) or not _is_num(warn):
        return None, f"{board['title']}：标红线要填数字。"
    watch, warn = float(watch), float(warn)
    if watch < 0:
        return None, f"{board['title']}：关注线不能是负数（0 表示一落后就关注）。"
    if warn > MAX_GAP:
        return None, f"{board['title']}：标红线最多 {MAX_GAP:g} 个百分点。"
    if watch >= warn:
        return None, f"{board['title']}：关注线要小于标红线（现在 {watch:g} ≥ {warn:g}）。"
    rule["watch_gap"] = round(watch, 2)
    rule["warn_gap"] = round(warn, 2)
    return rule, ""


def set_rules(patch: Any, by: str = "") -> dict[str, Any]:
    """改阈值。`patch` 只带要改的板块，其余保持不动。

    为什么不是「整份替换」：五张卡的设置界面一次会提交全部，但接口不该假设
    调用方都这样 —— 只调一张卡的脚本传一个 key 就该能跑通。缺的键沿用当前值，
    结果依然是幂等的（同一份 patch 重复提交，结果一样）。

    全有或全无：任何一条不合法就整份不写。半份规则生效比不生效更难查 ——
    用户会看到「我明明没改重大项目，它怎么变了」。
    """
    if not isinstance(patch, dict) or not patch:
        return {"ok": False, "error": "没有要改的阈值。"}

    current = load()
    merged = copy.deepcopy(current)
    for key, raw in patch.items():
        if key not in DEFAULT_RULES:
            return {"ok": False, "error": f"没有这个板块：{key}。"}
        rule, err = _clean_one(key, raw, current[key])
        if err:
            return {"ok": False, "error": err, "field": key}
        merged[key] = rule

    doc = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_by": by or "",
        "rules": merged,
    }
    store.write(STORE_NAME, doc)
    return {"ok": True, **view()}


def reset(by: str = "") -> dict[str, Any]:
    """恢复默认：写一张**空规则表**，不把默认值抄进去。

    和 people.set_watch 同一个道理 —— 留一份写死的默认值会盖住以后对默认表的
    调整，改默认值的人会发现「改了却不生效」。空表走 `load()` 的合并逻辑，
    默认值改了立刻对所有人生效；`updated_at / updated_by` 仍然留着，
    审计能回答「谁在什么时候恢复过默认」。
    """
    doc = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_by": by or "",
        "rules": {},
    }
    store.write(STORE_NAME, doc)
    return {"ok": True, **view()}


def view() -> dict[str, Any]:
    """接口要的形状：当前规则 + 默认值 + 可编辑的板块清单。

    默认值一并给出，前端才能对每一行算出「这一项是不是改过」，也才能把
    「恢复默认」按成真正的默认值 —— 不必在前端再抄一份 6.5 / 95 这种数。
    """
    doc = _stored()
    cur = load()
    boards: list[dict[str, Any]] = []
    for meta in BOARDS:
        key = meta["key"]
        rule = cur[key]
        base = DEFAULT_RULES[key]
        boards.append(
            {
                "key": key,
                "title": meta["title"],
                "code": meta["code"],
                "kind": meta["kind"],
                "unit": meta["unit"],
                "modes": [{"value": m, "label": MODE_LABELS[m]} for m in meta["modes"]],
                "rule": dict(rule),
                # 只比这四个字段：以后加字段不会让「已改过」的标记误亮
                "customized": any(rule[f] != base[f] for f in ("bench", "bench_value", "watch_gap", "warn_gap")),
            }
        )
    return {
        "rules": cur,
        "defaults": defaults(),
        "boards": boards,
        "max_gap": MAX_GAP,
        "updated_at": doc.get("updated_at") or "",
        "updated_by": doc.get("updated_by") or "",
        "customized": any(b["customized"] for b in boards),
    }
