"""Stage 5: control effectiveness (F-CTL-001), the model's own checks (F-CHK-001), statement integrity (F-FIN-001)."""
import hashlib
import time

import pytest
from conftest import statuses

from eae.context import AuditContext
from eae.finance import controls as C
from eae.finance import statements as ST
from eae.finance.labels import Labels
from eae.finance.lineitems import LineItemModel, classify, roll_key, unit_factor
from eae.intake import Intake, sniff_container
from eae.orchestrator import PROVIDERS
from eae.profiles import load_profile
from eae.testing.finance_fixtures import three_statement
from eae.testing.fixtures import formula_workbook as W


def model_of(data: bytes):
    c, why = sniff_container(data)
    ctx = AuditContext(intake=Intake("t.xlsx", "t.xlsx", ".xlsx", len(data), hashlib.sha256(data).hexdigest(), data,
                                     c, why), profile=load_profile("general"), providers=PROVIDERS,
                       deadline=time.monotonic() + 120)
    f = ctx.fact("formulas")
    assert f.state == "ok", f.reason
    return f.value


def analyse_all(data: bytes) -> dict[str, C.CheckResult]:
    m = model_of(data)
    labels = Labels(m)
    out = {}
    for chk in C.find_checks(m, labels):
        fc = m.cells[chk.nid]
        out[f"{m.sheets[fc.sheet].name}!{C.F.n_to_col(fc.col)}{fc.row}"] = C.analyse(m, chk, time.monotonic() + 60)
    return out


def result(o, rid):
    return dict((m.id, r) for m, r in o.results)[rid]


def statements_of(data: bytes) -> ST.Result:
    m = model_of(data)
    return ST.check(LineItemModel(m, Labels(m)))


# ------------------------------------------------------------------------------------------------ control analysis
def _row(cells: dict) -> bytes:
    base = {"A1": "Item", "B1": 100, "A2": "Other", "B2": 40, "A3": "Third", "B3": 60}
    base.update(cells)
    return W({"S": base})


def test_self_comparison_is_equivalent():
    r = analyse_all(_row({"A5": "Check", "B5": '=IF(B1=B1,"OK","Error")'}))["S!B5"]
    assert r.verdict == "equivalent" and "itself" in r.detail


def test_check_on_a_total_and_its_own_components_is_tautological():
    """B4 = B2+B3; 'B4 - (B2+B3)' reads the same inputs on both sides, and no fault in them can move it."""
    r = analyse_all(_row({"A4": "Total", "B4": "=B2+B3", "A5": "Total check", "B5": "=B4-(B2+B3)"}))["S!B5"]
    assert r.verdict == "equivalent"
    assert r.faults and not any(f.detected for f in r.faults)
    assert {f.cell for f in r.faults} == {"S!B2", "S!B3"}         # inputs only, never the formula cell B4


def test_independent_comparison_is_effective_and_faults_go_into_inputs_only():
    r = analyse_all(_row({"A4": "Total", "B4": "=B2+B3", "A5": "Check", "B5": "=B1-B4"}))["S!B5"]
    assert r.verdict == "effective"
    assert any(f.detected for f in r.faults)
    assert all(f.cell in ("S!B1", "S!B2", "S!B3") for f in r.faults)


def test_same_inputs_but_different_computations_is_not_called_tautological():
    """Equal input sets alone prove nothing: B1*B2 and B1+B2 read the same cells but differ under faults."""
    r = analyse_all(_row({"A5": "Check", "B5": '=IF(B1*B2=B1+B2,"OK","Error")'}))["S!B5"]
    assert r.verdict == "effective"


def test_copy_of_the_same_cell_is_reported_as_copy():
    r = analyse_all(_row({"C1": "=B1", "D1": "=C1", "A5": "Check", "B5": '=IF(C1=D1,"OK","Error")'}))["S!B5"]
    assert r.verdict == "copy" and "S!B1" in r.detail


def test_tolerance_wider_than_the_amounts_is_ineffective():
    r = analyse_all(_row({"A4": "Total", "B4": "=B2+B3", "A5": "Check",
                          "B5": '=IF(ABS(B1-B4)<1000,"OK","Error")'}))["S!B5"]
    assert r.verdict == "ineffective" and r.tolerance_ratio == pytest.approx(10.0)


def test_check_that_currently_fails_is_effective():
    r = analyse_all(_row({"A5": "Check", "B5": '=IF(B1=B2,"OK","Error")'}))["S!B5"]
    assert r.verdict == "effective" and "currently reports an error" in r.detail


def test_fault_injection_never_touches_the_file(audit):
    data = three_statement(defects=True)
    before = hashlib.sha256(data).hexdigest()
    audit(data)
    assert hashlib.sha256(data).hexdigest() == before


