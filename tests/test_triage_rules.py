"""v0.8.0: corrections found by auditing a real project-finance model and a gold-standard valuation model.

Each test builds a small TEST FILE workbook with the construct that produced a false or missing result, and checks
both sides: the legitimate construct is no longer reported, and the defect it resembles still is.
"""
import json

import pytest
from conftest import statuses
from test_finance import analyse_all, model_of, result, statements_of

from eae import evaluator as E
from eae import fixer
from eae.remediation import plan
from eae.testing.fixtures import formula_workbook as W

TITLE = {"Z1": "TEST FILE - synthetic"}


def _sheet(cells: dict) -> dict:
    return {**TITLE, **cells}


def _str(formula: str, text: str) -> tuple:
    """A formula cell whose result is stored as text (t="str"), the way some non-Excel writers store errors."""
    from eae.testing.fixtures import _xml_text
    return ("raw", f"<f>{_xml_text(formula)}</f><v>{_xml_text(text)}</v>", ' t="str"')


def _eval(data: bytes, cell: str):
    m = model_of(data)
    for nid, fc in enumerate(m.cells):
        if f"{E.F.n_to_col(fc.col)}{fc.row}" == cell:
            return E.Evaluator(m).eval_cell(nid)
    raise KeyError(cell)


# ------------------------------------------------------------------------------------------------ IRR
def test_irr_matches_the_documented_excel_example():
    """Microsoft's IRR example: -70000, 12000, 15000, 18000, 21000, 26000 gives 8.66 % (0.0866309480...)."""
    flows = {"A1": -70000, "A2": 12000, "A3": 15000, "A4": 18000, "A5": 21000, "A6": 26000}
    v = _eval(W({"S": _sheet({**flows, "B1": "=IRR(A1:A6)"})}), "B1")
    assert v == pytest.approx(0.0866309480365, abs=1e-12)
    v4 = _eval(W({"S": _sheet({**flows, "B1": "=IRR(A1:A5)"})}), "B1")        # documented: -2.1 % after four years
    assert round(v4, 3) == -0.021
    v2 = _eval(W({"S": _sheet({**flows, "B1": "=IRR(A1:A3,-0.1)"})}), "B1")   # documented: -44.4 % with a guess
    assert round(v2, 3) == -0.444


def test_irr_without_a_sign_change_is_num_and_bad_guess_is_not_guessed():
    assert _eval(W({"S": _sheet({"A1": 1, "A2": 2, "B1": "=IRR(A1:A2)"})}), "B1") == E.NUM
    with pytest.raises(E.Unsupported):          # never converges from this guess: not verified rather than #NUM!
        _eval(W({"S": _sheet({"A1": -1, "A2": 0, "A3": 0, "A4": 1e9, "B1": "=IRR(A1:A4,-0.99999)"})}), "B1")


def test_irr_results_are_now_verified_by_the_built_in_evaluator(audit):
    flows = {"A1": -70000, "A2": 12000, "A3": 15000, "A4": 18000, "A5": 21000, "A6": 26000}
    o = audit(W({"S": _sheet({**flows, "B1": ("=IRR(A1:A6)", 0.0866309480365316)})}), profile="general",
              only=["E-REC-001"])
    r = result(o, "E-REC-001")
    assert r.status.value == "PASS" and "1 of 1 stored results recalculated by the built-in evaluator" in r.message


# ------------------------------------------------------------------------------------------------ errors stored as text
def test_error_results_stored_as_text_are_read_as_errors(audit):
    """Some applications store a formula's error result as t="str"; the chain must compare as errors, not text."""
    data = W({"S": _sheet({"A1": _str("_xlfn.NOSUCH(1)", "#NAME?"), "A2": _str("A1+1", "#NAME?"),
                           "A3": _str('A1&"x"', "#NAME?")})})
    o = audit(data, profile="general", only=["E-REC-001", "D-ERR-001"])
    st = statuses(o)
    err = result(o, "D-ERR-001")
    assert st["D-ERR-001"] == "FAIL" and "'#NAME?': 3" in err.message
    assert any("stored as text" in str(e.observed) for e in err.evidence)
    rec = result(o, "E-REC-001")
    assert st["E-REC-001"] != "FAIL", rec.message        # A2 and A3 propagate #NAME? exactly as stored


