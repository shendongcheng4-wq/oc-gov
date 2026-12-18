"""公开网页检索。出处和摘要均取自搜索服务的同一条结果。"""
from __future__ import annotations

import re
from html import unescape
from http.client import HTTPException
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree


def _plain(value: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value)).split())


def search(query: str, *, subject: str = "") -> tuple[str, list[dict]]:
    """有明确主体时过滤同名、近形词条，首轮偏题则用主体全称重查一次。"""
    subject = subject.strip()[:120]
    text, sources = _lookup(query)
    if not subject or not sources:
        return text, sources
    def relevant(rows: list[dict]) -> list[dict]:
        return [row for row in rows if subject.casefold() in
                (row["report"] + " " + row["snippet"]).casefold()]

    matches = relevant(sources)
    if not matches and query.strip() != subject:
        text, sources = _lookup(subject)
        if not sources:
            return text, sources
        matches = relevant(sources)
    if not matches:
        return "已联网检索，网页摘要未涉及所问对象，无法核实。", []
    return _excerpts(matches), matches


def _excerpts(sources: list[dict]) -> str:
    return "互联网检索 · 网页摘要\n" + "\n\n".join(
        f"【{s['report']}】{s['snippet']}" for s in sources
    )


def _lookup(query: str) -> tuple[str, list[dict]]:
    query = " ".join(query.split())[:300]
    if not query:
        return "缺少公开检索关键词。", []
    url = "https://cn.bing.com/search?" + urlencode({"q": query, "format": "rss", "mkt": "zh-CN"})
    try:
        request = Request(url, headers={"Accept": "application/rss+xml, application/xml"})
        with urlopen(request, timeout=6) as response:
            feed = ElementTree.fromstring(response.read(512_001))
        if feed.find("channel") is None:
            raise ValueError("invalid search feed")
    except (OSError, HTTPException, ValueError, ElementTree.ParseError):
        return "互联网检索暂时不可用，请稍后重试。", []

    sources = []
    seen = set()
    for item in feed.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        try:
            parsed = urlsplit(link)
            host = parsed.hostname
        except ValueError:
            continue
        title = _plain(item.findtext("title") or "")[:180]
        snippet = _plain(item.findtext("description") or "")[:420]
        if parsed.scheme not in ("http", "https") or not host or not title or not snippet or link in seen:
            continue
        sources.append({"kind": "web", "report": title, "department": host, "url": link, "snippet": snippet})
        seen.add(link)
        if len(sources) == 4:
            break
    if not sources:
        return "互联网检索未找到带来源的网页摘要。", []
    return _excerpts(sources), sources
