#!/usr/bin/env python
"""采集溧阳、常州两站的政策文件与政策解读，并把解读和原文对上。

    python tools/gov_crawl.py                      # 只扫列表，报「有哪些新的」
    python tools/gov_crawl.py --fetch              # 抓正文落盘，报配对结果
    python tools/gov_crawl.py --fetch --import     # 抓完直接入库
    python tools/gov_crawl.py --due 20 --fetch --import   # 距上次成功不足 20 小时就退出

为什么要两站：溧阳门户的政策文件有一部分是转发常州市的，市级文件在溧阳站上
只有一条标题加外链。只盯溧阳，问「常州市这个办法怎么规定的」就查不到；只盯
常州，又漏掉溧阳自己的规范性文件。两站都采，条目上带 `site` 字段，答复时才
说得出「这是市里的文件，不是溧阳的」。

为什么要「解读配原文」：政策解读是 `news`（只作背景、不作出处），原文是
`norm`（可引为依据）。两条各自入库但互不知道，用户问「这个办法讲了什么」时
检索命中的是解读的口语转述，答案里就会出现「据报道」的说法，而真正的条款
躺在隔壁。配对之后，命中解读时能顺手把原文摆出来。

配对不靠猜书名：两站的解读页都有「相关文件：」这一栏（溧阳带链接、常州也带
链接），页面自己写明了对应哪份文件。只在没有这一栏时，才退回按《书名》比对。

落盘与入库：

    data/crawl/state.json          已抓过的 URL、上次运行时间（增量去重）
    data/crawl/pairs.json          解读 → 原文的对应关系（含书名）
    data/crawl/raw/<site>/*.json   正文缓存（重跑 --import 不必再联网）
    data/doc_src/news/             解读类，整篇入库（role=news）
    data/doc_src/rule/             原文类但没有条款结构，按章入库
    data/law_src/                  原文类且条款齐全，按条入 law.json

地方站有 WAF，连续请求会 403。这里固定「请求间隔 + 完整浏览器头」，并且
默认只抓增量 —— 定时任务一天跑一次不会触发，手动连跑要加 --delay 放宽。
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_mod
import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CRAWL = ROOT / "data" / "crawl"
STATE_FILE = CRAWL / "state.json"
PAIRS_FILE = CRAWL / "pairs.json"
RAW_DIR = CRAWL / "raw"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 栏目配置。`paging` 决定翻页写法：溧阳是 /class/CODE/2，常州栏目只有一页。
SITES: dict[str, dict[str, Any]] = {
    "liyang": {
        "name": "溧阳市人民政府",
        "host": "https://www.liyang.gov.cn",
        "referer": "https://www.liyang.gov.cn/",
        "paging": "path",
        "cats": {
            "解读": "/class/INFPQDFE",
            "规范性文件": "/class/OPBCQFLQ",
            "政府文件": "/class/OPEHQFEL",
            "政府办文件": "/class/OPEHQFEM",
        },
        # 正文容器：id 或 class 二选一，谁先命中用谁
        "content": [("id", "czfxcontent"), ("class", "NewsContent")],
    },
    "changzhou": {
        "name": "常州市人民政府",
        "host": "https://www.changzhou.gov.cn",
        "referer": "https://www.changzhou.gov.cn/",
        "paging": "none",
        "cats": {
            "解读": "/ns_class/zwgk_10_18_01",
            # 政府文件栏目页本身是个壳：正文列表由页面脚本塞进 iframe
            # （`FrameMoreInfo.src = furl`，furl 就是这里的路径）。直接抓
            # `/gi_class/szbg?...` 只能得到一排导航链接，这也是「政策文件库
            # 一直是 0 条」的真正原因 —— 抓错了页。
            "政府文件": "/gi_class/zupei_07_01",
            "政府办文件": "/gi_class/zupei_07",
        },
        # 解读页用 czfxfontzoom，原文页（gi_news）用 gzk-content —— 同一站两种
        # 模板。少配一个，原文就只剩「现将…印发给你们」那两行。
        "content": [("id", "zoomcon"), ("class", "gzk-content"), ("id", "czfxfontzoom")],
    },
}

# 解读类（只作背景）与原文类（可作依据）分开：入库的 role 不一样。
NEWS_CATS = {"解读", "政策图解", "图解"}

_ITEM_RE = re.compile(
    r"<a\s[^>]*href=['\"](?P<url>[^'\"]+)['\"][^>]*>(?P<inner>.*?)</a>", re.S
)
_TITLE_ATTR = re.compile(r"title=['\"](?P<title>[^'\"]*)['\"]")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_BOOK_RE = re.compile(r"《([^》]{2,40})》")
_ART_RE = re.compile(r"^第[一二三四五六七八九十百零〇两\d]{1,6}条")
# 正文容器没有自己的闭合边界（表格布局），所以靠这几行认出「正文到此为止」。
# 只在行首匹配：正文里提到「主办单位」是在句子中间，不会被误截。
# 不写「常州市人民政府」「溧阳市人民政府」这类**整行精确**的规则 —— 公文末尾
# 的落款就是这一行，一刀切下去，正文只剩主送机关和「请贯彻执行」两句话。
_FOOT_RE = re.compile(
    r"^("
    r"苏ICP备|网站标识码|主办：|承办：|版权所有|关闭窗口|打印本页|"
    r"返回顶部|上一篇|下一篇|相关链接|扫一扫|网站地图"
    r")"
)
_SITE_CHROME_RE = re.compile(r"^链接[:：]|主办[:：]|版权所有")
# 换行被 `<br>` 吃掉之后，整块页脚会并成一行：「溧阳政协网 / 溧阳市人民政府 /
# 苏ICP备…」。靠行首判断认不出来，所以再按「文里出现这些词且没几个句读」兜底。
_FOOT_HINT_RE = re.compile(r"ICP备|网站标识码|版权所有|大数据管理中心")
_NAV_LINE_RE = re.compile(r"^[^，。；：]{2,8}(UPDATE)?\s*\|")
_COMMENT_RE = re.compile(r"^(-->|<!--)$")
# 栏目页有时只是个壳，真列表在 iframe 里（溧阳的信息公开系统、常州的栏目框架页）。
_IFRAME_RE = re.compile(r"<iframe[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", re.I)
# 溧阳信息公开系统的条目，链接里塞了 `onmouseover="ddrivetip('索 引 号：…<br>信息标题：X<br>文  号：…')"`。
# 里面的 `<br>` 会提前截断标签匹配，剩下的属性文字就成了「标题」，于是清单里
# 出现「信息标题：市政府关于…的决定文 号：溧政规〔2026〕3号」这种半截话。
_TOOLTIP_TITLE_RE = re.compile(r"信息标题[:：]\s*([^<]{4,120})")
_TITLE_TAIL_RE = re.compile(r"\s*(?:文\s*号|索\s*引\s*号|产生日期|发布日期)[:：].*$")


# ── 网络 ──────────────────────────────────────────────────────────────


class Fetcher:
    """带节流的取页器。所有出口都走这里，间隔和请求头只写一份。"""

    def __init__(self, delay: float = 2.0, retry: int = 2) -> None:
        self.delay = max(0.0, delay)
        self.retry = max(0, retry)
        self.last = 0.0
        self.count = 0
        # 地方站的 WAF 会塞一枚 __jsluid_s，没有它第二跳就当成新访客。
        # 带上 cookie 罐，一次会话内的请求看起来像同一个浏览器。
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def get(self, url: str, referer: str) -> tuple[str, str]:
        """返回 (文本, 错误)。错误不抛 —— 一条抓不动不该中断整批。"""
        err = ""
        for attempt in range(self.retry + 1):
            gap = self.delay - (time.time() - self.last)
            if gap > 0:
                time.sleep(gap)
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Referer": referer,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Connection": "keep-alive",
                },
            )
            try:
                with self.opener.open(req, timeout=30) as resp:
                    data = resp.read()
                    self.last = time.time()
                    self.count += 1
                    text = _decode(data, resp.headers.get("Content-Type") or "")
                    if _is_block_page(text):
                        # 拦截页常常是 200：只看状态码会把它当成功，正文里
                        # 「触发访问限制」就成了知识库里的内容。
                        err = "WAF 拦截（页面要求稍后再试）"
                        if attempt < self.retry:
                            # WAF 的冷却窗口是分钟级，退避 2 个间隔没用；
                            # 撞一次就歇半分钟，比连续撞十次体面。
                            time.sleep(max(30.0, self.delay * 8))
                            continue
                        return "", err
                    return text, ""
            except urllib.error.HTTPError as exc:
                self.last = time.time()
                err = f"HTTP {exc.code}"
                # 403 是 WAF 的常规反应，退避一次再试；404 没救，直接放弃
                if exc.code in (403, 429, 503) and attempt < self.retry:
                    time.sleep(max(30.0, self.delay * 8))
                    continue
                return "", err
            except Exception as exc:  # noqa: BLE001 - 网络层的错都归到「抓不到」
                self.last = time.time()
                err = f"{type(exc).__name__}: {exc}"
                if attempt < self.retry:
                    time.sleep(self.delay * (attempt + 3))
                    continue
        return "", err


_BLOCK_MARKS = ("触发访问限制", "网站安全防护系统", "请开启 JavaScript", "访问过于频繁")


def _is_block_page(text: str) -> bool:
    return any(mark in text for mark in _BLOCK_MARKS)


def _decode(data: bytes, content_type: str) -> str:
    hit = re.search(r"charset=([\w-]+)", content_type, re.I)
    guesses = [hit.group(1)] if hit else []
    head = data[:2048].decode("ascii", "ignore")
    m = re.search(r"charset=['\"]?([\w-]+)", head, re.I)
    if m:
        guesses.append(m.group(1))
    guesses += ["utf-8", "gb18030"]
    for enc in guesses:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "ignore")


# ── 解析 ──────────────────────────────────────────────────────────────


def _iframe_src(html: str, base_url: str = "") -> str:
    """栏目页里那个 iframe 的地址（解实体、补成绝对地址）。没有就返回空串。

    iframe 的 src 里常带 `&amp;`（HTML 实体），不解开就当网址去请求，参数会
    变成 `amp;c=index`，服务器照样回 200，但回的是空列表 —— 那种「抓到了却没
    条目」最难查。
    """
    m = _IFRAME_RE.search(html or "")
    if not m:
        return ""
    src = html_mod.unescape(m.group(1)).strip()
    if not src or src.startswith(("javascript:", "#")):
        return ""
    return urllib.parse.urljoin(base_url, src) if base_url else src


def _clean_title(title: str, chunk: str = "") -> str:
    """把列表里带出来的标题收拾成一句干净的稿名。

    溧阳信息公开系统的标题混在 `onmouseover` 的 tooltip 里（`信息标题：…<br>文 号：…`），
    标签被 `<br>` 提前截断后，标题就成了「信息标题：…的决定文 号：溧政规〔2026〕3号」。
    先按 tooltip 里的「信息标题：」取真名，取不到再去掉前缀与尾巴。
    """
    m = _TOOLTIP_TITLE_RE.search(chunk or "")
    if m:
        return html_mod.unescape(m.group(1)).replace("\xa0", " ").strip()
    s = html_mod.unescape(title or "").replace("\xa0", " ").replace("\u3000", " ").strip()
    i = s.find("信息标题：")
    if i >= 0:
        s = s[i + len("信息标题："):]
    s = _TITLE_TAIL_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_list(html: str, site: str) -> list[dict[str, str]]:
    """列表页 → [{url, title, date}]。

    两站的条目都在 `<a title="...">标题</a>` 后面紧跟一个日期单元格，所以先抓
    链接、再在它后面一小段里找日期，比给两站各写一条长正则更耐改版。
    """
    host = SITES[site]["host"]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in _ITEM_RE.finditer(html):
        href = html_mod.unescape(m.group("url")).strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        path = urllib.parse.urlparse(href).path
        # 只认正文页：溧阳 /html/czly/…，常州 /ns_news/… 或 /gi_news/…
        if not re.search(r"/(?:html/czly|ns_news|gi_news)/", path):
            continue
        full = href if href.startswith("http") else host + ("" if href.startswith("/") else "/") + href
        if full in seen:
            continue
        attr = _TITLE_ATTR.search(m.group(0))
        title = html_mod.unescape(attr.group("title")) if attr else ""
        if not title:
            title = html_mod.unescape(re.sub(r"<[^>]+>", "", m.group("inner"))).strip()
        # tooltip 里那句「信息标题：」才是原题，优先用它
        title = _clean_title(title, m.group(0))
        if not title:
            continue
        tail = html[m.end() : m.end() + 400]
        dm = _DATE_RE.search(tail)
        # 列表里没有日期的链接是「党政信息」「网站地图」这类导航，不是稿件。
        # 正文页列表每一条都带发布日期，缺日期的宁可漏，不可混进来。
        if not dm:
            continue
        seen.add(full)
        out.append({"url": full, "title": title, "date": dm.group(0)})
    return out


def _slice_container(html: str, spec: list[tuple[str, str]]) -> str:
    """从整页里切出正文容器。切不到就返回空串 —— 宁可这一条不入库，也不把
    导航条和版权声明当正文收进来。

    只认**元素起始标签**（`<div class="x"`、`<td id="x"`）。页面的 `<style>`
    里也写着 `#zoomcon p{…}` 这样的选择器，按「任意标签里出现 id="zoomcon"」
    去搜会先撞上样式表，切出来的是整页 —— 正文只有六十几个字，页脚却全进来了。
    """
    for attr, value in spec:
        # class 允许「多类名」：国务院政策文件库的正文是
        # `class="border-table noneBorder pages_content"`，只认整串会切不到。
        if attr == "class":
            pat = (
                r"<(?:div|td|article|section|main|table)[^>]*?\bclass\s*=\s*['\"][^'\"]*"
                r"\b%s\b[^'\"]*['\"][^>]*>" % re.escape(value)
            )
        else:
            pat = (
                r"<(?:div|td|article|section|main|table)[^>]*?\b%s\s*=\s*['\"]%s['\"][^>]*>"
                % (attr, re.escape(value))
            )
        m = re.search(pat, html, re.I)
        if not m:
            continue
        rest = html[m.start() :]
        # 容器结束：下一个 footer/版权行之前。不做完整 DOM 解析 —— 这些站是
        # 表格布局，正规解析器出来的树比正文更难用。
        for stop in ("网站主办单位", "主办单位：", "苏ICP备", "版权所有", "关闭窗口"):
            i = rest.find(stop)
            if i > 200:
                rest = rest[:i]
                break
        return rest
    return ""


def html_to_lines(seg: str) -> str:
    """块级标签当换行，其余标签丢掉，保留段落结构。

    和 `law_import.html_to_text` 的差别：那个把所有标签都换成换行，适合抓条文
    （「第一条」独占一行）；这里只认块级标签，`<span>` 里的「相关文件：」不会
    被拆成两行。

    另外 `html` 参数要传**已经从容器开头切起的片段**：`_slice_container`
    返回的是「从容器标签起到页尾」，不收尾的话页脚永远进得来（容器没有自己的
    闭合边界）。
    """
    seg = re.sub(r"(?is)<(script|style|noscript).*?</\1>", "", seg)
    seg = re.sub(r"(?i)<br\s*/?>", "\n", seg)
    seg = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table|section|article)>", "\n", seg)
    seg = re.sub(r"(?s)<[^>]+>", "", seg)
    seg = html_mod.unescape(seg)
    lines: list[str] = []
    for raw in seg.split("\n"):
        line = raw.replace("\u3000", " ").replace("\xa0", " ").strip()
        line = re.sub(r"[ \t]+", " ", line)
        if not line or _COMMENT_RE.match(line):
            continue
        if re.fullmatch(r"[—\-–\s]*\d+[—\-–\s]*", line):  # 页码
            continue
        # 页脚、导航一出现就收尾：容器切得比正文长，多收的那截全是这些
        if _FOOT_RE.match(line) or _SITE_CHROME_RE.search(line):
            break
        if _NAV_LINE_RE.match(line) and len(line) < 60:
            continue
        lines.append(line)
    lines = _skip_related_head(lines)
    # 「苏ICP备」这类兜底判断要放在去掉页头之后：解读正文第一句就是「市政府
    # 办公室印发…」，一句一行为什么会并成一整行，这里往往连着好几个句号，
    # 所以按「句读少于 2」筛；但页头那些短行必须先不在考虑范围内。
    out: list[str] = []
    for line in lines:
        if _FOOT_HINT_RE.search(line) and line.count("。") < 2 and len(line) < 200:
            break
        out.append(line)
    return "\n".join(out)


_REL_HEAD_RE = re.compile(r"^相关(文件|解读|链接|阅读)[:：]?$")


def _skip_related_head(lines: list[str]) -> list[str]:
    """掐掉正文开头的「相关文件 / 相关解读」块。

    常州把这两个块放在正文容器**里面**，于是切出来的第一段是「相关文件：」+
    一份文件标题，再一段「相关解读：」+ 一篇问答标题。它们属于页头导航，不是
    正文 —— 留着会让整篇解读的第一句变成另一份文件的标题。
    """
    i = 0
    while i < len(lines) and i < 12:
        if not _REL_HEAD_RE.match(lines[i]):
            break
        i += 1
        # 紧跟的一两行是链接标题（带书名号、短、没有句读）；正文句子虽然也
        # 引用《书名》，但一定带逗号或句号，用它区分。
        for _ in range(2):
            if i >= len(lines):
                break
            nxt = lines[i]
            if _REL_HEAD_RE.match(nxt):
                break
            if "《" in nxt and len(nxt) <= 60 and "，" not in nxt and "。" not in nxt:
                i += 1
                continue
            break
    return lines[i:]


def find_related(html: str) -> dict[str, str] | None:
    """解读页上的「相关文件：」→ {url, title}。

    两站写法不同：溧阳把「相关文件：」写在链接文字**里面**（`<a><span>相关
    文件：</span>标题</a>`），常州写成链接**前面**的独立小标题（`<div>相关
    文件：</div><a>标题</a>`）。所以先看这个位置有没有落在某个 `<a>` 内部 ——
    落在里面就取那个链接，落在外面才往后找第一个链接。
    """
    i = html.find("相关文件")
    if i < 0:
        return None
    back = html.rfind("<a ", 0, i)
    start = i
    if back >= 0 and "</a>" not in html[back:i].lower():
        start = back  # 「相关文件」四个字就在这个链接里
    seg = html[start : i + 1200]
    m = re.search(r"<a\s[^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", seg, re.S)
    if not m:
        return None
    url = html_mod.unescape(m.group(1)).strip()
    title = html_mod.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
    title = re.sub(r"相关文件[：:]\s*", "", title)
    title = re.sub(r"\s+", " ", title).strip()
    if not url or not title:
        return None
    return {"url": url, "title": title}


def art_count(text: str) -> int:
    return sum(1 for line in text.split("\n") if _ART_RE.match(line.strip()))


def books_of(title: str) -> list[str]:
    return [b.strip() for b in _BOOK_RE.findall(title) if b.strip()]


# ── 状态 ──────────────────────────────────────────────────────────────


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            got = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(got, dict) and isinstance(got.get("items"), dict):
                got.setdefault("last_run", 0)
                return got
        except json.JSONDecodeError:
            pass
    return {"version": 1, "last_run": 0, "items": {}}


def save_state(state: dict[str, Any]) -> None:
    CRAWL.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def slug(title: str, url: str) -> str:
    """文件名：标题去掉路径里不能用的字符；太重名就缀链接尾号。"""
    base = re.sub(r"[\\/:*?\"<>|\s]+", "", title)[:60] or "未命名"
    tail = re.sub(r"\D", "", url)[-6:] or hashlib.sha1(url.encode()).hexdigest()[:6]
    return f"{base}-{tail}"


# ── 入库 ──────────────────────────────────────────────────────────────


def _write_material(path: Path, title: str, text: str, meta: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    mpath = path.parent / "manifest.json"
    manifest: dict[str, Any] = {}
    if mpath.exists():
        try:
            got = json.loads(mpath.read_text(encoding="utf-8"))
            manifest = got if isinstance(got, dict) else {}
        except json.JSONDecodeError:
            manifest = {}
    manifest[path.name] = {"title": title, **{k: v for k, v in meta.items() if v}}
    mpath.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def materialize(items: list[dict[str, Any]]) -> dict[str, int]:
    """落成导入器认的目录结构，返回各去向的份数。

    解读进 `doc_src/news`（整篇、role=news），原文按有没有条款分两路：条款够
    （≥8 条）进 `law_src` 走条级库，否则进 `doc_src/rule` 走章级库。分错的
    代价是「引不到第几条」或「把一份通知拆成十几条假法条」，所以宁可保守。
    """
    tally = {"news": 0, "law": 0, "rule": 0}
    for it in items:
        text = it.get("body") or ""
        title = it.get("title") or ""
        if not text.strip():
            continue
        url = it.get("url") or ""
        # 只传 source_url。列表上那个日期是**发布日期**，不是施行日期 ——
        # 拿来当 effective_from 会让界面写「2026-11-09 施行」，比留空更误导。
        meta = {"source_url": url}
        if it["cat"] in NEWS_CATS:
            path = ROOT / "data" / "doc_src" / "news" / f"{slug(title, url)}.txt"
            _write_material(path, title, text, meta)
            tally["news"] += 1
            continue
        if art_count(text) >= 8:
            path = ROOT / "data" / "law_src" / f"{slug(title, url)}.txt"
            _write_material(
                path,
                title,
                text,
                {**meta, "issuer": it.get("site_name") or "", "level": "行政规范性文件"},
            )
            tally["law"] += 1
        elif len(text.strip()) < 300:
            # 一纸印发通知：正文只有「现将《XX》印发给你们，请认真贯彻执行」，
            # 全文在附件里。收进制度规范只会让检索多出一条没有内容的条目，
            # 而且它顶着的名字是一个规划/办法 —— 看着像有，点开是空的。
            # 三百字以下一律不收：真正的短文件（公布名录、清单）也在 400 字以上。
            tally["thin"] = tally.get("thin", 0) + 1
        elif it["cat"] == "原文":
            # 顺解读带出来的原文常常只是一纸印发通知（正文 100 多字，全文在
            # 附件里）。这种收进「制度规范」只会让检索多出几条没有内容的条目，
            # 所以不入库 —— 配对关系已经记下来了，答复里说得出「原文是哪份」。
            tally["thin"] = tally.get("thin", 0) + 1
        else:
            path = ROOT / "data" / "doc_src" / "rule" / f"{slug(title, url)}.txt"
            _write_material(path, title, text, meta)
            tally["rule"] += 1
    return tally


def run_import(tally: dict[str, int]) -> int:
    """把刚落盘的目录交给两个导入器。缺省 `--keep`：同名法规不重导 —— 每次
    采集都重解析全库 660 多条，没必要，而且会让 doc_id 全体漂移。

    不再指定目标库：一篇文件归哪个参谋域由导入器逐篇判（`core/domain_router`）。
    采集的「制度规范」目录里经济、生态、民生的文件都有，按目录建库等于把材料
    类型当成了归属。
    """
    if not (tally.get("news") or tally.get("law") or tally.get("rule")):
        print("[crawl] 没有新材料，跳过入库")
        return 0
    sys.path.insert(0, str(ROOT / "tools"))
    rc = 0
    import doc_import
    import law_import

    if tally["news"]:
        rc |= doc_import.main(
            [
                "--dir", str(ROOT / "data" / "doc_src" / "news"),
                "--chunk", "whole", "--role", "news",
            ]
        )
    if tally["rule"]:
        rc |= doc_import.main(
            [
                "--dir", str(ROOT / "data" / "doc_src" / "rule"),
                "--chunk", "chapter", "--role", "norm",
            ]
        )
    if tally["law"]:
        rc |= law_import.main(["--dir", str(ROOT / "data" / "law_src"), "--keep"])
    return rc


# ── 主流程 ────────────────────────────────────────────────────────────


def collect(
    site: str,
    cats: dict[str, str],
    pages: int,
    limit: int,
    known: dict[str, Any],
    fetcher: Fetcher,
) -> list[dict[str, str]]:
    """扫栏目列表，返回还没抓过的条目。

    `limit` 是**每栏目**的上限，不是总数：一个栏目刷了 50 条新稿、另一个只有
    2 条时，按总数截会把小栏目整个吞掉。
    """
    cfg = SITES[site]
    fresh: dict[str, dict[str, str]] = {}
    for cat, path in cats.items():
        for page in range(1, max(1, pages) + 1):
            url = cfg["host"] + path
            if page > 1 and cfg["paging"] == "path":
                url = f"{cfg['host']}{path}/{page}"
            elif page > 1:
                break
            html, err = fetcher.get(url, cfg["referer"])
            if not html:
                print(f"[crawl] ! {site}/{cat} 第 {page} 页抓不到：{err}")
                continue
            got = parse_list(html, site)
            if not got:
                # 栏目页只是个壳：溧阳的政策文件栏目把列表塞在信息公开系统
                # 的 iframe 里（index.php?...catid=…），常州的老框架页用脚本
                # 往 iframe 里塞 furl。跟进一层再解析 —— 不跟进就永远是 0 条。
                src = _iframe_src(html, url)
                if src:
                    sub, err2 = fetcher.get(src, url)
                    if sub:
                        got = parse_list(sub, site)
                        if got:
                            print(f"[crawl]   {site}/{cat} 第 {page} 页（iframe）：{len(got)} 条")
            print(f"[crawl]   {site}/{cat} 第 {page} 页：{len(got)} 条")
            if not got:
                print(f"[crawl]     · 这个栏目列表是空壳（条目由信息公开系统另出），"
                      f"原文靠解读页的「相关文件」带出来")
                continue
            for it in got:
                if it["url"] in known or it["url"] in fresh:
                    continue
                fresh[it["url"]] = {**it, "site": site, "cat": cat}
    items = sorted(fresh.values(), key=lambda x: x.get("date") or "", reverse=True)
    if not limit:
        return items
    kept: list[dict[str, str]] = []
    per_cat: dict[str, int] = {}
    for it in items:
        n = per_cat.get(it["cat"], 0)
        if n >= limit:
            continue
        per_cat[it["cat"]] = n + 1
        kept.append(it)
    return kept


def fetch_bodies(items: list[dict[str, Any]], fetcher: Fetcher) -> list[dict[str, Any]]:
    """抓正文，顺便取「相关文件」。抓不到正文的条目也留下来（标题与链接对
    清单有用），只是不参与入库。"""
    out: list[dict[str, Any]] = []
    for it in items:
        site = it["site"]
        cfg = SITES[site]
        html, err = fetcher.get(it["url"], cfg["referer"])
        if not html:
            print(f"[crawl] ! 《{it['title'][:30]}》抓不到：{err}")
            out.append({**it, "body": "", "error": err})
            continue
        body = html_to_lines(_slice_container(html, cfg["content"]))
        if len(body) < 120:
            body = ""
        rel = find_related(html)
        if rel and rel["url"].startswith("/"):
            rel["url"] = cfg["host"] + rel["url"]
        it = {**it, "body": body, "related": rel, "site_name": cfg["name"]}
        out.append(it)
        mark = f"正文 {len(body)} 字" if body else "正文为空（疑似需浏览器渲染）"
        pair = f" · 配到原文：{rel['title'][:24]}" if rel else ""
        print(f"[crawl] + {it['title'][:34]} {it['date']} {mark}{pair}")
    return out


def fetch_docs(
    items: list[dict[str, Any]], fetcher: Fetcher, known: dict[str, Any], limit: int = 20
) -> list[dict[str, Any]]:
    """把解读页「相关文件」指的原文也抓回来。

    原文栏目的列表是空壳（条目由信息公开系统另出，抓不到），但解读页自己写着
    对应哪份文件 —— 顺着这条链接走，既不用猜，也不会抓错版本。
    """
    want: dict[str, dict[str, str]] = {}
    for it in items:
        rel = it.get("related")
        if not rel or not rel.get("url"):
            continue
        if rel["url"] in known or rel["url"] in want:
            continue
        want[rel["url"]] = rel
    out: list[dict[str, Any]] = []
    for url, rel in list(want.items())[: max(0, limit)]:
        site = "changzhou" if "changzhou.gov.cn" in url else "liyang"
        cfg = SITES[site]
        html, err = fetcher.get(url, cfg["referer"])
        if not html:
            print(f"[crawl] ! 原文《{rel['title'][:26]}》抓不到：{err}")
            continue
        body = html_to_lines(_slice_container(html, cfg["content"]))
        if len(body) < 120:
            print(f"[crawl] ! 原文《{rel['title'][:26]}》正文太短，跳过")
            continue
        arts = art_count(body)
        out.append(
            {
                "url": url,
                "title": rel["title"],
                "date": "",
                "site": site,
                "site_name": cfg["name"],
                "cat": "原文",
                "body": body,
            }
        )
        print(f"[crawl] ↳ 原文《{rel['title'][:30]}》{len(body)} 字 · 条文 {arts} 条")
    return out


def pair_up(items: list[dict[str, Any]], known: dict[str, Any]) -> list[dict[str, Any]]:
    """解读 → 原文。优先用页面上的「相关文件」，缺失时按书名在已知条目里找。

    按书名兜底只在**原文类**条目里找：解读配解读会配成一串互相引用的圈。
    """
    by_book: dict[str, dict[str, Any]] = {}
    for url, rec in known.items():
        if rec.get("cat") in NEWS_CATS:
            continue
        for book in books_of(rec.get("title") or ""):
            by_book.setdefault(book, {"url": url, **rec})
    for it in items:
        if it.get("cat") in NEWS_CATS:
            for book in books_of(it["title"]):
                by_book.setdefault(book, {"url": it["url"], "title": it["title"], **it})

    pairs: list[dict[str, Any]] = []
    for it in items:
        if it.get("cat") not in NEWS_CATS:
            continue
        rel = it.get("related")
        if rel and rel.get("url"):
            pairs.append(
                {
                    "news": it["url"],
                    "news_title": it["title"],
                    "doc": rel["url"],
                    "doc_title": rel["title"],
                    "how": "页面标注",
                }
            )
            continue
        for book in books_of(it["title"]):
            hit = by_book.get(book)
            if hit and hit.get("url") != it["url"]:
                pairs.append(
                    {
                        "news": it["url"],
                        "news_title": it["title"],
                        "doc": hit["url"],
                        "doc_title": hit.get("title") or "",
                        "how": f"书名《{book}》",
                    }
                )
                break
    return pairs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="采集溧阳 / 常州政策文件与解读")
    ap.add_argument("--site", default="all", help="liyang / changzhou / all")
    ap.add_argument("--cat", default="", help="只采某栏目，逗号分隔（默认全部）")
    ap.add_argument("--pages", type=int, default=1, help="列表翻几页（默认 1）")
    ap.add_argument("--limit", type=int, default=20, help="每栏目最多新条目（0=不限）")
    ap.add_argument("--delay", type=float, default=2.0, help="请求间隔秒（默认 2）")
    ap.add_argument("--due", type=float, default=0, help="距上次成功不足 N 小时则退出")
    ap.add_argument("--fetch", action="store_true", help="抓正文并缓存")
    ap.add_argument("--no-docs", action="store_true", help="不顺着解读页补抓原文")
    ap.add_argument("--import", dest="do_import", action="store_true", help="抓完入库")
    ap.add_argument("--dry-run", action="store_true", help="只看增量，不落数据不入库")
    args = ap.parse_args(argv)

    state = load_state()
    if args.due and state.get("last_run"):
        waited = (time.time() - float(state["last_run"])) / 3600
        if waited < args.due:
            print(f"[crawl] 距上次采集 {waited:.1f} 小时，未到 {args.due} 小时，跳过")
            return 0

    sites = list(SITES) if args.site == "all" else [args.site]
    for s in sites:
        if s not in SITES:
            print(f"[crawl] ! 未知站点：{s}")
            return 2

    wanted = {c.strip() for c in args.cat.split(",") if c.strip()}
    fetcher = Fetcher(delay=args.delay)
    all_items: list[dict[str, Any]] = []
    for s in sites:
        cats = SITES[s]["cats"]
        if wanted:
            cats = {k: v for k, v in cats.items() if k in wanted}
            if not cats:
                print(f"[crawl] ! {s} 没有栏目：{','.join(sorted(wanted))}")
                continue
        print(f"\n[crawl] == {SITES[s]['name']}（{len(cats)} 个栏目）")
        all_items += collect(s, cats, args.pages, args.limit, state["items"], fetcher)

    print(f"\n[crawl] 新增 {len(all_items)} 条（已抓过的不再列）")
    if not all_items:
        return 0
    if not args.fetch:
        for it in all_items[:40]:
            print(f"   {it['date']}  [{it['cat']}] {it['title'][:56]}")
        if len(all_items) > 40:
            print(f"   …… 另有 {len(all_items) - 40} 条")
        print("\n[crawl] 只扫了列表。要抓正文加 --fetch，要入库再加 --import")
        return 0
    if args.dry_run:
        print("[crawl] --dry-run，不抓正文")
        return 0

    got = fetch_bodies(all_items, fetcher)
    if not args.no_docs:
        got += fetch_docs(got, fetcher, state["items"], limit=args.limit or 40)
    pairs = pair_up(got, state["items"])
    print(f"[crawl] 配对：{len(pairs)} 组")
    for p in pairs[:20]:
        print(f"   解读《{p['news_title'][:26]}》 ← {p['how']} → 《{p['doc_title'][:26]}》")

    CRAWL.mkdir(parents=True, exist_ok=True)
    for it in got:
        site_dir = RAW_DIR / it["site"]
        site_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha1(it["url"].encode()).hexdigest()[:12] + ".json"
        (site_dir / name).write_text(
            json.dumps(it, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        state["items"][it["url"]] = {
            "site": it["site"],
            "cat": it["cat"],
            "title": it["title"],
            "date": it.get("date") or "",
            "raw": f"raw/{it['site']}/{name}",
            "fetched_at": int(time.time()),
            "has_body": bool(it.get("body")),
        }

    # 配对写进文件时不带正文，只留「谁对应谁」，答复层和界面都读得动
    old: list[dict[str, Any]] = []
    if PAIRS_FILE.exists():
        try:
            got_old = json.loads(PAIRS_FILE.read_text(encoding="utf-8"))
            old = got_old if isinstance(got_old, list) else []
        except json.JSONDecodeError:
            old = []
    merged = {(p["news"], p["doc"]): p for p in old if p.get("news") and p.get("doc")}
    for p in pairs:
        merged[(p["news"], p["doc"])] = p
    PAIRS_FILE.write_text(
        json.dumps(list(merged.values()), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    tally = materialize([it for it in got if it.get("body")])
    print(
        f"[crawl] 落盘：解读 {tally['news']} 份 / 法规 {tally['law']} 份 / "
        f"制度 {tally['rule']} 份 / 原文薄（只有印发通知，不入库） {tally.get('thin', 0)} 份"
    )

    rc = 0
    if args.do_import:
        rc = run_import(tally)
    else:
        print("[crawl] 未入库。确认无误后加 --import，或用两个导入器手工跑")

    state["last_run"] = int(time.time())
    save_state(state)
    news_n = sum(1 for it in got if it["cat"] in NEWS_CATS)
    print(
        f"[crawl] 完成：解读 {news_n} 条 / 原文 {len(got) - news_n} 条，"
        f"state 已更新（下次只抓增量）"
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
