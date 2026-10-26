"""Stage 3: formula parser, dependency graph and the formula rules (known positives and negative controls)."""
import json
import time
from pathlib import Path

import pytest
from conftest import custom_profile, statuses
from hypothesis import given, settings
from hypothesis import strategies as st

from eae import formula as F
from eae.formulas import analyse_text
from eae.testing.fixtures import formula_workbook as W

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "fixtures" / "real" / "apache-poi"


def result(o, rid):
    return dict((m.id, r) for m, r in o.results)[rid]


def cells_in(r):
    return {e.location.get("cell") for e in r.evidence}


# ------------------------------------------------------------------------------------------------ parser
@pytest.mark.parametrize("text,refs,funcs", [
    ("SUM(A1:B5)*C1", ["A1:B5", "C1"], ["SUM"]),
    ("Sheet1!A1+'My Sheet'!$B$3", ["Sheet1!A1", "'My Sheet'!$B$3"], []),
    ("SUM(Sheet1:Sheet3!A1)", ["Sheet1:Sheet3!A1"], ["SUM"]),
    ("[1]Sheet1!A1", ["[1]Sheet1!A1"], []),
    ("SUM(A:A,1:3)", ["A:A", "1:3"], ["SUM"]),
    ("_xlfn.XLOOKUP(A1,B:B,C:C)", ["A1", "B:B", "C:C"], ["_xlfn.XLOOKUP"]),
    ("LOG10(TAX1)", ["TAX1"], ["LOG10"]),                  # TAX1 is a cell, LOG10( a function
    ("IF(A1,,1)", ["A1"], ["IF"]),
    ("A1:B5 B2:C3", ["A1:B5", "B2:C3"], []),             # intersection
    ("(A1,B1)", ["A1", "B1"], []),                        # union inside parentheses
    ("SUM(Sheet1!#REF!)", ["Sheet1!#REF!"], ["SUM"]),
    ("[1]!LUCANET(\"x\")", [], ["[1]!LUCANET"]),
])
def test_tokenizer_extracts_references_and_functions(text, refs, funcs):
    toks = F.tokenize(text)
    assert [t.text for t in toks if t.kind == "ref"] == refs
    assert [t.text for t in toks if t.kind == "func"] == funcs
    F.parse(text)


@pytest.mark.parametrize("bad", ["SUM(A1", "1+", ")", '"abc', "A1 B1 +", "{A1}", "#BOGUS!"])
def test_malformed_formulas_raise_syntax_error_with_offset(bad):
    with pytest.raises(F.FormulaSyntaxError) as exc:
        F.parse(bad)
    assert exc.value.offset is not None


def test_excel_operator_precedence_unary_minus_binds_tighter_than_power():
    n = F.parse("-2^2")
    assert n.kind == "binop" and n.value == "^" and n.args[0].kind == "unop"


def test_r1c1_signature_equal_for_copied_formulas_and_absolute_refs_kept():
    assert F.r1c1_signature("A1*$C$1", 1, 2) == F.r1c1_signature("A7*$C$1", 7, 2)
    assert F.r1c1_signature("A1*$C$1", 1, 2) != F.r1c1_signature("A8*$C$1", 7, 2)


def test_shift_area_moves_relative_parts_only_and_detects_grid_exit():
    a = F.tokenize("$A1:B$2")[0].ref.area
    s = F.shift_area(a, 3, 1)
    assert s.a1() == "$A4:C$2"
    assert F.shift_area(F.tokenize("A1")[0].ref.area, -1, 0) is None


@settings(max_examples=3000, deadline=None)
@given(st.text(alphabet='ABCXYZ019$:!.,;()[]{}"\'#@%^&*+-/<>= _|\\\n', max_size=60))
def test_analyser_never_crashes_on_arbitrary_text(text):
    p = analyse_text(text)
    assert p.ok or p.error
    analyse_text(text, allow_union=True)


def _corpus_formulas():
    from eae.context import AuditContext
    from eae.intake import read_input
    from eae.orchestrator import PROVIDERS
    from eae.profiles import load_profile
    texts = set()
    prof = load_profile("package")
    for f in sorted(CORPUS.glob("*.xls*")):
        ctx = AuditContext(intake=read_input(str(f), 1 << 28), profile=prof, providers=PROVIDERS,
                           deadline=time.monotonic() + 300)
        fa = ctx.fact("formulas")
        if fa.state == "ok":
            texts |= set(fa.value.parsed)
    return sorted(texts)