def test_a_formula_returning_the_text_of_an_error_code_still_matches():
    from eae import formulas as FM
    fc = FM.FCell(0, 1, 1, '"#N/A"', "normal", cached="#N/A", cached_type="str")
    cv = E.cached_value(fc, None)
    assert cv == E.NA and E.same_stored(fc, cv, "#N/A") and not E.same(cv, "#N/A")


def test_non_excel_error_text_is_not_verified():
    from eae import formulas as FM
    fc = FM.FCell(0, 1, 1, "A2", "normal", cached="#ERROR!", cached_type="str")
    with pytest.raises(E.Unsupported):
        E.cached_value(fc, None)


# ------------------------------------------------------------------------------------------------ _xlws. prefix
def test_worksheet_function_without_xlfn_is_flagged_not_evaluated_and_fixed(tmp_path):
    cells = _sheet({"A1": 1, "A2": 2, "A3": 3, "B1": 1, "B2": 0, "B3": 1,
                    "C1": _str("SUM(_xlws.FILTER(A1:A3,B1:B3=1))", "#NAME?")})
    data = W({"S": cells})
    with pytest.raises(E.Unsupported, match="without the _xlfn. prefix"):
        _eval(data, "C1")
    src = tmp_path / "filter.xlsx"
    src.write_bytes(data)
    log = fixer.fix(str(src), str(tmp_path / "out"), "general")
    assert "add-xlfn-prefix" in log["classes_applied"]
    ch = [c for c in log["changes"] if c["class"] == "add-xlfn-prefix"]
    assert ch and ch[0]["after"] == "=SUM(_xlfn._xlws.FILTER(A1:A3,B1:B3=1))"
    # with the prefix the formula is evaluated (4.0), and the stored #NAME? is replaced
    stored = [c for c in log["changes"] if c["class"] == "store-results"]
    assert stored and stored[0]["after"] == "4.0"


# ------------------------------------------------------------------------------------------------ model checks
def _dscr(debt: float, dscr: float) -> bytes:
    return W({"S": _sheet({"A1": "Debt service", "B1": debt, "A2": "DSCR", "B2": dscr, "A3": "Minimum", "B3": 1.2,
                           "A4": "Minimum DSCR covenant status",
                           "B4": '=IF(B1=0,"N/A",IF(B2>=B3,"PASS","BREACH"))'})})


def test_model_declared_not_applicable_is_counted_not_unknown(audit):
    o = audit(_dscr(0, 0), profile="general", only=["F-CHK-001", "F-CTL-001"])
    chk = result(o, "F-CHK-001")
    assert chk.status.value == "NOT_APPLICABLE" and "'N/A'" in chk.reason
    assert statuses(o)["F-CTL-001"] != "FAIL"
    assert analyse_all(_dscr(0, 0))["S!B4"].verdict == "inactive"


def test_na_text_the_formula_cannot_return_stays_unknown():
    from eae.finance import controls as C
    chk = C.Check(0, "check", [], polarity="text", outcomes=("OK", "Error"))
    assert C.baseline_state(chk, "N/A") == "unknown"


def test_business_outcome_is_listed_for_confirmation_not_an_integrity_failure(audit):
    o = audit(_dscr(10, 1.0), profile="general", only=["F-CHK-001"])
    chk = result(o, "F-CHK-001")
    assert chk.status.value == "WARN" and "'BREACH' x1" in chk.message and "not integrity errors" in chk.message


