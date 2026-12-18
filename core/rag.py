"""通用文档 RAG：把上传的文件变成可检索的原文片段。

与 core/knowledge.py 的分工：
- knowledge.py 检索的是**系统内部已有的结构化数据**（指标口径、督办台账、会议记录），
  用 bigram + 术语加权，零依赖，返回的每条都带出处。
- 本模块检索的是**用户上传的任意文档**（政策文件、报告、汇报材料），落盘成
  分类库，切块建索引，问句来了按相关度召回原文片段。

界面上两者合并成一个「知识库」：清单页把系统记录和上传文档排在一起，靠
`kind == "doc"` 区分。合并发生在 app/main.py（`_kb_doc_entries`），不在这里 ——
两个模块谁也不该成为对方的下游。

两条链路都守同一条边界：**检索到的永远是真实存在的原文，模型不参与复述**。
数字进不进模型与"怎么检索"无关 —— 向量也好、bigram 也好，找到的都是原文，
原文带出处展示，模型没有机会把甲文件的话安到乙文件头上。

## 向量化是可选的

项目立身之本是「标准库即可跑」。向量化要 onnxruntime / fastembed 这类第三方
依赖，所以走**懒加载 + 静默降级**：

- 装了 fastembed（`pip install fastembed`）→ 真向量检索，能召回"用词不同但
  意思相关"的片段；
- 没装 → 退回 bigram 关键词检索（复用 knowledge.py 的思路），功能照常，只是
  召不回同义改写。

判定在 import 时做一次，之后每次调用只查一个布尔，不反复 try。

## 存储

- 控制面（库、文档的元数据）进 `data/rag.json`，复用 core/store.py 的 JSON 方案，
  跟项目其余部分一致，能进 git diff、坏了能手工修。
- 原文落盘 `data/rag_files/<kb_id>/<doc_id>.<ext>`，索引里只存切块和向量，
  不重复存全文。
- 每个库一个 SQLite 向量索引（`data/rag_idx/<kb_id>.sqlite`）。SQLite 是标准库
  自带，不破零依赖；embedding 用 struct.pack 存 BLOB，检索时进程内算余弦，
  几百上千块足够快 —— 这正是 octop 的 KnowledgeIndex 做法，规模再大才需要
  专用向量库。

## 依赖方向

本模块只依赖标准库 + 同项目 core 模块（store / docparse），不感知 HTTP。
将来包成 MCP 工具直接拿 create_base / upload_document / search 去用即可。
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import re
import secrets
import sqlite3
from contextlib import closing
import struct
import threading
from datetime import date
from pathlib import Path
from typing import Any

import embedding
import fastvec
import store

# ── 目录 ──────────────────────────────────────────────────────────────────
FILES_DIR = store.DATA_DIR / "rag_files"
INDEX_DIR = store.DATA_DIR / "rag_idx"
FILE = "rag"

# 切块参数（照 octop 的固定窗口 + 重叠）
CHUNK_SIZE = 800
CHUNK_OVERLAP = 120

# 检索默认参数（照 octop 的 retrieve.py）
DEFAULT_K = 8
DEFAULT_CHAR_BUDGET = 6000

# 库与文档的数量上限
MAX_BASES = 20
MAX_DOCS_PER_BASE = 100
MAX_DOC_BYTES = 9 * 1024 * 1024          # 单个文件解码后上限（与附件接口一致）
_MAX_PREVIEW_CHARS = 12000                # 单个文档参与切块的最大字数


# ── 向量化：懒加载 + 降级 ────────────────────────────────────────────────
#
# 复用 core/embedding.py 的共享向量化（fastembed + bge-small-zh-v1.5，
# 内网离线加载）。不可用就 _HAVE_EMBED = False，检索退回 bigram。
_HAVE_FASTEMBED = embedding.embedding_available()

_HAVE_EMBED = False


def _embed_model():
    """懒加载一个中文 embedding 模型。失败返回 None（调用方降级）。

    直接委托共享模块的实例，不再自己缓存一份。
    """
    global _HAVE_EMBED
    model = embedding._embed_model()
    _HAVE_EMBED = model is not None
    return model


def embedding_available() -> bool:
    return embedding.embedding_available()


def _embed(texts: list[str]) -> list[list[float]] | None:
    """把一串文本变成向量。不可用返回 None。"""
    return embedding.embed(texts)


# ── bigram 降级检索（与 knowledge.py 同一套思路） ─────────────────────────
#
# 中文没空格、标准库没分词器，把问句和片段都切成相邻二字组求覆盖率，是零依赖下
# 最稳的做法。这里只用于向量化不可用时的兜底，逻辑比 knowledge.py 精简：
# 片段是上传文档切出来的，没有"术语/单位/台账编号"那套加权。

_STOP_PHRASES = (
    "请问", "帮我", "查一下", "查查", "看一下", "看看", "介绍一下", "讲讲", "说说",
    "是怎么", "怎么", "如何", "什么", "哪些", "哪个", "多少", "为什么", "为何",
    "是否", "有没有", "是不是", "能不能", "可以", "一下", "有关", "关于", "相关",
    "情况", "怎么样",
)
_STOP_CHARS = set("的了吗呢吧啊呀哦么是在有和与及或就都也还很太更最把被让给对从向往于着过")


def _bigrams(text: str) -> set[str]:
    s = str(text or "")
    for p in _STOP_PHRASES:
        s = s.replace(p, " ")
    s = "".join(c for c in s if c not in _STOP_CHARS)
    s = re.sub(r"[\s\W_]+", "", s)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


# ── 切块 ──────────────────────────────────────────────────────────────────


def chunk_text(text: str, *, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """固定窗口 + 重叠切块。照 octop 的 chunk_text，纯字符窗口不做语义切分。"""
    if size <= 0:
        raise ValueError("size must be positive")
    if overlap < 0 or overlap >= size:
        raise ValueError("overlap must be non-negative and smaller than size")
    content = (text or "").strip()
    if not content:
        return []
    step = size - overlap
    chunks: list[str] = []
    for start in range(0, len(content), step):
        chunks.append(content[start : start + size])
        if start + size >= len(content):
            break
    return chunks


# ── 结构化切块：按条 / 按章 / 整篇 ────────────────────────────────────────
#
# 固定 800 字窗口对「一份文件讲一件事」是够的，对法规和制度就不行：命中的是
# 「某文件第 7 块」，而不是「第X条」。而条例的答复单位本来就是条 —— 引用时说不
# 出第几条，等于没引用。这里按文本自身的层级切，和 `lawbook` 的分条解析同源，
# 只是这里还要处理没有条号的制度（章级）和成篇的政策新闻（篇级）。

CHUNK_MODES = ("", "article", "chapter", "whole")
_CHUNK_MAX = 1200          # 单块上限：超了按段落再拆，避免一条顶别人十条
_ART_RE = re.compile(r"^第([一二三四五六七八九十百零〇两\d]{1,6})条")
_TOC_RE = re.compile(r"^目\s*录$")
_HEAD_RE = re.compile(
    r"^(第[一二三四五六七八九十]+[章节]"
    r"|[一二三四五六七八九十]+、)"
)
# 注意不把「（一）」「1.」当标题：它们在公文里是**条内的项**，不是层次。
# 当成标题切，一份 45 条的办法会被切成 38 个碎块，每条只剩半句。


def _split_long(text: str, limit: int = _CHUNK_MAX) -> list[str]:
    """把超长的一节按段落切开。段落比句子好切：公文一句能有一百多字。"""
    if len(text) <= limit:
        return [text]
    paras = [p for p in str(text).split("\n") if p.strip()]
    out: list[str] = []
    buf = ""
    for p in paras:
        if len(buf) + len(p) + 1 > limit and buf:
            out.append(buf.strip())
            buf = p
        else:
            buf = f"{buf}\n{p}" if buf else p
    if buf.strip():
        out.append(buf.strip())
    # 单段本身超限（无换行的长文）：退回定长切，总比截断强
    final: list[str] = []
    for piece in out:
        final.extend(chunk_text(piece, size=limit, overlap=0) if len(piece) > limit else [piece])
    return final


def _head_label(line: str, limit: int = 28) -> str:
    """标题行的短标签：「四十三、严格控制以市政府名义召开的全市性大会…」要的是前半句。

    公文的小标题常常就是整段第一句话，原样塞进 meta 会在界面上和正文重复一遍。
    """
    s = str(line or "").strip()
    for sep in ("。", "；", "，", "：", " "):
        if sep in s[:limit + 8]:
            s = s.split(sep)[0]
            break
    return s[:limit]


def chunk_structured(text: str, mode: str = "article") -> list[dict[str, Any]]:
    """按文本自身的层级切块，每块带一段 meta（条号 / 章节名）。

    三种粒度对应三类东西，这不是风格选择，是引用单位不同：

    - `article`：法规、办法、细则 —— 答复要落到「第X条」，所以按条切。
      认不出任何一条时退回 `chapter`，再退不回就按定长切（不静默返回空）。
    - `chapter`：制度、规范、工作方案 —— 没有条号，只有「一、二、三」式层次，
      答复落到「第几部分」。
    - `whole`：政策新闻、解读、通报 —— 本身是一篇完整的话，切开就没了语境，
      整篇作为一块，保留「这是一篇报道」的完整性。
    """
    content = str(text or "").strip()
    if not content:
        return []
    if mode == "whole":
        return [{"text": content, "meta": {"mode": "whole"}}]

    lines = [ln.strip() for ln in content.replace("\r", "").split("\n") if ln.strip()]
    if not any(_HEAD_RE.match(ln) or _ART_RE.match(ln) for ln in lines):
        # 没有任何可认的层级：如实退回定长，并在 meta 里标明，别假装切过
        return [{"text": c, "meta": {"mode": "fixed"}} for c in chunk_text(content)]

    out: list[dict[str, Any]] = []
    chapter = ""
    toc = False                # 正在目录段里：整段跳过，见下
    toc_chap = ""              # 目录段里最后一个章标题（正文的第一章，见下）
    pre: list[str] = []        # 章标题：拼到下一块开头，自己不单独成块
    buf: list[str] = []
    head_meta: dict[str, Any] = {}

    def flush() -> None:
        nonlocal buf
        body = "\n".join(buf).strip()
        buf = []
        if not body:
            return
        for part in _split_long(body):
            meta = dict(head_meta)
            # 章名在**开块时**就定下，不能到 flush 才取：flush 往往是被下一章
            # 的标题触发的，那时 chapter 已经翻篇，这一块会被记到下一章名下。
            label = meta.pop("_chapter", None)
            if label is None:
                label = chapter
            if label:
                meta.setdefault("chapter", label)
            out.append({"text": part, "meta": meta})

    for ln in lines:
        # 目录：门户页和红头文件都爱在正文前印一遍「第一章…第七章」，
        # 逐行看跟真正的章节一模一样。条文模式下整段跳过，从第一条重新开始，
        # 否则第一块会吸进一串章节目录，章名也会被目录里的「第六章」带偏。
        if mode == "article" and _TOC_RE.match(ln):
            flush()
            pre = []
            toc = True
            toc_chap = ""
            chapter = ""
            continue
        if toc:
            if _ART_RE.match(ln):
                # 目录到此为止。目录里那串章名不是正文的章：正文会把第一章再
                # 写一遍，而目录最后一个「第X章」常常是最后一章 —— 拿它当起始
                # 章，第一条就会被记成「第八章」。所以只认紧跟第一条的那个。
                toc = False
                if toc_chap:
                    chapter = _head_label(toc_chap)
            else:
                if _HEAD_RE.match(ln) and "章" in _HEAD_RE.match(ln).group(0):
                    toc_chap = ln
                continue
        m_art = _ART_RE.match(ln)
        m_head = _HEAD_RE.match(ln)
        is_chap = bool(m_head and m_head.group(0).startswith("第") and "章" in m_head.group(0))
        if is_chap:
            # 章标题不单独成块：「第二章 政务服务」切开就是一粒只有标题的结果，
            # 占名额不给内容。但它也不能丢 —— 阅读视图要看到章名，全文还原靠块
            # 首尾相接，丢了标题就成了没章节的文。所以留着、拼进下一块开头。
            chapter = _head_label(ln)
            flush()
            pre = [ln]
            continue
        if mode == "article":
            # 条文模式只认「第X条」：条内的「（一）」「1.」是款的编号，不是新块
            if m_art:
                flush()
                head_meta = {"mode": "article", "no_cn": f"第{m_art.group(1)}条", "_chapter": chapter}
                buf = pre + [ln]
                pre = []
            else:
                if pre:
                    buf, pre = pre + buf, []
                buf.append(ln)
            continue
        if m_head:
            flush()
            head_meta = {"mode": "chapter", "heading": _head_label(ln), "_chapter": chapter}
            buf = pre + [ln]
            pre = []
            continue
        if pre:
            buf, pre = pre + buf, []
        buf.append(ln)
    if pre:
        buf = pre + buf
    flush()
    if pre:
        buf = pre + buf
    flush()

    if mode == "article" and not any(p["meta"].get("no_cn") for p in out):
        # 说是法规却一条都没认出：退回章级，至少比整篇一块强
        return chunk_structured(content, "chapter")
    return out


# ── 控制面（JSON） ────────────────────────────────────────────────────────


def _empty() -> dict[str, Any]:
    return {"version": 1, "bases": []}


def _state() -> dict[str, Any]:
    raw = store.read_strict(FILE, _empty())
    if not isinstance(raw, dict) or not isinstance(raw.get("bases"), list):
        raise ValueError("知识库目录结构异常")
    raw.setdefault("version", 1)
    raw.setdefault("bases", [])
    return raw


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


def _doc_path(kb_id: str, doc_id: str, filename: str) -> Path:
    return FILES_DIR / kb_id / f"{doc_id}{Path(filename).suffix.lower()}"


# ── 政策时效 ────────────────────────────────────────────────────────────
#
# 政务知识库和通用知识库的分水岭就在这一节：通用库管「有没有」，政务库还得管
# 「还算不算数」。文档进库之后全文检索永远命中，模型于是永远理直气壮地引用一份
# 2019 年就废止的文件 —— 这不是模型在编，是知识库过期了，而界面上完全看不出来。
#
# 四个字段够用，不建政策关系图谱：
#   doc_no          文号（「某政发〔2023〕7 号」），出处里比只有标题可信
#   effective_from  施行日期，当天起有效
#   effective_to    废止日期，**当天起视为失效**
#   superseded_by   替代文件（名字或文号，自由文本）
#
# 状态不落库、每次现算：落一个 `status` 字段就要有人去改它，而「今天是否过期」
# 是会变的 —— 存下来的那天和看的那天不是同一天。

DATE_FIELDS = ("effective_from", "effective_to")


def norm_date(value: Any) -> str:
    """把日期归一成 ``YYYY-MM-DD``；空值返回 ``""``，看不懂的抛 ValueError。

    用户填的是政务写法（``2023年5月1日``、``2023/5/1``），存的和比的是同一套
    —— ISO 字符串按字典序就是时间序，省掉一个日期类型。
    """
    s = str(value or "").strip()
    if not s:
        return ""
    s = s.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
    s = "-".join([p for p in s.split("-") if p != ""])
    if re.fullmatch(r"\d{8}", s):
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if not m:
        raise ValueError(f"看不懂的日期：{value}（写成 2023-05-01 或 2023年5月1日）")
    y, mo, d = (int(x) for x in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError as exc:
        raise ValueError(f"日期不存在：{value}") from exc


def validity(doc: dict[str, Any] | None, today: date | None = None) -> dict[str, Any]:
    """这份文件现在还算不算数。

    三种状态之外还有一个「未标」——不标时效的文件仍然是可检索的（政务库里九成
    文件没有明确废止日），但界面必须说清「这条没有时效信息」，而不是默认它有效。
    默认有效是这类系统最容易造成的事故：没人核对过，系统却给了背书。
    """
    doc = doc or {}
    today = today or date.today()
    since = str(doc.get("effective_from") or "")
    until = str(doc.get("effective_to") or "")
    repl = str(doc.get("superseded_by") or "").strip()
    out = {
        "state": "unknown",
        "label": "未标时效",
        "detail": "",
        "from": since,
        "to": until,
        "superseded_by": repl,
        "stale": False,
    }
    if until and today.isoformat() >= until:
        out.update(state="expired", label="已废止", stale=True,
                   detail=f"{until} 起废止" + (f"，替代文件：{repl}" if repl else ""))
        return out
    if since and today.isoformat() < since:
        out.update(state="upcoming", label="尚未施行",
                   detail=f"{since} 起施行" + (f"，将替代：{repl}" if repl else ""))
        return out
    if since or until:
        out.update(state="valid", label="现行有效",
                   detail=f"{since} 起施行" if since else f"有效至 {until}")
    return out


def is_active(v: dict[str, Any] | None) -> bool:
    """能不能当「现行有效」用：只有 state=valid 才算。

    已废止、尚未施行不算；**未标时效的也不算** —— 用户明确要「只看现行」时，
    系统不能替没核对过的文件背书。默认检索（only_valid=False）仍会保留它们，
    并在结果里标「未标时效」。
    """
    return str((v or {}).get("state") or "unknown") == "valid"


def set_validity(kb_id: str, doc_id: str, *, effective_from: Any = None,
                 effective_to: Any = None, superseded_by: Any = None,
                 doc_no: Any = None) -> dict[str, Any] | None:
    """改一份文件的时效与文号。只动传进来的字段，没传的保持原样。

    `None` 与 `""` 要分开：「表单里没这一栏」和「把这一栏清空」是两件事，
    混成一个的话，只改施行日期就会顺手把废止日期抹掉。
    """
    patch: dict[str, Any] = {}
    clear: list[str] = []
    for key, raw in (("effective_from", effective_from), ("effective_to", effective_to)):
        if raw is None:
            continue          # 没传 = 不动
        val = norm_date(raw)
        if val:
            patch[key] = val
        else:
            clear.append(key)  # 传了空串 = 清空（表单里把日期删掉就是这个意思）
    if superseded_by is not None:
        val = str(superseded_by or "").strip()[:80]
        if val:
            patch["superseded_by"] = val
        else:
            clear.append("superseded_by")
    if doc_no is not None:
        val = str(doc_no or "").strip()[:80]
        if val:
            patch["doc_no"] = val
        else:
            clear.append("doc_no")
    if not patch and not clear:
        return None

    got: dict[str, Any] = {}

    def _do(cfg: dict[str, Any]) -> dict[str, Any]:
        for base in cfg.get("bases") or []:
            if base.get("id") != kb_id:
                continue
            for doc in base.get("documents") or []:
                if doc.get("id") != doc_id:
                    continue
                # 先后校验要拿**合并之后**的值来比：只改废止日的时候，施行日
                # 是库里的旧值，只看 patch 永远比不出来
                since = patch.get("effective_from") or doc.get("effective_from") or ""
                until = patch.get("effective_to") if "effective_to" in patch else (
                    "" if "effective_to" in clear else doc.get("effective_to") or "")
                if since and until and until < since:
                    raise ValueError("废止日期早于施行日期，这两栏是不是填反了")
                doc.update(patch)
                for key in clear:
                    doc.pop(key, None)
                got.update(doc)
                return cfg
        return cfg

    store.update(FILE, _do, _empty())
    return got or None


# ── 向量索引（每库一个 SQLite） ──────────────────────────────────────────


# 检索缓存：一次问句要扫 7 个库、7851 块，每块 512 维逐条点积实测 0.26 s。
# 失效键用 SQLite 的 `PRAGMA data_version`：**别的连接**一提交它就变。
# 为什么不用文件 mtime：Windows 上同一时钟刻度内的 UPDATE 可能 mtime/size 都不变，
# 缓存就会一直返回旧块（测试里「把 embedding 全置 NULL 后 has_vectors 仍为真」
# 复现的就是这个）；而 data_version 是 SQLite 自己维护的，跨进程写也认。
# 读连接常驻（每个库一条），顺带避免「读一次就把 WAL 合并掉再重读」。
_IDX_CACHE: dict[str, dict[str, Any]] = {}
_READ_CONNS: dict[str, sqlite3.Connection] = {}
_IDX_LOCK = threading.RLock()


def _drop_index_cache(kb_id: str) -> None:
    _IDX_CACHE.pop(str(kb_id), None)


def _close_index(kb_id: str) -> None:
    _IDX_CACHE.pop(str(kb_id), None)
    conn = _READ_CONNS.pop(str(kb_id), None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _empty_index() -> dict[str, Any]:
    return {"ver": None, "rows": [], "blobs": None, "mat": None}


def _index_rows(kb_id: str) -> dict[str, Any]:
    """读一个库的块与向量（缓存）。有 numpy 时 mat 已归一化，只等问句点积。"""
    kb_id = str(kb_id)
    path = INDEX_DIR / kb_id / "index.sqlite"
    with _IDX_LOCK:
        if not path.exists():
            _close_index(kb_id)
            return _IDX_CACHE.setdefault(kb_id, _empty_index())
        conn = _READ_CONNS.get(kb_id)
        if conn is None:
            try:
                conn = sqlite3.connect(path, check_same_thread=False)
            except sqlite3.DatabaseError:
                return _IDX_CACHE.setdefault(kb_id, _empty_index())
            _READ_CONNS[kb_id] = conn
        try:
            ver = int(conn.execute("PRAGMA data_version").fetchone()[0])
            hit = _IDX_CACHE.get(kb_id)
            if hit is not None and hit["ver"] == ver:
                return hit
            rows: list[tuple[str, int, str, str]] = []
            blobs: list[bytes] = []
            for doc_id, ordinal, text, blob, meta_json in conn.execute(
                "SELECT doc_id, ordinal, text, embedding, meta_json FROM chunks "
                "WHERE embedding IS NOT NULL"
            ):
                rows.append((str(doc_id), int(ordinal), str(text), str(meta_json or "{}")))
                blobs.append(blob)
        except sqlite3.DatabaseError:
            _close_index(kb_id)
            return _IDX_CACHE.setdefault(kb_id, _empty_index())
        mat = None
        if blobs:
            dims = {len(b) // 4 for b in blobs}
            if len(dims) == 1:
                mat = fastvec.from_blobs(blobs, dims.pop())
        # 用上矩阵就不再留 BLOB 副本（省一份和矩阵同样大的内存）；退化路径才需要它
        cache = {"ver": ver, "rows": rows, "blobs": None if mat is not None else blobs, "mat": mat}
        _IDX_CACHE[kb_id] = cache
        return cache


class _Index:
    """一个知识库的 SQLite 向量索引。embedding 存 BLOB，进程内算余弦。"""

    def __init__(self, kb_id: str):
        self._kb_id = kb_id
        self._path = INDEX_DIR / kb_id / "index.sqlite"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    embedding BLOB,
                    meta_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path)

    def replace_doc_chunks(
        self,
        doc_id: str,
        texts: list[str],
        embeddings: list[list[float]] | None = None,
        *,
        metadata: list[dict[str, Any]] | None = None,
    ) -> None:
        if embeddings is not None and len(texts) != len(embeddings):
            raise ValueError("texts and embeddings must have the same length")
        rows: list[tuple[str, str, int, str, bytes | None, str]] = []
        for ordinal, text in enumerate(texts):
            vec = None
            if embeddings is not None:
                vec = struct.pack(f"<{len(embeddings[ordinal])}f", *[float(x) for x in embeddings[ordinal]])
            meta = metadata[ordinal] if metadata is not None else {}
            import json

            rows.append(
                (
                    f"{doc_id}:{ordinal}",
                    doc_id,
                    ordinal,
                    text,
                    vec,
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                )
            )
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
            conn.executemany(
                "INSERT INTO chunks(chunk_id, doc_id, ordinal, text, embedding, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        # 这份文件重建了块：检索缓存里的向量与文本都作废
        _drop_index_cache(self._kb_id)

    def delete_doc(self, doc_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        _drop_index_cache(self._kb_id)

    def has_vectors(self) -> bool:
        """这个库里有没有一块带向量。

        存在的理由：入库时向量模型不可用（seed 脚本用系统 python 跑、fastembed
        只装在本机 venv 里就是这个结果），切块照建、向量全空。此时若还只走向量
        一路，`WHERE embedding IS NOT NULL` 扫回零行 —— 库看着有 30 份文件，
        搜什么都是空。检索方必须能问出这件事，然后改走关键词。

        顺带就是缓存的入口：查一次就知道有没有、有哪些块，后面检索直接用。
        """
        return bool(_index_rows(self._kb_id)["rows"])

    def set_embeddings(self, doc_id: str, vectors: dict[int, list[float]]) -> int:
        """按 ordinal 回填向量，只动传进来的那些块。返回更新条数。

        只 UPDATE 不重建：切块文本没变，重建要重新解析原文，而原文未必还在
        （扫描件、已删的临时文件）。回填是对「索引已经在、向量缺席」这个状态
        唯一安全的修法。
        """
        if not vectors:
            return 0
        with closing(self._connect()) as conn, conn:
            n = 0
            for ordinal, vec in vectors.items():
                blob = struct.pack(f"<{len(vec)}f", *[float(x) for x in vec])
                cur = conn.execute(
                    "UPDATE chunks SET embedding = ? WHERE doc_id = ? AND ordinal = ?",
                    (blob, doc_id, int(ordinal)),
                )
                n += max(0, int(cur.rowcount or 0))
        if n:
            _drop_index_cache(self._kb_id)
        return n

    def search(self, query_vec: list[float], k: int) -> list[dict[str, Any]]:
        """按余弦相似度返回 top-k 块（只对有向量的块算）。"""
        if k <= 0:
            return []
        query = [float(x) for x in query_vec]
        cache = _index_rows(self._kb_id)
        rows = cache["rows"]
        if not rows:
            return []
        hits: list[dict[str, Any]] = []

        # 有 numpy：一次矩阵乘出全部分数。meta 只解析进 top-k 的那几行，
        # 不再为 7851 块各解析一次 JSON（那一步单独就要 20 ms）。
        if cache["mat"] is not None:
            got = fastvec.top(cache["mat"], query, k)
            if got is None:
                return []
            for i, score in got:
                doc_id, ordinal, text, meta_json = rows[i]
                hits.append(
                    {
                        "doc_id": doc_id,
                        "ordinal": ordinal,
                        "text": text,
                        "score": score,
                        "meta": _load_meta(meta_json),
                    }
                )
            return hits

        qnorm = math.sqrt(sum(x * x for x in query))
        if qnorm == 0:
            return []
        for row, blob in zip(rows, cache["blobs"] or []):
            doc_id, ordinal, text, meta_json = row
            vec = struct.unpack(f"<{len(blob) // 4}f", blob)
            if len(vec) != len(query):
                continue
            norm = math.sqrt(sum(x * x for x in vec))
            score = 0.0 if norm == 0 else sum(a * b for a, b in zip(query, vec)) / (qnorm * norm)
            hits.append(
                {
                    "doc_id": doc_id,
                    "ordinal": ordinal,
                    "text": text,
                    "score": score,
                    "meta": _load_meta(meta_json),
                }
            )
        hits.sort(key=lambda h: h["score"], reverse=True)
        return hits[:k]


def _load_meta(raw: Any) -> dict[str, Any]:
    """meta_json 的容错解析。老库里这一列全是 '{}'，坏值当没有。"""
    if not raw:
        return {}
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _all_chunks(kb_id: str) -> list[dict[str, Any]]:
    """取一个库全部块（供 bigram 降级检索用）。"""
    path = INDEX_DIR / kb_id / "index.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT doc_id, ordinal, text, meta_json FROM chunks").fetchall()
    return [{"doc_id": d, "ordinal": o, "text": t, "meta": _load_meta(m)} for d, o, t, m in rows]


# ── 向量回填：把「有切块、没向量」的库修回可检索 ──────────────────────────
#
# 这个状态真实存在过：`seed_docs.py` / `seed_govinfo.py` 用系统 python 跑，
# 而 fastembed 只装在本机 venv 里 —— `_embed()` 返回 None，几十份文件全部落成
# `embedded: false`。之后服务进程里有模型，检索却只走向量一路，扫回零行。
# 表现不是报错，是「知识库有 30 份文件，搜正文一个字都不出来」。
#
# 回填而不是重建索引：切块文本没变，重建要重新解析原文，而原文可能是扫描件、
# 也可能已经被删。只 UPDATE 那一列 BLOB，是最小且可重复的修法。


def reembed(kb_id: str = "", *, force: bool = False) -> dict[str, Any]:
    """给已有切块补算向量。

    - `kb_id` 留空 = 全部库；指定则只修那一库。
    - `force=True` 连已向量化的块也重算（换了模型、要统一维度时用）。

    返回逐库统计，CLI 与接口都拿它说话。模型不可用时**抛错**而不是静默返回
    零：调用方要么在装配环境，要么得知道这次没修成。
    """
    probe = _embed(["探测"])
    if probe is None:
        raise RuntimeError(
            "向量模型不可用（fastembed 未安装，或本地缓存里没有 bge-small-zh-v1.5）。"
            "改用装了 fastembed 的解释器重跑，或接受关键词检索。"
        )
    bases = [b for b in _state()["bases"] if not kb_id or b["id"] == kb_id]
    if kb_id and not bases:
        raise LookupError("分类库不存在")
    out: dict[str, Any] = {"docs": 0, "chunks": 0, "skipped": 0, "bases": []}
    for base in bases:
        idx = _Index(base["id"])
        per: dict[str, Any] = {"id": base["id"], "name": base["name"],
                               "docs": 0, "chunks": 0, "skipped": 0}
        changed = False
        for doc in base.get("documents") or []:
            if doc.get("embedded") and not force:
                per["skipped"] += 1
                out["skipped"] += 1
                continue
            chunks = document_chunks(base["id"], doc["id"])
            if not chunks:
                per["skipped"] += 1
                out["skipped"] += 1
                continue
            vecs = _embed([c["text"] for c in chunks])
            if vecs is None:
                raise RuntimeError("向量化中途失败（模型被回收？），重跑一次即可")
            n = idx.set_embeddings(doc["id"], {c["ordinal"]: v for c, v in zip(chunks, vecs)})
            if n <= 0:
                per["skipped"] += 1
                out["skipped"] += 1
                continue
            doc["embedded"] = True
            per["docs"] += 1
            per["chunks"] += n
            out["docs"] += 1
            out["chunks"] += n
            changed = True
        if changed:
            embedded = {d["id"] for d in base["documents"] if d.get("embedded")}
            with store.lock_for(FILE):
                current = get_base(base["id"])
                if current:
                    for doc in current["documents"]:
                        if doc["id"] in embedded:
                            doc["embedded"] = True
                    _bump(current)
        out["bases"].append(per)
    return out



# ── 库与文档管理 ──────────────────────────────────────────────────────────


def list_bases() -> list[dict[str, Any]]:
    out = []
    for b in _state()["bases"]:
        docs = [d for d in b.get("documents") or []]
        out.append(
            {
                "id": b["id"],
                "name": b["name"],
                "description": b.get("description") or "",
                "created_at": b.get("created_at"),
                "doc_count": len(docs),
                "chunk_count": sum(int(d.get("chunk_count") or 0) for d in docs),
                "kind": b.get("kind") or "",
                "label": b.get("label") or "",
            }
        )
    return out


@store.serialized(FILE)
def create_base(
    name: str,
    description: str = "",
    kind: str = "",
    label: str = "",
) -> dict[str, Any]:
    """建一个分类库。

    `kind` / `label` 是可选的**归类**：知识库清单页按类型分 chip，库不挂归类就
    落到「上传文档」这个兜底类里；挂了（比如「重点领域」）则单独成类。这两个
    字段只是清单页的归类，不影响检索 —— 检索始终按库走，不按类走。
    """
    name = str(name or "").strip()
    if not name:
        raise ValueError("分类库名称不能为空")
    state = _state()
    if len(state["bases"]) >= MAX_BASES:
        raise ValueError(f"最多创建 {MAX_BASES} 个分类库")
    if any(b["name"] == name for b in state["bases"]):
        raise ValueError(f"已存在同名分类库「{name}」")
    import time

    base = {
        "id": _new_id("kb"),
        "name": name,
        "description": str(description or "").strip(),
        "created_at": int(time.time()),
        "documents": [],
    }
    # 只有挂了归类才写这两个键：默认库不该在 rag.json 里多出两个空字段，
    # 否则「没分类」和「分类叫空字符串」在文件里长得一样。
    if str(kind or "").strip():
        base["kind"] = str(kind).strip()
        base["label"] = str(label or "").strip()
    state["bases"].append(base)
    store.write(FILE, state)
    _Index(base["id"])  # 提前建好索引目录
    return base


@store.serialized(FILE)
def ensure_base(
    name: str,
    description: str = "",
    *,
    kind: str = "",
    label: str = "",
) -> dict[str, Any]:
    """按库名取库，没有就建。

    `create_base` 遇到重名会抛错，而导入器每次跑都会「取或建」——每个调用方
    自己先遍历再判断，迟早漏一处。库已存在时**不改** `kind/label`：归类可能
    是人在面板上手工调过的，一次导入不该把它盖回默认值。
    """
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("分类库名称不能为空")
    for b in _state()["bases"]:
        if b["name"] == clean:
            return b
    return create_base(clean, description, kind=kind, label=label)


def resolve_bases(names_or_ids: list[str] | tuple[str, ...] | None) -> list[str]:
    """把「库名或库 id」解析成现存库 id：保序、去重、解析不到的直接跳过。

    专家卡里的 `domain.bases` 存的是**库名**（人要能读懂、能在面板里勾），
    而 `search()` 要的是库 id。这层换算只写一份：库被改名或删掉之后，
    各调用方的行为必须一致 —— 跳过，不抛异常，也不拿别的库顶上。
    """
    wanted = [str(x).strip() for x in (names_or_ids or []) if str(x or "").strip()]
    if not wanted:
        return []
    bases = _state()["bases"]
    by_id = {b["id"]: b["id"] for b in bases}
    by_name = {b["name"]: b["id"] for b in bases}
    out: list[str] = []
    for key in wanted:
        bid = by_id.get(key) or by_name.get(key)
        if bid and bid not in out:
            out.append(bid)
    return out


def get_base(kb_id: str) -> dict[str, Any] | None:
    for b in _state()["bases"]:
        if b["id"] == kb_id:
            return b
    return None


@store.serialized(FILE)
def update_base(
    kb_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    kind: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """改分类库的名称、说明或归类。

    `kind`/`label` 只决定清单页分到哪个 chip，不影响检索（检索始终按库走）。
    传 `None` 是「这一项不动」，传空串是「摘掉」—— 两者必须分开，否则
    调用方没法同时表达「别改我名字」和「把这个库的归类清掉」。

    `kind="doc"` 视同清空：`doc` 是清单页的兜底类，挂在库上反而会跟兜底
    重名，chip 里出现两个「上传文档」。
    """
    base = get_base(kb_id)
    if base is None:
        raise ValueError("分类库不存在")
    upd = dict(base)
    if name is not None:
        clean = str(name).strip()
        if not clean:
            raise ValueError("分类库名称不能为空")
        if any(b["name"] == clean and b["id"] != kb_id for b in _state()["bases"]):
            raise ValueError(f"已存在同名分类库「{clean}」")
        upd["name"] = clean
    if description is not None:
        upd["description"] = str(description).strip()
    if kind is not None:
        k = str(kind).strip()
        if k and k != "doc":
            upd["kind"] = k
            upd["label"] = str(label if label is not None else "").strip() or k
        else:
            upd.pop("kind", None)
            upd.pop("label", None)
    elif label is not None:
        if "kind" not in upd:
            raise ValueError("这个库还没有归类，先设 kind 再设 label")
        upd["label"] = str(label).strip() or upd["kind"]
    return _bump(upd)


@store.serialized(FILE)
def delete_base(kb_id: str) -> bool:
    state = _state()
    keep = [b for b in state["bases"] if b["id"] != kb_id]
    if len(keep) == len(state["bases"]):
        return False
    state["bases"] = keep
    store.write(FILE, state)
    _close_index(kb_id)
    _remove_tree(FILES_DIR / kb_id)
    _remove_tree(INDEX_DIR / kb_id)
    return True


def _remove_tree(path: Path) -> None:
    import shutil

    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _bump(updated: dict[str, Any]) -> dict[str, Any]:
    state = _state()
    for i, b in enumerate(state["bases"]):
        if b["id"] == updated["id"]:
            state["bases"][i] = updated
            break
    store.write(FILE, state)
    return updated


# ── 解析：复用 docparse，未支持的格式明说 ────────────────────────────────


def _parse_bytes(data: bytes, name: str) -> tuple[str, str]:
    """解析文件为纯文本，返回 (text, error)。

    只给「不要页码」的调用方用；上传走 `_parse_document`，那份还要页码映射。
    """
    text, _meta, err = _parse_document(data, name)
    return text, err


def _is_pdf(name: str, data: bytes) -> bool:
    """后缀和文件头任一说是 PDF 就算。

    PDF 后缀被改错的（比如 .pdf 存成了 txt）很少见，但反过来 —— 从网盘下来
    后缀丢了 —— 很常见，所以文件头也要认一眼。
    """
    return (name or "").lower().endswith(".pdf") or data[:4] == b"%PDF"


def _parse_document(data: bytes, name: str) -> tuple[str, dict[str, Any], str]:
    """解析成 (文本, 页码元信息, 错误)。

    页码元信息只对 PDF 有：`{count, starts, indexed, scanned, capped}`。
    `starts[i]` 是第 i 页正文在全文里的起始偏移，前端拿它把「命中位置」换成
    「第几页」—— 阅读视图显示的本来就是那一页的图。
    """
    if not data:
        return "", {}, "文件是空的"
    low = (name or "").lower()
    if _is_pdf(low, data):
        return _parse_pdf(data)
    if low.endswith((".md", ".txt", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".html", ".htm")):
        text = _read_text_bytes(data)
        if text.strip():
            return text, {}, ""
        return "", {}, "文件里没有文字"
    import docparse

    out = docparse.parse_book(data, name, limit=_MAX_PREVIEW_CHARS)
    if out.get("ok"):
        return out["text"], {}, ""
    return "", {}, out.get("error") or "解析失败"


def _parse_pdf(data: bytes) -> tuple[str, dict[str, Any], str]:
    """PDF：按页取文字层，顺手记下每页的起点。

    页码是 PDF 阅读视图的骨架 —— 没有它，"命中在第 5 页"就只能退回"命中在
    第 3400 个字"，而用户看的是页面图。所以这里拼全文时手工算偏移，不靠
    `"\\n".join` 之后再去数。
    """
    import pdfdoc

    got = pdfdoc.extract(data)
    if not got.get("ok"):
        return "", {}, str(got.get("error") or "PDF 解析失败")

    starts: list[int] = []
    parts: list[str] = []
    pos = 0
    for page in got["pages"]:
        body = str(page.get("text") or "").strip()
        starts.append(pos)
        parts.append(body)
        pos += len(body) + 1  # +1 是 join 时那个换行

    text = "\n".join(parts)
    # 和文本文件同一个上限：超了只索引前面这部分，后面页码照样能翻（预览图
    # 是从原文件渲染的，不依赖索引），但要如实说"只索引了前 N 页"。
    if len(text) > _MAX_PREVIEW_CHARS:
        text = text[:_MAX_PREVIEW_CHARS]
    indexed = sum(1 for s in starts if s < len(text))
    meta = {
        "count": int(got.get("page_count") or len(starts)),
        "starts": starts[:indexed],
        "indexed": indexed,
        "scanned": bool(got.get("scanned")),
        "capped": indexed < int(got.get("page_count") or len(starts)),
    }
    return text, meta, ""


def _read_text_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc).replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


# ── 文档上传 / 删除 ───────────────────────────────────────────────────────


def upload_document(
    kb_id: str,
    filename: str,
    content: bytes,
    *,
    content_type: str = "",
    doc_no: str = "",
    effective_from: str = "",
    effective_to: str = "",
    superseded_by: str = "",
    chunk_mode: str = "",
    role: str = "",
    source_url: str = "",
) -> dict[str, Any]:
    """上传并入库。可在上传时就带上时效信息，也可以之后用 `set_validity` 补。

    上传时能带上是因为窗口期就这么长：文件刚落盘、人还记得这份文件什么时候
    废止，顺手填两栏的成本最低；等到发问时才发现引用的是废纸，再回头补已经晚了。

    `chunk_mode` 决定切块粒度（见 `chunk_structured`）：法规按条、制度按章、
    政策新闻整篇。空字符串是原来的固定窗口 —— 上传面板里人传的杂文件没有
    「条」可依，动它只会让召回变差。

    `role` 标这份文件在答复里能当什么用：`norm` 制度依据（可引为规定）、
    `news` 政策动态（只作背景，不作依据）。不标就按普通文件处理。
    """
    base = get_base(kb_id)
    if base is None:
        raise LookupError("分类库不存在")
    if len(base["documents"]) >= MAX_DOCS_PER_BASE:
        raise ValueError(f"一个分类库最多 {MAX_DOCS_PER_BASE} 个文档")
    if len(content) > MAX_DOC_BYTES:
        raise ValueError(f"文件超过 {MAX_DOC_BYTES // (1024 * 1024)}MB")

    # 日期先验：落盘和建索引都在后面，等写到一半才发现日期填错，就留下一个
    # 没有清单条目的孤儿文件，谁也清不掉
    since = norm_date(effective_from)
    until = norm_date(effective_to)
    if since and until and until < since:
        raise ValueError("废止日期早于施行日期，这两栏是不是填反了")

    # 只留文件名：有的客户端会把整条本地路径当 name 传上来（浏览器不会，脚本
    # 会），存进清单就变成「C:/Users/xxx/Desktop/…」这种一屏放不下的标题。
    # 顺带挡掉 `../` 这种不像文件名的东西 —— 名字只用于显示和取后缀。
    raw_name = str(filename or "").strip()
    name = Path(raw_name.replace("\\", "/")).name.strip() or "未命名"
    name = name[:120] or "未命名"
    text, pages, err = _parse_document(content, name)
    if err:
        raise ValueError(f"{name}：{err}")

    chunks = chunk_text(text)
    metas: list[dict[str, Any]] = [{} for _ in chunks]
    mode = str(chunk_mode or "")
    if mode:
        if mode not in CHUNK_MODES:
            raise ValueError(f"不认识的切块粒度：{mode}")
        parts = chunk_structured(text, mode)
        chunks = [p["text"] for p in parts]
        metas = [p["meta"] for p in parts]
    # 扫描件没有文字层，索引为空 —— 但它有页面图，能翻能看，只是搜不到。
    # 一律拒收会连带砍掉"能看"这件事，而红头文件扫描件恰恰是最常见的来文。
    scanned = bool(pages.get("scanned"))
    if not chunks and not scanned:
        raise ValueError(f"{name}：没有可索引的文字")

    # 向量化（可能降级为 None）
    vecs = _embed(chunks)

    doc_id = _new_id("doc")
    import time

    doc = {
        "id": doc_id,
        "name": name,
        "content_type": content_type or "",
        "byte_size": len(content),
        "chars": len(text),
        "chunk_count": len(chunks),
        "embedded": vecs is not None,
        "created_at": int(time.time()),
    }
    if mode:
        doc["chunk_mode"] = mode
    if role:
        doc["role"] = role
    if str(source_url or "").strip():
        # 采集来的文件（政策原文、解读、新闻）要给得回原处：本地这份是拷贝，
        # 出处的时效与更正以原页面为准
        doc["source_url"] = str(source_url).strip()[:400]
    # 时效四栏：填了才存。空字段不进库，`validity()` 见到就报「未标时效」——
    # 这和「标了但过期」是两件事，界面上不能混。
    for key, val in (("doc_no", str(doc_no or "").strip()[:80]),
                     ("effective_from", since),
                     ("effective_to", until),
                     ("superseded_by", str(superseded_by or "").strip()[:80])):
        if val:
            doc[key] = val
    if pages:
        # 页码表进控制面：阅读视图靠它把「命中位置」换算成「第几页」。
        # 12000 字上限下最多几十页，几百个整数，不值得另开一个文件。
        doc["pages"] = pages
    # 解析与向量化可并行。提交时重新校验最新目录，避免覆盖别人的上传或删除。
    with store.lock_for(FILE):
        current = get_base(kb_id)
        if current is None:
            raise LookupError("分类库不存在")
        if len(current["documents"]) >= MAX_DOCS_PER_BASE:
            raise ValueError(f"一个分类库最多 {MAX_DOCS_PER_BASE} 份文档")
        path = _doc_path(kb_id, doc_id, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        idx = _Index(kb_id)
        indexed = False
        try:
            path.write_bytes(content)
            idx.replace_doc_chunks(doc_id, chunks, vecs, metadata=metas if mode else None)
            indexed = True
            current["documents"].append(doc)
            _bump(current)
        except Exception:
            try:
                if indexed:
                    idx.delete_doc(doc_id)
            finally:
                path.unlink(missing_ok=True)
            raise
    return doc


def list_documents(kb_id: str) -> list[dict[str, Any]]:
    base = get_base(kb_id)
    if base is None:
        return []
    return list(base.get("documents") or [])


def browse_documents() -> list[dict[str, Any]]:
    """跨库列出全部文档，新→旧。

    和 `list_documents` 是两个用途：那个要指定库、给单库的管理面板用；
    这个供知识库页面当条目浏览，所以要带上库名，否则「XX政策.pdf」看不出
    它属于哪个库、为什么会被召回。
    """
    out: list[dict[str, Any]] = []
    for b in _state()["bases"]:
        for d in b.get("documents") or []:
            out.append(
                {
                    **d,
                    "kb_id": b["id"],
                    "kb_name": b["name"],
                    # 库挂的归类（见 create_base）：清单页据此分 chip。
                    # 没挂的落回「doc」，也就是「上传文档」那个兜底类。
                    "kb_kind": b.get("kind") or "doc",
                    "kb_label": b.get("label") or "",
                }
            )
    out.sort(key=lambda d: int(d.get("created_at") or 0), reverse=True)
    return out


def summary_document(question: str) -> dict[str, Any] | None:
    """摘要请求中省略的标题字词可跳过，但留下的字必须按顺序匹配同一篇标题。"""
    if not re.search(r"总结|概括|归纳|梳理|摘要|要点", question):
        return None
    quoted = re.search(r"《([^》]+)》", question)
    topic = quoted.group(1) if quoted else re.sub(
        r"请帮我|请你|帮我|总结|概括|归纳|梳理|提炼|一下|这篇文章|这份文件|主要内容|主要|核心|要点|摘要", "", question
    )
    topic = re.sub(r"[^\w]", "", topic).strip("请的").casefold()
    if len(topic) < 4:
        return None
    candidates = {}
    for doc in browse_documents():
        name = re.sub(r"[^\w]", "", Path(doc["name"]).stem).casefold()
        letters = iter(name)
        if all(c in letters for c in topic):
            candidates.setdefault(name, doc)
    if topic in candidates:
        return candidates[topic]
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    return None


def preview_chunks(kb_id: str, doc_id: str, limit: int = 3) -> list[str]:
    """取一篇文档开头的若干块，给清单页做预览。

    不重新解析原文件：索引里存的就是切好的原文，再解一遍只为得到同样的
    结果，还多一次格式兼容的风险。
    """
    path = INDEX_DIR / kb_id / "index.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT text FROM chunks WHERE doc_id = ? ORDER BY ordinal LIMIT ?",
            (doc_id, max(1, int(limit))),
        ).fetchall()
    return [str(r[0]) for r in rows]


def preview_chunks_many(
    kb_id: str, doc_ids: list[str], limit: int = 3
) -> dict[str, list[str]]:
    """一次取一个库里多篇文档的开头块，给知识库清单页用。

    清单页要列几百篇，逐篇调 `preview_chunks` 会开几百次 SQLite —— 实测 207 篇
    要 12 秒，打开知识库像卡住。这里按库开一次连接、一条 IN 查询取回，再按
    `ordinal` 截前几块；结果与逐篇调用一致，只是把连接开销摊薄。
    """
    ids = [str(x) for x in doc_ids if str(x)]
    if not ids:
        return {}
    path = INDEX_DIR / kb_id / "index.sqlite"
    if not path.exists():
        return {}
    marks = ",".join("?" for _ in ids)
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            f"SELECT doc_id, text FROM chunks WHERE doc_id IN ({marks})"
            " ORDER BY doc_id, ordinal",
            ids,
        ).fetchall()
    out: dict[str, list[str]] = {}
    for doc_id, text in rows:
        bucket = out.setdefault(str(doc_id), [])
        if len(bucket) < max(1, int(limit)):
            bucket.append(str(text))
    return out


# ── 阅读视图：全文还原、章节切分、命中定位 ──────────────────────────────
#
# 清单页原先只给「前 3 块 + 四格元信息」，读起来像一张表。文件不是表格，
# 它是章节结构；检索命中的也不是"某个 800 字窗口"，而是"某份文件的某一节"。
# 这里把两件事补齐：还原全文、认出章节，再把命中块映射到章节上。


def document_chunks(kb_id: str, doc_id: str) -> list[dict[str, Any]]:
    """按顺序取一篇文档的全部块（原文，不含向量）。"""
    path = INDEX_DIR / kb_id / "index.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT ordinal, text FROM chunks WHERE doc_id = ? ORDER BY ordinal",
            (doc_id,),
        ).fetchall()
    return [{"ordinal": int(o), "text": str(t)} for o, t in rows]


def document_text(kb_id: str, doc_id: str) -> str:
    """从索引还原全文。

    不重新解析原文件：索引里的块就是当初解析出来的那一份，重解只会多一次
    格式兼容的风险。切块是固定步长（size - overlap），拼回去时每块去掉与
    已拼文本尾部重叠的那 `CHUNK_OVERLAP` 个字即可。
    """
    chunks = document_chunks(kb_id, doc_id)
    if not chunks:
        return ""
    acc = chunks[0]["text"]
    for c in chunks[1:]:
        cut = min(CHUNK_OVERLAP, len(c["text"]))
        acc += c["text"][cut:]
    return acc


# 章节标题识别。政策文件的层级就这几种写法，一份文件里常混着用：
#   # 一级 / ## （一）…   （markdown）
#   第一章 / 第一部分
#   一、总体目标
#   （一）主要任务
#   1. 具体措施
# 只认「整行就是标题」，且不超过 _MAX_HEADING_CHARS 字 —— 正文里
# 「一、二、三产业融合」这种句子不该把文档切成两半。
_MAX_HEADING_CHARS = 40
# 纯数字编号（1. / 2、）在公文里既可能是小标题，也可能是条款。条款的特征是
# 带冒号/句号、句子长 —— 「1. 本单元业主表决通过：专有部分面积占……」当标题
# 认会把正文切得七零八落，所以这一路额外收紧。
_MAX_DIGIT_HEADING_CHARS = 24
_HEADING_RE = re.compile(
    r"^(?:(?P<md>#{1,6})\s*(?P<md_t>.+?)"
    r"|(?P<cn>第[一二三四五六七八九十百零〇\d]+[章节篇部分])\s*(?P<cn_t>.*)"
    r"|(?P<num>[一二三四五六七八九十百零〇]{1,4})、\s*(?P<num_t>.+)"
    r"|(?P<paren>[（(][一二三四五六七八九十百零〇\d]{1,4}[）)])\s*(?P<paren_t>.+)"
    r"|(?P<digit>\d{1,2}(?:\.\d{1,2})*)[、.．]\s*(?P<digit_t>\S.*)"
    r")$"
)


def _split_head(text: str) -> tuple[str, str]:
    """把「一、总体目标：到 2026 年底……」拆成标题和同行正文。

    公文里标题和第一句经常写在同一行（尤其是「一、总体目标：……」），整行当
    标题会把这段内容吞掉 —— 阅读视图上只剩一个标题、正文空着。有冒号就拆，
    没有就是纯标题。
    """
    m = re.match(r"^(.{1,30}?)[：:]\s*(.+)$", (text or "").strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return (text or "").strip(), ""


def _heading_of(line: str) -> tuple[str, int, str] | None:
    """一行如果像标题，返回 (标题文本, 层级, 同行正文)，否则 None。"""
    stripped = (line or "").strip()
    if not stripped or len(stripped) > _MAX_HEADING_CHARS:
        return None
    m = _HEADING_RE.match(stripped)
    if not m:
        return None
    if m.group("md"):
        title, rest = _split_head(m.group("md_t"))
        return title, len(m.group("md")), rest
    if m.group("cn"):
        title, rest = _split_head(stripped)
        return title, 1, rest
    if m.group("num"):
        title, rest = _split_head(stripped)
        return title, 1, rest
    if m.group("paren"):
        title, rest = _split_head(stripped)
        return title, 2, rest
    if len(stripped) > _MAX_DIGIT_HEADING_CHARS or re.search(r"[：:。；;]", stripped):
        return None
    return stripped, 3, ""


def split_chapters(text: str) -> list[dict[str, Any]]:
    """按标题行把正文切成章节。

    返回 [{title, level, start, end, text}]，按原文顺序。第一个标题之前的内容
    单独成一段（title 为空、level 0）—— 政策文件开头常有发文单位、成文日期，
    丢掉它们会让预览从半句话开始。整篇没有标题时，全文就是一段。
    """
    content = str(text or "")
    if not content.strip():
        return []

    marks: list[tuple[int, str, int, str]] = []
    pos = 0
    for line in content.split("\n"):
        hit = _heading_of(line)
        if hit:
            # 行首可能有缩进，偏移要算到标题真正开始的位置
            offset = len(line) - len(line.lstrip())
            marks.append((pos + offset, hit[0], hit[1], hit[2]))
        pos += len(line) + 1

    if not marks:
        return [{"title": "", "level": 0, "start": 0, "end": len(content), "text": content.strip("\n")}]

    out: list[dict[str, Any]] = []
    if marks[0][0] > 0:
        head = content[: marks[0][0]]
        if head.strip():
            out.append({"title": "", "level": 0, "start": 0, "end": marks[0][0], "text": head.strip("\n")})
    for i, (start, title, level, rest) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(content)
        segment = content[start:end]
        # 标题单独给，正文从标题那一行剩下的部分（冒号后的内容）+ 后续行开始，
        # 前端才不会把标题显示两遍，也不会丢掉写在标题行里的第一句。
        after = segment.split("\n", 1)[1].lstrip("\n") if "\n" in segment else ""
        body = f"{rest}\n{after}".strip("\n") if rest else after
        out.append({"title": title, "level": level, "start": start, "end": end, "text": body})
    return out


def _chapter_index(chapters: list[dict[str, Any]], pos: int) -> int:
    """字符偏移落在第几章。章节按 start 升序，线性扫足够（一章几千字以内）。"""
    if not chapters:
        return 0
    for i, c in enumerate(chapters):
        if int(c["start"]) <= pos < int(c["end"]):
            return i
    return len(chapters) - 1


def _page_of(starts: list[int], pos: int) -> int:
    """字符偏移落在第几页（1 起）。starts 是每页正文起点，升序。

    用二分而不是线性扫：一份 300 页的文件每章都要算一次，线性扫是 O(页数×章节数)。
    """
    if not starts:
        return 0
    return max(1, bisect.bisect_right(starts, max(0, int(pos))))


def doc_hits(kb_id: str, doc_id: str, query: str, k: int = 6) -> list[dict[str, Any]]:
    """一篇文档内部的命中块（带 ordinal，供映射到章节）。

    复用 `search` 而不是再写一套打分：同一个问句对同一份文件，问答复用的
    召回结果和这里看到的应该是同一批块，否则「页面说命中第 3 章、问答却引
    第 5 段」只是时间问题。
    """
    q = str(query or "").strip()
    if not q:
        return []
    hits = search([kb_id], q, k=max(24, k * 6), char_budget=10**9)
    mine = [h for h in hits if h["doc_id"] == doc_id]
    return mine[:k]


def doc_view(
    kb_id: str,
    doc_id: str,
    query: str = "",
    *,
    max_chars: int = 40000,
) -> dict[str, Any] | None:
    """一篇文档的阅读视图：元信息 + 章节 + 命中章节。

    `max_chars` 是上限不是目标：正常政策文件几千到两万字，全给。只有病态的
    超大文本才截断，并在返回值里如实标 `truncated`，前端不能假装它是全文。
    """
    base = get_base(kb_id)
    if base is None:
        return None
    doc = next((d for d in base["documents"] if d["id"] == doc_id), None)
    if doc is None:
        return None

    text = document_text(kb_id, doc_id)
    truncated = False
    if max_chars and len(text) > max_chars:
        text = text[:max_chars]
        truncated = True
    chapters = split_chapters(text)

    # PDF 的页码表：有了它，前端才能把章节/命中换成「第几页」并加载那一页的图
    pages_meta = doc.get("pages") or {}
    starts = list(pages_meta.get("starts") or [])
    if starts:
        for c in chapters:
            c["page"] = _page_of(starts, int(c.get("start") or 0))

    hits: list[dict[str, Any]] = []
    q = str(query or "").strip()
    if q:
        step = CHUNK_SIZE - CHUNK_OVERLAP
        for h in doc_hits(kb_id, doc_id, q):
            chunk_text_ = str(h["text"])
            # 章节定位用「块起点 + 词在块内的位置」，不是块起点：一个块常横跨
            # 两三节，只按起点算会把它整段记到上一节头上。字面找不到（换了说法、
            # 只靠语义命中）时退回块中点，比起点更不容易指错。
            idx = chunk_text_.find(q)
            pos = int(h["ordinal"]) * step + (idx if idx >= 0 else len(chunk_text_) // 2)
            ch = _chapter_index(chapters, pos)
            # 命中片段：语义命中时正文里根本没有原词（换说法也能召回），只高亮
            # 正文等于什么都没标。给一小段命中原文，让人看见"凭什么是这一节"。
            anchor = idx if idx >= 0 else 0
            snip_start = max(0, anchor - 100)
            snippet = chunk_text_[snip_start : snip_start + 320].strip()
            if snip_start > 0:
                snippet = "…" + snippet
            if snip_start + 320 < len(chunk_text_):
                snippet += "…"
            hits.append(
                {
                    "chapter": ch,
                    "chapter_title": chapters[ch]["title"] if chapters else "",
                    "page": _page_of(starts, pos) if starts else 0,
                    "ordinal": h["ordinal"],
                    "score": round(float(h.get("score") or 0), 3),
                    "count": chunk_text_.count(q) if q else 0,
                    "snippet": snippet,
                }
            )

    return {
        "ok": True,
        "doc": {
            "id": doc["id"],
            "name": doc["name"],
            "kb_id": kb_id,
            "kb_name": base["name"],
            # 归类（见 create_base）：阅读视图头部的类型标签用它，
            # 否则挂了「重点领域」的库里的文件，打开后还是写着「上传文档」
            "kb_kind": base.get("kind") or "doc",
            "kb_label": base.get("label") or "",
            "byte_size": int(doc.get("byte_size") or 0),
            "chars": len(text),
            "chunk_count": int(doc.get("chunk_count") or 0),
            "embedded": bool(doc.get("embedded")),
            "created_at": int(doc.get("created_at") or 0),
            "chapters": len(chapters),
            # 时效跟着阅读视图一起回：详情页要能就地改，也要能一眼看见「已废止」
            "doc_no": str(doc.get("doc_no") or ""),
            "effective_from": str(doc.get("effective_from") or ""),
            "effective_to": str(doc.get("effective_to") or ""),
            "superseded_by": str(doc.get("superseded_by") or ""),
            # 用途：`norm` 可作依据、`news` 只作背景（见 upload_document 的 role）。
            # 阅读视图头部要把它说出来 —— 一份政策解读和一份政府工作规则长得一样，
            # 但引用起来一个是「根据」、一个只能是「据报道」，打开时就该看出来。
            "role": str(doc.get("role") or ""),
            # 采集来源：政策解读与原文配对（见 app/main._kb_pair_index）靠它。
            # 详情里也带上，阅读视图那侧才行得通「看原文」——清单接口有 pair
            # 但阅读视图是另一个请求，不带就只剩一行备注文字。
            "source_url": str(doc.get("source_url") or ""),
            "validity": validity(doc),
        },
        # PDF 才有：总页数 / 已索引页数 / 是不是扫描件。前端据此决定显示页面图
        # 还是章节文字，并如实说明"这份没有文字层，只能看图"。
        "pages": {
            "count": int(pages_meta.get("count") or 0),
            "indexed": int(pages_meta.get("indexed") or 0),
            "scanned": bool(pages_meta.get("scanned")),
            "capped": bool(pages_meta.get("capped")),
        }
        if pages_meta
        else None,
        "chapters": chapters,
        "truncated": truncated,
        "hits": hits,
        "query": q,
    }


@store.serialized(FILE)
def delete_document(kb_id: str, doc_id: str) -> bool:
    base = get_base(kb_id)
    if base is None:
        return False
    doc = next((d for d in base["documents"] if d["id"] == doc_id), None)
    if doc is None:
        return False
    base["documents"] = [d for d in base["documents"] if d["id"] != doc_id]
    _bump(base)
    _Index(kb_id).delete_doc(doc_id)
    p = _doc_path(kb_id, doc_id, doc["name"])
    if p.exists():
        p.unlink(missing_ok=True)
    with _PAGE_LOCK:
        _PAGE_CACHE.clear()  # 文件没了，缓存里的图也不能再被取到
    return True


# ── 页面图（PDF 的"预览图"） ──────────────────────────────────────────────
#
# 阅读视图展示的是"这份文件的这一页"，所以图必须在服务端渲染：把原始 PDF 交给
# 浏览器自带的阅读器也行不通 —— 一要浏览器支持内联 PDF，二来那样就绕过了我们
# 自己的命中定位，用户看到的和检索命中的对不上。
#
# 缓存 24 页：翻页是来回的，单页渲染 10~30ms 不算贵，但连续翻十页会卡；
# 24 页 × 约 40KB 完全可以忽略。

_PAGE_CACHE: dict[tuple[str, int, int], bytes] = {}
_PAGE_CACHE_MAX = 24
# 服务是 ThreadingHTTPServer，一屏里六张页面图会同时打进来。没有这把锁的话
# "边遍历边 evict" 会撞出 `RuntimeError: dictionary changed size during
# iteration` —— 表现为随机几张图 503，而单张手动打开又都是好的。
_PAGE_LOCK = threading.Lock()


def page_image(kb_id: str, doc_id: str, page_no: int, *, width: int = 900) -> bytes | None:
    """渲染 PDF 的第 page_no 页为 PNG。文档不存在或无页码表时返回 None。

    `pages.count` 是文件真实页数，不是索引页数 —— 没索引到的页也能翻，
    只是里面搜不到东西。
    """
    base = get_base(kb_id)
    if base is None:
        return None
    doc = next((d for d in base["documents"] if d["id"] == doc_id), None)
    if doc is None or not (doc.get("pages") or {}).get("count"):
        return None
    path = _doc_path(kb_id, doc_id, doc["name"])
    if not path.exists():
        return None

    key = (doc_id, int(page_no), int(width))
    with _PAGE_LOCK:
        hit = _PAGE_CACHE.get(key)
    if hit is not None:
        return hit

    # 渲染放在锁外：一页十几毫秒，串行起来六张图就得排队，而同一个 key 重复
    # 渲染一次的代价比排队小。
    import pdfdoc

    png = pdfdoc.render(path.read_bytes(), int(page_no), width=width)
    with _PAGE_LOCK:
        while len(_PAGE_CACHE) >= _PAGE_CACHE_MAX:
            _PAGE_CACHE.pop(next(iter(_PAGE_CACHE)), None)
        _PAGE_CACHE[key] = png
    return png


# ── 检索 ──────────────────────────────────────────────────────────────────

# 向量余弦相似度召回下限。与 knowledge.py 同一套判断：bge-small-zh 对
# 「短查询 vs 长片段」有个 0.3~0.5 的背景相似度，语义不沾边也落在里面
# （实测「银河系有多少颗恒星」与「海绵城市导则」余弦 0.378，误召回导致
# 问数把「拒答」误判成「命中资料库」）。真命中都在 0.6 以上。定 0.55，
# 低于它不召回，宁可说没有也不硬凑。
#
# 但**字面命中不看这个分**（见 `_literal_hit`）。这里的片段长 800 字，一个三四字
# 的词落在里面会被稀释：实测「双随机」对确实写了这三个字的那一块只有 0.296，
# 「消防通道」0.337，「预付卡」0.408。照 0.55 一刀切，用户搜一个文件里原样写着
# 的词，得到的是「没有相关文件」——这是最难解释的一种错。字面对上就是字面上对，
# 和 knowledge.py 里「编号命中不看阈值」同一条道理：确定的证据比阈值可靠。
MIN_VECTOR_SIM = 0.55

# 字面检索（bigram 覆盖率）的下限。原来只要求「有交集」，于是「猫粮品牌对比
# 评测」只撞上「品牌」二字，覆盖率 1/6=0.167 也算命中，把两部营商环境条例和
# 三篇规划解读全召回来 —— 库里明明没有这个话题，界面却说「找到 5 条」。没有
# 向量时这是唯一一路，阈值就得自己兜住：一个二字组对上不算相关，两个以上
# （2/6≈0.33）才可能是「换了个说法在问同一件事」。
_MIN_BIGRAM_COVER = 0.3

# 字面命中也要有下界：查询太短会把整个库翻出来（搜「水」应该走语义，不该把写了
# 「水」字的每块都列出来），所以 2 个字以上才启用。
# 候选池放宽到 60：字面命中的块排名可能很靠后（那条 0.296 的排第 5），只取 top-k
# 会先被截掉；`_Index.search` 本来就要算遍全库再切片，放宽不增加成本。
_MIN_LITERAL_CHARS = 2
_LITERAL_POOL = 60


def _plain(text: str) -> str:
    """只留字：去掉空白、标点和 markdown 记号。

    切块是纯字符窗口，片段里常带「## 三、分类整治要求」这种标题记号，用户搜
    「分类整治要求」时字面是对的，但原样比对会被「三、」和空格卡住。两边都先
    去干净再比，口径才一致。
    """
    return re.sub(r"[\s\W_]+", "", str(text or "").lower())


def _literal_hit(query: str, text: str) -> bool:
    """问句是否原样落在这段里（去标点空白后逐字比对）。

    刻意不做同义、不做词干：这一路只证明一件事——他说的字，这段里真有。语义
    相关但换了说法的交给向量分，两路各管一段，不互相替。
    """
    q = _plain(query)
    if len(q) < _MIN_LITERAL_CHARS:
        return False
    return q in _plain(text)


def name_hit(filename: str, query: str) -> bool:
    """问句是否落在文件名里。

    单列一路是因为文件名比正文短得多：搜「加装电梯办事指南」，正文里这个词
    会被 800 字窗口稀释到 0.3 上下，而文件名本来就是那个名字。用户打全名时
    要找的就是这份文件，不该让它排在一堆正文命中后面。

    中文文件名常被中间几个字隔开（「加装电梯办事指南」vs 搜「加装电梯指南」），
    逐字 in 会漏，所以整串没对上时再看二字组覆盖率。
    """
    q = _plain(query)
    if len(q) < _MIN_LITERAL_CHARS:
        return False
    name = _plain(filename)
    if q in name:
        return True
    parts = _bigrams(q)
    if not parts:
        return False
    return sum(1 for p in parts if p in name) / len(parts) >= 0.7


def search(
    kb_ids: list[str],
    query: str,
    *,
    k: int = DEFAULT_K,
    char_budget: int = DEFAULT_CHAR_BUDGET,
    only_valid: bool = False,
) -> list[dict[str, Any]]:
    """跨库检索，返回按相关度降序的原文片段，每条带出处。

    两个信号取并集：向量分够高（语义相关，允许换说法），或者字面命中（他说的
    字这段里原样有）。只留向量分一条路的话，800 字片段会把短查询稀释到 0.3 上下，
    字面上明摆着写着也检不出来。

    `only_valid=True` 时只返回现行有效的文件（`state=valid`），已废止、尚未施行、
    未标时效的都不返回。
    """
    q = str(query or "").strip()
    if not q or not kb_ids or k <= 0 or char_budget <= 0:
        return []

    query_vec = _embed([q])
    ranked: list[dict[str, Any]] = []

    for kb_id in kb_ids:
        base = get_base(kb_id)
        if base is None:
            continue
        doc_by_id = {d["id"]: d for d in base["documents"]}
        idx = _Index(kb_id)
        # 按**库**判断走哪条路，不能按「模型在不在」判断。模型在、库里没向量
        # （seed 时模型不可用留下的库）是最坏的一种组合：走向量扫回零行，而
        # 关键词路又因为 query_vec 非空被跳过 —— 静默返回空结果，看起来像
        # 「库里真没有」。这种库改走 bigram，宁可召不准也不能召不到。
        use_vec = query_vec is not None and idx.has_vectors()
        if use_vec:
            # 候选池放宽：字面命中可能排名很靠后，先取 top-k 会把它们截掉
            hits = idx.search(query_vec[0], k=max(k, _LITERAL_POOL))
            # 向量路设下限，挡掉语义不沾边的背景相似度；字面命中的例外见
            # `_literal_hit` —— 那一路不看分。
            hits = [h for h in hits if h["score"] >= MIN_VECTOR_SIM or _literal_hit(q, h["text"])]
        else:
            hits = _bigram_search(kb_id, q, k=k)
        for h in hits:
            doc = doc_by_id.get(h["doc_id"])
            if doc is None:
                continue
            v = validity(doc)
            if only_valid and not is_active(v):
                continue
            # 废止文件**不剔除，只降权**。剔除看着更「干净」，但用户问的很可能
            # 就是那份旧文件（「2019 年那个办法怎么规定的」），搜不到等于系统
            # 假装它不存在。降权让现行文件排在前面，同时把「已废止」如实带出去。
            score = h["score"] * (0.55 if v["stale"] else 1.0)
            ranked.append(
                {
                    "kb_id": kb_id,
                    "kb_name": base["name"],
                    "doc_id": h["doc_id"],
                    "doc_name": doc["name"],
                    "ordinal": h["ordinal"],
                    "text": h["text"],
                    "score": score,
                    "raw_score": h["score"],
                    "validity": v,
                    "method": "vector" if use_vec else "bigram",
                    # 切块时留下的位置信息：法规是「第X条」，制度是「第几部分」。
                    # 空字典表示这份文件是定长窗口切的，说不出位置 —— 不编。
                    "meta": h.get("meta") or {},
                    "role": doc.get("role") or "",
                }
            )

    ranked.sort(key=lambda h: h["score"], reverse=True)
    return _trim_to_budget(ranked[:k], char_budget)


def _bigram_search(kb_id: str, query: str, k: int) -> list[dict[str, Any]]:
    q = _bigrams(query)
    if not q:
        return []
    scored = []
    for c in _all_chunks(kb_id):
        doc_bg = _bigrams(c["text"])
        if not doc_bg:
            continue
        inter = q & doc_bg
        if not inter:
            continue
        score = len(inter) / len(q)
        # 只覆盖到问句的一小截（「猫粮品牌对比评测」只撞上「品牌」两字），
        # 那不是相关，是两个字正好在同一份文件里。丢掉这一档，问什么都会
        # 回车一堆「两个字沾边」的法规和法律解释 —— 用户看到的是「搜什么都
        # 有结果」，实际上一条都不对。
        if score >= _MIN_BIGRAM_COVER:
            scored.append(
                {
                    "doc_id": c["doc_id"],
                    "ordinal": c["ordinal"],
                    "text": c["text"],
                    "meta": c.get("meta") or {},
                    "score": score,
                }
            )
    scored.sort(key=lambda h: h["score"], reverse=True)
    return scored[:k]


def _trim_to_budget(hits: list[dict[str, Any]], char_budget: int) -> list[dict[str, Any]]:
    out = []
    remaining = char_budget
    for h in hits:
        text = h["text"].strip()[:remaining]
        if not text:
            continue
        out.append({**h, "text": text})
        remaining -= len(text)
        if remaining <= 0:
            break
    return out


def stats() -> dict[str, Any]:
    """给 /api/health 或界面显示的状态。"""
    state = _state()
    bases = state["bases"]
    docs = sum(len(b.get("documents") or []) for b in bases)
    chunks = sum(int(d.get("chunk_count") or 0) for b in bases for d in b.get("documents") or [])
    return {
        "bases": len(bases),
        "documents": docs,
        "chunks": chunks,
        "embedding": embedding_available(),
        "vector_active": _HAVE_EMBED or _embed_model() is not None,
    }


def warm() -> dict[str, Any]:
    """预热：把各库的块与归一化向量矩阵读进缓存。启动时后台跑一次。

    只读盘、不编码问句：矩阵是索引里现成的 BLOB，一次读入约几十毫秒，
    之后每次检索只剩一次矩阵乘。失败不算错（索引可能还没建）。
    """
    bases = list_bases()
    warmed = 0
    for b in bases:
        try:
            if _index_rows(b["id"])["mat"] is not None:
                warmed += 1
        except Exception:  # noqa: BLE001 —— 预热不承担可用性
            continue
    return {"ok": True, "bases": len(bases), "vectors": warmed}
