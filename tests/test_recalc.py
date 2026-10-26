"""Stage 4: independent recalculation (built-in evaluator, LibreOffice second engine) and E-REC-001."""
import hashlib
import time
from pathlib import Path

import pytest
from conftest import custom_profile

from eae import evaluator as E
from eae import libreoffice as LO
from eae.context import AuditContext
from eae.intake import Intake, sniff_container
from eae.orchestrator import PROVIDERS
from eae.profiles import ProfileError, load_profile
from eae.testing.fixtures import FIXTURES
from eae.testing.fixtures import formula_workbook as W

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "fixtures" / "real" / "apache-poi"
HAS_LO = LO.find_soffice() is not None
needs_lo = pytest.mark.skipif(not HAS_LO, reason="LibreOffice (soffice) not installed")
NO_LO = custom_profile(second_engine="off")


def model_of(data: bytes, must: bool = True):
    c, why = sniff_container(data)
    ctx = AuditContext(intake=Intake("t.xlsx", "t.xlsx", ".xlsx", len(data), hashlib.sha256(data).hexdigest(), data,
                                     c, why), profile=load_profile("general"), providers=PROVIDERS,
                       deadline=time.monotonic() + 120)
    f = ctx.fact("formulas")
    if not must and f.state != "ok":
        return None
    assert f.state == "ok", f.reason
    return f.value


def evaluate(cells: dict, target: str = "Z1", sheet: str = "S", **kw):
    """Evaluate one formula cell of a one-sheet workbook with the built-in evaluator (inputs recalculated)."""
    m = model_of(W({sheet: cells}, **kw))
    from eae.formulas import find_cell
    nid = find_cell(m, sheet, target)
    return E.Evaluator(m).eval_cell(nid)


def rec(o):
    return dict((m.id, r) for m, r in o.results)["E-REC-001"]


# ------------------------------------------------------------------------------------------------ evaluator
@pytest.mark.parametrize("formula,expected", [
    ("=1+2*3", 7.0), ("=-2^2", 4.0), ("=2^3^2", 64.0), ('="a"&1&TRUE', "a1TRUE"), ("=1/0", E.DIV0),
    ('=1+"2"', 3.0), ('=1+"x"', E.VALUE), ("=TRUE+TRUE", 2.0), ('=+"text"', "text"), ("=0^0", E.NUM),
    ('="abc"="ABC"', True), ("=1<\"1\"", True), ("=TRUE>1", True),              # Excel orders number < text < bool
    ("=ROUND(2.5,0)", 3.0), ("=ROUND(-2.5,0)", -3.0), ("=ROUND(1.005,2)", 1.01), ("=MOD(-3,2)", 1.0),
    ("=INT(-1.5)", -2.0), ("=DATE(1900,3,1)", 61.0), ("=DATE(1900,2,29)", 60.0), ("=DAY(0)", 0.0),
    ("=MONTH(0)", 1.0), ("=YEAR(60)", 1900.0), ("=0.1+0.2-0.3", 0.0), ("=LOG(-1,1)", E.NUM), ("=LOG(10,1)", E.DIV0),
    ('=IF(1,"y")', "y"), ("=IF(0,1)", False), ('=IFERROR(1/0,"z")', "z"), ("=CHOOSE(2,10,20,30)", 20.0),
    ('=LEFT("abc",0)', ""), ('=MID("abcdef",2,3)', "bcd"), ('=SUBSTITUTE("aaa","a","b",2)', "aba"),
    ('=FIND("b","abcb",3)', 4.0), ('=SEARCH("?c","abc")', 2.0), ('=TRIM("  a   b ")', "a b"),
    ("=CEILING(-2.5,-2)", -4.0), ("=CEILING(2.5,-2)", E.NUM), ("=FLOOR(0.3,0.1)", 0.3), ("=EVEN(-1.5)", -2.0),
    ("=ODD(2)", 3.0), ("=FACT(5)", 120.0), ("=COMBIN(5,2)", 10.0), ("=ATAN2(0,0)", E.DIV0),
])
def test_scalar_semantics(formula, expected):
    v = evaluate({"Z1": formula})
    assert E.same(expected, v), (formula, v)


