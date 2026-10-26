"""Adversarial inputs, resource bounds, network isolation, read-only guarantee, worker failure handling."""
import hashlib
import os
import socket
import time

import pytest
from conftest import ROOT, custom_profile, statuses

from eae.models import Verdict
from eae.runner import NetworkBlocked, audit_isolated, network_blocked
from eae.testing.fixtures import FIXTURES, ORDER, Spec, build_zip, deep_xml, minimal_parts, package


def test_lying_declared_size_is_capped_on_actual_output(audit):
    """Central directory claims 10 bytes; the stream actually inflates to 5 MiB. Cap is 1 MiB."""
    p = minimal_parts()
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    specs = [Spec(n, p[n]) for n in names] + [Spec("xl/media/blob.bin", b"\0" * (5 << 20), cd_usize=10)]
    prof = custom_profile(limits={"max_entry_uncompressed": 1 << 20})
    t0 = time.monotonic()
    o = audit(build_zip(specs), profile=prof)
    assert time.monotonic() - t0 < 10
    st = statuses(o)
    assert st["A-ZIP-012"] == "FAIL"
    assert o.overall is Verdict.FAIL


def test_cumulative_cap(audit):
    p = minimal_parts()
    for i in range(6):
        p[f"xl/media/b{i}.bin"] = os.urandom(300_000)
    prof = custom_profile(limits={"max_total_uncompressed": 1_000_000})
    o = audit(package(p), profile=prof)
    assert statuses(o)["A-ZIP-012"] == "FAIL"


def test_deep_nesting_is_bounded(audit):
    o = audit(package({**minimal_parts(), "xl/styles.xml": deep_xml(5000)}))
    assert statuses(o)["A-XML-003"] == "FAIL"


def test_entry_count_limit(audit):
    p = minimal_parts()
    for i in range(60):
        p[f"xl/media/x{i}.xml"] = b"<x/>"
    o = audit(package(p), profile=custom_profile(limits={"max_entries": 50}))
    st = statuses(o)
    assert st["A-ZIP-001"] == "FAIL"
    assert st["B-OPC-001"] == "NOT_TESTED"          # nothing downstream pretends to have run
    assert o.overall is Verdict.FAIL


def test_encrypted_ooxml_is_locked_not_pass(audit):
    cfb = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100 + "EncryptionInfo".encode("utf-16-le") + \
        b"\0" * 20 + "EncryptedPackage".encode("utf-16-le") + b"\0" * 200
    o = audit(cfb)
    a2 = dict((m.id, r) for m, r in o.results)["A-INT-002"]
    assert a2.status.value == "INCONCLUSIVE" and "LOCKED_OR_ENCRYPTED" in a2.message
    assert statuses(o)["B-OPC-001"] == "NOT_TESTED"
    assert o.overall is Verdict.INCONCLUSIVE


def test_legacy_xls_renamed_to_xlsx(audit):
    cfb = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100 + "Workbook".encode("utf-16-le") + b"\0" * 200
    o = audit(cfb, name="old.xlsx")
    assert statuses(o)["A-INT-003"] == "FAIL"


def test_network_guard_blocks_connections():
    with network_blocked():
        with pytest.raises(NetworkBlocked):
            socket.create_connection(("127.0.0.1", 9))
        with pytest.raises(NetworkBlocked):
            socket.getaddrinfo("example.com", 443)
    socket.getaddrinfo("localhost", 0)   # restored afterwards


def test_audit_runs_under_network_guard(tmp_path, monkeypatch):
    import eae.runner as runner
    seen = {}

    def fake_audit(*a, **k):
        try:
            socket.create_connection(("127.0.0.1", 9))
        except NetworkBlocked:
            seen["blocked"] = True
        raise SystemExit
    monkeypatch.setattr(runner, "audit", fake_audit)
    f = tmp_path / "m.xlsx"
    f.write_bytes(package(minimal_parts()))
    with pytest.raises(SystemExit):
        runner.audit_in_process(str(f), custom_profile(), None, [])
    assert seen.get("blocked")


