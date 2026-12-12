"""条款库：把法规原文拆到「条」，检索能答到「第几条」。

与 `rag.py` 的分工：

- `rag.py` 处理「一份文件」，切块是 800 字的滑动窗口 —— 它回答的是「这段原文在
  哪份文件里」，适合汇报材料、公报、统计表这类没有条文结构的文档。
- 本模块处理「一部法规」，切分单位是**条**。问「申请公开多久答复」，答案不是
  某份文件里的 800 字，而是《政府信息公开条例》第三十三条；引用要能写到条，
  才能被拿去核对、被写进公文。

为什么不能只靠切块：条文是按「条」生效的。同样一段话落在第八条还是第三十三条，
法律后果完全不同；800 字窗口会把相邻三条混进同一块，引用时只能含糊地说「条例
里有规定」。所以这里单独解析、单独存、单独检索。

## 边界（写在这里，免得以后当成 bug 修）

- **不做法律推理**。只负责「找到条文原文 + 说清是哪一条」，是否适用由人判断。
- **不改写条文**。解析只做分段与编号识别，正文一个字都不动；解析失败就整本拒收，
  不做「尽力而为」的拼接 —— 条文错一个字比找不到更糟。
- **时效按文件级管**，不做到条级。一部条例被修订，整本换新；没有「某条单独失效」
  这种场景（真有的话是修正案，应该作为新文件入库）。

## 存储

`data/law.json`，和项目其余部分一样走 core/store.py：能手工看、能 git diff。
一部条例 56 条大约 30KB，几十部在几 MB 量级，整份读写的代价可以忽略。真要装
上千部再按书拆文件，届时 `_state()` 是唯一要改的地方。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any

import rag  # 只借 norm_date / validity 两个纯函数，不触发检索逻辑
import store

FILE = "law"

# 中文数字（条号、章号）。公文里的条号最大到「第一百二十条」这个量级，
# 千位用不上，但多认一个不花钱，省得将来遇到《民法典》那种 1260 条的法规。
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUM = "零〇一二三四五六七八九十百千两"

# 条、章、节的起始行。行首可能有缩进（公文常缩两个全角空格），
# 条号后面可能紧跟全角空格，也可能是正文直接接上。
_ARTICLE_RE = re.compile(rf"^第([{_CN_NUM}]+)条[\s　]*(.*)$")
_CHAPTER_RE = re.compile(rf"^第([{_CN_NUM}]+)(章|节)[\s　]*(.*)$")
# 「第X条」出现在问句里：用户可能直接问「第三十三条怎么规定」
_ASK_ARTICLE_RE = re.compile(rf"第([{_CN_NUM}]+)条")


def cn_number(text: str) -> int:
    """中文数字转整数：二十三 → 23，一百零五 → 105，十 → 10。

    解析不出来的返回 0，由调用方当作「没认出条号」处理 —— 不猜。
    """
    s = str(text or "").strip()
    if not s:
        return 0
    total = 0
    num = 0
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            total += (num or 1) * _CN_UNITS[ch]
            num = 0
        else:
            return 0
    return total + num


# 网页正文尾巴上的栏目导航。门户站的法规页在「第五十六条」之后紧跟着「解读」
# 「登录」「注册」和几条相关链接，parser 分不清它们和条文（都是短行），会把
# 它们并进最后一条里 —— 引用条文时后面拖着「登录 注册」是不能接受的。
# 判据：独立成行的导航词，或这几类前缀。真正的条文不会长成这样。
_TAIL_NOISE = {
    "解读", "登录", "注册", "打印", "关闭", "分享", "返回顶部",
    "扫一扫在手机打开当前页", "网站地图", "上一篇", "下一篇",
}
_TAIL_NOISE_RE = re.compile(
    r"^(相关(稿件|链接|阅读|报道|文章)|【?字体[：:]|扫一扫|主办单位|版权所有|"
    r"中华人民共和国中央人民政府|中国政府网)"
)

# 施行条款是法规的最后一条，写法高度固定：「本条例自2020年1月1日起施行」。
# 见到它就此收尾 —— 后面那些「首部针对…的法规出台」「李克强主持召开…」「登录 注册」
# 是网页的推荐位，词表穷举不过来（每份文件的推荐位都不一样）。这不是猜结构，
# 是利用「施行日期必须写在最后」这条立法惯例。
_END_OF_TEXT_RE = re.compile(
    r"^本(条例|法|办法|规定|细则|决定|意见)自.*(施行|实施|执行)"
)


def _clean(line: str) -> str:
    """一行里的全角空格压成半角、首尾去空白。正文内部的空格保留（人名、日期要用）。"""
    return str(line or "").replace("\u3000", " ").strip()


def _compact(title: str) -> str:
    """标题里的空格全去掉。「总　　则」是排版对齐用的，读起来不该带一堆空格。"""
    return re.sub(r"\s+", "", str(title or ""))


def parse(text: str) -> dict[str, Any]:
    """把法规全文解析成 {preamble, chapters, articles}。

    解析规则只有一条：**条文以「第X条」开头，其余行都算上一条的续行（款）**。
    章、节标题单独切出来挂到后续的条上，用来做「第几章第几条」的定位。

    整篇认不出任何一条时抛 ValueError（附上前 60 字），不返回空壳 —— 空壳会被
    当成「解析成功但没内容」入库，之后谁也说不清是解析坏了还是文件本来就没条文。
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [_clean(x) for x in raw.split("\n")]
    lines = [x for x in lines if x]

    articles: list[dict[str, Any]] = []
    chapters: list[dict[str, Any]] = []
    preamble: list[str] = []
    cur: dict[str, Any] | None = None
    chap: dict[str, Any] | None = None
    sect: str = ""

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        paras = [p for p in cur.pop("_paras") if p]
        cur["paragraphs"] = paras
        cur["text"] = "\n".join(paras).strip()
        cur["chapter_index"] = next(
            (i for i, c in enumerate(chapters) if c["no"] == cur["chapter_no"]), -1
        )
        cur["chapter_title"] = chap["title"] if chap else ""
        cur["section_title"] = cur.pop("_sect", "")
        articles.append(cur)
        cur = None

    for line in lines:
        # 正文结束后的栏目导航：遇到就停，后面的行一律不看
        if line in _TAIL_NOISE or _TAIL_NOISE_RE.match(line):
            break
        m_chap = _CHAPTER_RE.match(line)
        if m_chap:
            flush()
            kind = m_chap.group(2)
            no = cn_number(m_chap.group(1))
            title = _compact(m_chap.group(3))
            # 节是章的细分。存成同一条链，章号不变，只多一个节标题 ——
            # 引用粒度到条就够，节只用于阅读时显示层级。
            if kind == "章":
                chap = {"no": no, "no_cn": f"第{m_chap.group(1)}章", "title": title, "sections": []}
                chapters.append(chap)
                sect = ""
            elif chap is not None:
                chap["sections"].append({"no": no, "title": title})
                # 节标题要挂到条上：条文本里常常没有节名，而人恰恰按节名提问
                # （「简易程序什么情况下适用」——第五十一条通篇不提「简易程序」，
                # 只有第二节叫这个名字）。不挂就永远搜不到。
                sect = title
            continue

        m_art = _ARTICLE_RE.match(line)
        if m_art:
            no = cn_number(m_art.group(1))
            if no <= 0:
                # 认不出条号就别当条文头部处理 —— 宁可把这一行并进上一款，
                # 也不要在库里造一条编号为 0 的假条文
                if cur is not None:
                    cur["_paras"].append(line)
                continue
            flush()
            cur = {
                "no": no,
                "no_cn": f"第{m_art.group(1)}条",
                "chapter_no": chap["no"] if chap else 0,
                "_sect": sect,
                "_paras": [m_art.group(2)] if m_art.group(2) else [],
            }
            # 施行条款与条号同一行（「第七十二条　本条例自…起施行」）：这就是最后一条
            if cur["_paras"] and _END_OF_TEXT_RE.match(cur["_paras"][0]):
                flush()
                break
            continue

        if cur is not None:
            cur["_paras"].append(line)
            if _END_OF_TEXT_RE.match(line):
                flush()
                break
        elif not chapters:
            preamble.append(line)
        # 章标题之后、第一条之前的行（很少见）直接丢弃：它们是排版残留

    flush()
    # 解析不出条的残片（no == 0）不留在正文里：它们是「第X条」认错行的产物
    articles = [a for a in articles if a.get("no", 0) > 0 and a.get("text")]
    if not articles:
        raise ValueError(f"没有认出任何一条条文：{(raw or '')[:60]!r}")

    # 章的范围（从第几条到第几条），供目录与「共几章几条」显示
    for i, c in enumerate(chapters):
        mine = [a["no"] for a in articles if a.get("chapter_no") == c["no"]]
        c["from"], c["to"] = (min(mine), max(mine)) if mine else (0, 0)
        c["article_count"] = len(mine)

    # 目录里的章标题会被当成真的章。门户页在正文前先列一遍「第一章…第七章」，
    # 解析器逐行看，分不出这是目录还是正文 —— 结果章节表里每章出现两次，
    # 阅读视图的目录跟着重复一遍（行政处罚法 8 章会显示成 16 章）。
    # 判据是「章下有没有条文」：目录那批一条都没有，正文那批有。同号只留挂条文的。
    keep: dict[int, dict[str, Any]] = {}
    for c in chapters:
        prev = keep.get(c["no"])
        if prev is None or (c["article_count"] > 0 and prev["article_count"] == 0):
            keep[c["no"]] = c
    if len(keep) != len(chapters):
        chapters = [c for c in chapters if keep.get(c["no"]) is c]
        for a in articles:
            a["chapter_index"] = next(
                (i for i, c in enumerate(chapters) if c["no"] == a["chapter_no"]), -1
            )

    return {"preamble": preamble, "chapters": chapters, "articles": articles}


