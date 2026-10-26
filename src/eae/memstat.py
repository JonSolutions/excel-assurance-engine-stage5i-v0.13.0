"""Memory and progress accounting for one audit: which stage is running, and memory after each stage.

Read from /proc/self/status on Linux (resident and address-space size, current and peak); elsewhere only the peak
resident size from getrusage is available. Used for `--verbose` diagnostics and for saying, when the worker runs out
of memory, which stage hit the limit.
"""
from __future__ import annotations

import sys
import time
from typing import Any

STATE: dict[str, Any] = {"stage": "starting", "log": [], "t0": time.monotonic()}


def reset() -> None:
    STATE.update(stage="starting", log=[], t0=time.monotonic())


def snapshot() -> dict[str, int]:
    """MiB: rss (resident now), peak_rss, vsz (address space now), peak_vsz. Missing values are omitted."""
    out: dict[str, int] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            keys = {"VmRSS": "rss", "VmHWM": "peak_rss", "VmSize": "vsz", "VmPeak": "peak_vsz"}
            for line in fh:
                k, _, v = line.partition(":")
                if k in keys:
                    out[keys[k]] = int(v.split()[0]) // 1024
    except OSError:
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            out["peak_rss"] = peak // (1024 * 1024) if sys.platform == "darwin" else peak // 1024
        except (ImportError, OSError):
            pass
    return out


def enter(stage: str) -> float:
    STATE["stage"] = stage
    return time.monotonic()


def record(stage: str, started: float, always: bool = True) -> None:
    """Log a finished stage. Rules are logged only when slow (>2 s) or memory-hungry (resident grew >50 MiB)."""
    snap = snapshot()
    secs = time.monotonic() - started
    log = STATE["log"]
    if not always:
        prev = log[-1]["rss"] if log and "rss" in log[-1] else None
        if secs < 2 and (prev is None or snap.get("rss", 0) - prev < 50):
            return
    log.append({"stage": stage, "seconds": round(secs, 2), **snap})


def describe_peak() -> str:
    s = snapshot()
    parts = []
    if "peak_rss" in s:
        parts.append(f"peak resident {s['peak_rss']} MiB")
    if "peak_vsz" in s:
        parts.append(f"peak address space {s['peak_vsz']} MiB")
    return ", ".join(parts) or "peak use not measurable on this platform"