def test_reference_extraction_agrees_with_openpyxl_tokenizer_on_every_corpus_formula():
    """Independent oracle: openpyxl's tokenizer must find exactly the same ranges and functions."""
    pytest.importorskip("openpyxl")
    from openpyxl.formula.tokenizer import Token, Tokenizer
    texts = _corpus_formulas()
    assert len(texts) > 5000
    mismatches = []
    for t in texts:
        ot = Tokenizer("=" + t)
        theirs = sorted(x.value.replace(" ", "") for x in ot.items if x.type == Token.OPERAND and
                        x.subtype == Token.RANGE)
        theirs_f = sorted(x.value.rstrip("(").upper() for x in ot.items if x.type == Token.FUNC and
                          x.subtype == Token.OPEN)
        toks = F.tokenize(t)
        mine = sorted(x.text.replace(" ", "") for x in toks if x.kind in ("ref", "name", "struct", "dde"))
        mine_f = sorted(x.text.upper() for x in toks if x.kind == "func")
        if (mine, mine_f) != (theirs, theirs_f):
            mismatches.append(t)
    assert not mismatches, mismatches[:10]


def test_every_corpus_formula_parses():
    bad = [t for t in _corpus_formulas() if not analyse_text(t).ok]
    assert not bad, bad[:10]


# ------------------------------------------------------------------------------------------------ cycles
def test_two_cell_cycle_fails_with_reproducible_path(audit):
    o = audit(W({"Calc": {"A1": "=B1+1", "B1": "=A1*C1", "C1": 2}}))
    r = result(o, "D-CYC-001")
    assert r.status.value == "FAIL"
    assert cells_in(r) == {"A1", "B1"}
    assert any("Calc!A1 -> Calc!B1 -> Calc!A1" in e.note or "Calc!B1 -> Calc!A1 -> Calc!B1" in e.note
               for e in r.evidence)


def test_total_that_includes_itself_is_a_cycle(audit):
    o = audit(W({"S": {"A1": 1, "A2": 2, "A3": "=SUM(A1:A3)"}}))
    r = result(o, "D-CYC-001")
    assert r.status.value == "FAIL" and cells_in(r) == {"A3"}


def test_self_reference_and_cross_sheet_and_name_cycles_fail(audit):
    assert statuses(audit(W({"S": {"A1": "=A1+1"}})))["D-CYC-001"] == "FAIL"
    assert statuses(audit(W({"S": {"A1": "=T!A1"}, "T": {"A1": "=S!A1"}})))["D-CYC-001"] == "FAIL"
    o = audit(W({"S": {"A1": "=Loop*2"}}, names=(("Loop", "S!$A$1"),)))
    assert statuses(o)["D-CYC-001"] == "FAIL"


def test_cycle_through_expanded_shared_formula(audit):
    # B1:B3 share "B2" (each cell points one row down); B4 points back to B1.
    cells = {"B1": ("raw", '<f t="shared" ref="B1:B3" si="0">B2</f>'), "B2": ("raw", '<f t="shared" si="0"/>'),
             "B3": ("raw", '<f t="shared" si="0"/>'), "B4": "=B1"}
    r = result(audit(W({"S": cells})), "D-CYC-001")
    assert r.status.value == "FAIL" and cells_in(r) == {"B1", "B2", "B3", "B4"}


def test_iterative_calculation_turns_cycle_into_review(audit):
    o = audit(W({"S": {"A1": "=B1", "B1": "=A1"}}, calc_pr=' iterate="1" iterateCount="100"'))
    assert statuses(o)["D-CYC-001"] == "REVIEW_REQUIRED"


def test_loop_only_through_address_function_is_review_not_fail(audit):
    assert statuses(audit(W({"S": {"A1": "=ROW(A1)"}})))["D-CYC-001"] == "REVIEW_REQUIRED"


