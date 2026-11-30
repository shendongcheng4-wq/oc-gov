"""数值闸：让数字过模型，但不让数字失控。

原来的规矩是「参谋一个数字都不许说」。代价很明显 —— 它看不见 8% 还是 2%，
只能判断方向，于是只能说「偏高、偏低、要盯住」，说了三句等于没说。

把数值放给它是一步，但放开之后必须换一道更硬的锁：**每个数字都要能追到来源**。

三种来源，只有前两种放行：

1. 接口给的数（现值、同比、环比、目标）—— 直接放行；
2. 由这些数算出来的数 —— 必须把算式写进正文（`1024.8 - 882.6 = 142.2`），
   代码验等式成立、操作数也都在放行集合里，才算数；
3. 其他 —— 判为编造，整段不可用；调用方先用 `salvage()` 逐句剔除违规句
   （留下的句子仍然逐句过闸），一句都留不下才退回模板 / 整段丢弃。

**截止日不算报数**：`12月31日前完成`、`11月上旬前报一次` 是对将来的时限，
不是对已发生事实的引用，追不到出处也放行；`8月11日披露` 这种「已发生」的日期
照样要溯源。

**为什么要求写算式**：模型算错时最难查，因为结果看起来像模像样。让它把推导
过程交出来，等式不成立立刻就能看出来，用户在界面上也能照着核。这比事后抽查
可靠得多，也是「数值过模型」还能保住可核性的唯一办法。

**期次里的数字不拆开放行**：`2026年1-7月` 当作一个字面量整段抹掉再检查，
而不是把 2026、1、7 放进白名单。否则「1 个百分点」这种编造就借着期次里的
那个 1 混过去了。同理，模型要是把「1-7月」写成「7月」，剩下的 7 无可追溯，
会被判坏 —— 这恰好是我们要拦的那类错。

容差留 0.05 或千分之二：模型常做四舍五入（142.19 / 142.2），卡太死会把
正确结果判死，等于逼它不要算。
"""

from __future__ import annotations

import re
from typing import Any

