"""运行时数据的 JSON 存储。

oc-gov 刻意不用 SQLite：单机单进程、数据量在几百 KB 量级，JSON 能直接用编辑器
打开、能进 git diff、坏了能手工修。代价是并发写要自己兜住，做法是：

- **全量替换 + tmp 后 rename**：单文件写入是原子的，读到的永远是完整 JSON；
- **每个文件一把可重入锁**：`ThreadingHTTPServer` 是多线程的，读-改-写必须串行，
  否则两个请求同时「读 8 条 → 加 1 条 → 写 9 条」会丢掉一条。

跨文件一致性由业务层处理。会议和指示建单使用 oversight.creation_batch 的恢复日志。
"""

from __future__ import annotations

import json
import os
import threading
import tempfile
from functools import wraps
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("OCGOV_DATA") or (ROOT / "data"))

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def path_of(name: str) -> Path:
    return DATA_DIR / (name if name.endswith(".json") else f"{name}.json")


def lock_for(name: str) -> threading.RLock:
    name = str(path_of(name).absolute())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(name)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[name] = lock
        return lock


def serialized(name: str):
    """在同一文件锁内执行完整读改写。"""
    def decorate(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            with lock_for(name):
                return fn(*args, **kwargs)
        return call
    return decorate


def read_strict(name: str, default: Any = None) -> Any:
    """只有尚未建档可使用初值。损坏、读失败及结构错位不得触发覆盖。"""
    with lock_for(name):
        try:
            raw = path_of(name).read_text(encoding="utf-8")
        except FileNotFoundError:
            return default
        data = json.loads(raw)
        if isinstance(default, (dict, list)) and not isinstance(data, type(default)):
            raise ValueError(f"{name} 存档结构异常，已停止写入")
        return data


def read(name: str, default: Any = None) -> Any:
    """读整个文件。文件不存在或内容损坏都返回 default，不抛异常。

    损坏时静默返回 default 是有意的：演示数据坏了不该让服务起不来。但真实业务
    数据不能这样兜——那时候要显式报错，别学这里。
    """
    p = path_of(name)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8") or "null")
    except (json.JSONDecodeError, OSError):
        return default


def write(name: str, data: Any) -> None:
    with lock_for(name):
        _write_unlocked(name, data)


def _write_unlocked(name: str, data: Any) -> None:
    p = path_of(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=1)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(p)
    finally:
        tmp.unlink(missing_ok=True)


def update(name: str, fn: Callable[[Any], Any], default: Any = None) -> Any:
    """读-改-写，整个过程在同一把锁内。fn 的返回值会被写回。"""
    with lock_for(name):
        current = read_strict(name, default)
        result = fn(current)
        _write_unlocked(name, result)
        return result