def test_static_offset_and_literal_indirect_are_resolved(audit):
    # OFFSET(A1,1,0) is A2, and A2 feeds A1: a real cycle the engine must see.
    assert statuses(audit(W({"S": {"A1": "=OFFSET(A1,1,0)", "A2": "=A1"}})))["D-CYC-001"] == "FAIL"
    assert statuses(audit(W({"S": {"A1": '=INDIRECT("A2")', "A2": "=A1"}})))["D-CYC-001"] == "FAIL"
    # OFFSET's base is an address, not a value: a loop only through it is never a FAIL, it goes to review.
    assert statuses(audit(W({"S": {"A1": "=OFFSET(A1,1,0)", "A2": 5}})))["D-CYC-001"] == "REVIEW_REQUIRED"
    assert statuses(audit(W({"S": {"A1": "=OFFSET(B1,1,0)", "A2": 5}})))["D-CYC-001"] == "PASS"


def test_computed_reference_with_dependents_is_inconclusive_not_pass(audit):
    o = audit(W({"S": {"A1": 1, "B1": '=INDIRECT("A"&C1)', "C1": 1, "D1": "=B1*2"}}))
    r = result(o, "D-CYC-001")
    assert r.status.value == "INCONCLUSIVE" and cells_in(r) == {"B1"}


def test_computed_reference_without_dependents_cannot_hide_a_cycle(audit):
    o = audit(W({"S": {"A1": 1, "B1": '=INDIRECT("A"&C1)', "C1": 1}}))
    r = result(o, "D-CYC-001")
    assert r.status.value == "PASS" and "cannot close a loop" in r.message


def test_unparsable_formula_with_dependents_blocks_a_clean_cycle_result(audit):
    o = audit(W({"S": {"A1": "=SUM(B1", "B1": "=A1"}}))
    st_ = statuses(o)
    assert st_["D-FRM-001"] == "INCONCLUSIVE" and st_["D-CYC-001"] == "INCONCLUSIVE"


def test_graph_edge_limit_makes_cycle_check_inconclusive(audit):
    prof = custom_profile(limits={"max_graph_edges": 1})
    o = audit(W({"S": {"A1": 1, "A2": "=A1", "A3": "=A2", "A4": "=SUM(A2:A3)"}}), profile=prof)
    assert statuses(o)["D-CYC-001"] == "INCONCLUSIVE"


def test_negative_controls_long_chain_and_column_totals_have_no_cycle(audit):
    cells = {"A1": 1}
    for r in range(2, 1001):
        cells[f"A{r}"] = f"=A{r - 1}+B{r}"
        cells[f"B{r}"] = r
    cells["C1"] = "=SUM(A:A)"
    cells["C2"] = "=SUM(A1:A1000)"
    o = audit(W({"S": cells}))
    st_ = statuses(o)
    assert st_["D-CYC-001"] == "PASS" and st_["D-FRM-001"] == "PASS" and st_["D-REF-001"] == "PASS"


# ------------------------------------------------------------------------------------------------ references
@pytest.mark.parametrize("formula", ["=SUM(#REF!)", "=Missing!A1", "=UndefinedName*2", "=T[NoSuchColumn]",
                                     "=NoTable[Amount]"])
def test_broken_references_fail(audit, formula):
    o = audit(W({"S": {"A1": 1, "A2": 2, "B1": formula}}, tables=(("S", "T", "A1:A2", ["Amount"]),)))
    r = result(o, "D-REF-001")
    assert r.status.value == "FAIL" and "B1" in cells_in(r)


def test_valid_names_tables_and_lambda_parameters_resolve(audit):
    o = audit(W({"S": {"A1": "Amount", "A2": 2, "A3": 3,
                       "B1": "=SUM(T[Amount])", "B2": "=SUM(T)", "B3": "=Rate*A2",
                       "B4": "=_xlfn.LET(_xlpm.x,A2,_xlpm.x*A3)", "B5": "=SUM(T[[#All],[Amount]])",
                       "B6": "=S!LocalRate+A3"}},
                names=(("Rate", "S!$A$2"), ("LocalRate", "S!$A$3", "0")),
                tables=(("S", "T", "A1:A3", ["Amount"]),)))
    assert statuses(o)["D-REF-001"] == "PASS"


def test_broken_name_is_fail_when_used_and_warn_when_unused(audit):
    used = audit(W({"S": {"A1": "=Gone+1"}}, names=(("Gone", "S!#REF!"),)))
    assert statuses(used)["D-REF-001"] == "FAIL" and statuses(used)["C-NAME-001"] == "PASS"
    unused = audit(W({"S": {"A1": 1}}, names=(("Gone", "S!#REF!"),)))
    assert statuses(unused)["D-REF-001"] == "PASS"                  # one home since v0.9.0: C-NAME-001
    r = result(unused, "C-NAME-001")
    assert r.status.value == "WARN" and r.evidence[0].note.endswith("no formula or name uses it: delete it")


