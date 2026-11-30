"""个人工作台 · 关注指标的警戒线。

和城市罗盘的阈值（core/compass_rules.py）刻意分成两套，不是重复实现：

- **罗盘阈值**是市领导给全市定的一条判定口径，五张板块卡共用一份，全局唯一。
  它回答的是「这一项放在全市盘子里，算不算落后」。
- **警戒线**是「我关注这一项时，掉到多少我要知道」，按人存、按指标存。
  两个人看同一个数，可以各自画各自的线 —— 那正是个人工作台的意思。

同一个指标在两处可能给出不同结论，这不矛盾：一个问的是全市考核，一个问的是
我自己的提醒。为了不让两套混在一起，界面上只在关注卡（个人区域）出现警戒线，
罗盘卡上不出现；文案也一直带「警戒线」三个字。

**只设一条线，不分关注/预警两级。** 罗盘卡上用 pct 描述「落后多少」很自然，因为
五张卡量的都是完成率；关注指标里有亿元、项、户，「落后 3 亿元算关注、5 亿元算预警」
这种分级对不同量纲的指标没有共同含义，也多一层没人配的旋钮。一条线 + 一句
「低于/高于警戒线多少」，是这张卡能说清楚的上限。

判定方向取自指标字典的 `direction`：失业率这类 `negative` 指标是**高于**线才报。

存储形状（data/watch_limits.json）：

    {"people": {"mayor": {"TZ_12345_CLOSURE": {"line": 96.0,
                                              "updated_at": "2026-11-30 10:02:11"}}}}

只存设过线的，没设的指标不占位 —— 读的时候按「没有线」处理。
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import mockdata as md  # noqa: E402  （core/metrics 在 sys.path 上，和 people.py 同一套）
import people  # noqa: E402
import store

STORE_NAME = "watch_limits"


def _doc() -> dict[str, Any]:
    doc = store.read(STORE_NAME, {}) or {}
    if not isinstance(doc, dict):
        doc = {}
    ppl = doc.get("people")
    return {"people": ppl if isinstance(ppl, dict) else {}}


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def all_of(pid: str | None) -> dict[str, dict[str, Any]]:
    """这个人设过的全部警戒线：{code: {line, updated_at}}。"""
    key = people.resolve(pid)
    mine = _doc()["people"].get(key)
    if not isinstance(mine, dict):
        return {}
    # 指标字典里删过的 code 不该继续生效（否则会去判一个取不到数的指标）
    return {
        code: dict(v)
        for code, v in mine.items()
        if code in md.METRICS and isinstance(v, dict) and _is_num(v.get("line"))
    }


def line_of(pid: str | None, code: str) -> float | None:
    hit = all_of(pid).get(code)
    return float(hit["line"]) if hit else None


def set_line(pid: str | None, code: str, line: Any) -> dict[str, Any]:
    if code not in md.METRICS:
        return {"ok": False, "error": f"没有这个指标：{code}。警戒线只能设在已注册的指标上。"}
    if not _is_num(line):
        return {"ok": False, "error": "警戒线要填一个数字。"}
    key = people.resolve(pid)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _write(doc: dict[str, Any]) -> dict[str, Any]:
        ppl = doc.setdefault("people", {})
        mine = ppl.setdefault(key, {})
        mine[code] = {"line": float(line), "updated_at": stamp}
        return doc

    store.update(STORE_NAME, _write, {"people": {}})
    return {"ok": True, "person": key, "code": code, "line": float(line), **view(key)}


def clear(pid: str | None, code: str | None = None) -> dict[str, Any]:
    """删掉某一条，code 传空就删这个人的全部。"""
    key = people.resolve(pid)

    def _write(doc: dict[str, Any]) -> dict[str, Any]:
        ppl = doc.setdefault("people", {})
        mine = ppl.get(key)
        if not isinstance(mine, dict):
            return doc
        if code:
            mine.pop(code, None)
        else:
            mine.clear()
        # 清空了就把这个人整条删掉，别留一个空对象冒充"配过但没内容"
        if not mine:
            ppl.pop(key, None)
        return doc

    store.update(STORE_NAME, _write, {"people": {}})
    return {"ok": True, "person": key, "cleared": code or "all", **view(key)}


def view(pid: str | None) -> dict[str, Any]:
    limits = all_of(pid)
    return {
        "person": people.resolve(pid),
        "limits": limits,
        "count": len(limits),
    }
