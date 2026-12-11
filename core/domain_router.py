"""把上传材料按**参谋域**分家。

原来分类库是按材料类型建的（法律法规 / 制度规范 / 政策动态），类型回答的是
「这份文件是什么」，却回答不了参谋最关心的「这份文件该谁读」。参谋域回答的
是后者，而且 `experts.domain.bases` 绑的就是库 —— 按域建库之后，采集回来的
政策原文才第一次进得了参谋的检索范围（此前一百多份采集文件没有一位参谋挂得上）。

## 判断依据

采集链路能拿到的元数据只有标题、正文、栏目、网址：政府信息公开页上的
「主题分类 / 发文机关」两栏没有被抓下来，所以不能直接读官方分类，只能自己判。
判据按可靠性排队：

1. `forced` 显式指定（`manifest.json` 或命令行 `--domain`）—— 人说了算，
   一律优先，不再打分。这是纠偏的唯一入口。
2. 标题主体（书名号里那段，没有书名号就用整条标题）里的**强词**。
3. 标题主体里的**责任单位**（如「市生态环境局」）。
4. 标题里的弱词（跨域通用词，如「企业」「项目」）与正文里的强词，权重低。

**标题必须自己说出归属**：只有正文命中、标题一个字都没提的，一律落综合。
反过来「正文里提了两句」就被判进某个域，是最容易出的错 —— 一份讲法治政府
建设的年度报告，正文里当然会提到营商环境。

打不出分的落 `general`（综合政策）。**判不出来就落综合，不硬塞进最像的域**：
把《市政府工作规则》塞进社会治理，参谋会拿它当治理依据引用，比不收更糟。

## 跨域只归主域

一份文件只有一个家。同一段原文同时喂给两位参谋，两句结论就会各引一半、
又回到「同一场会两个说法」。确实跨域的文件按得分最高的主域走，另一位参谋
要读，由人在 `manifest.json` 里改 `domain` —— 这是有意留给人的口子。

## 与「类型」的关系

域库里的文件不再按类型分库，但**类型没有丢**：`role`（norm / news）和
`chunk_mode`（article / chapter / whole）本来就记在每份文档上，答复层与清单页
照旧用它们区分「可引为依据」和「只作背景」。本模块只负责「归哪个域」。

## 词表为什么是手写的

不拿指标名自动生成：指标是「经济运行」这类域的产物，反过来用指标名去认政策
文件，会把《优化营商环境条例》认成「市场主体数量」那一格。词表要按政策文件的
说法写（招商、签约、河道、垃圾、养老），不是按统计口径的说法写。
"""

from __future__ import annotations

import re
from typing import Any