def test_ok_text_or_the_difference_is_read_as_failing_when_not_ok(audit):
    """IF(diff < tol, "True", diff): a result other than "True" came from the difference branch."""
    cells = {"A1": "Total assets", "B1": 100, "A2": "Total liabilities and equity", "B2": 99,
             "A3": "Check", "B3": ('=IF(B1-B2<0.00001,"True",B1-B2)', 1.0)}
    o = audit(W({"S": _sheet(cells)}), profile="general", only=["F-CHK-001"])
    assert result(o, "F-CHK-001").status.value == "FAIL"
    cells["B2"], cells["B3"] = 100, ('=IF(B1-B2<0.00001,"True",B1-B2)', "True")
    o = audit(W({"S": _sheet(cells)}), profile="general", only=["F-CHK-001"])
    assert result(o, "F-CHK-001").status.value == "PASS"


def test_guarded_difference_is_zero_ok():
    from eae.finance import controls as C
    from eae.formula import tokenize  # noqa: F401  (parser used by _ast)
    node = E._ast("IF(ABS(B1)<0.000001,0,B2-B3)")
    assert C._polarity(node) == "zero-ok"
    assert C._polarity(E._ast('IF(B1>0,"OK",B2-B3)')) == "text"


def test_one_sided_test_is_effective_when_a_lowered_input_trips_it():
    """Minimum-balance test: closing cash = MIN(cash, minimum); raising cash never trips it, lowering it does."""
    cells = {"A1": "Cash before distribution", "B1": 3, "A2": "Minimum balance", "B2": 2,
             "A3": "Released", "B3": "=MAX(0,B1-B2)", "A4": "Closing cash", "B4": "=B1-B3",
             "A5": "Minimum balance test", "B5": "=B4-B2"}
    r = analyse_all(W({"S": _sheet(cells)}))["S!B5"]
    assert r.verdict == "effective"
    assert any(f.detected and f.injected < f.original for f in r.faults)


# ------------------------------------------------------------------------------------------------ patterns
def _blocks(break_cell: str | None = None) -> bytes:
    cells = {"E1": 10}
    for start in (1, 5, 9):
        cells[f"B{start}"] = "=$E$1"
        for r in range(start + 1, start + 4):
            cells[f"B{r}"] = f"=B{r - 1}*2"
    if break_cell:
        cells[break_cell] = f"={break_cell[0]}{int(break_cell[1:]) - 1}*3"
    return W({"S": _sheet(cells)})


def test_first_row_of_repeated_blocks_is_a_layout_not_a_break(audit):
    o = audit(_blocks(), profile="general", only=["D-PAT-001"])
    r = result(o, "D-PAT-001")
    assert r.status.value == "PASS" and "repeated 4-row blocks" in r.message


def test_a_real_break_inside_repeated_blocks_is_still_reported(audit):
    o = audit(_blocks("B7"), profile="general", only=["D-PAT-001"])
    r = result(o, "D-PAT-001")
    assert r.status.value == "WARN" and [e.location.get("cell") for e in r.evidence] == ["B7"]


def test_unit_constants_are_counted_and_typed_counters_are_one_pattern(audit):
    cells = {"A1": 5, "A2": 6, "A3": 7, "A4": 8,
             "B1": "=A1*8760", "B2": "=A2*8760", "B3": "=A3/365", "B4": "=A4/1000000",
             "C1": "=A1^3", "C2": "=A2^4", "C3": "=A3^5", "C4": "=A4^6",
             "D1": "=A1*1.17"}
    o = audit(W({"S": _sheet(cells)}), profile="general", only=["D-HC-001"])
    r = result(o, "D-HC-001")
    assert r.status.value == "WARN"
    assert "8760 in 2 formula cell(s)" in r.message and "365 in 1" in r.message
    cells_flagged = {e.location["cell"] for e in r.evidence}
    assert cells_flagged == {"C1", "D1"}               # C1:C4 is one pattern with 4 variants; B is not flagged
    c1 = next(e for e in r.evidence if e.location["cell"] == "C1")
    assert "4 hand-written variants" in c1.note


