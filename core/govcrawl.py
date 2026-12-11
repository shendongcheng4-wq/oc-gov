"""知识库里的「采集更新」：把 `tools/gov_crawl.py` 当子进程跑，进度落盘。

为什么是子进程而不是 import 进来直接跑：一次采集要两三分钟、几十个 HTTP
请求，放在请求线程里会把整个服务卡住 —— 用户点一下按钮，其余所有页面都等
着。子进程还顺带解决了「抓一半服务重启」的问题：抓取状态在 `state.json`，
进程没了就是没了，不会留下半份内存状态。

一个进程只能有一个采集在跑（两站都打同一批网址，并行只会更容易被 WAF 拦）。
状态写在 `data/crawl/job.json`：谁点的、什么时候开始、跑到哪一步、结果如何。
服务重启后如果发现 job.json 还写着 running 但本地没有进程，就按「被中断」
报 —— 不假装它还在跑。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CRAWL_DIR = ROOT / "data" / "crawl"
JOB_FILE = CRAWL_DIR / "job.json"
LOG_FILE = CRAWL_DIR / "last_run.log"
STATE_FILE = CRAWL_DIR / "state.json"
SCRIPT = ROOT / "tools" / "gov_crawl.py"
POLICY_SCRIPT = ROOT / "tools" / "policy_crawl.py"

_PROC: subprocess.Popen | None = None
_LOCK = threading.Lock()

# 输出里这三行是给人看的结论，抓出来存进 job.json，前端不必解析日志
_RE_CRAWL = re.compile(r"\[crawl\] 完成：解读 (\d+) 条 / 原文 (\d+) 条")
_RE_DOC = re.compile(r"\[doc\] 完成：(\d+) 份入库 / 跳过 (\d+) / 失败 (\d+)")
_RE_LAW = re.compile(r"\[import\] 完成：(\d+) 部入库 / 跳过 (\d+) / 失败 (\d+)；库里共 (\d+) 部 (\d+) 条")
_RE_SKIP = re.compile(r"未到 [\d.]+ 小时，跳过|距上次不足 [\d.]+ 小时，跳过")
_RE_POLICY = re.compile(r"\[policy\] 落盘 (\d+) 篇")


def _read_job() -> dict[str, Any]:
    try:
        got = json.loads(JOB_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return got if isinstance(got, dict) else {}


def _write_job(job: dict[str, Any]) -> None:
    CRAWL_DIR.mkdir(parents=True, exist_ok=True)
    JOB_FILE.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")


def _tail(n: int = 8) -> list[str]:
    try:
        lines = [x for x in LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
    except OSError:
        return []
    return lines[-n:]


def _summary(text: str) -> dict[str, Any]:
    """把日志里的结论行变成数字。抓不到就空着 —— 不编「成功」。"""
    out: dict[str, Any] = {}
    m = _RE_CRAWL.search(text)
    if m:
        out["news"], out["doc"] = int(m.group(1)), int(m.group(2))
    m = _RE_DOC.search(text)
    if m:
        out["imported_docs"], out["skipped_docs"], out["failed_docs"] = (
            int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = _RE_LAW.search(text)
    if m:
        out["imported_books"], out["skipped_books"], out["failed_books"] = (
            int(m.group(1)), int(m.group(2)), int(m.group(3)))
        out["books_total"], out["articles_total"] = int(m.group(4)), int(m.group(5))
    if _RE_SKIP.search(text):
        out["skipped_by_due"] = True
    m = _RE_POLICY.search(text)
    if m:
        out["policy_saved"] = int(m.group(1))
    return out


def _last_run_ts() -> int:
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return int(st.get("last_run") or 0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0


def _watch(proc: subprocess.Popen, job: dict[str, Any]) -> None:
    """等子进程收尾，把结果写回 job.json。"""
    global _PROC
    code = proc.wait()
    text = ""
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    job.update(
        {
            "state": "done" if code == 0 else "failed",
            "ended_at": int(time.time()),
            "exit_code": code,
            "summary": _summary(text),
            "tail": _tail(),
        }
    )
    if code != 0 and not job["tail"]:
        job["tail"] = [f"采集进程退出码 {code}，且没有输出（可能是解释器路径不对）"]
    _write_job(job)
    with _LOCK:
        if _PROC is proc:
            _PROC = None


def _spawn(
    kind: str,
    due_hours: float,
    delay: float,
    who: str,
    limit: int,
) -> tuple[subprocess.Popen | None, dict[str, Any]] | None:
    """起一个子进程并写 job.json；已有采集在跑时返回 None。

    调用方负责在进程结束后清 `_PROC` 并写最终结果 —— `_watch` 和 `_watch_all`
    两条路都要用同一套起进程逻辑。
    """
    global _PROC
    with _LOCK:
        if _PROC is not None and _PROC.poll() is None:
            return None
        CRAWL_DIR.mkdir(parents=True, exist_ok=True)
        if kind == "policy":
            cmd = [
                sys.executable, "-X", "utf8", str(POLICY_SCRIPT),
                "--due", str(due_hours), "--fetch", "--import",
                "--site", "all", "--limit", str(max(1, int(limit))),
            ]
        else:
            cmd = [
                sys.executable, "-X", "utf8", str(SCRIPT),
                "--due", str(due_hours), "--fetch", "--import", "--delay", str(delay),
            ]
        log = open(LOG_FILE, "w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            log.close()
            job = {"state": "failed", "started_at": int(time.time()), "who": who,
                   "kind": kind, "tail": [f"起不来：{exc}"]}
            _write_job(job)
            return None, job
        job = {
            "state": "running",
            "started_at": int(time.time()),
            "ended_at": 0,
            "pid": proc.pid,
            "who": who,
            "kind": kind,
            "due_hours": due_hours,
            "cmd": " ".join(cmd[1:]),
            "tail": [],
        }
        _write_job(job)
        _PROC = proc
    return proc, job


def start(
    due_hours: float = 0.0,
    delay: float = 2.0,
    who: str = "",
    kind: str = "local",
    limit: int = 20,
) -> dict[str, Any]:
    """起单个采集（地方或上级）。保留给脚本/测试；界面按钮走 start_all。"""
    spawned = _spawn(kind, due_hours, delay, who, limit)
    if spawned is None:
        return {"ok": True, "started": False, "running": True, "job": _read_job(),
                "note": "已经有一个采集在跑，等它结束"}
    proc, job = spawned
    if proc is None:
        return {"ok": False, "started": False, "error": "起不来", "job": job}
    threading.Thread(target=_watch, args=(proc, job), daemon=True).start()
    return {"ok": True, "started": True, "running": True, "job": job}


def _watch_all(
    first_proc: subprocess.Popen,
    first_job: dict[str, Any],
    due_hours: float,
    delay: float,
    who: str,
    limit: int,
) -> None:
    """串行跑地方 → 上级，最后把两段结果合成一个 job。

    两段写同一个 log/job，不能并行；地方跑完再起上级，避免 WAF 与状态互相覆盖。
    """
    global _PROC
    code = first_proc.wait()
    local_text = ""
    try:
        local_text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    local_tail = _tail()
    local_sum = _summary(local_text)
    with _LOCK:
        if _PROC is first_proc:
            _PROC = None

    spawned = _spawn("policy", due_hours, delay, who, limit)
    pcode = -1
    policy_tail: list[str] = []
    policy_sum: dict[str, Any] = {}
    if spawned:
        pproc, _pjob = spawned
        if pproc is not None:
            pcode = pproc.wait()
            try:
                policy_text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
            except OSError:
                policy_text = ""
            policy_tail = _tail()
            policy_sum = _summary(policy_text)
            with _LOCK:
                if _PROC is pproc:
                    _PROC = None
        else:
            pcode = -1
    else:
        policy_tail = ["上级采集：已有任务在跑，跳过"]

    first_job.update(
        {
            "state": "done" if code == 0 and pcode == 0 else "failed",
            "ended_at": int(time.time()),
            "exit_code": 0 if code == 0 and pcode == 0 else (code or pcode),
            "summary": {**local_sum, **policy_sum},
            "tail": (local_tail[-3:] + policy_tail[-3:])[-6:],
            "phases": [
                {"kind": "local", "exit_code": code, "summary": local_sum},
                {"kind": "policy", "exit_code": pcode, "summary": policy_sum},
            ],
        }
    )
    _write_job(first_job)


def start_all(
    due_hours: float = 0.0,
    delay: float = 2.0,
    who: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """界面「采集」按钮：地方 + 上级一次跑完。"""
    spawned = _spawn("local", due_hours, delay, who, limit)
    if spawned is None:
        return {"ok": True, "started": False, "running": True, "job": _read_job(),
                "note": "已经有一个采集在跑，等它结束"}
    proc, job = spawned
    if proc is None:
        return {"ok": False, "started": False, "error": "起不来", "job": job}
    job["kind"] = "all"
    _write_job(job)
    threading.Thread(
        target=_watch_all,
        args=(proc, job, due_hours, delay, who, limit),
        daemon=True,
    ).start()
    return {"ok": True, "started": True, "running": True, "job": job}


def status() -> dict[str, Any]:
    """当前状态。running 与否以**进程**为准，不以 job.json 的自述为准。"""
    job = _read_job()
    running = _PROC is not None and _PROC.poll() is None
    if job.get("state") == "running" and not running:
        # 服务重启或进程被杀：别让它一直显示「采集中」
        job.update({"state": "interrupted", "ended_at": int(time.time()),
                    "tail": (job.get("tail") or []) + ["进程已不在了（服务重启或被抓取进程中断）"]})
        _write_job(job)
    if running:
        job["tail"] = _tail()
        job["elapsed"] = int(time.time()) - int(job.get("started_at") or time.time())
    return {
        "ok": True,
        "running": running,
        "job": job,
        "last_run": _last_run_ts(),
    }
