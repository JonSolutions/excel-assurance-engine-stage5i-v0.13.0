"""Fix plan (estimates, 30-minute verdict) and `eae fix` (corrected copy, verified by re-audit and an independent
diff). The original file must never change, and nothing may claim "no errors" unless the audit says PASS."""
import hashlib
import json
import zipfile

import jsonschema
import pytest
from conftest import ROOT, statuses

from eae import fixer
from eae.cli import main
from eae.profiles import load_profile
from eae.remediation import BUDGET_MINUTES, plan
from eae.report import build_report
from eae.runner import audit_in_process
from eae.testing.fixtures import FIXTURES

SCHEMA = json.loads((ROOT / "schemas" / "report.schema.json").read_text())
SYN = ROOT / "fixtures" / "synthetic"


def _report(path):
    return build_report(audit_in_process(str(path), load_profile("general"), None, []))


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ------------------------------------------------------------------------------------------------ fix plan
def test_plan_has_steps_estimates_and_a_budget_verdict():
    rep = _report(SYN / "finance_defects.xlsx")
    jsonschema.validate(rep, SCHEMA)
    fp = rep["fix_plan"]
    assert "Estimate, not a measurement" in fp["estimate_basis"]
    by = {f["rule_id"]: f for f in fp["findings"]}
    assert set(by) == {r["rule_id"] for r in rep["results"] if r["status"] in ("FAIL", "WARN", "REVIEW_REQUIRED")}
    pat = by["D-PAT-002"]
    assert pat["kind"] == "mechanical" and pat["minutes_estimate"] == 1
    assert pat["steps"][0].startswith("Schedules!D3: replace constant 0 with the formula used in C3")
    assert by["F-CTL-001"]["items"] == 4            # 4 check rows, each copied across 4 periods: 4 fixes
    assert by["F-FIN-001"]["kind"] == "judgment" and "likely_causes" in by["F-FIN-001"]
    assert fp["human_minutes_estimate"] == sum(f["minutes_estimate"] for f in fp["findings"])
    assert fp["within_budget"] is (fp["human_minutes_estimate"] <= BUDGET_MINUTES)
    assert fp["budget_plan"]["minutes_estimate"] <= BUDGET_MINUTES
    human = {k for k, f in by.items() if f["kind"] not in ("auto", "reject")}
    assert set(fp["budget_plan"]["rule_ids"]) | set(fp["budget_plan"]["left_out"]) == human
    assert "cannot show the workbook has no errors" in fp["statement"]
    assert [f["rank"] for f in fp["findings"]] == list(range(1, len(fp["findings"]) + 1))


def test_plan_never_says_error_free_when_nothing_was_found_but_coverage_is_missing():
    rep = _report(SYN / "valid_minimal.xlsx")
    fp = rep["fix_plan"]
    assert rep["verdict"]["overall"] != "PASS"
    assert fp["findings"] == [] and fp["within_budget"] is True
    assert "No findings to fix" in fp["statement"] and "Only a PASS verdict" in fp["statement"]


def test_plan_for_a_hostile_package_is_reject_not_an_estimate(tmp_path):
    rep = _report(SYN / "zip_slip.xlsx")
    fp = rep["fix_plan"]
    rej = [f for f in fp["findings"] if f["kind"] == "reject"]
    assert rej and all(f["minutes_estimate"] is None for f in rej)
    assert fp["within_budget"] is None and fp["auto_fixable"] == []
    from eae.remediation import render_text
    from eae.report_html import render_html
    assert "Fix plan" in render_html(rep) and "reject" in render_text(fp)
    with pytest.raises(fixer.FixRefused):
        fixer.fix(str(SYN / "zip_slip.xlsx"), str(tmp_path), "general")


def test_plan_is_in_every_fixture_report_and_deterministic(audit):
    for name in ("formula_defects", "stale_values", "overlap"):
        a = build_report(audit(FIXTURES[name][1](), profile="general"))
        b = build_report(audit(FIXTURES[name][1](), profile="general"))
        jsonschema.validate(a, SCHEMA)
        assert a["fix_plan"] == b["fix_plan"]
        assert a["fix_plan"] == plan(a)


# ------------------------------------------------------------------------------------------------ eae fix
# the v0.10.0 restructuring classes are tested in test_restructure_fix.py; these tests pin the earlier classes
V09 = [c for c in fixer.CLASSES if c not in ("extract-typed-numbers", "retire-unused-inputs",
                                             "remove-ineffective-checks")]


def _fix(tmp_path, name, src=None, classes=V09):
    src = src or SYN / f"{name}.xlsx"
    h = _sha(src)
    log = fixer.fix(str(src), str(tmp_path / "out"), "general", classes)
    assert _sha(src) == h, "the original file must never change"
    return log