# ------------------------------------------------------------------------------------------------ statements
def test_opening_line_is_matched_to_the_closing_line_its_formulas_link_to():
    cells = {"A6": "Year", "C6": 2027, "D6": 2028, "E6": 2029,
             "A7": "Opening unrestricted cash", "C7": 3, "D7": ("=C15", 5), "E7": ("=D15", 7),
             "A8": "Cash inflow", "C8": 2, "D8": 2, "E8": 2,
             "A15": "Closing unrestricted project cash", "C15": ("=C7+C8", 5), "D15": ("=D7+D8", 7),
             "E15": ("=E7+E8", 9)}
    res = statements_of(W({"S": _sheet(cells)}))
    names = [k for k in res.tested if "Opening unrestricted cash" in k]
    assert names and "the line its formulas link to" in names[0] and res.tested[names[0]] == 2
    assert not res.findings and not res.not_identified


def test_typed_opening_balance_against_a_linked_closing_line_is_still_found():
    cells = {"A6": "Year", "C6": 2027, "D6": 2028, "E6": 2029,
             "A7": "Opening unrestricted cash", "C7": 3, "D7": ("=C15", 5), "E7": 6,     # E7 typed, wrong
             "A8": "Cash inflow", "C8": 2, "D8": 2, "E8": 2,
             "A15": "Closing unrestricted project cash", "C15": ("=C7+C8", 5), "D15": ("=D7+D8", 7),
             "E15": ("=E7+E8", 8)}
    res = statements_of(W({"S": _sheet(cells)}))
    assert len(res.findings) == 1 and res.findings[0].period == "2029"


def test_one_identity_off_by_the_same_amount_every_period_is_one_root_cause(audit):
    from eae.testing.finance_fixtures import three_statement
    o = audit(three_statement(defects=True), profile="general", only=["F-FIN-001"])
    r = result(o, "F-FIN-001")
    assert "distinct difference(s)" in r.message


# ------------------------------------------------------------------------------------------------ stored precision
def _rounded_model(digits: int, skew: float = 0.0) -> bytes:
    cells = {}
    for i in range(1, 61):
        b = i / 7 + 100
        c = b - 100
        bs = float(f"{b:.{digits}g}")
        cs = float(f"{c:.{digits}g}") * (1 + skew)
        cells[f"A{i}"] = i
        cells[f"B{i}"] = (f"=A{i}/7+100", bs if digits < 17 else b)
        cells[f"C{i}"] = (f"=B{i}-100", cs if digits < 17 else c * (1 + skew))
    return W({"S": _sheet(cells)})


def test_results_saved_with_ten_digits_are_compared_at_that_precision(audit):
    o = audit(_rounded_model(10), profile="general", only=["E-REC-001"])
    r = result(o, "E-REC-001")
    assert r.status.value == "PASS", r.message
    assert "significant digits this file stores" in r.message


def test_full_precision_files_keep_the_strict_comparison(audit):
    o = audit(_rounded_model(17, skew=3e-7), profile="general", only=["E-REC-001"])
    assert result(o, "E-REC-001").status.value == "FAIL"


# ------------------------------------------------------------------------------------------------ fix plan
def _report(results: list[dict]) -> dict:
    return {"results": results, "verdict": {"overall": "FAIL"}, "input": {"extension": ".xlsx"}}


def _r(rid, status, severity, evidence, message="", truncated=0):
    return {"rule_id": rid, "title": rid, "status": status, "severity": severity, "evidence": evidence,
            "message": message, "evidence_truncated": truncated}


def _cell(sheet, cell, observed, expected=None, note=""):
    return {"kind": "cell", "location": {"sheet": sheet, "cell": cell}, "observed": observed, "expected": expected,
            "note": note}


