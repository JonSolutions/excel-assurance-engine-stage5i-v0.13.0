"""Any file size: memory budget from available RAM, formula model sized to the budget, streamed XML parts, limits.

Every degraded check must say why; nothing may read as "no formulas" or PASS because it was skipped.
"""
import json
import subprocess
import sys

import pytest
from conftest import ROOT, custom_profile, statuses

from eae import budget
from eae.limits import Limits
from eae.testing.huge_workbook import write_huge
from eae.testing.large_model import large_model

FORMULA_RULES = ("D-FRM-001", "D-CYC-001", "D-REF-001", "D-FN-001", "D-PAT-001", "E-REC-001")


@pytest.fixture
def limit():
    """Set the audit's memory budget for one test, then restore it."""
    saved = dict(budget.STATE)

    def _set(nbytes: int) -> None:
        budget.set_limit(nbytes, "test")
    yield _set
    budget.STATE.clear()
    budget.STATE.update(saved)


def test_automatic_memory_limit_comes_from_available_memory():
    mb, how = budget.resolve_mb(0)
    assert mb >= budget.MIN_MB
    assert how.startswith("automatic")
    avail, _ = budget.available()
    if avail is not None:
        # available memory moves between the two readings; allow 64 MiB of drift
        assert abs(mb - max(budget.MIN_MB, int(avail * budget.SHARE) // 2**20)) <= 64
    assert budget.resolve_mb(1234) == (1234, "set by --memory-mb or the profile limit worker_memory_mb")
    assert Limits().worker_memory_mb == 0          # automatic by default


def test_time_budget_grows_with_the_input_unless_the_profile_fixes_it():
    assert Limits().time_budget(0) == 300
    assert Limits().time_budget(100 * 2**20) == 2300
    assert Limits().time_budget(10 * 2**30) == 7200
    assert Limits(time_budget_seconds=60).time_budget(100 * 2**20) == 60


def test_model_caps_reserve_formulas_before_constants():
    lim = budget.BASELINE_BYTES + 100 * 2**20
    room = budget.model_bytes(lim, 0)
    f, k = budget.model_caps(lim, 0, 1000)
    assert f == room // budget.FORMULA_BYTES
    assert k == (room - 1000 * budget.FORMULA_BYTES) // budget.CONSTANT_BYTES
    assert budget.model_caps(lim, 0, 10**9)[1] == 0


def test_formula_model_too_big_for_the_budget_is_not_tested_with_the_reason(audit, limit):
    data = large_model(segments=2, rows=40, periods=10)          # 840 formula cells
    limit(budget.BASELINE_BYTES + 2 * len(data) + int(200 * budget.FORMULA_BYTES / budget.MODEL_SHARE))
    o = audit(data, profile="general")
    st = statuses(o)
    reasons = {m.id: r.reason for m, r in o.results}
    for rid in FORMULA_RULES:
        assert st[rid] == "NOT_TESTED", rid
        assert "memory budget holds" in reasons[rid] and "--memory-mb" in reasons[rid]
    # package and security axes still complete
    assert st["A-ZIP-012"] == "PASS" and st["I-MAC-001"] in ("PASS", "NOT_APPLICABLE")
    assert o.overall.value != "PASS"


def test_formula_cell_limit_never_reads_as_no_formulas(audit):
    """Before v0.6.0 a model over max_formula_cells came back with no cells, and rules said 'no formula cells'."""
    o = audit(large_model(segments=1, rows=20, periods=5), profile=custom_profile(limits={"max_formula_cells": 10}))
    st = statuses(o)
    reasons = {m.id: r.reason for m, r in o.results}
    for rid in ("D-FRM-001", "D-FN-001", "D-PAT-001"):
        assert st[rid] == "NOT_TESTED" and "max_formula_cells=10" in reasons[rid]


def test_constants_beyond_the_budget_make_recalculation_inconclusive_with_the_reason(audit, limit):
    data = large_model(segments=2, rows=40, periods=10)
    # room for every formula and only a few hundred constants (the Data sheet alone has 4,000)
    limit(budget.BASELINE_BYTES + 2 * len(data) +
          int((840 * budget.FORMULA_BYTES + 300 * budget.CONSTANT_BYTES) / budget.MODEL_SHARE))
    o = audit(data, profile="general")
    r = {m.id: r for m, r in o.results}["E-REC-001"]
    assert r.status.value in ("INCONCLUSIVE", "REVIEW_REQUIRED", "NOT_TESTED")
    text = json.dumps([e.__dict__ for e in r.evidence], default=str) + r.message + r.reason
    assert "memory budget" in text


def test_input_larger_than_the_budget_is_reported_not_crashed(audit, limit):
    data = large_model(segments=1, rows=20, periods=5)
    limit(budget.BASELINE_BYTES + len(data))                     # cannot hold 1.5x the input
    o = audit(data, profile="general")
    assert o.intake.container == "oversize"
    assert "memory budget" in o.intake.container_evidence
    assert o.overall.value != "PASS"


def test_large_sheet_parts_are_streamed_not_held(tmp_path):
    p = tmp_path / "big.xlsx"
    info = write_huge(str(p), rows=40_000, cols=10, formula_rows=500)
    assert info["xml_bytes"] > 12 * 2**20
    from conftest import load_profile
    from eae.context import AuditContext
    from eae.intake import read_input
    from eae.orchestrator import PROVIDERS
    prof = load_profile("general")
    ctx = AuditContext(intake=read_input(str(p), prof.limits.max_file_bytes), profile=prof, providers=PROVIDERS,
                       deadline=10**12)
    m = ctx.get("inflated")
    assert "xl/worksheets/sheet1.xml" in m.streamed and "xl/worksheets/sheet1.xml" not in m.retained
    res = ctx.get("xml").results["xl/worksheets/sheet1.xml"]
    assert res.parsed and not res.held
    inv = ctx.get("inventory")
    assert sum(s.cells for s in inv.sheets) >= 400_000


def test_peak_memory_on_a_streamed_100_mb_workbook(tmp_path):
    """3 million cells, about 100 MB of sheet XML. Run in a fresh process so the peak is this audit's own."""
    p = tmp_path / "huge.xlsx"
    info = write_huge(str(p), rows=300_000, cols=10, formula_rows=2_000)
    assert info["xml_bytes"] > 95 * 10**6
    code = (
        "import sys, json; sys.path.insert(0, sys.argv[2])\n"
        "from eae.runner import run\nfrom eae import memstat\n"
        "rep, meta = run(sys.argv[1], 'general', isolate=False)\n"
        "print(json.dumps({'peak': memstat.snapshot(), 'overall': str(rep['verdict'])[:200],"
        " 'statuses': {r['rule_id']: r['status'] for r in rep['results']}}))\n")
    out = subprocess.run([sys.executable, "-c", code, str(p), str(ROOT / "src")], capture_output=True, text=True,
                         timeout=900, check=True)
    res = json.loads(out.stdout.strip().splitlines()[-1])
    peak = res["peak"].get("peak_rss")
    assert res["statuses"]["K-ENG-001"] == "PASS"
    assert res["statuses"]["A-ZIP-012"] == "PASS"
    assert res["statuses"]["E-REC-001"] == "PASS"
    if peak is not None:                                         # Linux: about 3 MiB per 10 MB of XML at v0.6.0
        assert peak < 1100, res["peak"]