# ------------------------------------------------------------------------------------------------ functions
def test_unknown_and_addin_functions_need_review_but_known_and_lambda_names_pass(audit):
    assert statuses(audit(W({"S": {"A1": "=FROBNICATE(1)"}})))["D-FN-001"] == "REVIEW_REQUIRED"
    assert statuses(audit(W({"S": {"A1": "=_xll.PRICER(1)"}})))["D-FN-001"] == "REVIEW_REQUIRED"
    ok = audit(W({"S": {"A1": "=MyFn(2)", "A2": "=_xlfn.XLOOKUP(1,B1:B2,C1:C2)", "A3": "=SUMPRODUCT(B1:B2)"}},
                 names=(("MyFn", "_xlfn.LAMBDA(_xlpm.x,_xlpm.x*2)"),)))
    assert statuses(ok)["D-FN-001"] == "PASS"


def test_newer_function_without_xlfn_prefix_fails_and_with_prefix_passes(audit):
    r = result(audit(W({"S": {"A1": "=XLOOKUP(1,B1:B2,C1:C2)"}})), "D-FN-002")
    assert r.status.value == "FAIL" and "_xlfn.XLOOKUP(" in r.evidence[0].expected
    assert statuses(audit(W({"S": {"A1": "=_xlfn.XLOOKUP(1,B1:B2,C1:C2)", "A2": "=SUM(B1:B2)"}})))[
        "D-FN-002"] == "PASS"


def test_volatile_functions_warn(audit):
    assert statuses(audit(W({"S": {"A1": "=TODAY()"}})))["D-VOL-001"] == "WARN"
    assert statuses(audit(W({"S": {"A1": "=SUM(B1:B2)"}})))["D-VOL-001"] == "PASS"


@pytest.mark.parametrize("formula,expected", [
    ("=cmd|'/C calc'!A0", "FAIL"),
    ("=CALL(\"kernel32\",\"x\",\"J\")", "FAIL"),
    ('=_xlfn.WEBSERVICE("https://example.com")', "REVIEW_REQUIRED"),
    ('=HYPERLINK("file:///C:/secret.txt","x")', "REVIEW_REQUIRED"),
    ('=HYPERLINK("https://example.com","x")', "PASS"),
    ('=HYPERLINK("#S!A1","x")', "PASS"),
])
def test_formula_security(audit, formula, expected):
    assert statuses(audit(W({"S": {"A1": formula}})))["I-FRM-001"] == expected


# ------------------------------------------------------------------------------------------------ patterns
def _column(b3: str, total: str | None = None) -> dict:
    cells = {}
    for r in range(1, 6):
        cells[f"A{r}"], cells[f"C{r}"] = r, r * 10
        cells[f"B{r}"] = f"=A{r}+C{r}"
    cells["B3"] = b3
    if total:
        cells["B6"] = total
    return cells


def test_pattern_break_with_shifted_reference_warns(audit):
    r = result(audit(W({"S": _column("=A3+C4")})), "D-PAT-001")
    assert r.status.value == "WARN" and cells_in(r) == {"B3"}
    assert "same structure, different references" in r.evidence[0].note


def test_consistent_column_and_total_rows_are_not_pattern_breaks(audit):
    assert statuses(audit(W({"S": _column("=A3+C3")})))["D-PAT-001"] == "PASS"
    cells = _column("=A3+C3")
    cells.update({"B6": "=SUM(B1:B5)", "B7": "=A7+C7", "A7": 1, "C7": 1})
    del cells["B4"]
    cells["B4"] = "=A4+C4"
    # B6 is a total between B5 and B7 (both =A+C): recognised as a total, not a break.
    assert statuses(audit(W({"S": cells})))["D-PAT-001"] == "PASS"


def test_typed_number_inside_formula_run_warns(audit):
    r = result(audit(W({"S": _column(55)})), "D-PAT-002")
    assert r.status.value == "WARN" and cells_in(r) == {"B3"}