# ── 存储 ──────────────────────────────────────────────────────────────────

# law.json 有 7 MB 上下：一次知识库问句要按命中取 6 次书，每次取都要把整份
# 解析一遍，加上 search 自己那两次 —— 实测单次解析 24 ms，光解析就上百毫秒。
# 按 (mtime, size) 缓存整份解析结果；写路径（delete / repoint / 导入）改完文件
# mtime 就变，下一次调用自然重读，不需要谁记得来清缓存。
_STATE: dict[str, Any] = {"key": None, "doc": None}
# 条文二字组（BM25 的语料）缓存：6920 条、每条要过一遍 replace/切片，实测一次
# 160 ms，而条文只在改库时变。跟着 _STATE 的文件 key 走，写路径清 _STATE 时一并清。
_BG: dict[str, Any] = {"key": None, "by_book": {}}


def _state_key() -> tuple[int, int] | None:
    try:
        st = store.path_of(FILE).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _drop_state_cache() -> None:
    """写完之后主动作废：Windows 上 mtime 粒度粗，同一毫秒内改两次可能撞同一把钥匙。"""
    _STATE["key"] = None
    _STATE["doc"] = None
    _BG["key"] = None
    _BG["by_book"].clear()


def _state() -> dict[str, Any]:
    key = _state_key()
    if key is not None and _STATE["key"] == key and isinstance(_STATE["doc"], dict):
        return _STATE["doc"]
    raw = store.read(FILE)
    if not isinstance(raw, dict) or not isinstance(raw.get("books"), list):
        raw = {"version": 1, "books": []}
        store.write(FILE, raw)
    raw.setdefault("version", 1)
    raw.setdefault("books", [])
    # 刚补写过空库的话，key 要按写完之后的状态重取，否则下一次调用还会白解析一遍
    _STATE["key"] = _state_key()
    _STATE["doc"] = raw
    return raw


