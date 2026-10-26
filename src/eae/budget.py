"""Memory budget for one audit, derived from what the machine (or container) can actually give.

The worker's address-space limit is ``Limits.worker_memory_mb`` when a profile or ``--memory-mb`` sets one;
otherwise (``worker_memory_mb = 0``, the default) it is 85% of the memory available now: the smaller of the
kernel's MemAvailable and the cgroup limit minus what the cgroup already uses (containers, WSL), never below
``MIN_MB``. Stages that hold per-cell data size themselves from this budget: the formula model refuses to load
more formula cells than the budget holds (the formula axes then report why), and caps stored constants (the
recalculation then reports the capped sheets), so a large workbook degrades with reasons instead of failing.
"""
from __future__ import annotations

import os
from typing import Any

MIN_MB = 1024
SHARE = 0.85
BASELINE_BYTES = 160 * 1024 * 1024     # interpreter, engine code and fixed tables
# Marginal cost measured over a whole audit (v0.6.0, CPython 3.12/3.13, 64-bit): about 1.1 KiB per formula cell
# (cell, graph node, edges, evaluation) and 150-300 bytes per stored constant. Rounded up for headroom.
FORMULA_BYTES = 1536
CONSTANT_BYTES = 320
MODEL_SHARE = 0.6                       # of the budget left after the baseline and the input itself

STATE: dict[str, Any] = {"limit_bytes": None, "source": None}


def _read_int(path: str) -> int | None:
    try:
        with open(path, encoding="ascii") as fh:
            raw = fh.read().strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                parts = v.split()
                if parts and parts[0].isdigit():
                    out[k] = int(parts[0]) * 1024
    except OSError:
        pass
    return out


def _cgroup_room() -> tuple[int, str] | None:
    """Bytes the current cgroup may still allocate, if it has a limit (v2, then v1)."""
    for limit_path, used_path in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                                  ("/sys/fs/cgroup/memory/memory.limit_in_bytes",
                                   "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        limit = _read_int(limit_path)
        if limit is None or limit >= 1 << 60:     # "max" or the v1 "unlimited" sentinel
            continue
        used = _read_int(used_path) or 0
        return max(limit - used, 0), f"cgroup limit {limit // 2**20} MiB, {used // 2**20} MiB in use"
    return None


def available() -> tuple[int | None, str]:
    """(bytes available to a new process, how that was determined). None when the OS does not say."""
    info = _meminfo()
    best: int | None = None
    how = []
    if "MemAvailable" in info:
        best = info["MemAvailable"]
        how.append(f"MemAvailable {best // 2**20} MiB of {info.get('MemTotal', 0) // 2**20} MiB")
    room = _cgroup_room()
    if room is not None and (best is None or room[0] < best):
        best = room[0]
        how.append(room[1])
    if best is None:
        try:
            best = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
            how.append(f"physical memory {best // 2**20} MiB (available memory not reported by the OS)")
        except (ValueError, OSError, AttributeError):
            return None, "available memory not reported by the OS"
    return best, "; ".join(how)


def resolve_mb(configured: int | None) -> tuple[int, str]:
    """(worker memory limit in MiB, where it came from). ``configured`` 0/None means automatic."""
    if configured:
        return int(configured), "set by --memory-mb or the profile limit worker_memory_mb"
    avail, how = available()
    if avail is None:
        return 4096, f"automatic: {how}; fixed fallback 4096 MiB"
    mb = max(MIN_MB, int(avail * SHARE) // 2**20)
    return mb, f"automatic: {int(SHARE * 100)}% of available memory ({how}), at least {MIN_MB} MiB"


def set_limit(limit_bytes: int, source: str) -> None:
    STATE.update(limit_bytes=limit_bytes, source=source)


def limit_bytes(configured: int | None = None) -> int:
    if STATE["limit_bytes"] is None:
        mb, how = resolve_mb(configured)
        set_limit(mb * 2**20, how)
    return STATE["limit_bytes"]


def model_bytes(limit: int, input_bytes: int) -> int:
    """Bytes the per-cell formula model may use: a share of what is left after the baseline and the input."""
    return max(int((limit - BASELINE_BYTES - 2 * input_bytes) * MODEL_SHARE), 0)


def model_caps(limit: int, input_bytes: int, formula_cells: int) -> tuple[int, int]:
    """(maximum formula cells, maximum stored constants) the budget holds, given the expected formula count.
    Formulas are reserved first; constants get what remains."""
    room = model_bytes(limit, input_bytes)
    max_formulas = room // FORMULA_BYTES
    left = room - min(formula_cells, max_formulas) * FORMULA_BYTES
    return max_formulas, max(left // CONSTANT_BYTES, 0)


def input_fits(limit: int, input_bytes: int) -> bool:
    """The input is read into memory once; it must leave room for the baseline and the package's central data."""
    return BASELINE_BYTES + int(input_bytes * 1.5) <= limit
