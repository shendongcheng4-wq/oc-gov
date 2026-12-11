"""项目内置的自动采集调度：服务在跑，就按周期抓地方 + 上级政策文件。

为什么不做成系统计划任务：这台机器上服务是长期跑的，调度放在项目里，换机器/
换部署方式不用再配 crontab；状态也跟 `data/crawl/` 放一起，界面能直接看到
「上次什么时候、下次什么时候」。

## 周期

- `OCGOV_AUTOCRAWL_HOURS`：默认 **168**（每周一次）；`OCGOV_AUTOCRAWL=0` 关闭。
- `OCGOV_AUTOCRAWL_TICK`：检查间隔，默认 1800 秒（半小时看一眼）。
- `OCGOV_AUTOCRAWL_LIMIT`：上级政策每次最多抓几条，默认 20。

## 顺序

先地方（溧阳/常州），等子进程结束，再上级（江苏省政府/国务院）。两个采集写
同一个 `job.json`/`last_run.log`，并行会互相覆盖，所以**串行**。每次子进程自己
带 `--due 24`：同一份数据一天内不会重复抓，周期由本线程控制。

## 首次启动

不立刻抓：服务刚起来就发几十个请求，会让启动看起来卡住。第一次只记
`last_run=now`，从下一个周期开始；要马上抓就点知识库里的「采集更新」。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import govcrawl

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "data" / "crawl" / "auto.json"
LOG_FILE = ROOT / "data" / "crawl" / "auto.log"

HOURS = float(os.environ.get("OCGOV_AUTOCRAWL_HOURS") or 168)
TICK = max(60, int(os.environ.get("OCGOV_AUTOCRAWL_TICK") or 1800))
LIMIT = max(1, int(os.environ.get("OCGOV_AUTOCRAWL_LIMIT") or 20))

_STOP = threading.Event()


def enabled() -> bool:
    return os.environ.get("OCGOV_AUTOCRAWL") != "0"


def _load() -> dict:
    try:
        got = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _log(msg: str) -> None:
    print(f"[autocrawl] {msg}", flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _wait_idle(kind: str, timeout: float = 1800.0) -> None:
    """等当前采集子进程收尾。采集一次两三分钟，给 30 分钟上限。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not govcrawl.status().get("running"):
            return
        time.sleep(5)
    _log(f"{kind} 采集超过 {int(timeout)} 秒仍未结束，本轮放弃等待")


def _run(state: dict) -> None:
    if govcrawl.status().get("running"):
        _log("已有采集在跑，本轮跳过")
        return
    started = int(time.time())
    _log(f"开始自动采集（地方 → 上级，上级每次最多 {LIMIT} 条）")
    notes = []
    for kind, label in (("local", "地方"), ("policy", "上级")):
        got = govcrawl.start(due_hours=24, who="自动采集", kind=kind, limit=LIMIT)
        if got.get("started"):
            _log(f"{label}采集已启动")
        elif got.get("running"):
            _log(f"{label}采集：已有任务在跑，等它结束")
        else:
            notes.append(f"{label}起不来：{got.get('error') or got.get('note') or '未知'}")
            _log(notes[-1])
        _wait_idle(kind)
        st = govcrawl.status()
        job = st.get("job") or {}
        if job.get("state") == "failed":
            notes.append(f"{label}失败（退出码 {job.get('exit_code')}）")
    state.update(
        {
            "last_run": started,
            "last_finished": int(time.time()),
            "last_note": "；".join(notes) or "完成",
        }
    )
    _save(state)
    _log(f"本轮结束：{state['last_note']}")


def _loop() -> None:
    state = _load()
    if not state.get("last_run"):
        # 首次启动不立刻抓：先记时间，下个周期再说
        state["last_run"] = int(time.time())
        state["last_note"] = "首次启动，从下个周期开始"
        _save(state)
    _log(f"自动采集线程启动，周期 {HOURS:g} 小时")
    while not _STOP.wait(TICK):
        state = _load()
        last = float(state.get("last_run") or 0)
        if time.time() - last < HOURS * 3600:
            continue
        try:
            _run(state)
        except Exception as exc:  # noqa: BLE001 —— 调度线程不能因为一次失败就退出
            _log(f"自动采集异常：{type(exc).__name__}: {exc}")
            state["last_note"] = f"异常：{type(exc).__name__}"
            state["last_run"] = int(time.time())
            _save(state)


def start_worker() -> threading.Thread | None:
    """服务启动时调用。`OCGOV_AUTOCRAWL=0` 可关掉（测试/单次演示）。"""
    if not enabled():
        return None
    th = threading.Thread(target=_loop, name="autocrawl", daemon=True)
    th.start()
    return th


def status() -> dict:
    state = _load()
    last = int(state.get("last_run") or 0)
    return {
        "enabled": enabled(),
        "every_hours": HOURS,
        "tick_seconds": TICK,
        "last_run": last,
        "last_finished": int(state.get("last_finished") or 0),
        "last_note": str(state.get("last_note") or ""),
        "next_run": int(last + HOURS * 3600) if last else 0,
        "running": bool(govcrawl.status().get("running")),
    }