# 域的中文名与对应的参谋 id。参谋 id 与 `experts.py` 一致；`general` 不是参谋域，
# 是没有明确归属时的兜底类，谁也不挂它。
DOMAINS: tuple[dict[str, Any], ...] = (
    {
        "id": "economy",
        "label": "经济运行",
        "expert": "economy",
        "strong": (
            "工业", "制造业", "规上", "增加值", "国民经济", "生产总值", "GDP",
            "财政", "税收", "预算", "社零", "消费", "市场主体", "营商环境",
            "产业链", "园区", "开发区", "数字经济", "数据产业", "新能源产业",
            "服务业", "建筑业", "金融", "价格", "统计", "供销", "商务",
            "市场监管", "质量监督", "知识产权", "公平竞争", "国有企业",
            "民营经济", "惠企", "助企", "纾困", "减税降费", "科技创新",
            "创新型城市", "人工智能", "生物制造", "低空经济", "出海",
            "政府采购", "经济运行", "不正当竞争", "中小企业", "产品质量",
        ),
        "weak": ("经济", "企业", "产业", "市场", "增长", "订单", "产能"),
        "units": ("市统计局", "市财政局", "市市场监督管理局", "市工信局", "市商务局"),
    },
    {
        "id": "investment",
        "label": "招商引资",
        "expert": "investment",
        # 招商的词要收窄：「投资」归项目口（固定资产投资），不在这里。
        "strong": (
            "招商引资", "招商", "签约", "投资促进", "项目招引", "招引", "落户",
            "外资", "外商投资", "产业项目", "投资协议", "推介会", "以商引商",
            "土地管理", "公司法", "合伙企业",
        ),
        "weak": ("引进", "合作"),
        "units": ("市投资促进局",),
    },
    {
        "id": "project",
        "label": "重大项目",
        "expert": "project",
        "strong": (
            "重大项目", "重点项目", "重点工程", "固定资产投资", "开工", "竣工",
            "投产", "要素保障", "用地保障", "供地", "城中村改造", "城市更新",
            "老旧小区", "老城厢", "棚户区", "基础设施", "交通运输", "招投标",
            "政府投资项目", "政府投资", "专项债", "项目建设", "投资完成", "审批",
            "城乡规划", "招标投标", "房屋征收", "建设工程", "建筑法", "物业管理",
        ),
        "weak": ("项目", "建设", "施工", "工程", "规划"),
        "units": ("市发展和改革委员会",),
    },
    {
        "id": "society",
        "label": "社会治理",
        "expert": "society",
        "strong": (
            "12345", "热线", "市长信箱", "诉求", "信访", "矛盾纠纷", "调解",
            "公共安全", "安全生产", "应急", "应急救援", "消防", "减灾",
            "自然灾害", "事故", "防汛", "烟花爆竹", "城管", "城市管理",
            "交通管理", "社会治理", "网格", "治安", "风险隐患", "突发事件",
            "社会心理", "水上活动", "行政处罚", "道路交通安全", "行政强制",
        ),
        "weak": ("安全", "稳定", "秩序"),
        "units": (
            "市政务服务和数据管理局", "市城管局", "市大数据局", "市公安局",
        ),
    },
    {
        "id": "livelihood",
        "label": "民生保障",
        "expert": "livelihood",
        "strong": (
            "就业", "创业", "教育", "义务教育", "学校", "医疗", "卫生", "医院",
            "养老", "老年人", "托育", "社会保险", "社保", "医保", "救助", "低保",
            "劳动合同", "劳动者", "未成年人",
            "民生实事", "公积金", "住房", "殡葬", "食品药品", "食品安全",
            "药品", "文化", "体育", "健身", "马拉松", "赛事", "旅游", "人才",
            "乡村振兴", "乡村全面振兴", "农业", "农村", "耕地", "农药",
            "涉农", "农民", "脱贫", "残疾人", "妇女", "儿童", "退役军人", "物价",
        ),
        "weak": ("民生", "保障", "群众"),
        "units": (
            "国家统计局本市调查队", "市政府办公室（民生实事专班）", "市民政局",
            "市卫健局", "市教育局", "市人社局", "团市委",
        ),
    },
    {
        "id": "eco",
        "label": "生态环境",
        "expert": "eco",
        "strong": (
            "生态环境", "环保", "污染", "空气质量", "大气", "水环境", "河道",
            "水利", "水资源", "节约用水", "垃圾", "生活垃圾", "污水", "排放",
            "碳达峰", "碳中和", "节能", "辐射", "蓝线", "绿化", "生态",
            "环境整治", "城乡环境", "饮用水", "土壤", "固废", "危废", "噪声",
            "自然资源", "水库", "环境影响评价", "水法", "排污许可", "天目湖",
        ),
        # 「治理」不算生态的弱词：「社会治理」是另一个域的强词，放进来会互相抢。
        "weak": ("环境", "保护"),
        "units": ("市生态环境局",),
    },
)

GENERAL: dict[str, Any] = {"id": "general", "label": "综合政策", "expert": ""}

