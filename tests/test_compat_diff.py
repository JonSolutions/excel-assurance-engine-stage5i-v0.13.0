"""Stage 4: Excel version compatibility (J-CMP-001) and the save round-trip diff (eae diff)."""
import json

import pytest
from conftest import custom_profile

from eae import diff as D
from eae.cli import main
from eae.functions import FUTURE, MIN_VERSION
from eae.profiles import ProfileError, load_profile
from eae.testing.fixtures import formula_workbook as W


def cmp_result(o):
    return dict((m.id, r) for m, r in o.results)["J-CMP-001"]


def test_every_post_2007_function_has_a_version_or_is_reported_unknown():
    assert FUTURE - set(MIN_VERSION) == {"ECMA.CEILING"}


def test_no_target_reports_the_minimum_version_without_passing(audit):
    r = cmp_result(audit(W({"S": {"A1": 1, "B1": "=_xlfn.XLOOKUP(1,A1:A1,A1:A1)", "C1": "=_xlfn.IFS(A1>0,1)"}})))
    assert r.status.value == "NOT_APPLICABLE"
    assert "2021 (XLOOKUP, IFS)" in r.message
    assert {e.observed for e in r.evidence} == {"XLOOKUP", "IFS"}


@pytest.mark.parametrize("target,status", [("2016", "WARN"), ("2019", "WARN"), ("2021", "PASS"), ("365", "PASS")])
def test_target_version_decides(audit, target, status):
    data = W({"S": {"A1": 1, "B1": "=_xlfn.XLOOKUP(1,A1:A1,A1:A1)", "C1": "=SUM(A1)"}})
    r = cmp_result(audit(data, profile=custom_profile(compat_target=target)))
    assert r.status.value == status
    if status == "WARN":
        assert r.evidence[0].location["cell"] == "B1" and "target is Excel" in r.evidence[0].expected


def test_windows_only_function_warns_even_when_version_is_fine(audit):
    r = cmp_result(audit(W({"S": {"A1": '=_xlfn.WEBSERVICE("http://example.invalid")'}}),
                         profile=custom_profile(compat_target="365")))
    assert r.status.value == "WARN" and "Windows only" in r.evidence[0].expected


def test_unknown_version_is_inconclusive(audit):
    r = cmp_result(audit(W({"S": {"A1": "=_xlfn.ECMA.CEILING(1,1)"}}), profile=custom_profile(compat_target="2016")))
    assert r.status.value == "INCONCLUSIVE"


def test_functions_in_defined_names_count(audit):
    data = W({"S": {"A1": 1}}, names=(("Pick", "_xlfn.XLOOKUP(1,S!$A$1,S!$A$1)"),))
    r = cmp_result(audit(data, profile=custom_profile(compat_target="2016")))
    assert r.status.value == "WARN" and r.evidence[0].location.get("name", "").lower() == "defined name pick"


def test_profile_rejects_unknown_target():
    with pytest.raises(ProfileError):
        custom_profile(compat_target="2003")


# ------------------------------------------------------------------------------------------------ diff
def _pair(tmp_path, a, b):
    pa, pb = tmp_path / "a.xlsx", tmp_path / "b.xlsx"
    pa.write_bytes(a)
    pb.write_bytes(b)
    return str(pa), str(pb)


def test_identical_files_have_no_differences_and_exit_zero(tmp_path, capsys):
    data = W({"S": {"A1": 1, "B1": ("=A1*2", 2)}})
    pa, pb = _pair(tmp_path, data, data)
    assert main(["diff", pa, pb]) == 0
    assert "No differences in the compared scope" in capsys.readouterr().out


def test_diff_finds_every_kind_of_change(tmp_path, capsys):
    a = W({"S": {"A1": 1, "A2": "x", "B1": ("=A1*2", 2), "B2": ("=A1+1", 2), "B3": ("=A1", 1)}, "T": {"A1": 5}},
          names=(("Rate", "S!$A$1"),))
    b = W({"S": {"A1": 1, "A2": "y", "B1": ("=A1*3", 3), "B2": 2, "B3": ("=A1", 1)}, "T": {"A1": 5}},
          names=(("Rate", "S!$A$2"),), calc_pr=' calcMode="manual"')
    pa, pb = _pair(tmp_path, a, b)
    r = D.compare(pa, pb, load_profile("general"))
    kinds = {(x["kind"], x["where"]) for x in r.differences}
    assert ("value-changed", "S!A2") in kinds
    assert ("formula-changed", "S!B1") in kinds and ("stored-result-changed", "S!B1") in kinds
    assert ("formula-removed", "S!B2") in kinds
    assert ("defined-name", "Rate") in kinds
    assert ("calc-setting", "calcPr/@calcMode") in kinds
    assert not any(w == "S!B3" for _, w in kinds)
    assert main(["diff", pa, pb, "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["identical_in_compared_scope"] is False and "styles and number formats" in out["not_compared"]


def test_shared_and_expanded_formulas_compare_equal(tmp_path):
    shared = W({"S": {"A1": 1, "A2": 2, "B1": ("raw", '<f t="shared" ref="B1:B2" si="0">A1*2</f><v>2</v>'),
                      "B2": ("raw", '<f t="shared" si="0"/><v>4</v>')}})
    plain = W({"S": {"A1": 1, "A2": 2, "B1": ("=A1*2", 2), "B2": ("=A2*2", 4)}})
    pa, pb = _pair(tmp_path, shared, plain)
    assert D.compare(pa, pb, load_profile("general")).differences == []


def test_true_function_and_constant_are_equivalent_spellings(tmp_path):
    pa, pb = _pair(tmp_path, W({"S": {"A1": ("=IF(FALSE,1,2)", 2)}}), W({"S": {"A1": ("=IF(FALSE(),1,2)", 2)}}))
    r = D.compare(pa, pb, load_profile("general"))
    assert [x["kind"] for x in r.differences] == ["formula-rewritten-equivalent"]


def test_sheet_rename_and_reorder_are_reported(tmp_path):
    pa, pb = _pair(tmp_path, W({"A": {"A1": 1}, "B": {"A1": 2}}), W({"B": {"A1": 2}, "C": {"A1": 1}}))
    r = D.compare(pa, pb, load_profile("general"))
    assert r.differences[0]["kind"] == "sheet-list"
    assert any(x["kind"] == "sheet-cells-not-compared" for x in r.differences)


def test_diff_never_modifies_either_file(tmp_path):
    a, b = W({"S": {"A1": 1}}), W({"S": {"A1": 2}})
    pa, pb = _pair(tmp_path, a, b)
    D.compare(pa, pb, load_profile("general"))
    assert (tmp_path / "a.xlsx").read_bytes() == a and (tmp_path / "b.xlsx").read_bytes() == b