def test_stale_results_are_refreshed_and_proved(tmp_path):
    log = _fix(tmp_path, "stale_values")
    assert log["classes_applied"] == ["store-results"]
    v = log["verification"]
    assert {(x["rule_id"], x["before"], x["after"]) for x in v["fixed"]} == {("E-REC-001", "FAIL", "PASS")}
    assert v["regressions"] == [] and v["independent_diff"]["unexpected"] == {}
    assert set(v["independent_diff"]["counts"]) == {"stored-result-changed"}
    assert all(c["note"].startswith("formula =") for c in log["changes"])
    # an independent fresh audit of the written copy agrees
    copy = tmp_path / "out" / "stale_values.fixed.xlsx"
    assert statuses(audit_in_process(str(copy), load_profile("general"), None, []))["E-REC-001"] == "PASS"
    assert (tmp_path / "out" / "after").is_dir() and (tmp_path / "out" / "stale_values.fix-log.json").is_file()
    assert "cannot be called error-free" in log["statement"]


def test_xlfn_prefix_and_missing_results(tmp_path):
    log = _fix(tmp_path, "formula_defects")
    assert set(log["classes_applied"]) == {"add-xlfn-prefix", "store-results"}
    with zipfile.ZipFile(tmp_path / "out" / "formula_defects.fixed.xlsx") as z:
        xml = z.read("xl/worksheets/sheet3.xml").decode()
    assert "_xlfn.XLOOKUP(" in xml
    fixed = {x["rule_id"]: x for x in log["verification"]["fixed"]}
    assert fixed["D-FN-002"]["after"] == "PASS"
    assert fixed["D-CACHE-001"]["locations_cleared"] >= 20
    assert log["verification"]["independent_diff"]["counts"]["formula-changed"] == 1
    assert any("cannot recalculate exactly" in n or "circular" in n for n in log["not_applied"])
    # what is left is for a human, not offered as automatic again
    assert all(f["kind"] != "auto" for f in log["remaining_plan"]["findings"])


@pytest.mark.parametrize("name,rule,cls", [("stale_calcchain", "B-CALC-001", "remove-stale-calcchain"),
                                           ("vba_in_xlsx", "I-MAC-001", "remove-macros-from-xlsx")])
def test_package_classes(tmp_path, name, rule, cls):
    log = _fix(tmp_path, name)
    assert log["classes_applied"] == [cls]
    fx = {x["rule_id"]: x for x in log["verification"]["fixed"]}
    assert fx[rule]["after"] in ("PASS", "NOT_APPLICABLE")
    assert log["verification"]["regressions"] == []


def test_saved_folder_path_is_removed_from_a_real_workbook(tmp_path):
    src = ROOT / "fixtures" / "real" / "apache-poi" / "MatrixFormulaEvalTestData.xlsx"
    log = _fix(tmp_path, "", src)
    assert log["classes_applied"] == ["remove-saved-path"]
    assert {x["rule_id"]: x["after"] for x in log["verification"]["fixed"]}["I-PII-001"] == "PASS"
    with zipfile.ZipFile(tmp_path / "out" / "MatrixFormulaEvalTestData.fixed.xlsx") as z:
        assert b"absPath" not in z.read("xl/workbook.xml")
        assert z.testzip() is None


def test_a_fix_that_makes_things_worse_is_dropped_and_nothing_is_written(tmp_path, monkeypatch):
    real = fixer._value_xml
    monkeypatch.setattr(fixer, "_value_xml", lambda v: (b"", b"12345") if isinstance(v, float) else real(v))
    log = _fix(tmp_path, "stale_values")
    assert log["classes_applied"] == [] and "store-results" in log["classes_dropped_after_verification"]
    assert not (tmp_path / "out" / "stale_values.fixed.xlsx").exists()
    assert "original file is unchanged" in log["statement"]


def test_nothing_to_fix_writes_only_the_log(tmp_path):
    # finance_defects has one safe fix since v0.9.0 (BS!B4 typed 200, the row formula's value): left out here
    log = _fix(tmp_path, "finance_defects", classes=["store-results", "add-xlfn-prefix"])
    assert log["changes"] == [] and log["output"]["file_name"] is None
    assert log["remaining_plan"]["findings"]


def test_cli_fix(tmp_path, capsys):
    rc = main(["fix", str(SYN / "stale_values.xlsx"), "-o", str(tmp_path)])
    out = capsys.readouterr().out
    assert "verified E-REC-001: FAIL -> PASS" in out and "FIX PLAN" in out
    assert rc == 5                                   # copy re-audited INCOMPLETE under 'general': not a pass
    assert main(["fix", str(SYN / "zip_slip.xlsx"), "-o", str(tmp_path / "z")]) == 1
    assert main(["fix", str(SYN / "stale_values.xlsx"), "-o", str(tmp_path), "--class", "nope"]) == 2