def test_original_file_is_never_modified(tmp_path):
    from eae.cli import main
    f = tmp_path / "model.xlsx"
    f.write_bytes(package(minimal_parts()))
    before = (hashlib.sha256(f.read_bytes()).hexdigest(), f.stat().st_mtime_ns, f.stat().st_size)
    main(["audit", str(f), "--profile", "package", "--no-isolation", "--quiet", "--output", str(tmp_path / "out")])
    after = (hashlib.sha256(f.read_bytes()).hexdigest(), f.stat().st_mtime_ns, f.stat().st_size)
    assert before == after
    assert sorted(p.name for p in tmp_path.iterdir()) == ["model.xlsx", "out"]


def test_worker_timeout_is_error_not_pass(tmp_path):
    f = tmp_path / "m.xlsx"
    f.write_bytes(package(minimal_parts()))
    report, _, _ = audit_isolated(str(f), "package", None, None, timeout_s=0.001, memory_mb=2048)
    assert report["verdict"]["overall"] == "ERROR_DURING_TEST"
    k = next(r for r in report["results"] if r["rule_id"] == "K-ENG-001")
    assert k["status"] == "ERROR_DURING_TEST" and "timeout" in k["reason"]
    assert all(r["status"] == "NOT_TESTED" for r in report["results"] if r["rule_id"] != "K-ENG-001")


def test_isolated_worker_matches_in_process(tmp_path):
    from eae.profiles import load_profile
    from eae.report import build_report
    from eae.runner import audit_in_process
    f = tmp_path / "m.xlsx"
    f.write_bytes(package(minimal_parts()))
    iso, _, _ = audit_isolated(str(f), "package", None, None, timeout_s=120, memory_mb=2048)
    local = build_report(audit_in_process(str(f), load_profile("package"), None, []))
    assert iso == local


@pytest.mark.skipif(not os.path.exists("/proc/self"), reason="POSIX rlimit check")
def test_worker_memory_exhaustion_is_error_not_pass(tmp_path):
    f = tmp_path / "m.xlsx"
    f.write_bytes(package(minimal_parts()))
    report, _, _ = audit_isolated(str(f), "package", None, None, timeout_s=120, memory_mb=8)
    assert report["verdict"]["overall"] == "ERROR_DURING_TEST"


def test_no_source_file_uses_eval_or_pickle():
    """Guard against unsafe deserialisation / expression evaluation creeping into the engine."""
    for py in (ROOT / "src" / "eae").rglob("*.py"):
        text = py.read_text()
        for bad in ("eval(", "exec(", "pickle", "marshal.loads", "yaml.load(", "shell=True"):
            assert bad not in text, f"{py.name} contains {bad}"


# ------------------------------------------------------------------------------------------------ v0.5.2: memory
def _no_lo_profile(tmp_path):
    import json
    raw = json.loads((ROOT / "src/eae/profile_data/package.json").read_text())
    raw.update(id="package-nolo", second_engine="off")
    p = tmp_path / "profile.json"
    p.write_text(json.dumps(raw))
    return str(p)


def test_out_of_memory_names_the_stage_and_falls_back_to_light_mode(tmp_path, monkeypatch):
    """A worker that runs out of memory building the formula model still reports the package and security
    checks (light mode); K-ENG-001 says which stage failed, under which limit, and how to raise it."""
    f = tmp_path / "m.xlsx"
    f.write_bytes(FIXTURES["formula_defects"][1]())
    monkeypatch.setenv("EAE_TEST_MEMORY_ERROR_IN", "formulas")
    report, iso, diag = audit_isolated(str(f), _no_lo_profile(tmp_path), None, None, timeout_s=120, memory_mb=3000)
    by = {r["rule_id"]: r for r in report["results"]}
    k = by["K-ENG-001"]
    assert k["status"] == "ERROR_DURING_TEST"
    assert "while building 'formulas'" in k["reason"] and "3000 MiB" in k["reason"] and "--memory-mb" in k["reason"]
    assert report["verdict"]["overall"] == "ERROR_DURING_TEST"
    assert by["A-ZIP-013"]["status"] == "PASS" and by["A-XML-001"]["status"] == "PASS"     # light mode ran these
    assert by["D-CYC-001"]["status"] == "NOT_TESTED" and "light mode" in by["D-CYC-001"]["reason"]
    assert "light mode" in iso and diag["full"]["failed_stage"] == "building 'formulas'"
    assert all(r["status"] != "FAIL" or r["rule_id"][0] in "ABCI" for r in report["results"])