def test_references_ranges_and_aggregates():
    cells = {"A1": 1, "A2": 2, "A3": "x", "A4": ("=1/0", "#DIV/0!"), "B1": 10, "B2": "5"}
    assert evaluate({**cells, "Z1": "=SUM(A1:A3,B1)"}) == 13.0              # text in a range is ignored
    assert evaluate({**cells, "Z1": "=SUM(A1:A4)"}) == E.DIV0               # errors propagate
    assert evaluate({**cells, "Z1": "=COUNT(A1:A3,B2)"}) == 2.0
    assert evaluate({**cells, "Z1": "=COUNTA(A1:A3,B2)"}) == 4.0
    assert evaluate({**cells, "Z1": '=SUMIF(A1:A3,">1")'}) == 2.0
    assert evaluate({**cells, "Z1": "=SUMPRODUCT(A1:A2,B1:B2)"}) == 10.0    # "5" in a multi-cell range counts 0
    assert evaluate({**cells, "Z1": "=VLOOKUP(2,A1:B2,2,FALSE)"}) == "5"
    assert evaluate({**cells, "Z1": "=MATCH(\"x\",A1:A3,0)"}) == 3.0
    assert evaluate({**cells, "Z1": "=INDEX(A1:B2,2,2)"}) == "5"


def test_implicit_intersection_including_other_sheets():
    data = W({"S": {"A1": 1, "A2": 2, "A3": 3, "B2": "=A1:A3*10"},
              "T": {"B3": "=S!A1:A3"}})
    m = model_of(data)
    from eae.formulas import find_cell
    ev = E.Evaluator(m)
    assert ev.eval_cell(find_cell(m, "S", "B2")) == 20.0
    assert ev.eval_cell(find_cell(m, "T", "B3")) == 3.0


def test_whole_column_lookup_is_fast_and_correct():
    cells = {f"A{r}": r for r in range(1, 200)} | {f"B{r}": r * 2 for r in range(1, 200)}
    cells |= {f"C{r}": f"=VLOOKUP({r},A:B,2,FALSE)" for r in range(1, 200)}
    m = model_of(W({"S": cells}))
    ev = E.Evaluator(m)
    t = time.monotonic()
    vals = [ev.eval_cell(n) for n in range(len(m.cells))]
    assert vals == [r * 2.0 for r in range(1, 200)]
    assert time.monotonic() - t < 10


def test_structured_totals_row_is_its_own_section():
    cells = {"A1": "Name", "B1": "Qty", "A2": "a", "B2": 1, "A3": "b", "B3": 2, "A4": "Total", "B4": "=SUBTOTAL(109,T[Qty])",
             "D1": "=T[[#Totals],[Qty]]", "D2": "=SUM(T[Qty])"}
    data = W({"S": cells}, tables=(("S", "T", "A1:B4", ["Name", "Qty"], 1),))
    m = model_of(data)
    from eae.formulas import find_cell
    ev = E.Evaluator(m)
    assert ev.eval_cell(find_cell(m, "S", "B4")) == 3.0
    assert ev.eval_cell(find_cell(m, "S", "D1")) == 3.0
    assert ev.eval_cell(find_cell(m, "S", "D2")) == 3.0


@pytest.mark.parametrize("formula,why", [
    ("=TODAY()", "volatile"), ("=RAND()", "volatile"), ("=HYPOTHETICALFN(1)", "not implemented"),
    ("=SUM(S:T!A1)", "3-D"), ("=[1]Sheet1!A1", "external"),
])
def test_unsupported_constructs_are_refused_not_guessed(formula, why):
    with pytest.raises(E.Unsupported) as exc:
        evaluate({"A1": 1, "Z1": formula})
    assert why in str(exc.value)


def test_text_format_codes_outside_the_modelled_subset_are_refused():
    with pytest.raises(E.Unsupported):
        evaluate({"A1": 1.5, "Z1": '=TEXT(A1,"# ?/?")'})


def _corpus_agreement(names):
    match = unsupported = 0
    bad = []
    for name in names:
        m = model_of((CORPUS / name).read_bytes(), must=False)
        if m is None:           # encrypted / unreadable corpus members have no formulas to compare
            continue
        ev = E.Evaluator(m)
        for nid, fc in enumerate(m.cells):
            try:
                cv = E.cached_value(fc, m.shared_strings)
            except E.Unsupported:
                continue
            if cv is None:
                continue
            try:
                v = ev.eval_cell(nid)
            except E.Unsupported:
                unsupported += 1
                continue
            if E.same(cv, v):
                match += 1
            else:
                bad.append((name, m.node_label[nid], fc.text, E.show(cv), E.show(v)))
    return match, unsupported, bad


def test_evaluator_reproduces_excel_cached_results_on_the_poi_formula_test_workbook():
    """Ground truth: values Excel computed and stored (Apache POI's FormulaEvalTestData_Copy.xlsx, 1295 formulas
    across ~200 functions and operators). Every evaluated cell must agree; refusals are allowed, wrong answers not."""
    match, unsupported, bad = _corpus_agreement(["FormulaEvalTestData_Copy.xlsx"])
    assert bad == []
    assert match >= 1200 and match + unsupported == 1295


def test_evaluator_reproduces_excel_cached_results_across_the_corpus():
    names = sorted(p.name for p in CORPUS.iterdir() if p.suffix in (".xlsx", ".xlsm"))
    match, unsupported, bad = _corpus_agreement(names)
    assert bad == []
    assert match >= 12_700


