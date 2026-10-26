"""Audit supervisor: network guard, isolated worker process with time/memory limits, report writing."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import multiprocessing as mp
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from .intake import InputTooLarge, Intake, read_input, sniff_container
from .models import Waiver
from .orchestrator import AuditOutcome, audit, failed_outcome
from .profiles import Profile, load_profile
from .report import build_report, dumps, run_metadata


class NetworkBlocked(RuntimeError):
    pass


@contextlib.contextmanager
def network_blocked() -> Iterator[None]:
    """Make every outbound socket operation raise. The audit never needs the network."""
    def deny(*_a: Any, **_k: Any) -> Any:
        raise NetworkBlocked("network access is disabled during audits")

    saved = (socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo)
    socket.socket.connect = deny          # type: ignore[method-assign]
    socket.socket.connect_ex = deny       # type: ignore[method-assign]
    socket.create_connection = deny       # type: ignore[assignment]
    socket.getaddrinfo = deny             # type: ignore[assignment]
    try:
        yield
    finally:
        (socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo) = saved


def load_waivers(path: str | None) -> list[Waiver]:
    if not path:
        return []
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("waivers file must be a JSON list")
    keys = {"rule_id", "file_sha256", "reason", "approver", "expires", "scope"}
    out = []
    for i, w in enumerate(raw):
        if not isinstance(w, dict) or set(w) - keys or not {"rule_id", "file_sha256", "reason", "approver",
                                                             "expires"} <= set(w):
            raise ValueError(f"waiver #{i}: needs rule_id, file_sha256, reason, approver, expires (scope optional)")
        out.append(Waiver(**w))
    return out


def _intake_or_error(path: str, profile: Profile) -> Intake:
    from . import budget
    try:
        size = os.stat(path).st_size
        limit = budget.limit_bytes(profile.limits.worker_memory_mb)
        if size <= profile.limits.max_file_bytes and not budget.input_fits(limit, size):
            raise InputTooLarge(f"the {size // 2**20} MiB file does not fit the {limit // 2**20} MiB memory budget "
                                "(it is read into memory once); raise it with 'eae audit --memory-mb N' or the "
                                "profile limit worker_memory_mb")
        return read_input(path, profile.limits.max_file_bytes)
    except InputTooLarge as exc:
        # Hash only the bytes we are willing to read; report an oversized input as a hard error.
        with open(path, "rb") as fh:
            head = fh.read(4096)
        import hashlib
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        p = Path(path)
        c, why = sniff_container(head)
        why = exc.args[0] if "memory budget" in str(exc) else f"file exceeds max_file_bytes={profile.limits.max_file_bytes}"
        return Intake(str(p), p.name, p.suffix.lower(), p.stat().st_size, h.hexdigest(), b"", "oversize",
                      f"{why}; first bytes suggest {c}")


def audit_in_process(path: str, profile: Profile, only: list[str] | None, waivers: list[Waiver]) -> AuditOutcome:
    intake = _intake_or_error(path, profile)
    if intake.container == "oversize":
        return failed_outcome(intake, profile, intake.container_evidence)
    with network_blocked():
        return audit(intake, profile, only=only, waivers=waivers)


def _child(conn, path: str, profile_ref: str, only, waivers_path, mem_bytes: int,
           light: str = "", mem_source: str = "") -> None:  # pragma: no cover
    from . import budget, memstat
    budget.set_limit(mem_bytes, mem_source)
    limited = False
    try:
        try:
            import resource
            if mem_bytes:
                # Soft limit only: the engine's own memory is capped, while a second-engine subprocess
                # (LibreOffice) is given its own limit (Limits.second_engine_memory_mb). Being a soft limit, it
                # can be lifted again to report a failure.
                _, hard = resource.getrlimit(resource.RLIMIT_AS)
                resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, hard))
                limited = True
        except (ImportError, ValueError, OSError):
            pass
        profile = load_profile(profile_ref)
        intake = _intake_or_error(path, profile)
        if intake.container == "oversize":
            o = failed_outcome(intake, profile, intake.container_evidence)
        else:
            with network_blocked():
                o = audit(intake, profile, only=only, waivers=load_waivers(waivers_path), light=light)
        report = build_report(o)
        del o
        conn.send(("ok", report, {"stages": memstat.STATE["log"], "peak": memstat.snapshot()}))
    except MemoryError:
        stage = memstat.STATE["stage"]
        log = list(memstat.STATE["log"])
        # Free what the audit held and lift the soft limit, so the failure itself can still be reported.
        import gc
        gc.collect()
        if limited:
            try:
                import resource
                _, hard = resource.getrlimit(resource.RLIMIT_AS)
                resource.setrlimit(resource.RLIMIT_AS, (hard, hard))
            except (ImportError, ValueError, OSError):
                pass
        limit = f"{mem_bytes // (1024 * 1024)} MiB address-space limit" if limited else "available memory"
        msg = (f"worker exceeded its {limit} while {stage}; {memstat.describe_peak()}. Raise it with "
               f"'eae audit --memory-mb N' or the profile limit 'worker_memory_mb'")
        conn.send(("error", msg, {"stages": log, "peak": memstat.snapshot(), "failed_stage": stage}))
    except BaseException as exc:  # noqa: BLE001
        conn.send(("error", f"{type(exc).__name__}: {exc} (while {memstat.STATE['stage']})",
                   {"stages": list(memstat.STATE["log"]), "failed_stage": memstat.STATE["stage"]}))
    finally:
        conn.close()


def _worker(path: str, profile_ref: str, only, waivers_path, timeout_s: float, memory_mb: int,
            light: str = "", mem_source: str = "") -> tuple[str, Any, dict[str, Any]]:
    """One isolated worker run: ("ok", report, diagnostics) or ("error", reason, diagnostics)."""
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(child, path, profile_ref, only, waivers_path, memory_mb * 1024 * 1024,
                                            light, mem_source), daemon=True)
    proc.start()
    child.close()
    reason = ""
    msg = None
    if parent.poll(timeout_s):
        try:
            msg = parent.recv()
        except EOFError:
            reason = "worker exited without a result"
    else:
        reason = f"worker exceeded the {timeout_s:.0f}s timeout and was terminated"
    proc.join(5)
    if proc.is_alive():
        proc.kill()
        proc.join()
    if msg:
        return msg[0], msg[1], msg[2] if len(msg) > 2 else {}
    return "error", reason or f"worker exited with code {proc.exitcode}", {}


def audit_isolated(path: str, profile_ref: str, only: list[str] | None, waivers_path: str | None,
                   timeout_s: float | None, memory_mb: int | None) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Run the audit in a separate process. If the full audit fails (memory, time, crash), run it again in light
    mode: package, security and inventory checks only, every other rule NOT_TESTED with the reason. Returns
    (report, isolation description, diagnostics)."""
    from . import budget
    profile = load_profile(profile_ref)
    mem, source = budget.resolve_mb(memory_mb or profile.limits.worker_memory_mb)
    budget.set_limit(mem * 2**20, source)
    if not timeout_s:
        # The audit's own time budget stops heavy stages with a reason; the wall-clock kill is only a backstop.
        timeout_s = profile.limits.time_budget(os.stat(path).st_size) + 120
    kind, payload, diag = _worker(path, profile_ref, only, waivers_path, timeout_s, mem, mem_source=source)
    diag = {"memory_limit_mb": mem, "memory_limit_source": source, "timeout_seconds": round(timeout_s),
            "full": diag}
    if kind == "ok":
        return payload, _isolation_desc(mem), diag
    reason = payload
    diag["full_failure"] = reason
    kind, payload, light_diag = _worker(path, profile_ref, only, waivers_path, timeout_s, mem, light=reason,
                                        mem_source=source)
    diag["light"] = light_diag
    if kind == "ok":
        return payload, _isolation_desc(mem) + "; full audit failed, light mode", diag
    diag["light_failure"] = payload
    o = failed_outcome(_intake_or_error(path, profile), profile, reason)
    return build_report(o), _isolation_desc(mem), diag


