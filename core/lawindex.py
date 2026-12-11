"""法条向量索引：按「条」做 embedding，补 BM25 检不到的同义改写。

为什么单独一个索引，不塞进 `law.json`：

- `law.json` 是控制面，几千条已经是几百 KB；每条再带 512 维向量会涨到几十 MB，
  而且每次改一条就要重写整份文件。向量是**派生数据**，坏了可以重算，不该跟
  条文正文绑在一起。
- 一个库一个 SQLite（`data/law_idx.sqlite`），标准库自带，BLOB 存 float32，
  检索时进程内算余弦 —— 和 `rag.py` 的向量索引同一套做法，规模再大才需要专用库。

## 降级

模型不可用（fastembed 没装 / 本地没有 bge-small-zh-v1.5）时 `available()`
返回 False，`lawbook.search` 照旧走 BM25，不报错、不阻塞。索引缺失也一样：
**向量是加分项，不是检索的前置条件。**

## 什么时候重建

- 第一次：`python tools/law_reembed.py`
- 导入新法规后：`tools/law_import.py` 末尾会尽力同步一次；也可以手工跑
- `sync()` 按 `text_hash` 增量：条文没变就跳过，只补新增/改动；`force=True`
  全量重算（换模型、维度变了时用）
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
import struct
import threading
import time
from array import array
from pathlib import Path
from typing import Any

import embedding
import store

FILE = "law_idx"
DB_PATH = store.DATA_DIR / "law_idx.sqlite"

_MODEL = "BAAI/bge-small-zh-v1.5"
_BATCH = 32
# 余弦下限：低于它的向量命中不进结果（与 rag.MIN_VECTOR_SIM 同一个口径）
MIN_SIM = 0.55

_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"mtime": -1.0, "rows": []}


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS articles ("
        " book_id TEXT NOT NULL, no INTEGER NOT NULL, dim INTEGER NOT NULL,"
        " vec BLOB NOT NULL, text_hash TEXT NOT NULL, updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (book_id, no))"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def available() -> bool:
    """索引存在且模型可用。两个条件缺一都不能做向量检索。"""
    try:
        return DB_PATH.exists() and DB_PATH.stat().st_size > 0 and embedding.embedding_available()
    except OSError:
        return False


def stats() -> dict[str, Any]:
    """索引现状：条数、维度、模型、更新时间。索引不存在时返回零值。"""
    if not DB_PATH.exists():
        return {"articles": 0, "dim": 0, "model": "", "updated_at": 0}
    try:
        with _connect() as conn:
            n = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            dim = conn.execute("SELECT MAX(dim) FROM articles").fetchone()[0] or 0
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.DatabaseError:
        return {"articles": 0, "dim": 0, "model": "", "updated_at": 0}
    return {
        "articles": int(n),
        "dim": int(dim),
        "model": meta.get("model", ""),
        "updated_at": int(meta.get("updated_at", 0) or 0),
    }


def _text(book: dict[str, Any], art: dict[str, Any]) -> str:
    """喂给模型的文本：书名 + 章名 + 节名 + 条文。

    书名和章名是立法者写的分类标签，对「这条属于什么事」帮助很大；只喂条文
    容易把「第三十三条」这种纯编号文本变成没有主题的向量。
    """
    parts = [
        str(book.get("title") or ""),
        str(art.get("chapter_title") or ""),
        str(art.get("section_title") or ""),
        str(art.get("text") or ""),
    ]
    return "｜".join(p for p in parts if p)


def sync(
    books: list[dict[str, Any]] | None = None,
    *,
    force: bool = False,
    progress: Any = None,
) -> dict[str, Any]:
    """增量同步法条向量。返回统计；模型不可用时抛 RuntimeError。

    `books` 为空表示全部法规；只传一部分时，删除逻辑只清理这些书里已经不存在
    的条 —— 不能因为同步一本书把别的书的向量删掉。
    """
    if not embedding.embedding_available():
        raise RuntimeError(
            "向量模型不可用（fastembed 未安装，或本地缓存里没有 bge-small-zh-v1.5）。"
            "先装好模型再跑，或继续用 BM25。"
        )
    import lawbook

    all_books = lawbook._state()["books"]
    scope = books if books is not None else all_books
    scope_ids = {str(b["id"]) for b in scope}

    with _LOCK:
        conn = _connect()
        try:
            existing = {
                (str(bid), int(no)): h
                for bid, no, h in conn.execute(
                    "SELECT book_id, no, text_hash FROM articles"
                ).fetchall()
            }
            todo: list[tuple[str, int, str, str]] = []
            seen: set[tuple[str, int]] = set()
            for book in scope:
                bid = str(book["id"])
                for art in book.get("articles") or []:
                    no = int(art.get("no") or 0)
                    if no <= 0:
                        continue
                    key = (bid, no)
                    seen.add(key)
                    text = _text(book, art)
                    digest = _hash(text)
                    if not force and existing.get(key) == digest:
                        continue
                    todo.append((bid, no, text, digest))

            done = 0
            dim = 0
            for start in range(0, len(todo), _BATCH):
                batch = todo[start: start + _BATCH]
                vecs = embedding.embed([t[2] for t in batch])
                if vecs is None:
                    raise RuntimeError("向量化中途失败（模型被回收？），重跑一次即可")
                now = int(time.time())
                rows = []
                for (bid, no, _text_, digest), vec in zip(batch, vecs):
                    dim = len(vec)
                    rows.append((bid, no, dim, struct.pack(f"<{dim}f", *vec), digest, now))
                conn.executemany(
                    "INSERT OR REPLACE INTO articles(book_id,no,dim,vec,text_hash,updated_at)"
                    " VALUES(?,?,?,?,?,?)",
                    rows,
                )
                conn.commit()
                done += len(rows)
                if progress:
                    progress(done, len(todo))

            # 清理：只删本次范围内、正文里已经不存在（或 force 重算后多余）的条
            stale = [k for k in existing if k[0] in scope_ids and k not in seen]
            if stale:
                conn.executemany(
                    "DELETE FROM articles WHERE book_id=? AND no=?", stale
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", ("model", _MODEL)
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                ("updated_at", str(int(time.time()))),
            )
            conn.commit()
            total = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
        finally:
            conn.close()

    return {
        "books": len(scope),
        "articles": int(total),
        "embedded": done,
        "skipped": len(todo) - done,
        "dim": dim,
    }


def clear() -> None:
    """删掉整个索引文件（换模型重建用）。"""
    try:
        DB_PATH.unlink(missing_ok=True)
    except OSError:
        pass
    _CACHE["mtime"] = -1.0
    _CACHE["rows"] = []


def _load() -> list[tuple[str, int, array, float]]:
    """把全部向量读进内存并算好模长。文件没变就用缓存。"""
    st = DB_PATH.stat()
    if _CACHE["mtime"] == st.st_mtime:
        return _CACHE["rows"]
    with _connect() as conn:
        rows = conn.execute("SELECT book_id, no, vec FROM articles").fetchall()
    out: list[tuple[str, int, array, float]] = []
    for bid, no, blob in rows:
        vec = array("f")
        vec.frombytes(blob)
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        out.append((str(bid), int(no), vec, norm))
    _CACHE.update(mtime=st.st_mtime, rows=out)
    return out


def search(query: str, *, k: int = 60) -> list[dict[str, Any]]:
    """按语义找最相近的条文，返回 `[{book_id, no, score}]`，按相似度降序。"""
    q = str(query or "").strip()
    if not q or not available():
        return []
    vecs = embedding.embed([q])
    if not vecs:
        return []
    src = vecs[0]
    qnorm = math.sqrt(sum(x * x for x in src)) or 1.0
    scored: list[tuple[float, str, int]] = []
    for bid, no, vec, norm in _load():
        if len(vec) != len(src):
            continue
        dot = sum(a * b for a, b in zip(src, vec))
        score = dot / (qnorm * norm)
        if score >= MIN_SIM:
            scored.append((score, bid, no))
    scored.sort(reverse=True)
    return [
        {"book_id": bid, "no": no, "score": round(score, 4)}
        for score, bid, no in scored[: max(1, int(k))]
    ]