def test_stored_input_mode_reads_other_formulas_at_their_stored_values():
    data = W({"S": {"A1": 5, "B1": ("=A1*2", 99), "C1": ("=B1+1", 100)}})
    m = model_of(data)
    from eae.formulas import find_cell
    local = E.Evaluator(m, local=True)
    assert local.check(find_cell(m, "S", "C1")) == 100.0      # 99 + 1: consistent with what the file shows
    assert local.check(find_cell(m, "S", "B1")) == 10.0       # the stale cell itself
    assert E.Evaluator(m).eval_cell(find_cell(m, "S", "C1")) == 11.0


# ------------------------------------------------------------------------------------------------ E-REC-001
def test_stale_values_fail_at_the_root_cells_only_with_evidence(audit):
    o = audit(FIXTURES["stale_values"][1](), profile=NO_LO)
    r = rec(o)
    assert r.status.value == "FAIL"
    assert sorted(e.location["cell"] for e in r.evidence) == ["B2", "B3", "B4"]
    e = r.evidence[0]
    assert (e.observed, e.expected) == ("1000.0", "1200.0")
    assert "Inputs!B1=1200.0" in e.note and "=Inputs!$B$1*(1+Inputs!$B$2)^(A2-2022)" in e.note
    assert "read this value" in e.note


def test_consistent_workbook_passes_with_full_coverage(audit):
    data = W({"S": {"A1": 2, "A2": 3, "B1": ("=A1*A2", 6), "B2": ('=IF(B1>5,"big","small")', "big"),
                    "B3": ("=SUM(A1:B1)", 8)}})
    r = rec(audit(data, profile=NO_LO))
    assert r.status.value == "PASS" and "3 of 3" in r.message


def test_no_stored_values_is_not_applicable_not_pass(audit):
    r = rec(audit(W({"S": {"A1": 1, "B1": "=A1+1"}}), profile=NO_LO))
    assert r.status.value == "NOT_APPLICABLE"


def test_unverifiable_cells_make_the_result_inconclusive_and_are_named(audit):
    data = W({"S": {"A1": 0.05, "B1": ("=NPER(A1,-100,1000)", 14.2067), "C1": ("=A1*2", 0.1)}})
    r = rec(audit(data, profile=NO_LO))
    assert r.status.value == "INCONCLUSIVE"
    text = " ".join(f"{e.observed} {e.note}" for e in r.evidence)
    assert "NPER not implemented" in text and "B1" in text
    assert "second engine disabled" in r.message


def test_time_dependent_cells_are_excluded_and_said_so(audit):
    data = W({"S": {"A1": ("=TODAY()", 45000), "B1": ("=A1+1", 45001)}})
    r = rec(audit(data, profile=NO_LO))
    assert r.status.value == "PASS" and "1 excluded" in r.message


def test_manual_calculation_mode_is_named_in_the_evidence(audit):
    data = W({"S": {"A1": 3, "B1": ("=A1*2", 5)}}, calc_pr=' calcMode="manual"')
    r = rec(audit(data, profile=NO_LO))
    assert r.status.value == "FAIL" and "calculation mode is manual" in r.evidence[0].note


def test_precision_as_displayed_disables_the_comparison(audit):
    data = W({"S": {"A1": 3, "B1": ("=A1/7", 0.43)}}, calc_pr=' fullPrecision="0"')
    r = rec(audit(data, profile=NO_LO))
    assert r.status.value == "INCONCLUSIVE"


def test_circular_cells_are_not_judged(audit):
    data = W({"S": {"A1": ("=B1+1", 5), "B1": ("=A1+1", 7)}})
    r = rec(audit(data, profile=NO_LO))
    assert r.status.value == "INCONCLUSIVE"
    assert "circular" in " ".join(e.observed for e in r.evidence)


# ------------------------------------------------------------------------------------------------ second engine
def test_profile_rejects_unknown_second_engine():
    with pytest.raises(ProfileError):
        custom_profile(second_engine="excel")


def test_network_exposure_lists_reasons():
    m = model_of(W({"S": {"A1": '=WEBSERVICE("http://example.invalid")', "B1": "=[1]Sheet1!A1"}}))

    class _Opc:
        relationships = []
        parts = ["xl/externalLinks/externalLink1.xml"]
    reasons = LO.network_exposure(_Opc(), m)
    assert any("external links" in r for r in reasons)
    assert any("other workbooks" in r for r in reasons)


