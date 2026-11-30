"""出厂默认关注 —— 每个身份「默认看哪几项指标」。

内置默认表是 `people.DEFAULT_WATCH`（代码里那张四行的表）。这份文件只存**覆盖**：
配过的身份读覆盖，没配过的仍走内置表。所以「恢复默认」是删掉这个身份的覆盖键，
而不是抄一份内置值写进文件 —— 抄一份会把以后对内置表的调整盖住，改内置表的人
会发现「改了却不生效」（`compass_rules.reset` / `people.set_watch` 是同一个坑）。

存储形状（data/watch_defaults.json）：

    {"updated_at": "...", "updated_by": "mayor",
     "people": {"mayor": ["GDP_TOTAL", "GY_VA_GROWTH"], ...}}

**默认只决定「新看的人先看到什么」**，不覆盖已经自己挑过关注的人：
`people.watch_of()` 先看这个人有没有存过 watch，存过就用存的。这条边界很重要，
否则管理员改一次出厂默认，会把所有人手动加的关注一起冲掉。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import store

STORE_NAME = "watch_defaults"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _doc() -> dict[str, Any]:
    doc = store.read(STORE_NAME, {})
    return doc if isinstance(doc, dict) else {}


def overrides() -> dict[str, list[str]]:
    """所有身份的覆盖表。死指标（指标字典里已删的）在这里就滤掉，

    否则界面上会显示一个点不开的编号 —— 和 `people.watch_of()` 同一个处理。
    """
    import mockdata as md

    people = _doc().get("people")
    if not isinstance(people, dict):
        return {}
    out: dict[str, list[str]] = {}
    for pid, codes in people.items():
        if isinstance(codes, list) and all(isinstance(c, str) for c in codes):
            out[str(pid)] = [c for c in codes if c in md.METRICS]
    return out


def defaults_of(pid: str, builtin: list[str]) -> list[str]:
    """该身份生效的出厂默认。没配过就返回调用方给的内置表。"""
    got = overrides().get(pid)
    return list(got) if got is not None else list(builtin)


def view(pid: str, builtin: list[str]) -> dict[str, Any]:
    """界面要的三样东西：现在生效的、内置那份、有没有被改过。

    三个一起给是必须的：「恢复默认」要显示回哪儿去，只给生效值的话，
    界面上那个按钮按下去之前没人知道会变成什么。
    """
    got = overrides().get(pid)
    return {
        "person": pid,
        "codes": list(got) if got is not None else list(builtin),
        "builtin": [c for c in builtin],
        "customized": got is not None,
        "updated_at": _doc().get("updated_at") or "",
        "updated_by": _doc().get("updated_by") or "",
    }


def save(pid: str, codes: Any, builtin: list[str], by: str = "", limit: int = 8) -> dict[str, Any]:
    """整份替换某身份的出厂默认。

    用整份替换而不是 add/remove：前端本来就有完整列表，整份写是幂等的；
    add/remove 在并发点两次时会加两遍（`people.set_watch` 同样的理由）。
    """
    import mockdata as md

    if not isinstance(codes, list):
        return {"ok": False, "error": "codes 必须是数组。"}

    clean: list[str] = []
    for raw in codes:
        code = str(raw or "").strip()
        if not code:
            continue
        if code not in md.METRICS:
            return {"ok": False, "error": f"没有注册这个指标：{code}。只能关注已注册指标。"}
        if code not in clean:
            clean.append(code)

    # 空表一律拒。唯一的例外是「内置表本来就是空」的身份（单位账号刻意没有默认关注）：
    # 那种身份清空等于没配，拦下来只会让人以为坏了。
    if not clean and builtin:
        return {"ok": False, "error": "出厂默认至少要留一项 —— 空表等于让新看的人对着一片空白。"}
    if len(clean) > limit:
        return {"ok": False, "error": f"最多关注 {limit} 个指标，收到 {len(clean)} 个。"}

    def _apply(doc: Any) -> dict[str, Any]:
        doc = doc if isinstance(doc, dict) else {}
        people = doc.get("people") if isinstance(doc.get("people"), dict) else {}
        people[pid] = clean
        return {
            "updated_at": _now(),
            "updated_by": by or "",
            "people": people,
        }

    store.update(STORE_NAME, _apply, {})
    return {"ok": True, **view(pid, builtin)}


def reset(pid: str, builtin: list[str], by: str = "") -> dict[str, Any]:
    """恢复内置默认：删掉这个身份的覆盖键，不写一份内置值进去。"""
    def _drop(doc: Any) -> dict[str, Any]:
        doc = doc if isinstance(doc, dict) else {}
        people = doc.get("people") if isinstance(doc.get("people"), dict) else {}
        people.pop(pid, None)
        return {
            "updated_at": _now(),
            "updated_by": by or "",
            "people": people,
        }

    store.update(STORE_NAME, _drop, {})
    return {"ok": True, "reset": True, **view(pid, builtin)}
