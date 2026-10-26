"""Verdict semantics: errors and gaps can never become a PASS."""
import pytest
from conftest import custom_profile

from eae.models import Axis, Evidence, ResultInvariantError, RuleResult, Status, Verdict
from eae.orchestrator import axis_verdict, overall_verdict


def ev():
    return [Evidence("file", {"byte_offset": 0}, "x")]


@pytest.mark.parametrize("status", [Status.FAIL, Status.WARN, Status.REVIEW_REQUIRED])
def test_problem_without_evidence_is_rejected(status):
    with pytest.raises(ResultInvariantError):
        RuleResult("A-INT-001", status, "msg")


@pytest.mark.parametrize("status", [Status.NOT_TESTED, Status.INCONCLUSIVE, Status.ERROR_DURING_TEST,
                                    Status.NOT_APPLICABLE])
def test_gap_without_reason_is_rejected(status):
    with pytest.raises(ResultInvariantError):
        RuleResult("A-INT-001", status, "msg")


def test_accepted_exception_requires_waiver():
    with pytest.raises(ResultInvariantError):
        RuleResult("A-INT-001", Status.ACCEPTED_EXCEPTION, "msg", ev())


def r(status, rid="A-INT-001"):
    if status in (Status.FAIL, Status.WARN, Status.REVIEW_REQUIRED):
        return RuleResult(rid, status, "m", ev())
    if status in (Status.NOT_TESTED, Status.INCONCLUSIVE, Status.ERROR_DURING_TEST, Status.NOT_APPLICABLE):
        return RuleResult(rid, status, "m", reason="why")
    return RuleResult(rid, status, "m")


def test_error_is_never_pass():
    assert axis_verdict([r(Status.PASS), r(Status.ERROR_DURING_TEST)], set()) is Verdict.ERROR_DURING_TEST


def test_fail_dominates_error():
    assert axis_verdict([r(Status.ERROR_DURING_TEST), r(Status.FAIL)], set()) is Verdict.FAIL


def test_not_tested_makes_axis_incomplete_unless_accepted():
    rs = [r(Status.PASS, "A-INT-001"), r(Status.NOT_TESTED, "B-SCH-001")]
    assert axis_verdict(rs, set()) is Verdict.INCOMPLETE
    assert axis_verdict(rs, {"B-SCH-001"}) is Verdict.PASS


def test_axis_with_nothing_executed_is_not_tested():
    assert axis_verdict([r(Status.NOT_TESTED)], set()) is Verdict.NOT_TESTED
    assert axis_verdict([], set()) is Verdict.NOT_TESTED


def test_inconclusive_and_review_are_not_pass():
    assert axis_verdict([r(Status.PASS), r(Status.INCONCLUSIVE)], set()) is Verdict.INCONCLUSIVE
    assert axis_verdict([r(Status.PASS), r(Status.REVIEW_REQUIRED)], set()) is Verdict.REVIEW_REQUIRED


def test_required_axis_not_tested_blocks_pass():
    v = {a: Verdict.PASS for a in Axis}
    v[Axis.FINANCIAL] = Verdict.NOT_TESTED
    assert overall_verdict(v, tuple(Axis)) is Verdict.INCOMPLETE
    assert overall_verdict(v, (Axis.SECURITY, Axis.TECHNICAL)) is Verdict.PASS


def test_failure_in_non_required_axis_still_fails():
    v = {a: Verdict.NOT_TESTED for a in Axis}
    v[Axis.SECURITY] = Verdict.PASS
    v[Axis.TECHNICAL] = Verdict.PASS
    v[Axis.USER_EXPERIENCE] = Verdict.FAIL
    assert overall_verdict(v, (Axis.SECURITY, Axis.TECHNICAL)) is Verdict.FAIL


def test_only_run_is_never_pass(audit):
    from eae.testing.fixtures import minimal_parts, package
    o = audit(package(minimal_parts()), only=["A-ZIP-001"])
    assert o.overall is Verdict.INCOMPLETE


def test_default_profile_cannot_pass_in_stage_1(audit):
    from eae.testing.fixtures import minimal_parts, package
    o = audit(package(minimal_parts()), profile="general")
    assert o.overall is Verdict.INCOMPLETE


def test_profile_rejects_unknown_keys_and_rules():
    from eae.profiles import ProfileError
    with pytest.raises(ProfileError):
        custom_profile(macroz="fail")
    with pytest.raises(ProfileError):
        custom_profile(disabled_rules=["X-NOPE-001"])


def test_disabled_rule_is_reported_not_dropped(audit):
    from eae.testing.fixtures import minimal_parts, package
    o = audit(package(minimal_parts()), profile=custom_profile(disabled_rules=["B-PKG-001"]))
    res = dict((m.id, rr) for m, rr in o.results)["B-PKG-001"]
    assert res.status is Status.NOT_TESTED and "disabled by profile" in res.reason
    assert o.overall is Verdict.INCOMPLETE
