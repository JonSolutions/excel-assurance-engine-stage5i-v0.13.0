"""Report schema and determinism, CLI exit codes, waivers, rule catalogue completeness."""
import datetime as dt
import json

import jsonschema
import pytest
from conftest import ROOT, statuses

from eae.cli import main
from eae.models import Status, Verdict, Waiver
from eae.registry import REGISTRY, catalog, load_all
from eae.report import build_report, dumps
from eae.testing.fixtures import FIXTURES, minimal_parts, package

SCHEMA = json.loads((ROOT / "schemas" / "report.schema.json").read_text())


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_fixture_report_matches_schema(audit, name):
    rep = build_report(audit(FIXTURES[name][1]()))
    jsonschema.validate(rep, SCHEMA)


def test_report_is_deterministic(audit):
    data = FIXTURES["overlap"][1]()
    a = dumps(build_report(audit(data)))
    b = dumps(build_report(audit(data)))
    assert a == b
    assert "started_utc" not in a and "duration" not in a


def test_cli_writes_report_and_separate_run_metadata(tmp_path):
    f = tmp_path / "model.xlsx"
    f.write_bytes(package(minimal_parts()))
    out = tmp_path / "out"
    assert main(["audit", str(f), "--profile", "package", "--output", str(out), "--quiet"]) == 0
    d = next(out.iterdir())
    rep = json.loads((d / "report.json").read_text())
    run = json.loads((d / "run.json").read_text())
    jsonschema.validate(rep, SCHEMA)
    assert run["input_sha256"] == rep["input"]["sha256"] and "started_utc" in run
    assert run["isolation"].startswith("separate process")


@pytest.mark.parametrize("fixture,profile,code", [
    ("valid_minimal", "package", 0),
    ("valid_minimal", "general", 5),        # stage 1 cannot fully verify: INCOMPLETE, not a pass
    ("bad_crc", "package", 1),
    ("stale_calcchain", "package", 6),      # PASS_WITH_WARNINGS
    ("external_link", "submission", 1),     # submission profile forbids external links
])
def test_cli_exit_codes(tmp_path, fixture, profile, code):
    f = tmp_path / "model.xlsx"
    f.write_bytes(FIXTURES[fixture][1]())
    assert main(["audit", str(f), "--profile", profile, "--quiet", "--no-isolation"]) == code


def test_cli_usage_errors(tmp_path, capsys):
    f = tmp_path / "model.xlsx"
    f.write_bytes(b"")
    assert main(["audit", str(f), "--profile", "nope", "--quiet"]) == 2
    assert main(["audit", str(f), "--only", "Z-ZZZ-999", "--quiet"]) == 2
    assert main(["audit", str(tmp_path / "missing.xlsx"), "--quiet"]) == 2