def list_books() -> list[dict[str, Any]]:
    """书目清单（不含条文，几百 KB 的正文不该塞进清单接口）。"""
    out = []
    for b in _state()["books"]:
        out.append(
            {
                "id": b["id"],
                "title": b["title"],
                "doc_no": b.get("doc_no") or "",
                "issuer": b.get("issuer") or "",
                "level": b.get("level") or "",
                "chapter_count": len(b.get("chapters") or []),
                "article_count": len(b.get("articles") or []),
                "validity": rag.validity(b),
                "kb_id": b.get("kb_id") or "",
                "doc_id": b.get("doc_id") or "",
                # 原文链接：采集入库时写着，界面上「查看原文」要用，政策解读
                # 与原文配对时也靠它（两边各存一份网址，比存 id 稳 —— 重建
                # 索引会换 id，网址不会）。
                "source_url": b.get("source_url") or "",
                "created_at": b.get("created_at"),
            }
        )
    return out


def get_book(book_id: str) -> dict[str, Any] | None:
    for b in _state()["books"]:
        if b["id"] == book_id:
            return b
    return None


def find_by_title(title: str) -> dict[str, Any] | None:
    """按书名找书。两边都要剥《》—— 只剥问的那一侧，库里的书名带着书名号，
    永远匹配不上，`--keep` 就成了摆设（同一部法每采一次加一本）。
    """
    t = _compact(title).replace("《", "").replace("》", "")
    for b in _state()["books"]:
        if _compact(b["title"]).replace("《", "").replace("》", "") == t:
            return b
        if _compact(b.get("short") or "").replace("《", "").replace("》", "") == t:
            return b
    return None


def find_by_source(url: str) -> dict[str, Any] | None:
    """按原文网址找书。

    同一份文件可能以两种名字出现：正文是《X 办法》，但列表页给的是
    「市政府关于印发《X 办法》的通知」。按书名去重挡不住这种，按网址可以 ——
    网址是这份稿子的身份，标题只是它的外衣。
    """
    want = str(url or "").strip().rstrip("/")
    if not want:
        return None
    for b in _state()["books"]:
        if str(b.get("source_url") or "").strip().rstrip("/") == want:
            return b
    return None


_STRIPPABLE_PREFIX = ("中华人民共和国",)


def display_short(book: dict[str, Any]) -> str:
    """界面上书名怎么显示：能省才省，省出歧义就露全名。

    `short` 是**检索别名**（用户口中的「建筑垃圾管理办法」「行政处罚法」都要能对上），
    不等于**引用书名**。两件事混在一起会出事：

    - 「中华人民共和国行政处罚法 → 行政处罚法」：全国只有这一部，省掉国名前缀不产生歧义；
    - 「溧阳市建筑垃圾管理办法 → 建筑垃圾管理办法」：常州市另有《常州市建筑垃圾管理办法》，
      省掉地名后指向就不唯一了；
    - 「江苏省行政规范性文件管理规定 → 江苏省规范性文件管理规定」：少一个「行政」，
      恰好是 2022 年已废止的省政府令第54号的旧名 —— 这不是简称，是改成了另一部法。

    所以只有「全名去掉国名前缀正好等于 short」才用简称，其余一律用全名。
    """
    s = str(book.get("short") or "").strip()
    t = str(book.get("title") or "").strip()
    if not s:
        return t
    if s == t:
        return t
    if t.endswith(s) and t[: len(t) - len(s)] in _STRIPPABLE_PREFIX:
        return s
    return t