# 行政类文件：标题一说这个，就不该再按正文里的只言片语判域。
# 政府信息公开年度报告里当然会写财政收入，法治政府报告里当然会写营商环境 ——
# 拿这些当依据，等于把「文件提到了什么」当成「文件管什么」。
GENERAL_HINTS: tuple[str, ...] = (
    "法治政府",
    "政府信息公开",
    "信息公开指南", "信息公开目录", "信息公开年报", "信息公开制度",
    "政府领导",
    "赋权",
    "政府工作报告",
    "工作分工", "新闻发言人",
    "行政规范性文件",
    "权力清单",
    "重大行政决策",
    "综合窗口",
    "行政复议",
)

# 权重。标题是人工写的摘要，一个强词就够定调；正文里同一个词可能反复出现，
# 只按「出现过」计一次，并压一个上限 —— 否则一份 15 页的报告靠关键词堆量，
# 就能盖过标题里写明了归属的那一份。
_W_TITLE_UNIT = 4.5
_W_BODY_STRONG = 0.6
_W_BODY_WEAK = 0.15
_W_BODY_UNIT = 1.5
_BODY_CAP = 2.0
_BODY_CHARS = 4000

# 低于这个分就当没有明确归属。3 分 = 标题主体里至少有一个二字强词。
MIN_SCORE = 3.0

_BY_ID = {d["id"]: d for d in DOMAINS}
_INNER_RE = re.compile(r"《([^》]{2,})》")
# 库里存的是文件名，不是给人看的标题：去掉扩展名和采集时加的 `-123456` 尾巴。
_EXT_RE = re.compile(r"\.(pdf|docx?|xlsx?|csv|md|markdown|txt|html?)$", re.I)
_TAIL_RE = re.compile(r"-\d{5,}$")


def display_title(name: str) -> str:
    """文件名 → 用于匹配和展示的标题。"""
    t = str(name or "").strip()
    return _TAIL_RE.sub("", _EXT_RE.sub("", t))


def by_id(domain_id: str) -> dict[str, Any] | None:
    """按 id 取域定义；`general` 也认。"""
    key = str(domain_id or "").strip()
    return GENERAL if key == GENERAL["id"] else _BY_ID.get(key)


def resolve(name_or_id: str) -> str:
    """把域 id 或中文名解析成 id；认不出来返回空串。

    manifest 里人写「生态环境」比写 `eco` 自然，两种都得认 —— 但认不出时
    必须返回空串由调用方决定怎么办，不能默默当综合：那等于把人的配置吃掉。
    """
    key = str(name_or_id or "").strip()
    if not key:
        return ""
    if key in (GENERAL["id"], GENERAL["label"]):
        return GENERAL["id"]
    for d in DOMAINS:
        if key in (d["id"], d["label"]):
            return d["id"]
    return ""


def _subject(title: str) -> str:
    """标题里的**被规定对象**。

    「市政府办公室关于印发《常州市河道生态蓝线管理办法》的通知」要判的是书名号
    里的那份办法，不是这份转发通知；「关于《X》的政策解读」同理。没有书名号的
    （「常州市人民政府工作规则」）用整条标题。
    """
    got = _INNER_RE.findall(str(title or ""))
    return max(got, key=len) if got else str(title or "")


def _norm(text: str) -> str:
    """匹配前统一空白，并摘掉「工作」两个字。

    中文没有词边界，二字词做子串匹配会被常用搭配误伤：政府信息公**开工**作年度
    报告里含「开工」，《公开工作…》同理。所有域词里都不含「工作」，整词摘除比
    维护一张例外表干净。
    """
    return re.sub(r"\s+", "", str(text or "")).replace("工作", "")


def _kw_weight(kw: str) -> float:
    """越长的词越具体，权重越高：同分时「产业项目」该压过「产业」。"""
    return 3.0 + max(0, min(len(kw), 5) - 2) * 0.4