def test_profile_memory_limit_is_used_and_reported(tmp_path):
    import json
    raw = json.loads((ROOT / "src/eae/profile_data/package.json").read_text())
    raw.update(id="small", limits={**raw.get("limits", {}), "worker_memory_mb": 1234})
    p = tmp_path / "small.json"
    p.write_text(json.dumps(raw))
    f = tmp_path / "m.xlsx"
    f.write_bytes(package(minimal_parts()))
    _, iso, diag = audit_isolated(str(f), str(p), None, None, timeout_s=120, memory_mb=None)
    assert diag["memory_limit_mb"] == 1234 and ("1234 MiB" in iso or "no memory rlimit" in iso)


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="Linux /proc needed")
def test_reading_the_input_does_not_reserve_the_file_size_limit(tmp_path):
    """v0.5.1 read every input with a 256 MiB buffer, which counted against the worker's address-space limit.
    Measured in a fresh process, since the peak is per process."""
    import subprocess
    import sys
    f = tmp_path / "m.xlsx"
    f.write_bytes(package(minimal_parts()))
    code = ("import sys; sys.path.insert(0, sys.argv[2]); from eae import memstat; from eae.intake import read_input;"
            "b = memstat.snapshot()['peak_vsz']; read_input(sys.argv[1], 1 << 30);"
            "print(memstat.snapshot()['peak_vsz'] - b)")
    out = subprocess.run([sys.executable, "-c", code, str(f), str(ROOT / "src")], capture_output=True, text=True,
                         check=True)
    assert int(out.stdout.strip()) < 64


def test_large_realistic_model_completes_within_default_limits(tmp_path):
    """22 sheets, 110,000 shared formulas, 5,500 whole-column SUMIF / INDEX-MATCH lookups (TEST FILE)."""
    from eae.testing.large_model import large_model
    f = tmp_path / "large.xlsx"
    f.write_bytes(large_model())
    report, iso, diag = audit_isolated(str(f), _no_lo_profile(tmp_path), None, None, timeout_s=600, memory_mb=None)
    by = {r["rule_id"]: r for r in report["results"]}
    assert by["K-ENG-001"]["status"] == "PASS", by["K-ENG-001"].get("reason")
    assert by["E-REC-001"]["status"] == "PASS", by["E-REC-001"]["message"]
    assert "115,500 of 115,500" in by["E-REC-001"]["message"] or "115500 of 115500" in by["E-REC-001"]["message"]
    assert not any(r["status"] == "ERROR_DURING_TEST" for r in report["results"])
    peak = diag["full"]["peak"]
    assert peak.get("peak_vsz", 0) < 1024, peak       # a quarter of the default 4096 MiB limit


def test_formula_model_memory_per_constant_cell():
    """A 16 MB data-heavy workbook holds millions of constants; v0.5.2 used ~189 bytes per cell (tuple keys),
    v0.5.3 ~137. Measured with tracemalloc on 200,000 cells (numbers and text)."""
    import random
    import tracemalloc

    from eae.formula import n_to_col
    from eae.testing.fixtures import formula_workbook
    from test_recalc import model_of
    rnd = random.Random(2)
    cells = {f"{n_to_col(c)}{r}": (round(rnd.random() * 1e6, 4) if c % 4 else f"Name {r} {c}")
             for r in range(1, 10001) for c in range(1, 21)}
    data = formula_workbook({"Data": cells})
    tracemalloc.start()
    try:
        m = model_of(data)
        held, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(m.sheets[0].constants) + len(m.sheets[0].other) == 200_000
    assert held / 200_000 < 165, f"{held / 200_000:.0f} bytes per cell"