def test_plan_counts_root_causes_not_cells():
    zeros = [_cell("S", f"{c}94", "constant 0.0", "formula like x") for c in "NOPQR"]
    copies = [_cell("S", f"{c}20", "=C7-C9" + ("" if c == "C" else "  [shared formula anchored at C20, shifted]"),
                    "a check") for c in "CDEFG"]
    hc = [_cell("A", "C9", "=X-2027+1", note="literal(s) 2027; 17 cell(s) share this pattern"),
          _cell("B", "S2", "=Y-2027+1", note="literal(s) 2027; 2720 cell(s) share this pattern"),
          _cell("B", "I5", "=Z^3", note="literal(s) 3, 4, 5; 3 hand-written variants")]
    fin = [{"kind": "identity", "location": {"part": "(model)"}, "observed": "1", "expected": "2",
            "note": f"Total assets = Total liabilities and equity, {y}: left 1 vs right 2 (difference -1.0)"}
           for y in (2025, 2026, 2027)]
    fp = plan(_report([
        _r("D-PAT-002", "WARN", "MAJOR", zeros),
        _r("F-CTL-001", "FAIL", "MAJOR", copies),
        _r("D-HC-001", "WARN", "MINOR", hc, "3 pattern(s) of hard-coded numbers (3 distinct formula(s), 2740 cells)."),
        _r("F-FIN-001", "FAIL", "CRITICAL", fin, "30 identity failure(s) with 1 distinct difference(s). Tested: x.",
           truncated=27)]))
    by = {f["rule_id"]: f for f in fp["findings"]}
    assert (by["D-PAT-002"]["items"], by["D-PAT-002"]["cells"]) == (1, 5)
    assert (by["F-CTL-001"]["items"], by["F-CTL-001"]["cells"]) == (1, 5)
    assert (by["D-HC-001"]["items"], by["D-HC-001"]["cells"]) == (2, 2740)     # 2027 typed in two places: one input
    assert (by["F-FIN-001"]["items"], by["F-FIN-001"]["cells"]) == (1, 30)
    assert json.dumps(fp)                               # serialisable


def test_budget_plan_takes_part_of_a_finding_type_when_all_of_it_does_not_fit():
    hc = [_cell("S", f"C{i}", f"=A{i}*{1000 + i}.5", note=f"literal(s) {1000 + i}.5; 1 cell(s)") for i in range(15)]
    fp = plan(_report([_r("D-HC-001", "WARN", "MINOR", hc, "15 pattern(s) (15 distinct formula(s), 15 cells).")]))
    assert fp["human_minutes_estimate"] == 45 and fp["within_budget"] is False
    part = fp["budget_plan"]["partial"]["D-HC-001"]
    assert part == {"root_causes": 10, "of": 15, "minutes_estimate": 30}
    assert "10 of the 15 D-HC-001 root causes" in fp["statement"]


# ------------------------------------------------------------------------------------------------ v0.8.0 (2): budget criteria
def _peer(scale: int) -> dict:
    """A peer company's cash-flow statement (one entity per sheet)."""
    return _sheet({"A1": "Year", "C1": 2021, "D1": 2022, "E1": 2023,
                   "A2": "Cash at beginning of year", "C2": 100 * scale, "D2": ("=C4", 150 * scale),
                   "E2": ("=D4", 175 * scale),
                   "A3": "Net change in cash", "C3": 50 * scale, "D3": 25 * scale, "E3": 5 * scale,
                   "A4": "Cash at end of year", "C4": ("=C2+C3", 150 * scale), "D4": ("=D2+D3", 175 * scale),
                   "E4": ("=E2+E3", 180 * scale)})