def _isolation_desc(memory_mb: int) -> str:
    if sys.platform.startswith("linux") or sys.platform == "darwin":
        return f"separate process, RLIMIT_AS={memory_mb} MiB, wall-clock timeout"
    return "separate process, wall-clock timeout (no memory rlimit on this OS)"


def write_outputs(report: dict[str, Any], run: dict[str, Any], out_dir: str) -> Path:
    d = Path(out_dir) / f"{Path(report['input']['file_name']).stem}-{report['input']['sha256'][:12]}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.json").write_text(dumps(report), encoding="utf-8")
    (d / "run.json").write_text(dumps(run), encoding="utf-8")
    from .report_html import render_csv, render_html
    (d / "report.html").write_text(render_html(report), encoding="utf-8")
    (d / "issues.csv").write_text(render_csv(report), encoding="utf-8")
    from .registry import catalog
    from .sarif import render_sarif
    sarif = render_sarif(report, {r["id"]: r for r in catalog()})
    (d / "report.sarif").write_text(dumps(sarif), encoding="utf-8")
    return d


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def run(path: str, profile_ref: str, only: list[str] | None = None, waivers_path: str | None = None,
        isolate: bool = True, timeout_s: float | None = None, memory_mb: int | None = None
        ) -> tuple[dict[str, Any], dict[str, Any]]:
    started, t0 = now_utc(), time.monotonic()
    if isolate:
        report, iso, diag = audit_isolated(path, profile_ref, only, waivers_path, timeout_s, memory_mb)
        o = None
    else:
        from . import budget, memstat
        profile = load_profile(profile_ref)
        mem, source = budget.resolve_mb(memory_mb or profile.limits.worker_memory_mb)
        budget.set_limit(mem * 2**20, source + " (not enforced: no isolation)")
        o = audit_in_process(path, profile, only, load_waivers(waivers_path))
        report, iso = build_report(o), "in-process (no isolation)"
        diag = {"memory_limit_mb": mem, "memory_limit_source": budget.STATE["source"],
                "full": {"stages": memstat.STATE["log"], "peak": memstat.snapshot()}}
    meta = run_metadata(o, time.monotonic() - t0, iso, started)
    meta["file_bytes"] = Path(path).stat().st_size
    meta["resources"] = diag
    meta["input_sha256"] = report["input"]["sha256"]
    meta["pid"] = os.getpid()
    return report, meta