# ------------------------------------------------------------------------------------------------ line items
@pytest.mark.parametrize("label,kind", [
    ("Total assets", "total_assets"), ("Total liabilities & shareholders' equity", "total_le"),
    ("Total equity", "total_equity"), ("Cash at end of year", "closing_cash"), ("Opening cash", "opening_cash"),
    ("Net increase (decrease) in cash", "net_change_cash"), ("Cash and cash equivalents", "cash"),
    ("Net income", "net_income"), ("Retained earnings", "retained_earnings"), ("Dividends paid", "dividends"),
    ("Revenue", None), ("Total assets check", None)])
def test_classify(label, kind):
    assert classify(label) == kind


@pytest.mark.parametrize("text,factor", [("Summary (USD 000)", 1e3), ("$m", 1e6), ("in millions", 1e6),
                                         ("£'000", 1e3), ("USD bn", 1e9), ("Income statement (USD)", 1.0),
                                         ("Line item", 1.0), ("Balance sheet", 1.0)])
def test_unit_factor(text, factor):
    assert unit_factor(text) == factor


def test_roll_key():
    assert roll_key("Opening accounts receivable") == ("open", "accounts receivable")
    assert roll_key("Closing balance of debt") == ("close", "debt")
    assert roll_key("Revenue") is None


def _bs(ta, tl, te, unit="") -> bytes:
    s = {"A1": unit or "Balance sheet", "A2": "Year", "B2": 2024, "C2": 2025, "D2": 2026,
         "A3": "Total assets", "A4": "Total liabilities", "A5": "Total equity"}
    for c, a, l_, e in zip("BCD", ta, tl, te):
        s[f"{c}3"], s[f"{c}4"], s[f"{c}5"] = a, l_, e
    return W({"BS": s})


def test_balanced_sheet_passes_and_each_period_is_counted():
    r = statements_of(_bs([10, 20, 30], [4, 5, 6], [6, 15, 24]))
    assert not r.findings and r.tested == {"Total assets = Total liabilities + Total equity": 3}


def test_unbalanced_period_is_reported_with_both_sides():
    r = statements_of(_bs([10, 20, 30], [4, 5, 6], [6, 15, 25]))
    (f,) = r.findings
    assert f.period == "2026" and f.lhs_value == 30 and f.rhs_value == 31
    assert [s.item.label for s in f.rhs] == ["Total liabilities", "Total equity"]


def test_sign_flip_hint():
    (f,) = statements_of(_bs([10, 20, -30], [4, 5, 6], [6, 15, 24])).findings
    assert "sign" in f.hint


def test_balance_sheet_without_liabilities_and_equity_totals_is_not_identified():
    data = W({"BS": {"A2": "Year", "B2": 2024, "C2": 2025, "D2": 2026, "A3": "Total assets", "B3": 1, "C3": 2,
                     "D3": 3}})
    r = statements_of(data)
    assert not r.tested and r.not_identified and "Total liabilities" in r.not_identified[0]


def test_retained_earnings_accepts_either_dividend_sign():
    for div in (5, -5):
        s = {"A2": "Year", "B2": 2024, "C2": 2025, "D2": 2026, "A3": "Net income", "C3": 20, "D3": 30,
             "A4": "Dividends", "C4": div, "D4": div, "A5": "Retained earnings", "B5": 100, "C5": 115, "D5": 140}
        r = statements_of(W({"S": s}))
        assert not r.findings and r.tested["Retained earnings = previous + net income - dividends"] == 2
    s["D5"] = 150
    (f,) = statements_of(W({"S": s})).findings
    assert f.period == "2026"


# ------------------------------------------------------------------------------------------------ end to end
def test_clean_three_statement_model(audit):
    o = audit(three_statement(defects=False))
    st = statuses(o)
    assert (st["F-CTL-001"], st["F-CHK-001"], st["F-FIN-001"]) == ("PASS", "PASS", "PASS")
    msg = result(o, "F-FIN-001").message
    for identity in ("Total assets = Total liabilities and equity (4 period(s))",
                     "Closing cash = Opening cash + Net change in cash (3 period(s))",
                     "Balance-sheet cash = cash-flow closing cash (8 period(s))",     # incl. the summary in USD 000
                     "Retained earnings = previous + net income - dividends (3 period(s))"):
        assert identity in msg


def test_planted_control_defects_each_get_the_right_verdict():
    got = analyse_all(three_statement(defects=True))
    verdicts = {k: r.verdict for k, r in got.items()}
    for c in "BCDE":
        assert verdicts[f"Checks!{c}3"] == "effective"
        assert verdicts[f"Checks!{c}4"] == "equivalent"
        assert verdicts[f"Checks!{c}5"] == "copy"
        assert verdicts[f"Checks!{c}6"] == "ineffective"
    assert "currently reports an error" in got["Checks!E3"].detail
    assert any(f.detected for f in got["Checks!B3"].faults)