def test_balance_sheet_cash_is_not_compared_with_another_entitys_cash_flow():
    model = _sheet({"A1": "Year", "C1": 2021, "D1": 2022, "E1": 2023, "A2": "Cash", "C2": ("=1+0.5", 1.5),
                    "D2": ("=C2+0.25", 1.75), "E2": ("=D2+0.05", 1.8)})
    res = statements_of(W({"Model": model, "PeerA": _peer(10 ** 6), "PeerB": _peer(1)}))
    assert "Balance-sheet cash = cash-flow closing cash" not in res.tested
    assert any("not paired across entities" in n for n in res.not_identified)
    # on its own sheet the pairing still runs and still finds a real difference
    own = _peer(1)
    own.update({"A6": "Cash", "C6": ("=C4", 150), "D6": ("=D4-5", 170), "E6": ("=E4", 180)})
    res2 = statements_of(W({"Own": own, "PeerB": _peer(1)}))
    assert res2.tested["Balance-sheet cash = cash-flow closing cash"] == 3
    assert [f.period for f in res2.findings if f.identity.startswith("Balance-sheet cash")] == ["2022"]


def test_retained_earnings_gap_without_a_dividends_line_is_untested_not_a_defect():
    cells = {"A1": "Year", "C1": 2021, "D1": 2022, "E1": 2023,
             "A2": "Net income", "C2": ("=5+5", 10), "D2": ("=C2", 10), "E2": ("=D2", 10),
             "A3": "Retained earnings", "C3": 100, "D3": ("=C3+D2-6", 104), "E3": ("=D3+E2", 114)}
    res = statements_of(W({"S": _sheet(cells)}))           # 2022: 6 paid out somewhere unnamed
    assert not res.findings and any("1 period(s)" in n and "no dividends line" in n for n in res.not_identified)
    cells.update({"A4": "Dividends", "C4": 0, "D4": ("=1+1", 2), "E4": ("=0+0", 0)})   # named, and still 4 short
    res2 = statements_of(W({"S": _sheet(cells)}))
    assert [f.period for f in res2.findings] == ["2022"]


def _err(formula: str, code: str) -> tuple:
    from eae.testing.fixtures import _xml_text
    return ("raw", f"<f>{_xml_text(formula)}</f><v>{code}</v>", ' t="e"')


def test_error_origins_are_separated_from_cells_that_inherit_them(audit):
    cells = {"A1": 1, "A2": 0, "B1": _err("$A$1/$A$2", "#DIV/0!"), "B2": _err("$A$1/$A$2", "#DIV/0!"),
             "C1": _err("B1*2", "#DIV/0!"), "C2": _err("B2*2", "#DIV/0!"), "D1": _err("SUM(C1:C2)", "#DIV/0!")}
    o = audit(W({"S": _sheet(cells)}), profile="general", only=["D-ERR-001"])
    r = result(o, "D-ERR-001")
    assert r.status.value == "FAIL"
    assert "Origins: 2 cell(s)" in r.message and "1 distinct formula(s)" in r.message
    origins = [e.location["cell"] for e in r.evidence if "(error origin)" in str(e.observed)]
    assert origins == ["B1", "B2"]
    fp = plan(_report([{**_r("D-ERR-001", "FAIL", "CRITICAL",
                             [{"kind": e.kind, "location": e.location, "observed": e.observed} for e in r.evidence],
                             r.message)}]))
    assert fp["findings"][0]["items"] == 1                    # one formula to fix, not five cells


def test_a_row_that_differs_from_the_rows_around_it_but_is_consistent_is_a_line_item(audit):
    cells = {}
    for c in "BCDE":
        p = chr(ord(c) - 1)
        cells[f"{c}1"] = f"={p}1*2"
        cells[f"{c}2"] = f"={p}1+{p}3"          # its own line, copied across
        cells[f"{c}3"] = f"={p}3*2"
    cells.update({"A1": 1, "A2": 1, "A3": 1})
    o = audit(W({"S": _sheet(cells)}), profile="general", only=["D-PAT-001"])
    r = result(o, "D-PAT-001")
    assert r.status.value == "PASS" and "separate line items" in r.message