def test_cli_rule_list_explain_validate_self_test(capsys):
    assert main(["rule-list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["rules"]) == len(REGISTRY.rules)
    assert main(["explain", "B-CALC-001"]) == 0
    assert "NEGATIVE CONTROL" in capsys.readouterr().out
    assert main(["validate-config", str(ROOT / "src/eae/profile_data/package.json")]) == 0
    assert main(["self-test"]) == 0


def _waiver(sha, rule="B-CALC-001", expires="2099-01-01", **kw):
    return Waiver(rule_id=rule, file_sha256=sha, reason=kw.get("reason", "Known stale chain; Excel rebuilds it"),
                  approver=kw.get("approver", "Model owner"), expires=expires)


def test_waiver_converts_problem_and_keeps_audit_trail(audit):
    data = FIXTURES["stale_calcchain"][1]()
    import hashlib
    sha = hashlib.sha256(data).hexdigest()
    o = audit(data, waivers=[_waiver(sha)])
    r = dict((m.id, x) for m, x in o.results)["B-CALC-001"]
    assert r.status is Status.ACCEPTED_EXCEPTION and r.original_status is Status.WARN and r.evidence
    assert o.overall is Verdict.PASS
    rep = build_report(o)
    jsonschema.validate(rep, SCHEMA)
    item = next(x for x in rep["results"] if x["rule_id"] == "B-CALC-001")
    assert item["original_status"] == "WARN" and item["waiver"]["approver"] == "Model owner"


@pytest.mark.parametrize("change,why", [
    ({"sha": "0" * 64}, "SHA-256"),
    ({"expires": "2020-01-01"}, "expired"),
    ({"rule": "A-ZIP-001"}, "only FAIL"),
    ({"approver": " "}, "approver"),
])
def test_invalid_waivers_are_ignored_and_reported(audit, change, why):
    import hashlib
    data = FIXTURES["stale_calcchain"][1]()
    sha = change.pop("sha", hashlib.sha256(data).hexdigest())
    o = audit(data, waivers=[_waiver(sha, **change)])
    assert statuses(o)["B-CALC-001"] == "WARN"
    assert why in o.waivers_ignored[0]["ignored_because"]


def test_waivers_use_evaluation_date(audit):
    import hashlib
    from eae.orchestrator import audit as run
    from eae.intake import Intake
    from eae.profiles import load_profile
    data = FIXTURES["stale_calcchain"][1]()
    sha = hashlib.sha256(data).hexdigest()
    intake = Intake("x.xlsx", "x.xlsx", ".xlsx", len(data), sha, data, "zip", "test")
    o = run(intake, load_profile("package"), waivers=[_waiver(sha, expires="2026-06-30")],
            today=dt.date(2026, 7, 1))
    assert o.waivers_ignored and "expired" in o.waivers_ignored[0]["ignored_because"]


REQUIRED_META = ("id", "title", "layer", "axis", "category", "severity", "confidence", "rationale", "detection",
                 "remedy", "version")


def test_every_rule_has_complete_metadata():
    load_all()
    for meta, fn in REGISTRY.all():
        d = meta.to_dict()
        for k in REQUIRED_META:
            assert d[k], f"{meta.id}: missing {k}"
        if fn is not None:
            assert meta.references, f"{meta.id}: implemented rule without references"
        else:
            assert meta.follow_up, f"{meta.id}: unimplemented capability without a plan"


def test_committed_rule_catalogue_is_in_sync():
    committed = json.loads((ROOT / "rules" / "catalog.json").read_text())
    assert committed["rules"] == catalog(), "run: python main.py rule-list --json > rules/catalog.json"


def test_every_implemented_rule_has_a_known_positive_or_is_exempt():
    """Each implemented rule must be exercised to a non-PASS status by at least one test fixture or test."""
    load_all()
    covered = {rid for _, _, exp in FIXTURES.values() for rid, s in exp.items() if s not in ("PASS",)}
    from test_rule_positives import EXEMPT, POSITIVES
    tested_elsewhere = set(POSITIVES) | set(EXEMPT)
    implemented = {m.id for m, fn in REGISTRY.all() if fn is not None}
    assert implemented <= covered | tested_elsewhere, implemented - covered - tested_elsewhere


def test_html_and_csv_reports_are_written_and_escaped(tmp_path):
    import csv
    p = dict(minimal_parts())
    p["xl/worksheets/sheet1.xml"] = p["xl/worksheets/sheet1.xml"].replace(
        b'<c r="B1"><f>A1*C1</f><v>11</v>', b'<c r="B1" t="e"><f>A1/0</f><v>#DIV/0!</v>')
    f = tmp_path / "<img src=x onerror=alert(1)>.xlsx"
    f.write_bytes(package(p))
    out = tmp_path / "out"
    assert main(["audit", str(f), "--profile", "package", "--output", str(out), "--quiet", "--no-isolation"]) == 1
    d = next(out.iterdir())
    page = (d / "report.html").read_text()
    assert "<img src=x" not in page and "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "D-ERR-001" in page and "Not tested" in page
    rows = list(csv.DictReader((d / "issues.csv").open()))
    err = next(r for r in rows if r["rule_id"] == "D-ERR-001")
    assert err["status"] == "FAIL" and '"cell": "B1"' in err["first_location"]
    assert any(r["status"] == "NOT_TESTED" for r in rows)
