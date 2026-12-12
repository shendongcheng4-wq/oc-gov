"""可选的向量加速层：numpy 在就用矩阵乘，不在就返回 None 让调用方走原循环。

**为什么不算新增依赖。** 走向量检索的前提是 fastembed 能加载模型，而 fastembed
自己依赖 numpy —— 模型可用时 numpy 一定在。CI 和「纯标准库跑」的机器上
fastembed 没装，向量这条路本来就不走（`embedding_available()` 为 False），
这里的 import 失败也正好让调用方退回原来的 Python 循环，行为一字不变。

**为什么要这一层。** 纯 Python 算余弦是逐条 512 维点积：法条 6920 条、上传文档
7851 块，一次检索就是 350 万次乘加，实测 0.24 s + 0.26 s。矩阵乘把同一批数
交给 numpy，实测单次 1.6 ms —— 这是「装得上就快两个数量级、装不上就维持原样」
的典型位置，和 fastembed / pypdfium2 的处理方式一致。
"""

from __future__ import annotations

from typing import Any

try:  # 可选依赖：没有就降级，不做任何提示
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None

HAS_NUMPY = _np is not None


def available() -> bool:
    """numpy 能不能用。注意它只决定「有没有加速」，不决定「能不能检索」。"""
    return _np is not None


def from_blobs(blobs: list[bytes], dim: int) -> Any | None:
    """把一批 float32 小端 BLOB 拼成归一化矩阵；不可用时返回 None。

    行归一化在这里一次做完：检索时只需给问句算一次模长，余弦就退化成点积。
    维度为 0、空批次、字节数对不上都返回 None —— 调用方据此退回逐条循环。
    """
    if _np is None or not blobs or dim <= 0:
        return None
    if any(len(b) != dim * 4 for b in blobs):
        return None
    try:
        mat = _np.frombuffer(b"".join(blobs), dtype="<f4").reshape(len(blobs), dim)
    except (TypeError, ValueError):
        return None
    mat = mat.astype(_np.float32, copy=True)
    norms = _np.linalg.norm(mat, axis=1)
    norms[norms == 0] = 1.0
    mat /= norms[:, None]
    return mat


def top(matrix: Any, query: list[float], k: int) -> list[tuple[int, float]] | None:
    """余弦 top-k，返回 [(行号, 分数)] 按分降序；不可用/维度不合返回 None。

    分数是「归一化后的点积」，与逐条 `dot/(|q||v|)` 是同一条式子，只在浮点
    尾数上差几位 —— 调用方把分数 round 到 4 位，排序不受影响。
    """
    if _np is None or matrix is None or k <= 0:
        return None
    q = _np.asarray(query, dtype=_np.float32)
    if q.ndim != 1 or q.shape[0] != matrix.shape[1]:
        return None
    norm = float(_np.linalg.norm(q))
    if norm == 0:
        return None
    scores = matrix @ (q / norm)
    kk = min(max(1, int(k)), int(scores.shape[0]))
    idx = _np.argpartition(scores, -kk)[-kk:]
    idx = idx[_np.argsort(scores[idx])[::-1]]
    return [(int(i), float(scores[i])) for i in idx]