def add_book(
    *,
    title: str,
    text: str,
    doc_no: str = "",
    issuer: str = "",
    level: str = "",
    short: str = "",
    effective_from: Any = None,
    effective_to: Any = None,
    superseded_by: str = "",
    source_url: str = "",
    source_name: str = "",
    kb_id: str = "",
    doc_id: str = "",
    replace: bool = False,
) -> dict[str, Any]:
    """解析并入库一部法规。同名书默认拒绝，`replace=True` 时整本替换。

    返回书目（含章节与条数），不含条文 —— 调用方要条文自己 `get_book`。
    """
    title = str(title or "").strip()
    if not title:
        raise ValueError("法规名称不能为空")
    parsed = parse(text)
    no = str(doc_no or "").strip()
    if replace:
        for b in _state()["books"]:
            if _compact(b["title"]).replace("《", "").replace("》", "") == _compact(title).replace("《", "").replace("》", ""):
                delete_book(b["id"])
                break
    elif find_by_title(title) is not None:
        raise ValueError(f"《{title}》已在库中（要覆盖请用 replace）")

    since = rag.norm_date(effective_from)
    until = rag.norm_date(effective_to)
    if since and until and until < since:
        raise ValueError("废止日期早于施行日期，这两栏是不是填反了")

    book = {
        "id": _new_id("law"),
        "title": title,
        "short": str(short or "").strip(),
        "doc_no": no[:80],
        "issuer": str(issuer or "").strip()[:80],
        "level": str(level or "").strip()[:40],
        "effective_from": since,
        "effective_to": until,
        "superseded_by": str(superseded_by or "").strip()[:80],
        "source_url": str(source_url or "").strip(),
        "source_name": str(source_name or "").strip()[:80],
        "kb_id": str(kb_id or ""),
        "doc_id": str(doc_id or ""),
        "created_at": int(time.time()),
        "preamble": parsed["preamble"],
        "chapters": parsed["chapters"],
        "articles": parsed["articles"],
    }

    def _do(state: dict[str, Any]) -> dict[str, Any]:
        state["books"].append(book)
        return state

    store.update(FILE, _do, {"version": 1, "books": []})
    _drop_state_cache()
    return {k: v for k, v in book.items() if k not in ("articles", "preamble", "chapters")} | {
        "chapter_count": len(book["chapters"]),
        "article_count": len(book["articles"]),
    }


def _new_id(prefix: str) -> str:
    import secrets

    return f"{prefix}_{secrets.token_hex(4)}"


def delete_book(book_id: str) -> bool:
    state = _state()
    keep = [b for b in state["books"] if b["id"] != book_id]
    if len(keep) == len(state["books"]):
        return False
    state["books"] = keep
    store.write(FILE, state)
    _drop_state_cache()
    return True


def repoint(book_id: str, kb_id: str, doc_id: str) -> dict[str, Any] | None:
    """改「读全文」的指向。

    法规原文可能搬库（按参谋域重新分家时），`kb_id / doc_id` 是法条条目与全文
    之间唯一的连线：不跟着改，界面上那个按钮就会跳到一个已经删掉的库。只动这两栏，
    条文与书目本身不重建 —— 重建会让 `law_xxx` 这个 id 变掉，引用了它的会话与
    材料全部失联。
    """
    state = _state()
    for book in state["books"]:
        if book["id"] != book_id:
            continue
        book["kb_id"] = str(kb_id or "")
        book["doc_id"] = str(doc_id or "")
        store.write(FILE, state)
        _drop_state_cache()
        return {k: v for k, v in book.items() if k not in ("articles", "preamble", "chapters")}
    return None


# ── 检索 ──────────────────────────────────────────────────────────────────
#
# 条文短（几十到几百字）、库小（几十部、几千条），不值得上向量库；但也不能只
# 做字面命中 —— 问「多久答复」而条文写的是「20 个工作日内予以答复」，二字组
# 能对上「答复」，问「能不能不给」就对不上了。所以两个信号相加：
#
#   覆盖率  问句的二字组有多少落在这一条里（含章标题，章名本身就是主题词）
#   条号    问句里点了「第X条」，那一条直接置顶（这是最确定的意图）
#
# 覆盖率之外还要求**命中个数 >= 2**：只对上一个「政府」就算相关，等于把整部
# 条例都当答案。这一条是照 knowledge.py 的既有教训抄的。

_STOP_PHRASES = (
    "请问", "帮我", "查一下", "查查", "看一下", "看看", "介绍一下", "讲讲", "说说",
    "是怎么", "怎么", "如何", "什么", "哪些", "哪个", "多少", "为什么", "为何",
    "是否", "有没有", "是不是", "能不能", "可以", "一下", "有关", "关于", "相关",
    "情况", "怎么样", "规定", "要求",
    # 问「多久」时的疑问词本身不指向任何一条，留在问句里只会稀释权重
    "多长时间", "多久", "几天", "什么时候",
)
_STOP_CHARS = set("的了吗呢吧啊呀哦么是在有和与及或就都也还很太更最把被让给对从向往于着过")