def classify(title: str, body: str = "", *, forced: str = "") -> dict[str, Any]:
    """判一份材料归哪个域。

    `forced` 是人工指定（域 id 或中文名）：认得出来就直接用，认不出来记一笔
    `bad_forced` 交给调用方报错，不静默忽略。

    返回 `{id, label, score, why}`。`why` 是命中的词/单位 —— 干跑表要给人看
    依据，日志里也要留证据。判不出明确归属时返回 `general`。
    """
    if forced:
        did = resolve(forced)
        if did:
            return {"id": did, "label": by_id(did)["label"], "score": 0.0,
                    "why": [f"人工指定：{forced}"], "forced": True}
        return {"id": GENERAL["id"], "label": GENERAL["label"], "score": 0.0,
                "why": [], "bad_forced": str(forced)}

    raw_title = str(title or "")
    head = _norm(_subject(raw_title))
    # 提示词按**原始标题**查，不能按 `_norm` 的结果查：`_norm` 摘掉了「工作」，
    # 「政府工作报告」「工作规则」这类提示会跟着一起被摘掉，行政类文件就又跑回
    # 正文里去认域了。
    plain = re.sub(r"\s+", "", raw_title)
    for hint in GENERAL_HINTS:
        if hint in plain:
            return {"id": GENERAL["id"], "label": GENERAL["label"],
                    "score": 0.0, "why": [f"行政类：{hint}"]}

    text = _norm(str(body or "")[: _BODY_CHARS])
    scored: list[dict[str, Any]] = []
    for dom in DOMAINS:
        title_hits: list[str] = []
        body_hits: list[str] = []
        title_score = 0.0
        body_score = 0.0
        # 同一个词只算一次，且标题命中就不再拿正文加一次 —— 标题说过的话，
        # 不该被正文重复计一遍。
        for kw in dom["strong"]:
            if kw in head:
                title_score += _kw_weight(kw)
                title_hits.append(kw)
            elif kw in text:
                body_score += _W_BODY_STRONG
                body_hits.append(kw)
        for kw in dom["weak"]:
            if kw in head:
                title_score += 1.0
                title_hits.append(kw)
            elif kw in text:
                body_score += _W_BODY_WEAK
                body_hits.append(kw)
        for unit in dom["units"]:
            if unit in head:
                title_score += _W_TITLE_UNIT
                title_hits.append(unit)
            elif unit in text:
                body_score += _W_BODY_UNIT
                body_hits.append(unit)
        # 正文封顶：一份通篇讲别的、只在段落里提了两句的文件，不该靠堆词
        # 盖过标题里写明了归属的那一份。
        score = title_score + min(_BODY_CAP, body_score)
        longest = max((len(h) for h in title_hits), default=0)
        scored.append(
            {
                "id": dom["id"],
                "label": dom["label"],
                "score": round(score, 3),
                "title_hits": title_hits,
                "body_hits": body_hits,
                "title_hit_count": len(title_hits),
                "longest": longest,
            }
        )

    scored.sort(key=lambda s: (s["score"], s["title_hit_count"], s["longest"]), reverse=True)
    top = scored[0]
    # 没有标题依据就不算判出来：正文命中只用来给标题命中加分，不能独立定域。
    if top["score"] < MIN_SCORE or not top["title_hits"]:
        return {"id": GENERAL["id"], "label": GENERAL["label"],
                "score": top["score"], "why": top["title_hits"] + top["body_hits"]}
    second = scored[1] if len(scored) > 1 else None
    if second and (
        abs(second["score"] - top["score"]) < 1e-9
        and second["title_hit_count"] == top["title_hit_count"]
        and second["longest"] == top["longest"]
    ):
        # 完全分不出主次才落综合。掷硬币式的主域比综合更危险：人会以为那是判过的。
        return {"id": GENERAL["id"], "label": GENERAL["label"], "score": top["score"],
                "why": [f"同分：{top['id']} / {second['id']}"]}
    why = [*top["title_hits"], *top["body_hits"]][:6]
    return {"id": top["id"], "label": top["label"], "score": top["score"], "why": why}


def choices() -> list[dict[str, str]]:
    """给面板/命令行用的域清单（含综合），顺序稳定。"""
    return [{"id": d["id"], "label": d["label"], "expert": d["expert"]} for d in DOMAINS] + [
        {"id": GENERAL["id"], "label": GENERAL["label"], "expert": ""}
    ]