def test_planted_defects_end_to_end(audit):
    o = audit(three_statement(defects=True))
    ctl = result(o, "F-CTL-001")
    assert ctl.status.value == "FAIL"
    cells = {e.location["cell"] for e in ctl.evidence}
    assert {f"{c}{r}" for c in "BCDE" for r in (4, 5, 6, 7)} == cells          # balance check row 3 is not blamed
    assert sum("typed text 'OK'" in str(e.observed) for e in ctl.evidence) == 4

    chk = result(o, "F-CHK-001")
    assert chk.status.value == "FAIL" and [e.location["cell"] for e in chk.evidence] == ["E3"]

    fin = result(o, "F-FIN-001")
    assert fin.status.value == "FAIL"
    heads = [e.note for e in fin.evidence if e.kind == "identity"]
    assert len(heads) == 3
    assert any(h.startswith("Total assets = Total liabilities and equity, 2027") and "difference -50" in h
               for h in heads)
    assert any(h.startswith("Opening accounts receivable = previous period's closing accounts receivable, 2026")
               for h in heads)
    assert any(h.startswith("Balance-sheet cash = cash-flow closing cash, 2026") and "unit mismatch" in h
               for h in heads)
    sides = {(e.location["sheet"], e.location["cell"]) for e in fin.evidence if e.kind == "cell"}
    assert {("BS", "E5"), ("BS", "E11"), ("Schedules", "D3"), ("Schedules", "C5"), ("Summary", "D3"),
            ("CF", "D9")} == sides


def test_no_period_layout_is_not_applicable(audit):
    o = audit(W({"S": {"A1": "x", "B1": 1, "B2": "=B1*2"}}))
    st = statuses(o)
    assert st["F-FIN-001"] == "NOT_APPLICABLE" and st["F-CTL-001"] == "NOT_APPLICABLE"


def test_partly_identified_statements_are_inconclusive_not_pass(audit):
    o = audit(W({"BS": {"A2": "Year", "B2": 2024, "C2": 2025, "D2": 2026, "A3": "Total assets", "B3": 1, "C3": 2,
                        "D3": 3}}))
    r = result(o, "F-FIN-001")
    assert r.status.value == "INCONCLUSIVE" and r.evidence


def test_string_compared_as_data_is_not_a_status_check():
    """From the real corpus (POI test sheet): ="TRUE"<>B16 compares a string with a cell; it is not a check."""
    got = analyse_all(W({"S": {"A1": "Formula", "B1": True, "C1": '="TRUE"<>B1',
                               "D1": '=IF(B1,"OK","Error")'}}))
    assert "S!C1" not in got
    assert "S!D1" not in got or got["S!D1"].verdict != "equivalent"


def test_period_rows_without_statement_lines_are_not_applicable_and_say_why(audit):
    o = audit(W({"S": {"A2": "Year", "B2": 2024, "C2": 2025, "D2": 2026, "A3": "Units sold", "B3": 1, "C3": 2,
                       "D3": 3}}))
    r = result(o, "F-FIN-001")
    assert r.status.value == "NOT_APPLICABLE" and "not tested" in r.message


def test_large_identity_is_proved_by_algebra(monkeypatch):
    """Closing = opening + additions - disposals, then 'opening + additions - disposals - closing' is zero for any
    input: proved by writing the formulas out, without fault injection, when the inputs are large."""
    monkeypatch.setattr(C, "LARGE_INPUTS", 0)
    r = analyse_all(_row({"A4": "Closing", "B4": "=B1+B2-B3", "A5": "Roll-forward check",
                          "B5": "=B1+B2-B3-B4"}))["S!B5"]
    assert r.verdict == "equivalent" and "algebraically identical" in r.detail and not r.faults


def test_independent_sides_are_not_called_identical(monkeypatch):
    monkeypatch.setattr(C, "LARGE_INPUTS", 0)
    r = analyse_all(_row({"A4": "Total", "B4": "=B2+B3", "A5": "Check", "B5": "=B1-B4"}))["S!B5"]
    assert r.verdict == "effective"


def test_faults_reach_the_rows_a_criteria_count_reads():
    """A register sorted by year: faults spread across it, so a count of one year's rows is shown able to fail
    instead of every fault landing in another year and the check looking ineffective."""
    cells = {f"A{r}": (2023 if r <= 30 else 2024) for r in range(1, 61)}
    cells.update({"C1": ("=COUNTIF(A1:A60,2024)", 30), "B62": "Register count check",
                  "C62": ('=IF(C1=30,"PASS","REVIEW")', "PASS")})
    r = analyse_all(W({"S": cells}))["S!C62"]
    assert r.verdict == "effective", r.detail


def test_a_status_on_an_identity_is_proved_by_algebra(monkeypatch):
    monkeypatch.setattr(C, "LARGE_INPUTS", 0)
    r = analyse_all(_row({"A4": "Closing", "B4": "=B1+B2-B3", "A5": "Roll-forward difference",
                          "B5": "=B1+B2-B3-B4", "A6": "Roll-forward check",
                          "B6": '=IF(ABS(B5)<0.000001,"PASS","REVIEW")'}))["S!B6"]
    assert r.verdict == "equivalent" and "algebraically identical" in r.detail