# 「多久能答复」这类问句的字面里没有「20 个工作日」，纯字面匹配会把只提到「答复」
# 的相邻条排到前面（实测第三十五条压在第三十三条之上）。这里加一条**窄口径**的
# 意图修正：问句在问时限、条文里有明确天数，那就加权。不是理解法律，只是把
# 「问时限」和「写着时限」这两件事对上，口径写死在这个正则里，不会外溢。
_ASK_WHEN_RE = re.compile(r"多久|多少天|多少日|多长时间|几天|多少个?工作日|什么时候|何时|时限|期限")
# 中文数字也要认：「二十日内作出决定」是行政许可法写时限的标准句式，只认阿拉伯
# 数字会让整部法里所有时限条文都拿不到这档加权。
_CN_NUM = "一二三四五六七八九十百千零〇两"
_DURATION_RE = re.compile(rf"(?:\d+|[{_CN_NUM}]+)\s*个?\s*(?:工作日|日|天|月|年)")
# 成文日期不是时限：「自2022年8月1日起施行」不该算作限条文，判断前先摘掉整串日期。
_FULL_DATE_RE = re.compile(rf"[{_CN_NUM}\d]{{2,4}}\s*年\s*[{_CN_NUM}\d]{{1,2}}\s*月\s*[{_CN_NUM}\d]{{1,2}}\s*日")


def _has_duration(text: str) -> bool:
    return bool(_DURATION_RE.search(_FULL_DATE_RE.sub("", str(text or ""))))


def _bigrams(text: str) -> set[str]:
    s = str(text or "")
    for p in _STOP_PHRASES:
        s = s.replace(p, " ")
    s = "".join(c for c in s if c not in _STOP_CHARS)
    s = re.sub(r"[\s\W_]+", "", s)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i: i + 2] for i in range(len(s) - 1)}


def _bigram_counts(text: str) -> dict[str, int]:
    """同一套切分，但保留出现次数。

    次数有用：第三十三条里「答复」出现三次，第三十条只出现一次，两条例行文都像
    「问答复」，靠词频才能把真正讲答复程序的那一条排前面。这就是 tf-idf 的 tf，
    没有它，长条文和短条文在同一个覆盖率上打平。
    """
    s = str(text or "")
    for p in _STOP_PHRASES:
        s = s.replace(p, " ")
    s = "".join(c for c in s if c not in _STOP_CHARS)
    s = re.sub(r"[\s\W_]+", "", s)
    out: dict[str, int] = {}
    if len(s) < 2:
        return {s: 1} if s else out
    for i in range(len(s) - 1):
        g = s[i: i + 2]
        out[g] = out.get(g, 0) + 1
    return out


def cite(hit: dict[str, Any]) -> str:
    """标准引用写法：『《中华人民共和国政府信息公开条例》第三十三条』。

    带书名号、带「第X条」（中文数字，和原文一致），这样粘进公文不用再改。
    """
    return f"《{hit.get('book_title') or ''}》{hit.get('no_cn') or ''}"


# ── 效力层级与地域 ────────────────────────────────────────────────────────
#
# 同一件事，国家法律、江苏省条例、常州市办法可能都有规定。库到几千条以后，
# 「都命中」时谁排前面不能靠 BM25 的毫厘之差：给每条命中标出层级与地域，
# 并提供过滤参数，让调用方按问题选（问「溧阳怎么办」看本地，问「依据」看上位法）。
# 默认不过滤，只做很小的适用性加成 —— 加成最多 4%，只影响接近平局的名次。
_LEVEL_RANK = {
    "法律": 5,
    "行政法规": 4,
    "地方性法规": 3,
    "地方政府规章": 2,
    "行政规范性文件": 1,
    "党内法规": 3,
}
_REGION_RANK = {"national": 0, "jiangsu": 1, "changzhou": 2, "liyang": 3}
_REGION_LABEL = {
    "national": "国家",
    "jiangsu": "江苏省",
    "changzhou": "常州市",
    "liyang": "溧阳市",
}
_REGION_KEYS = (("liyang", ("溧阳",)), ("changzhou", ("常州",)), ("jiangsu", ("江苏",)))


def level_rank(level: str) -> int:
    """效力层级的排序分：法律 5 > 行政法规 4 > 地方性法规 3 > 规章 2 > 规范性文件 1。"""
    return _LEVEL_RANK.get(str(level or "").strip(), 0)


def region_of(book: dict[str, Any] | None) -> str:
    """这部法规的地域：national / jiangsu / changzhou / liyang。

    先看标题再看制定机关：溧阳、常州、江苏是按「越具体越优先」排的，所以
    溧阳要在常州之前判 —— 「常州市溧阳市」这种写法不该被认成常州。
    认不出的一律按 national：没有地域信息的书，多半是国家法律法规。
    """
    book = book or {}
    title = str(book.get("title") or "")
    issuer = str(book.get("issuer") or "")
    for key, needles in _REGION_KEYS:
        if any(n in title or n in issuer for n in needles):
            return key
    return "national"


def region_label(book: dict[str, Any] | None) -> str:
    return _REGION_LABEL.get(region_of(book), "")