@needs_lo
def test_libreoffice_corroborates_a_stale_value_and_never_touches_the_original(audit, tmp_path):
    data = FIXTURES["stale_values"][1]()
    o = audit(data, profile="general")
    r = rec(o)
    assert r.status.value == "FAIL"
    assert all("LibreOffice full recalculation also gives" in e.note for e in r.evidence)
    assert "LibreOffice" in r.message and "network" in r.message
    assert (tmp_path / "model.xlsx").read_bytes() == data


@needs_lo
def test_libreoffice_alone_disagreeing_is_review_not_fail(audit):
    # NPER is not implemented by the built-in evaluator; the stored value is wrong (should be ~14.2067).
    data = W({"S": {"A1": 0.05, "B1": ("=NPER(A1,-100,1000)", 99), "C1": ("=A1*2", 0.1)}})
    r = rec(audit(data, profile="general"))
    assert r.status.value == "REVIEW_REQUIRED"
    assert r.evidence[0].location["cell"] == "B1" and "not Excel" in r.evidence[0].note


@needs_lo
def test_libreoffice_confirms_cells_the_builtin_evaluator_cannot(audit):
    data = W({"S": {"A1": 0.05, "B1": ("=NPER(A1,-100,1000)", 14.206699082890463), "C1": ("=A1*2", 0.1)}})
    r = rec(audit(data, profile="general"))
    assert r.status.value == "PASS" and "1 more confirmed by LibreOffice" in r.message


@needs_lo
def test_engines_disagreeing_downgrades_a_builtin_finding_to_inconclusive(audit, monkeypatch):
    """Guard against evaluator bugs: if the built-in evaluator differs from the stored value but LibreOffice
    reproduces it, the finding is not reported as a defect."""
    monkeypatch.setitem(E.FUNCS, "SQRT", lambda env, args: 42.0)        # simulate an evaluator bug
    data = W({"S": {"A1": 16, "B1": ("=SQRT(A1)", 4)}})
    r = rec(audit(data, profile="general"))
    assert r.status.value == "INCONCLUSIVE"
    assert "engines disagree" in r.message or "the two engines disagree" in r.message


@needs_lo
def test_report_stays_deterministic_with_the_second_engine(audit):
    from eae.report import build_report, dumps
    data = W({"S": {"A1": 0.05, "B1": ("=NPER(A1,-100,1000)", 14.206699082890463)}})
    a = dumps(build_report(audit(data, profile="general")))
    b = dumps(build_report(audit(data, profile="general")))
    assert a == b and "LibreOffice" in a


# ------------------------------------------------------------------------------------------------ v0.5.2
_DATA = {**{f"A{r}": r for r in range(1, 2001)}, **{f"B{r}": r * 2 for r in range(1, 2001)}}


def _eval_with_data(formula: str):
    m = model_of(W({"Data": _DATA, "S": {"A1": 5, "Z1": formula}}))
    from eae.formulas import find_cell
    return E.Evaluator(m).eval_cell(find_cell(m, "S", "Z1"))


@pytest.mark.parametrize("formula,expected", [
    # SUMPRODUCT evaluates its arguments as arrays in any formula (v0.5.1 applied implicit intersection: 0)
    ("=SUMPRODUCT((Data!A1:A10=5)*Data!B1:B10)", 10.0),
    ("=SUMPRODUCT((Data!A:A=5)*Data!B:B)", 10.0),
    ("=SUMPRODUCT(--(Data!A1:A10>7))", 3.0),
    ("=SUMPRODUCT((Data!A1:A10=A1)*1)", 1.0),
    # whole-column conditional aggregates: only the used area is read, blanks beyond it still count
    ("=SUMIF(Data!A:A,5,Data!B:B)", 10.0),
    ('=COUNTIF(Data!A:A,"")', 1048576.0 - 2000),
    ('=COUNTIF(Data!A1:A3000,"")', 1000.0),
    ('=COUNTIFS(Data!A:A,"<>5",Data!B:B,"<>")', 1999.0),
    ('=SUMIFS(Data!B:B,Data!A:A,">1998")', 3998.0 + 4000.0),
    ('=AVERAGEIF(Data!A:A,">1998",Data!B:B)', 3999.0),
])
def test_array_arguments_and_whole_column_aggregates(formula, expected):
    assert _eval_with_data(formula) == expected


def test_huge_array_operation_is_refused_not_built():
    with pytest.raises(E.Unsupported, match="array operation"):
        _eval_with_data("=SUMPRODUCT(--(Data!A:C>1))")


def test_range_cache_stays_within_its_memory_budget():
    m = model_of(W({"Data": _DATA, "S": {"A1": 1}}))
    ev = E.Evaluator(m)
    for c in range(1, 400):                         # 399 distinct whole-column ranges: 418M cells uncapped
        ev.range_values(E.Rng(0, 1, c, 1048576, c))
        assert ev.rv_cells <= ev.rv_limit <= E.RV_CACHE_CELLS