# 数字片段：支持千分位（接口格式化后是「1,024.8 亿元」），符号不参与溯源
# 全角逗号也要认：模型复制「1，024.8」很常见，拆成 1 和 024.8 就会误判。
_NUM = re.compile(r"\d{1,3}(?:[，,]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
# 算式：a - b = c，容忍全角等号、乘除号、两侧空格
# 减号要认全：模型写「1,024.8 − 882.6 = 142.2」时用的是排版减号 U+2212，
# 只认 ASCII `-` 会把这个正确的算式判成编造，然后那张句被逐句剔除 ——
# 用户看到的就是「数没了、只剩口径说明」。破折号 `—` 故意不收：期次区间
# 「1—7月」用的就是它，收进来会把区间误当算式。
_EQ = re.compile(
    r"(-?\d[\d,，]*(?:\.\d+)?\s*[%％]?)\s*([-+*/×÷+－−–])\s*"
    r"(-?\d[\d,，]*(?:\.\d+)?\s*[%％]?)\s*[=＝]\s*(-?\d[\d,，]*(?:\.\d+)?)"
)
# 一个字符串算不算「纯数值」：8.9 / +5.4% / 1,024.8 亿元 / 45 项 / 6.5%
_PURE = re.compile(
    r"^\s*[+-]?[\d,，]+(?:\.\d+)?\s*(?:%|％|pct|个百分点|亿元|万元|亿|万|个|项|人|天|家|件)?\s*$"
)


def _to_float(text: str) -> float:
    # 去掉千分位、百分号和空格：算式里的操作数常写成「8% - 6.5%」
    return float(re.sub(r"[,，%％\s]", "", text))


# 法规里的中文数字。必须带着量词才算数：光认「一」「二」会把「第一项」「一站式」
# 全折算成数值，白名单越放越松，闸门就形同虚设。前面是「第」的一律不认（序数）。
_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_WITH_UNIT = re.compile(
    r"(?<!第)([零〇一二两三四五六七八九十百千]+)"
    r"(?=\s*(?:个?工作日|日|天|个月|年|小时|分钟|个|项|件|人|户|家|元|万元|亿元))"
)


def _cn_value(text: str) -> int | None:
    """「二十」→20、「十五」→15、「一百零五」→105。认不出返回 None。"""
    total = 0
    num = 0
    seen = False
    for ch in text:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
            seen = True
        elif ch in _CN_UNIT:
            total += (num or 1) * _CN_UNIT[ch]
            num = 0
            seen = True
        else:
            return None
    return total + num if seen else None


_OPS = {"－": "-", "−": "-", "–": "-", "＋": "+"}


def _apply(a: float, op: str, b: float) -> float | None:
    op = _OPS.get(op, op)
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op in ("*", "×"):
        return a * b
    if op in ("/", "÷"):
        return None if b == 0 else a / b
    return None


def _close(x: float, y: float) -> bool:
    return abs(x - y) <= max(0.05, abs(y) * 0.002)


def numbers_in(text: str, with_chinese: bool = False) -> set[float]:
    """一段文字里出现过的数值，用于「这段记录里的数可以引用」。

    只给系统自己存的记录用（民情焦点的件数人数、督办台账的件数天数）。参谋的
    底稿里有这段记录、却不放行它的数，就会出现「说了 128 件被判编造」—— 而
    那 128 正是系统写在焦点台账里的。

    `with_chinese` 给法规原文用。法令写法是「自受理之日起二十日内作出决定」，
    只认阿拉伯数字就等于把这条原文里的数全部判成无出处：模型照着条文写「20 日
    内」，闸门回一句「删掉了 2 处查不到出处的表述」，删掉的其实是有出处的话。
    默认关着 —— 会议纪要、台账里的中文数字多是「一件」「第一项」这类序数，
    不折算成数值反而更干净。
    """
    out: set[float] = set()
    raw = str(text or "")
    for match in _NUM.finditer(raw):
        try:
            out.add(_to_float(match.group(0)))
        except ValueError:  # pragma: no cover - 正则已保证是数字
            continue
    if with_chinese:
        for match in _CN_WITH_UNIT.finditer(raw):
            value = _cn_value(match.group(1))
            if value is not None:
                out.add(float(value))
    return out


def _walk(obj: Any, numbers: set[float], literals: list[str], depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        numbers.add(float(obj))
        return
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return
        if _PURE.match(text):
            for m in _NUM.finditer(text):
                numbers.add(float(m.group(0)))
        elif len(text) >= 2:
            # 含中文/字母的字符串（期次、指标名、部门、状态）整体当字面量，
            # 不拆数字。拆了就等于把 1、7、2026 全放进白名单。
            literals.append(text)
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            # sources 要算进来：披露日期（「8月10日披露」）是引擎给的出处信息，
            # 模型引用它是在交代来源，不是报数。把它排除掉会逼模型不敢说出处。
            if key in ("trace", "raw"):
                continue
            if key in ("value", "target_note", "period_note") and isinstance(value, str):
                # value / target_note 是引擎算好的数值文本（「1,024.8 亿元」
                # 「高于年度目标 1.5 pct」）。它们天然含中文单位和修饰，不能按
                # 字面量处理，否则模型只说「1.5 个百分点」就成了无出处 ——
                # 而那正是引擎算给它的数。
                for match in _NUM.finditer(value):
                    numbers.add(_to_float(match.group(0)))
                literals.append(value.strip())
                continue
            if key == "notes" and isinstance(value, (list, tuple)):
                # 口径说明里的数字（「年主营业务收入 2000 万元及以上」）是官方口径的
                # 组成部分，模型转述它是在说清口径，不是报数。
                for item in value:
                    if isinstance(item, str):
                        for match in _NUM.finditer(item):
                            numbers.add(_to_float(match.group(0)))
                        literals.append(item.strip())
                continue
            _walk(value, numbers, literals, depth + 1)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _walk(item, numbers, literals, depth + 1)


def facts_of(payload: Any) -> tuple[set[float], list[str]]:
    """从一个结果 payload 里抽出（可放行的数，需整段抹掉的字面量）。"""
    numbers: set[float] = set()
    literals: list[str] = []
    _walk(payload, numbers, literals)
    return numbers, literals


# 期次片段：2026年 / 2026年7月 / 7月。用户问句里的月份要能放行 ——
# 他问「7月份」，参谋回「7月当月」是在接话，不是编期次。
_PERIOD_PIECE = re.compile(r"\d{4}年(?:\d{1,2}月)?|\d{1,2}月")
# 期次区间：1-7月 / 1—7月 / 1至7月。口径标签写成「2026年1—7月累计」时，
# 模型通常只说「1—7月」，不带上年份和「累计」，得单独认出来整段抹掉。
_PERIOD_RANGE = re.compile(r"\d{1,2}\s*[－—–~～至\u2010\u2011\u2212-]\s*\d{1,2}\s*月")
# 模型还常把「1-7月」写成「1-7」（省略「月」），例如「与1-7的口径不同」。
# 不带月份的区间也要认，否则残留的 1 会把整段正确解读判死。
_PERIOD_BARE = re.compile(r"\d{1,2}\s*[－—–~～至\u2010\u2011\u2212-]\s*\d{1,2}(?!\d)")
# 截止日：12月31日前 / 本月底前 / 11月上旬前 / 2026年11月前。
# 这是对**将来**的时限，不是报一个已发生的事实，追不到出处也不该拦 ——
# 建议里「什么时候之前办完」正是最该留下的部分。
# 只认带「前/截止」的写法：「8月11日披露」这种对已发生事实的引用照样要溯源。
#
# 年份前缀是可选的：建议里常写「2026年11月上旬前报一次」，只认「11月」会把
# 前面的 2026 剩成裸数字，整条建议跟着整段被丢 —— 而那只是个年份，不是数值。
_YEAR_OPT = r"(?:\d{4}\s*年\s*)?"
_DEADLINE = re.compile(
    _YEAR_OPT + r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]\s*(?:之前|以前|前|截止)"
    r"|" + _YEAR_OPT + r"\d{1,2}\s*月底\s*(?:之前|以前|前|截止)"
    r"|" + _YEAR_OPT + r"\d{1,2}\s*月\s*(?:上旬|中旬|下旬)\s*(?:之前|以前|前|截止)"
    r"|" + _YEAR_OPT + r"\d{1,2}\s*月\s*(?:之前|以前|前|截止)"
    r"|(?:今年|本年|年底|年内)\s*(?:之前|以前|前|底前)"
)


def _norm_period(text: str) -> str:
    """期次写法归一：连接符统一、数字与「月/年/季」之间的空格去掉。

    模型经常写「1—7 月」「1 - 7月」，和标签里的「1—7月」字面不同，不归一就
    永远匹配不上，1 和 7 会被当成裸露数字，整段正确解读被误杀。
    """
    text = re.sub(r"[－—–~～至\u2010\u2011\u2212-]", "-", text)
    text = re.sub(r"\s*-\s*", "-", text)
    text = re.sub(r"(?<=\d)\s+(?=[月年日季])", "", text)
    # 「2026 年 9 月」中间那个空格也要抹：只抹「数字+空格+单位」的话，抹完还剩
    # 「2026年 9月」，而变体表里是「2026年9月」，整段期次匹配不上 —— 于是短的
    # 「9月」先被抹掉，剩下一个赤裸的「2026年」，被判成查不到出处。模型只是把
    # 引用来源写成了带空格的样子，却要为此多花一轮重答。
    text = re.sub(r"(?<=[年月日季])\s+(?=\d)", "", text)
    return text


def _variants(lit: str) -> list[str]:
    """一个字面量的合法写法。

    `2026年1-7月` 在实际文本里常被写成 `1-7月`（年份省略）、破折号也可能被换成
    全角或「至」。这几种都是同一个期次，抹掉整段才不至于把 1、7 当成裸露数字；
    而单写 `7月` 不是任何一个变体，仍会被判坏 —— 那正是「把累计说成单月」要拦的。

    发布日期同理：出处里存的是 `2026-08-10`，模型转述时写「8月10日披露」。
    不给这个变体，模型一交代出处就会被判编数 —— 罚的是它做了对的事。
    """
    out = {lit, _norm_period(lit)}
    iso = re.fullmatch(r"(\d{4})\s*-\s*(\d{1,2})\s*-\s*(\d{1,2})", lit.strip())
    if iso:
        month, day = int(iso.group(2)), int(iso.group(3))
        out.update(
            {
                f"{month}月{day}日",
                f"{month:02d}月{day:02d}日",
                f"{month}月{day}号",
                f"{iso.group(1)}年{month}月{day}日",
            }
        )
    # 只有年月的 ISO 期次（源数据里就是 `2026-08`）：模型转述时也照抄这个写法，
    # 不给变体就会被拆成 2026、08 两个裸数字，一句「2026-08 是 95.4%」直接判死。
    ym = re.fullmatch(r"(\d{4})\s*-\s*(\d{1,2})", lit.strip())
    if ym:
        month = int(ym.group(2))
        out.update(
            {
                f"{ym.group(1)}年{month}月",
                f"{ym.group(1)}年{month:02d}月",
                f"{month}月",
                f"{month:02d}月",
            }
        )
    for item in list(out):
        m = re.match(r"^\d{4}年(.+)$", item)
        if m:
            out.add(m.group(1))
    # 期次里的年份单独放行。`2026年9月` 整段被抹掉之后，正文里另一句「2026 年
    # 年度目标 6.5%」只剩一个裸年份，而 2026 不是它编的数，是这条数据自己的年份。
    # 不放行的话，模型每交代一次出处都要被判一次「查不到 2026」，白烧一轮重答。
    # 只加**出处里出现过的**年份：库里没有的年份照样拦，那才是真编的。
    for year in set(re.findall(r"(?<!\d)(\d{4})(?=\s*[年\-/])", lit)):
        out.add(year + "年")
        out.add(year)
    return [x for x in out if len(x) >= 2]


def _period_digits(literals: list[str]) -> set[int]:
    """期次里出现过的月/年数字。用来判断「1—6月」这种区间是不是拼出来的。"""
    out: set[int] = set()
    for lit in literals:
        for piece in _PERIOD_PIECE.findall(lit) + _PERIOD_RANGE.findall(lit):
            for match in _NUM.finditer(piece):
                out.add(int(_to_float(match.group(0))))
    return out


def _drop_known_ranges(text: str, digits: set[int]) -> str:
    """抹掉「两端都是已知期次数字」的区间，如 1—6月（6 来自 6 月累计）。

    只认 1-2 位的月序，不会碰到总量（1024.8）和年份（2026）。
    两端有一个不认识，就留给后面的数字校验去拦。
    """
    def repl(match: re.Match[str]) -> str:
        a, b = int(match.group(1)), int(match.group(2))
        if a in digits and b in digits:
            return " "
        return match.group(0)

    return re.sub(r"(\d{1,2})\s*-\s*(\d{1,2})\s*月?", repl, text)


def _strip(text: str, literals: list[str]) -> str:
    probe = _norm_period(text)
    # **长的先抹**。`2026年7月` 会同时产出 `7月` 这个变体，若先抹短的，
    # 原串就被拆成「2026年 」，反过来把 2026 判成无出处 —— 正确的话被误杀。
    variants: list[str] = []
    for lit in literals:
        variants.extend(_variants(lit))
    for variant in sorted(set(variants), key=len, reverse=True):
        if variant and variant in probe:
            probe = probe.replace(variant, " ")
    return probe


def _prepare(
    payload: Any,
    extra: set[float] | None,
    extra_literals: list[str] | None,
) -> tuple[set[float], list[str]]:
    """算出（放行的数，需整段抹掉的字面量）。audit 与 leads_with_value 共用。"""
    allowed, literals = facts_of(payload)
    if extra:
        allowed |= {float(x) for x in extra}
    if extra_literals:
        titles = [str(x) for x in extra_literals]
        literals = literals + titles
        # 专有名词里的数字是**标识号**（12345、第 14 次常务会），参谋要点名就得
        # 说出来。只放这一份清单里的数字，正文摘录不在这里 —— 正文里的数照样拦。
        for title in titles:
            for match in _NUM.finditer(title):
                allowed.add(_to_float(match.group(0)))

    # 问句里点到的月份（「7月份」）要单独放行，否则参谋连「7月当月」都说不出口。
    # 只抽 年/月 这种期次片段，不碰其他数字。
    for lit in list(literals):
        for piece in _PERIOD_PIECE.findall(lit):
            if len(piece) >= 2:
                literals.append(piece)
        for piece in _PERIOD_RANGE.findall(lit):
            literals.append(re.sub(r"[－—–~～至\u2010\u2011\u2212-]", "-", piece))
        for piece in _PERIOD_BARE.findall(lit):
            literals.append(re.sub(r"[－—–~～至\u2010\u2011\u2212-]", "-", piece))
    return allowed, literals


def _equations(text: str, allowed: set[float]) -> tuple[list[str], list[str], set[float]]:
    """先验算式，并把结果加入放行集合：一句话里可能先算再引用。"""
    bad: list[str] = []
    computed: list[str] = []

    for match in _EQ.finditer(text):
        a, op, b, c = match.group(1), match.group(2), match.group(3), match.group(4)
        try:
            fa, fb, fc = _to_float(a), _to_float(b), _to_float(c)
        except ValueError:  # pragma: no cover - 正则已保证是数字
            bad.append(match.group(0))
            continue
        got = _apply(fa, op, fb)
        if (
            got is not None
            and _close(got, fc)
            and any(_close(fa, x) for x in allowed)
            and any(_close(fb, x) for x in allowed)
        ):
            allowed.add(fc)
            computed.append(match.group(0))
        else:
            bad.append(match.group(0))
    return bad, computed, allowed


def _residual(text: str, literals: list[str]) -> str:
    """把期次、截止日、已认识的区间和专有名词抹掉，剩下的才是「裸露的数」。

    顺序有讲究：先抹截止日（12月31日前），再抹区间（1—6月），最后抹单个月份（6月）。
    反过来的话「6月」先被抹掉，剩下「1- 」既不成区间也认不出来，1 就裸露了。
    """
    rest = _norm_period(_EQ.sub(" ", text))
    rest = _DEADLINE.sub(" ", rest)
    rest = _drop_known_ranges(rest, _period_digits(literals))
    return _strip(rest, literals)


def audit(
    text: str,
    payload: Any,
    extra: set[float] | None = None,
    extra_literals: list[str] | None = None,
) -> dict[str, Any]:
    """核一段模型文本里的数字。

    返回 `{"ok": bool, "bad": [无出处的数字], "computed": [已验证的算式]}`。
    `ok=False` 时调用方不能原样使用这段文字：要么整段丢弃，要么按句剔除违规句
    （core/agent.py 的 `_salvage`）。不能只删掉那几个数字 —— 算式可能连环，
    删数字只会把一句话改成病句，还看不出错在哪。

    `extra_literals` 给「点名」用：记录标题里的 `第 14 次常务会`、`12345`
    是专有名词，参谋提到它们是在指出处，不是报数。只放标题，不放正文。
    """
    allowed, literals = _prepare(payload, extra, extra_literals)
    bad, computed, allowed = _equations(text, allowed)

    rest = _residual(text, literals)
    for match in _NUM.finditer(rest):
        value = _to_float(match.group(0))
        if not any(_close(value, x) for x in allowed):
            bad.append(match.group(0))

    return {"ok": not bad, "bad": bad, "computed": computed}


# 句子切分：句号、问号、叹号、分号、换行。和 core/agent.py 的 `_SENT_SPLIT`
# 同一套切法 —— 那边用来逐句剔除，这边用来只看第一句。
_SENT = re.compile(r"(?<=[。！？；\n])")


def salvage(
    text: str,
    payload: Any,
    extra: set[float] | None = None,
    extra_literals: list[str] | None = None,
    *,
    min_chars: int = 0,
    min_ratio: float = 0.0,
) -> tuple[str, list[str]] | None:
    """整段过不了闸时，逐句重审：只剔除违规的那几句。

    为什么需要它：建议类回复里常有「还剩 2 天」「第 12 次常务会」这类数字，
    它们不是指标值，却足以让整段作废 —— 结果是点名单位、点明时限的那几句
    全被丢掉，用户问建议只落一句「数字无法溯源」。

    逐句剔除保住的仍是同一条底线：留下来的每个数都能溯源。整段都违规时
    返回 None，由调用方按「整段不可用」处理。

    `min_chars` / `min_ratio` 是「救回来的部分够不够说话」的门槛：主回答要求
    不低于原文三成、至少 20 字；参谋只有四句，留一句动作也算数，所以门槛更低。
    """
    raw = str(text or "")
    sentences = [s for s in _SENT.split(raw) if s.strip()]
    if len(sentences) < 2:
        return None
    kept: list[str] = []
    dropped: list[str] = []
    for sent in sentences:
        if audit(sent, payload, extra, extra_literals)["ok"]:
            kept.append(sent)
        else:
            dropped.append(sent.strip())
    if not kept or not dropped:
        return None
    out = "".join(kept).strip()
    if len(out) < min_chars or len(out) < int(len(raw) * min_ratio):
        return None
    return out, dropped


def leads_with_value(text: str, payload: Any, extra: set[float] | None = None) -> bool | None:
    """第一句里有没有「报数」—— 值来自接口，或是全文里验过的算式结果。

    为什么需要这个：数值全对、出处也齐，但第一句是口径说明
    （「GDP 按累计口径公布，没有 7 月单月值」），用户要的那个数被埋在第三句。
    用户问的是数，第一眼看到的却是一段免责声明，等于先让他读注意事项再告诉他答案。

    判断口径刻意从严：首句里的数必须能在放行集合里找到。**期次里的数字不算**
    （「7 月」是标签不是答案），所以先按 audit 的办法把期次、截止日、指标名抹掉，
    剩下的才当裸数看。算式写在别的句子里也算数 —— 只要那个结果在全文验过等式，
    首句写「142.2 亿元」就成立。

    返回 None 表示判不了（可用数值清单是空的，或模型根本没写数），调用方不要据此
    重答；返回 False 才是「该报数却把数放到了后面」。
    """
    allowed, literals = _prepare(payload, extra, None)
    if not allowed:
        return None
    _bad, _computed, allowed = _equations(text, allowed)

    # 只抹「期次 / 日期 / 指标名」这类字面量，**不抹数值本身**。audit 里数值字符串
    # 也是字面量（模型整段照抄就不算编造），但在这里抹掉它们，就等于把
    # 「有没有报数」这个判断的依据一起抹了：连 1,024.8 都看不见，永远判 None。
    soft = [lit for lit in literals if not _PURE.match(lit)]

    sentences = [s for s in _SENT.split(text) if s.strip()]
    if not sentences:
        return None
    first = sentences[0]
    for match in _NUM.finditer(_residual(first, soft)):
        value = _to_float(match.group(0))
        if any(_close(value, x) for x in allowed):
            return True
    # 首句一个可溯源的数都没有：只有当全文里确实报过数时才算「埋在后面」。
    for match in _NUM.finditer(_residual(text, soft)):
        value = _to_float(match.group(0))
        if any(_close(value, x) for x in allowed):
            return False
    return None