def _rank_boost(level: str, region: str) -> float:
    """适用性加成：地方越具体、层级越高，微调越大，封顶约 4%。

    只是「接近平局时」的先验，不改 BM25 的主次 —— 一条明显更相关的条文
    不该因为它是国家法律就被地方文件压下去。
    """
    return 1.0 + 0.01 * _REGION_RANK.get(region, 0) + 0.005 * (level_rank(level) - 3)


def _hit_payload(
    book: dict[str, Any],
    art: dict[str, Any],
    score: float,
    *,
    semantic: float = 0.0,
) -> dict[str, Any]:
    """把一条命中装成统一形状：时效降权、层级/地域加成都在这里做。

    BM25 命中与向量命中走同一个出口，避免两处各写一份、慢慢漂移。
    """
    v = rag.validity(book)
    # 已废止不剔除、只降权：用户问的可能就是那份旧文件。剔除看着干净，
    # 但系统会假装它不存在；降权让现行件排前，同时把「已废止」如实带出去。
    if v.get("stale"):
        score *= 0.55
    reg = region_of(book)
    score *= _rank_boost(book.get("level") or "", reg)
    return {
        "book_id": book["id"],
        "book_title": book["title"],
        "book_short": display_short(book),
        "doc_no": book.get("doc_no") or "",
        "level": book.get("level") or "",
        "level_rank": level_rank(book.get("level") or ""),
        "region": reg,
        "region_label": _REGION_LABEL.get(reg, ""),
        "region_rank": _REGION_RANK.get(reg, 0),
        "no": art.get("no"),
        "no_cn": art.get("no_cn") or "",
        "chapter_no": art.get("chapter_no") or 0,
        "chapter_title": art.get("chapter_title") or "",
        "section_title": art.get("section_title") or "",
        "text": art.get("text") or "",
        "paragraphs": art.get("paragraphs") or [],
        "score": round(score, 3),
        "semantic": round(float(semantic), 3),
        "cite": f"《{book['title']}》{art.get('no_cn') or ''}",
        "validity": v,
    }


# 混排权重：BM25 分先除以 0.8 截到 1，再与余弦加权。0.8 是这批语料里「强命中」
# 的大致起点（问「第三十三条」能到 1.0 以上，泛词命中多在 0.3–0.6）。
# 弱 BM25（0.39）+ 强向量（0.59）时向量胜出；强 BM25（0.92）仍压住一般向量命中。
_BM25_SCALE = 0.8
_W_BM25 = 0.45
_W_VEC = 0.55


def _rank_hits(
    query: str,
    raw_hits: list[tuple[dict[str, Any], dict[str, Any], float]],
    books: list[dict[str, Any]],
    asked_no: int,
) -> list[dict[str, Any]]:
    """把 BM25 原始分与向量余弦合成最终名次。

    没有向量索引时原样返回 BM25 分，行为与纯 BM25 完全一致 —— 降级不能改变
    已有排序，否则「模型没装」和「模型装坏了」看起来会是两套系统。
    """
    vec_map: dict[tuple[str, int], float] = {}
    try:
        import lawindex

        if lawindex.available():
            for item in lawindex.search(query, k=80):
                vec_map[(str(item.get("book_id") or ""), int(item.get("no") or 0))] = float(
                    item.get("score") or 0
                )
    except Exception:  # noqa: BLE001 —— 向量索引坏了不该连带 BM25 一起失败
        vec_map = {}
    if not vec_map:
        return [_hit_payload(book, art, score) for book, art, score in raw_hits]

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for book, art, score in raw_hits:
        key = (str(book["id"]), int(art.get("no") or 0))
        cos = vec_map.get(key, 0.0)
        hybrid = _W_BM25 * min(1.0, score / _BM25_SCALE) + _W_VEC * cos
        if asked_no and int(art.get("no") or 0) == asked_no:
            hybrid = max(hybrid, 1.0)
        out.append(_hit_payload(book, art, hybrid, semantic=cos))
        seen.add(key)

    # 字面完全没命中的语义候选：给 0.55×余弦的底分，低于正常 BM25 命中，
    # 但足以压过 0.3–0.4 的泛词命中（「申请之后多久有回音」就靠这条进前排）。
    allowed = {str(b["id"]): b for b in books}
    for (bid, no), cos in vec_map.items():
        if (bid, no) in seen:
            continue
        book = allowed.get(bid)
        if book is None:
            continue
        art = next((a for a in book.get("articles") or [] if int(a.get("no") or 0) == no), None)
        if art is None:
            continue
        out.append(_hit_payload(book, art, _W_VEC * cos, semantic=cos))
    return out


# 政务口语的固定说法：这些词在法规里几乎不会原样出现，但对应关系是确定的。
# 「材料不齐」在政务语境里就是「补正申请材料」，不是建筑工地的材料；向量会被
# 「材料」带到建筑法去，所以先改写再检索。只替换整句，不叠加 —— 叠加会把
# 「材料不齐全怎么办」稀释成一堆泛词，反倒把「补正」那条压下去（实测）。
_REWRITES = (
    (("材料不齐", "材料不全", "材料不完整"), "补正 申请"),
    (("回音", "回复", "答复时间"), "答复 工作日"),
)


