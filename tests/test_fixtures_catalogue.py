"""Every known-positive fixture is detected with evidence; every defective fixture is kept from passing."""
import pytest
from conftest import statuses

from eae.models import PROBLEM_STATUSES, Verdict
from eae.testing.fixtures import FIXTURES


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_fixture_expectations(audit, name):
    desc, build, expect = FIXTURES[name]
    o = audit(build())
    got = statuses(o)
    for rule_id, want in expect.items():
        assert got[rule_id] == want, f"{name}: {rule_id} expected {want}, got {got[rule_id]}"
    # Every reported problem carries evidence (enforced by the model, re-checked end to end here).
    for meta, r in o.results:
        if r.status in PROBLEM_STATUSES:
            assert r.evidence, f"{name}: {meta.id} {r.status} has no evidence"
    if not name.startswith("valid"):
        assert o.overall not in (Verdict.PASS,), f"{name}: defective fixture produced PASS"
    assert not any(r.status.value == "ERROR_DURING_TEST" for _, r in o.results), \
        f"{name}: engine error {[(m.id, r.reason) for m, r in o.results if r.status.value == 'ERROR_DURING_TEST']}"


def test_failures_point_to_exact_location(audit):
    o = audit(FIXTURES["duplicate_entry"][1]())
    res = dict((m.id, r) for m, r in o.results)["A-ZIP-003"]
    offsets = {e.location["local_header_offset"] for e in res.evidence}
    assert len(offsets) == 2 and all(e.location["part"] == "xl/workbook.xml" for e in res.evidence)


def test_xxe_is_reported_with_line_and_never_resolved(audit):
    o = audit(FIXTURES["xxe"][1]())
    res = dict((m.id, r) for m, r in o.results)["A-XML-002"]
    e = res.evidence[0]
    assert e.location["part"] == "xl/styles.xml" and e.location["line"] == 2
    assert "root:" not in repr(o.results)   # /etc/passwd content never appears
