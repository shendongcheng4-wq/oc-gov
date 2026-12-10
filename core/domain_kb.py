"""参谋域 ↔ 分类库的换算。

一个地方回答两个问题：这个域对应的库**叫什么**、**怎么建**。导入器、迁移脚本、
清单页都走这里 —— 三处各写一份 `by_id(...)["label"]`，改一个域的名字时就会
有一处忘改，清单里随即出现两个同义 chip。

库名直接用域的中文名（「经济运行」），`kind` 用域 id（`economy`）。两者同时
挂在库上：`kind` 是清单页合并 chip 的键，`label` 是人看的名字，`experts.domain.
bases` 绑的是库名 —— 人要在面板里认得出绑的是哪个域。
"""

from __future__ import annotations

import domain_router
import rag

_DESC = "{label}：按参谋域归类的政策原文、制度与解读"


def label(domain_id: str) -> str:
    """域 id → 中文名。认不出的 id 一律当综合：宁可显示「综合政策」，
    也不要在清单页造一个没有名字的 chip。"""
    dom = domain_router.by_id(domain_id) or domain_router.by_id(domain_router.GENERAL["id"])
    return str(dom["label"])


def name(domain_id: str) -> str:
    """域 id → 分类库名。库名与域中文名同字，改一处即全改。"""
    return label(domain_id)


def base_for(domain_id: str) -> dict:
    """取这个域的分类库，没有就建。"""
    did = domain_router.resolve(domain_id) or domain_router.GENERAL["id"]
    dom = domain_router.by_id(did) or domain_router.by_id(domain_router.GENERAL["id"])
    return rag.ensure_base(
        str(dom["label"]),
        _DESC.format(label=dom["label"]),
        kind=str(dom["id"]),
        label=str(dom["label"]),
    )


def route(title: str, body: str = "", *, forced: str = "", create: bool = True) -> tuple[dict, dict | None]:
    """判域并取库，返回 `(判定结果, 分类库)`。

    导入器要的总是这两样，分两步写会各写一遍「判不出来怎么办」。人工指定
    认不出来时**抛错**：让人写错的 `domain` 静默落进综合，比直接报错糟得多。

    `create=False` 供 `--dry-run` 用：只判域、不建库 —— 干跑顺手在数据目录里
    建出七个空库，是最容易被当成「已经迁过了」的那种脏。
    """
    got = domain_router.classify(title, body, forced=forced)
    if got.get("bad_forced"):
        raise ValueError(f"认不出参谋域：{got['bad_forced']}")
    return got, (base_for(got["id"]) if create else None)
