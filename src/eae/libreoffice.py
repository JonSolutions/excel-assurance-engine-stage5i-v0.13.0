"""Second recalculation engine: LibreOffice Calc, run headless on a private copy of the file.

LibreOffice is an independent implementation of Excel's formula language. It is used only to cross-check stored
values the built-in evaluator cannot verify, and to corroborate (or contradict) the built-in evaluator's findings.
It is not Excel: where it alone disagrees with a stored value the result is REVIEW_REQUIRED, never FAIL.

Safety:
* the original file is never opened by LibreOffice; a copy is written to a fresh temporary directory;
* a throw-away user profile forces recalculation on load, disables macro execution and never updates links;
* when available, the process runs in an empty network namespace (``unshare -rn``); when it is not available the
  engine is skipped for workbooks that could reach the network (external links, data connections, web functions,
  DDE, external relationships);
* the process group is killed at the time limit and gets its own address-space limit.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache

from .functions import FETCHES

PROFILE_XCU = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema"
 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Calc/Formula/Load"><prop oor:name="OOXMLRecalcMode" oor:op="fuse">
<value>0</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Formula/Load"><prop oor:name="ODFRecalcMode" oor:op="fuse">
<value>0</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse">
<value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution"
 oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Content/Update"><prop oor:name="Link" oor:op="fuse">
<value>1</value></prop></item>
</oor:items>
"""
# Calc/Content/Update/Link: 0 = always, 1 = never, 2 = on request. Never update links.


class EngineUnavailable(Exception):
    pass


@dataclass
class EngineRun:
    output: bytes                 # the recalculated workbook as LibreOffice saved it (xlsx)
    version: str
    isolation: str                # how the process was isolated
    seconds: float
    notes: list[str] = field(default_factory=list)


@lru_cache(maxsize=1)
def find_soffice() -> str | None:
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name)
        if p:
            return p
    return None


@lru_cache(maxsize=1)
def version() -> str:
    exe = find_soffice()
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "--headless", "--version"], capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL)
        line = (out.stdout or "").strip().splitlines()
        return line[0] if line else "LibreOffice (version unknown)"
    except (OSError, subprocess.SubprocessError):
        return "LibreOffice (version unknown)"


@lru_cache(maxsize=1)
def netns_available() -> bool:
    exe = shutil.which("unshare")
    if not exe:
        return False
    try:
        return subprocess.run([exe, "-rn", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def network_exposure(opc, model) -> list[str]:  # noqa: ANN001
    """Reasons the workbook could make LibreOffice touch the network (used when no network namespace exists)."""
    out = []
    for r in opc.relationships:
        if (r.mode or "").lower() == "external" and not (r.type or "").endswith("/hyperlink"):
            out.append(f"external relationship {r.short_type} -> {r.target}")
    if any(p.startswith(("xl/externalLinks/", "xl/connections.xml", "xl/queryTables/")) for p in opc.parts):
        out.append("external links or data connections")
    if model is not None:
        if model.external_refs:
            out.append("formulas reference other workbooks")
        for p in model.parsed.values():
            if p.dde:
                out.append("DDE formulas")
                break
            hit = set(p.funcs) & FETCHES
            if hit:
                out.append(f"formulas call {sorted(hit)[0]}")
                break
    return out[:5]


def recalculate(data: bytes, extension: str, timeout_s: float, memory_mb: int, exposure: list[str]) -> EngineRun:
    exe = find_soffice()
    if not exe:
        raise EngineUnavailable("LibreOffice (soffice) is not installed")
    isolated = netns_available()
    if not isolated and exposure:
        raise EngineUnavailable("no network namespace available and the workbook could reach the network ("
                                + "; ".join(exposure) + ")")
    ext = extension if extension in (".xlsx", ".xlsm", ".xltx", ".xltm") else ".xlsx"
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="eae-lo-") as tmp:
        prof = os.path.join(tmp, "profile", "user")
        os.makedirs(prof)
        with open(os.path.join(prof, "registrymodifications.xcu"), "w", encoding="utf-8") as fh:
            fh.write(PROFILE_XCU)
        src = os.path.join(tmp, "in" + ext)
        with open(src, "wb") as fh:
            fh.write(data)
        out_dir = os.path.join(tmp, "out")
        os.makedirs(out_dir)
        cmd = [exe, "--headless", "--norestore", "--nologo", "--nolockcheck", "--nodefault",
               f"-env:UserInstallation=file://{os.path.join(tmp, 'profile')}",
               "--convert-to", "xlsx:Calc MS Excel 2007 XML", "--outdir", out_dir, src]
        if isolated:
            cmd = [shutil.which("unshare") or "unshare", "-rn"] + cmd
        env = {"HOME": tmp, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
               "SAL_USE_VCLPLUGIN": "svp"}
        lim = memory_mb * 1024 * 1024

        def pre() -> None:  # pragma: no cover - runs in the child
            try:
                import resource
                _, hard = resource.getrlimit(resource.RLIMIT_AS)
                soft = lim if hard == resource.RLIM_INFINITY else min(lim, hard)
                resource.setrlimit(resource.RLIMIT_AS, (soft, hard))
            except (ImportError, ValueError, OSError):
                pass

        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, cwd=tmp, start_new_session=True, preexec_fn=pre)
        try:
            _, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise EngineUnavailable(f"LibreOffice did not finish within {timeout_s:.0f}s") from None
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)     # stray helper processes
            except (ProcessLookupError, PermissionError):
                pass
        out = os.path.join(out_dir, "in.xlsx")
        if not os.path.exists(out):
            tail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            raise EngineUnavailable(f"LibreOffice produced no output (exit {proc.returncode}"
                                    + (f": {tail[0][:200]}" if tail else "") + ")")
        with open(out, "rb") as fh:
            result = fh.read()
    iso = ("private copy; temporary profile (recalculate on load, macros disabled, links never updated); "
           + ("no network (empty network namespace)" if isolated else
              "network namespace unavailable, run only because the workbook has no network-reaching content")
           + f"; {memory_mb} MiB address-space limit; {timeout_s:.0f}s limit")
    return EngineRun(result, version(), iso, time.monotonic() - t0)
