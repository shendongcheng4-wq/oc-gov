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
import fastvec
import store

FILE = "law_idx"
DB_PATH = store.DATA_DIR / "law_idx.sqlite"

_MODEL = "BAAI/bge-small-zh-v1.5"
_BATCH = 32
# 余弦下限：低于它的向量命中不进结果（与 rag.MIN_VECTOR_SIM 同一个口径）
MIN_SIM = 0.55

_LOCK = threading.Lock()
# 检索缓存：key = (文件身份, data_version)。data_version 只有**别的连接**提交时
# 才变，跨进程写也认；文件指纹再兜住「索引被删掉重建」这种情况。
# 读连接常驻（一条）：新开一条连接每次都从 1 开始算 data_version，比不出变化。
# mat 非空时 rows 只存 (book_id, no)；没有 numpy 时 rows 存 (book_id, no, array, norm)。
_CACHE: dict[str, Any] = {"key": None, "rows": [], "mat": None}
_READ_CONN: sqlite3.Connection | None = None


def _read_conn() -> sqlite3.Connection | None:
    global _READ_CONN
    if _READ_CONN is None:
        try:
            _READ_CONN = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        except sqlite3.DatabaseError:
            return None
    return _READ_CONN


def _close_read_conn() -> None:
    global _READ_CONN
    if _READ_CONN is not None:
        try:
            _READ_CONN.close()
        except sqlite3.Error:
            pass
        _READ_CONN = None


def _file_key(conn: sqlite3.Connection) -> tuple[int, int, int, int, int]:
    """缓存键：文件身份（删掉重建能认出来）+ SQLite data_version（跨连接写能认出来）。"""
    st = DB_PATH.stat()
    ver = int(conn.execute("PRAGMA data_version").fetchone()[0])
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, ver)


def _drop_cache() -> None:
    global _CACHE
    _CACHE = {"key": None, "rows": [], "mat": None}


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

    `books=None` 表示全部法规；只传一部分时，删除逻辑只清理这些书里已经不存在
    的条 —— 不能因为同步一本书把别的书的向量删掉。
    """
    if not embedding.embedding_available():
        raise RuntimeError(
            "向量模型不可用（fastembed 未安装，或本地缓存里没有 bge-small-zh-v1.5）。"
            "先装好模型再跑，或继续用 BM25。"
        )
    import lawbook

    if books is None:
        source = store.read_strict(lawbook.FILE)
        if not isinstance(source, dict) or not isinstance(source.get("books"), list):
            raise ValueError("法规目录缺失或损坏，已保留原索引")
        scope = source["books"]
    else:
        scope = books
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
            stale = [k for k in existing if (books is None or k[0] in scope_ids) and k not in seen]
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
        # 写完了让检索侧下次重读（WAL 模式下主文件 mtime 未必变，不能只靠它）
        _drop_cache()

    return {
        "books": len(scope),
        "articles": int(total),
        "embedded": done,
        "skipped": len(todo) - done,
        "dim": dim,
    }


def clear() -> None:
    """删掉整个索引文件（换模型重建用）。"""
    with _LOCK:
        _close_read_conn()
        DB_PATH.unlink(missing_ok=True)
        _drop_cache()


def _load() -> dict[str, Any]:
    """把全部向量读进内存。索引没变就用缓存。

    有 numpy 时缓存一张归一化矩阵（rows 只留 book_id/no，省一份 14 MB 的
    array 副本）；没有就维持原来的 (book_id, no, array, norm) 逐条列表。
    """
    global _CACHE
    with _LOCK:
        if not DB_PATH.exists():
            _close_read_conn()
            _drop_cache()
            return _CACHE
        conn = _read_conn()
        if conn is None:
            _drop_cache()
            return _CACHE
        try:
            key = _file_key(conn)
            if _CACHE["key"] == key:
                return _CACHE
            rows = conn.execute("SELECT book_id, no, vec FROM articles").fetchall()
        except (OSError, sqlite3.DatabaseError):
            _close_read_conn()
            _drop_cache()
            return _CACHE
        ids = [(str(bid), int(no)) for bid, no, _blob in rows]
        mat = None
        if rows:
            dims = {len(blob) // 4 for _bid, _no, blob in rows}
            if len(dims) == 1:
                mat = fastvec.from_blobs([blob for _bid, _no, blob in rows], dims.pop())
        if mat is not None:
            out: list[tuple[str, int]] = ids
        else:
            out = []
            for bid, no, blob in rows:
                vec = array("f")
                vec.frombytes(blob)
                norm = math.sqrt(sum(x * x for x in vec)) or 1.0
                out.append((str(bid), int(no), vec, norm))
        _CACHE = {"key": key, "rows": out, "mat": mat}
        return _CACHE


def search(query: str, *, k: int = 60) -> list[dict[str, Any]]:
    """按语义找最相近的条文，返回 `[{book_id, no, score}]`，按相似度降序。"""
    q = str(query or "").strip()
    if not q or not available():
        return []
    vecs = embedding.embed([q])
    if not vecs:
        return []
    src = vecs[0]
    limit = max(1, int(k))
    cache = _load()

    # 有 numpy：一次矩阵乘出全部分数，取 top-k 再按阈值筛。
    # 与逐条算的顺序不完全一样（这里是「先取 top-k 再筛」），但结果等价：
    # 通过阈值的一定在 top-k 里，除非通过阈值的本来就不足 k 条。
    if cache["mat"] is not None:
        got = fastvec.top(cache["mat"], src, limit)
        if got is None:
            return []
        rows = cache["rows"]
        return [
            {"book_id": rows[i][0], "no": rows[i][1], "score": round(score, 4)}
            for i, score in got
            if score >= MIN_SIM
        ]

    qnorm = math.sqrt(sum(x * x for x in src)) or 1.0
    scored: list[tuple[float, str, int]] = []
    for bid, no, vec, norm in cache["rows"]:
        if len(vec) != len(src):
            continue
        dot = sum(a * b for a, b in zip(src, vec))
        score = dot / (qnorm * norm)
        if score >= MIN_SIM:
            scored.append((score, bid, no))
    scored.sort(reverse=True)
    return [
        {"book_id": bid, "no": no, "score": round(score, 4)}
        for score, bid, no in scored[:limit]
    ]