def test_plan_charges_one_cause_once():
    fin = [{"kind": "identity", "location": {"part": "(model)"}, "observed": "1", "expected": "2",
            "note": "Total assets = Total liabilities and equity, 2025: left 1 vs right 2 (difference -1.0)"},
           _cell("BS", "M51", "1", note="left: 'Total assets' (formula)"),
           _cell("BS", "M77", "2", note="right: 'Total liabilities and equity' (formula)")]
    chk = [_cell("BS", f"{c}79", "1.0", "the check's OK state", note=f"=IF({c}77-{c}51<0.00001, \"True\", "
                 f"{c}77-{c}51); check 'Check': stored 1.0") for c in "MNO"] + \
          [_cell("Ops", "C28", "#NAME?", "the check's OK state", note="=C23*C6=C27; check 'Check': stored #NAME?"),
           _cell("Ops", "C40", "FALSE", "the check's OK state", note="=C38=C39; check 'Check': stored FALSE")]
    err = [_cell("Ops", "C9", "#NAME? (error origin)"), _cell("Ops", "D9", "#DIV/0! (error origin)")]
    fp = plan(_report([
        _r("F-FIN-001", "FAIL", "CRITICAL", fin, "1 identity failure(s) with 1 distinct difference(s). Tested: x."),
        _r("F-CHK-001", "FAIL", "MAJOR", chk, "5 of 9 check(s) currently report an error."),
        _r("D-FN-002", "FAIL", "MAJOR", [_cell("Ops", "C9", "FILTER(", "_xlfn._xlws.FILTER(")]),
        _r("D-ERR-001", "FAIL", "CRITICAL", err, "9 cell(s) store error values. Origins: 2 cell(s) produce an "
           "error from inputs that are not errors (2 distinct formula(s); by error {'#DIV/0!': 1, '#NAME?': 1}); "
           "every other error cell inherits one.")]))
    by = {f["rule_id"]: f for f in fp["findings"]}
    assert by["F-CHK-001"]["items"] == 1                       # only C40 is a cause of its own
    assert "1 under D-ERR-001" in by["F-CHK-001"]["estimate_note"]
    assert "3 under F-FIN-001" in by["F-CHK-001"]["estimate_note"]
    assert by["D-ERR-001"]["items"] == 1                       # the #NAME? origin is the missing prefix (D-FN-002)
    d = fp["drivers"]
    assert [x["minutes_estimate"] for x in d] == sorted((x["minutes_estimate"] for x in d), reverse=True)
    assert abs(sum(x["share"] for x in d) - 1) < 0.01


def test_diff_does_not_report_an_unreadable_result_that_was_not_touched(tmp_path):
    from eae import diff as D
    from eae.profiles import load_profile
    data = W({"S": _sheet({"A1": 1, "B1": _str("A1+1", "#ERROR!"), "C1": ("=A1*2", 2)})})
    a, b = tmp_path / "a.xlsx", tmp_path / "b.xlsx"
    a.write_bytes(data)
    b.write_bytes(data)
    assert "result-unreadable" not in D.compare(str(a), str(b), load_profile("general")).counts


def test_name_errors_left_after_the_prefix_fix_are_stale_results():
    err = [_cell("Ops", "C9", "#NAME? (error origin)"), _cell("Ops", "D9", "#DIV/0! (error origin)")]
    msg = ("9 cell(s) store error values. Origins: 2 cell(s) produce an error from inputs that are not errors "
           "(2 distinct formula(s); by error {'#DIV/0!': 1, '#NAME?': 1}); every other error cell inherits one.")
    base = [_r("D-ERR-001", "FAIL", "CRITICAL", err, msg), _r("E-REC-001", "FAIL", "MAJOR", [_cell("Ops", "C9", "x")])]
    ok = [{**_r(x, "PASS", "MAJOR", []), "evidence": []} for x in ("D-FN-001", "D-FN-002")]
    by = {f["rule_id"]: f for f in plan(_report(base + ok))["findings"]}
    assert by["D-ERR-001"]["items"] == 1
    by2 = {f["rule_id"]: f for f in plan(_report(base))["findings"]}      # functions not shown to be known
    assert by2["D-ERR-001"]["items"] == 2