def test_hard_coded_numbers_warn_but_exempt_patterns_pass(audit):
    r = result(audit(W({"S": {"A1": 1, "B1": "=A1*1.17", "B2": "=A1*1.17"}})), "D-HC-001")
    assert r.status.value == "WARN" and "1.17" in r.evidence[0].note
    r = result(audit(W({"S": {"A1": "=5"}})), "D-HC-001")
    assert r.status.value == "WARN" and "only a typed value" in r.evidence[0].note
    ok = audit(W({"S": {"A1": 1, "B1": "=ROUND(A1,2)", "B2": "=A1*100", "B3": "=A1^2", "B4": "=A1-1",
                       "B5": "=IF(A1>0,A1,0)"}}))
    assert statuses(ok)["D-HC-001"] == "PASS"


# ------------------------------------------------------------------------------------------------ roles
def test_sheet_roles_discovery_and_declared_override(audit):
    wb = W({"Inputs": {"A1": 100, "A2": 0.05}, "Calc": {"A1": "=Inputs!A1*(1+Inputs!A2)", "A2": "=A1"},
            "Summary": {"A1": "=Calc!A1", "A2": "=Calc!A2"}, "Notes": {"A1": "Read me"}})
    o = audit(wb)
    r = result(o, "C-ROLE-001")
    roles = {e.location["sheet"]: e.observed for e in r.evidence}
    assert roles["Inputs"] == "role=input confidence=HIGH"
    assert roles["Calc"] == "role=calculation confidence=HIGH"
    assert roles["Summary"] == "role=output confidence=HIGH"
    assert roles["Notes"] == "role=documentation confidence=HIGH"
    o2 = audit(wb, profile=custom_profile(sheet_roles={"Notes": "input"}))
    roles2 = {e.location["sheet"]: e.observed for e in result(o2, "C-ROLE-001").evidence}
    assert roles2["Notes"] == "role=input confidence=DECLARED"


def test_profile_rejects_unknown_sheet_role():
    from eae.profiles import ProfileError
    with pytest.raises(ProfileError):
        custom_profile(sheet_roles={"Notes": "decorative"})


# ------------------------------------------------------------------------------------------------ no formulas
def test_rules_are_not_applicable_without_formulas(audit):
    st_ = statuses(audit(W({"S": {"A1": 1}})))
    for rid in ("D-CYC-001", "D-REF-001", "D-FRM-001", "D-FN-001", "D-PAT-001", "D-HC-001", "I-FRM-001"):
        assert st_[rid] == "NOT_APPLICABLE", rid


# ------------------------------------------------------------------------------------------------ SARIF + trace
def test_sarif_output_validates_against_the_official_schema(tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    from eae.cli import main
    f = tmp_path / "cyc.xlsx"
    f.write_bytes(W({"S": {"A1": "=B1", "B1": "=A1"}}))
    out = tmp_path / "out"
    assert main(["audit", str(f), "--profile", "package", "--output", str(out), "--quiet", "--no-isolation"]) == 1
    d = next(out.iterdir())
    sarif = json.loads((d / "report.sarif").read_text())
    report = json.loads((d / "report.json").read_text())
    schema = json.loads((ROOT / "tests/vendor/sarif-schema-2.1.0.json").read_text())
    jsonschema.Draft4Validator(schema).validate(sarif)
    run = sarif["runs"][0]
    assert len(run["results"]) == len(report["results"])
    cyc = next(x for x in run["results"] if x["ruleId"] == "D-CYC-001")
    assert cyc["kind"] == "fail" and cyc["level"] == "error"
    assert {"fullyQualifiedName": "S!A1", "kind": "element"} in cyc["locations"][0]["logicalLocations"]
    not_tested = {x["rule_id"] for x in report["coverage"]["not_tested"]}
    notified = {n["descriptor"]["id"] for n in run["invocations"][0]["toolExecutionNotifications"]}
    assert not_tested <= notified
    assert all(x["level"] == "none" for x in run["results"] if x["kind"] != "fail")
    assert run["properties"]["verdict"] == report["verdict"]["overall"]


def test_trace_command_shows_cycle_path_and_unresolved_names(tmp_path, capsys):
    from eae.cli import main
    f = tmp_path / "t.xlsx"
    f.write_bytes(W({"S": {"A1": "=B1+Nope", "B1": "=A1"}}))
    assert main(["trace", str(f), "S!A1"]) == 0
    out = capsys.readouterr().out
    assert "CIRCULAR       : S!A1 -> S!B1 -> S!A1" in out
    assert "UNRESOLVED     : undefined-name: Nope" in out