def _rewrite(q: str) -> str:
    for keys, replacement in _REWRITES:
        if any(k in q for k in keys):
            return replacement
    return q


def search(
    query: str,
    *,
    limit: int = 6,
    book_id: str = "",
    level: str = "",
    region: str = "",
    only_valid: bool = False,
) -> list[dict[str, Any]]:
    """按条检索，返回条文级命中（每条带 cite）。

    `book_id` 非空时只在这一部里找（用户已经指明「条例第几条」时用）。

    `level` / `region` 非空时按效力层级、地域收窄；`only_valid=True` 排除已废止。
    默认都不过滤：地方问题往往要同时看上位法和本地规定，硬筛会漏依据。

    打分用 **BM25**（idf + 词频饱和 + 长度归一），不是简单的「对上了几个词」：

    - 「政府」「信息」「公开」这种词条条都有，靠它们算出的覆盖率全是 0.6 上下的
      平局，排序等于随机；「答复」「补正」只在少数几条出现，才真正指向某一条 → idf。
    - 第三十三条里「答复」出现三次，第三十条只有一次 → 词频要有用。
    - 但词频和长条文天然占便宜：第三十六条列了十几项，什么词都多一遍，纯 tf 会把
      它顶到所有问题前面 → 除以长度（BM25 的 b 项）把这一条拉回来。

    BM25 是信息检索里的老公式，参数 k1 / b 用惯例值，不针对这批数据调参 ——
    调参调出来的排序换个库就失效，反而说不清为什么。

    时效与层级：已废止的**不剔除、只乘 0.55**（用户可能就是问那份旧文件），
    现行有效件自然排前；层级与地域只做很小的适用性加成，并写进命中的字段，
    调用方要硬过滤就传 `level` / `region` / `only_valid`。

    语义召回：如果 `data/law_idx.sqlite` 存在（`tools/law_reembed.py` 按条建的
    向量），BM25 分（除以 0.8 截到 1）×0.45 与余弦×0.55 混排。这样「申请之后
    多久有回音」这种字面不沾边的问法能落到「20 个工作日答复」那一条；没有索引
    就原样用 BM25，排序与纯 BM25 一致 —— 降级不能改变已有行为。
    """
    raw = str(query or "").strip()
    if not raw:
        return []
    # 条号从原问句里取：改写会把「第三十条」这类限定词一起换掉，先记下来
    asked_no = 0
    m = _ASK_ARTICLE_RE.search(raw)
    if m:
        asked_no = cn_number(m.group(1))
    q = _rewrite(raw)
    q_bg = _bigrams(q)
    if not q_bg:
        return []

    # 问句里点了名的法规：整句里含有某部法的全名（或它的检索别名），就先把候选
    # 收窄到它。假设用户打得出全名 —— 「常州市节约用水管理办法对城镇水价怎么
    # 规定的」有十四个字是书名，只有「城镇水价怎么规定」才是问题，不先摘掉书名，
    # BM25 会被书名里的字主导，把「施行日期」「适用范围」那两条顶上来。
    #
    # 用**最长命中**：同时对上「优化营商环境条例」和「江苏省优化营商环境条例」
    # 时取后者，才不会把省级条例的问句答成国家条例。
    named: dict[str, Any] | None = None
    named_len = 0
    qt = _compact(raw)
    for b in _state()["books"]:
        if book_id and b["id"] != book_id:
            continue
        for cand in (b["title"], b.get("short") or ""):
            ct = _compact(cand)
            if len(ct) >= 4 and ct in qt and len(ct) > named_len:
                named, named_len = b, len(ct)

    # 书名里的字不参与打分。「按书名收窄」只管换不换库，不管权重 —— 收窄到
    # 《常州市节约用水管理办法》之后，「节约」「用水」这些书名自带的词仍是
    # 每一两条就有一个，占了问句十四个字里的十二个，真正的问题只剩「城镇水价」。
    # idf 在**这一部之内**压不住它们（全库都有的字，在单部里也是全有），只能从
    # 问句这侧剔掉。剔完至少留两个二字组，否则宁可不剔 —— 剔空了等于不检索。
    if named is not None:
        named_bg: set[str] = set()
        for _c in (named["title"], named.get("short") or ""):
            named_bg |= _bigrams(_c)
        rest = q_bg - named_bg
        if len(rest) >= 2:
            q_bg = rest

    # 先把候选条与它们的二字组摊平：idf 要跨条统计，不能边扫边算
    books = [b for b in _state()["books"] if not book_id or b["id"] == book_id]
    if named is not None:
        books = [named]
    if level:
        books = [b for b in books if str(b.get("level") or "") == str(level)]
    if region:
        books = [b for b in books if region_of(b) == str(region)]
    if only_valid:
        books = [b for b in books if rag.is_active(rag.validity(b))]
    pool: list[tuple[dict[str, Any], dict[str, Any], dict[str, int], frozenset[str], int, set[str], set[str]]] = []
    # 每条的二词组按书缓存：第一次算 160 ms，之后只做拼接。书/条文改了就换 key。
    # 章名/节名的二字组、词频集合、长度一起存：打分时每条都要用，现算是 1.4 万次
    # 切片 + 6920 次 set()，比缓存多花的这点内存贵得多。
    bg_key = _STATE.get("key")
    if _BG["key"] != bg_key:
        _BG["key"] = bg_key
        _BG["by_book"].clear()
    for book in books:
        bid = str(book.get("id") or "")
        items = _BG["by_book"].get(bid)
        if items is None:
            items = []
            for art in book.get("articles") or []:
                chap = str(art.get("chapter_title") or "")
                sect = str(art.get("section_title") or "")
                bg = _bigram_counts(f"{art.get('text') or ''} {chap} {sect}")
                if bg:
                    items.append((art, bg, frozenset(bg), sum(bg.values()), _bigrams(chap), _bigrams(sect)))
            _BG["by_book"][bid] = items
        for art, bg, bg_set, dl, chap_bg, sect_bg in items:
            pool.append((book, art, bg, bg_set, dl, chap_bg, sect_bg))
    if not pool:
        return []

    df: dict[str, int] = {}
    for _b, _a, _bg, bg_set, _dl, _c, _s in pool:
        for g in q_bg & bg_set:
            df[g] = df.get(g, 0) + 1
    total = len(pool)
    avgdl = sum(_dl for _b, _a, _bg, _s2, _dl, _c, _s in pool) / total or 1.0
    k1, b = 1.2, 0.75

    def idf(g: str) -> float:
        # +1 平滑：没出现过的组也会参与分母，避免「整库只此一条」时除零
        return math.log(1 + total / (1 + df.get(g, 0)))

    q_weight = sum(idf(g) for g in q_bg) or 1.0
    ask_when = bool(_ASK_WHEN_RE.search(q))
    raw_hits: list[tuple[dict[str, Any], dict[str, Any], float]] = []
    for book, art, bg, bg_set, dl, chap_bg, sect_bg in pool:
        inter = q_bg & bg_set
        norm = k1 * (1 - b + b * dl / avgdl)
        score = sum(
            idf(g) * (bg[g] * (k1 + 1)) / (bg[g] + norm) for g in inter
        ) / q_weight
        text = str(art.get("text") or "")
        # 章名本身就是主题词：「主动公开」既是第三章的章名，也是最常见的问法。
        # 问句把某个章名的大部分二字组都盖住时，这一章里的条文整体加权 —— 这不是
        # 猜，是用原文自己的层级做先验（章名是立法者写的分类标签）。
        if chap_bg:
            ratio = len(q_bg & chap_bg) / len(chap_bg)
            if ratio >= 0.5:
                score *= 1 + 0.3 * ratio
        # 节名同理，只是更细（「简易程序」是第二节的名字，不是章的）。
        # 权重给得比章低：节名短，两三个字全中更容易是巧合。
        if sect_bg:
            s_ratio = len(q_bg & sect_bg) / len(sect_bg)
            if s_ratio >= 0.5:
                score *= 1 + 0.25 * s_ratio
        if ask_when and _has_duration(text):
            # 不封顶。封过：条文的文本得分本来就能到 1.4，而这里 min(1.0, …) 把
            # 「审核一般不少于5个工作日」那条压到 1.0，反倒排在只反复出现「合法性审核」
            # 四个字、却没有任何时限的条文后面 —— 问时限却拿到讲分工的条文。
            score *= 1.25
        if asked_no and int(art.get("no") or 0) == asked_no:
            score = max(score, 1.0)
        if score <= 0:
            continue
        # 单个二字组命中只在问句本身很短时才认：四五个字的问句对上「答复」是
        # 一半信息，不该丢；十几个字的问句只对上一个词则近乎噪音（同 knowledge.search）
        if len(inter) < 2 and len(q_bg) >= 4 and score < 1.0:
            continue
        raw_hits.append((book, art, score))
    # 有向量索引就 BM25 + 余弦混排；没有就原样用 BM25（降级不改排序）
    hits = _rank_hits(q, raw_hits, books, asked_no)
    # 同分时先地方、后层级：这是「适用性」的先验，不是相关性判断。
    hits.sort(key=lambda h: (
        -float(h["score"]), -int(h["region_rank"]), -int(h["level_rank"]), int(h["no"] or 0)
    ))
    return hits[: max(1, int(limit))]


def stats() -> dict[str, int]:
    books = _state()["books"]
    return {
        "books": len(books),
        "articles": sum(len(b.get("articles") or []) for b in books),
        "chapters": sum(len(b.get("chapters") or []) for b in books),
    }


def warm() -> dict[str, Any]:
    """预热：把 BM25 二字组池与法条向量矩阵建进缓存。启动时后台跑一次。

    第一次问法条要 0.5 秒：6920 条切片 + 全区 512 维点积。切片结果和归一化
    矩阵都缓存在进程里，预热一次，之后每次问都是几十毫秒。失败不算错。
    """
    if not _state()["books"]:
        return {"ok": False, "reason": "no_books"}
    try:
        search("预热点", limit=1)
    except Exception:  # noqa: BLE001 —— 预热只是快，不承担可用性
        return {"ok": False, "reason": "warm_failed"}
    return {"ok": True, "books": len(_state()["books"])}
