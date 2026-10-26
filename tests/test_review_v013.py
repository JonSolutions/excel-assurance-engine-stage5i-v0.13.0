"""v0.13.0: the finding types a reviewer reported on the copy `eae fix` wrote of the Walmart DCF (348 minutes), and
the fixer defaults that copy taught.

Each test builds a small TEST FILE workbook with the construct the reviewer named and checks it is found with the
exact cells, then the near-miss that must not be found.
"""
from test_finance import result

from eae import fixer
from eae.categories import CATEGORIES
from eae.profiles import with_category
from eae.remediation import FIXES
from eae.testing.fixtures import formula_workbook as W

T = {"Z1": "TEST FILE - synthetic"}


def _run(audit, data, rules, category=None):
    return audit(data, profile=with_category("general", category) if category else "general", only=list(rules))


def _cells(r):
    return [e.location.get("cell") for e in r.evidence]


# ------------------------------------------------------------------------------------------------ F-CTL-002
def _controls(label_only: bool) -> bytes:
    ledger = {**T, "A3": "Revenue", "B3": 100, "A4": "Segment A", "B4": 60, "A5": "Segment B", "B5": 40}
    ctl = {**T, "A5": "Check ID", "B5": "Test", "C5": "Difference", "D5": "Result", "A6": "Checks by area"}
    rows = range(7, 13)
    for r in rows:
        ctl[f"A{r}"] = f"H{r:02d}"
        ctl[f"B{r}"] = f"Revenue = segments, test {r}"
        if label_only and r in (9, 10):
            if r == 10:
                ctl[f"D{r}"] = "PASS"
            continue
        ctl[f"C{r}"] = (f"=Ledger!B3-Ledger!B4-Ledger!B5", 0)
        ctl[f"D{r}"] = (f'=IF(ABS(C{r})<=0.001,"PASS","REVIEW")', "PASS")
    return W({"Ledger": ledger, "Model Controls": ctl})


def test_check_rows_that_compute_nothing_are_found(audit):
    r = result(_run(audit, _controls(True), ["F-CTL-002"]), "F-CTL-002")
    assert r.status.value == "WARN"
    assert sorted(_cells(r)) == ["D10", "D9"]          # the heading row 6 (one text cell) is not a check
    assert any("typed as 'PASS'" in str(e.observed) for e in r.evidence)


def test_a_full_checks_table_passes(audit):
    assert result(_run(audit, _controls(False), ["F-CTL-002"]), "F-CTL-002").status.value == "PASS"


# ------------------------------------------------------------------------------------------------ D-INP-004
def _ratios(linked: bool) -> bytes:
    ledger = {**T, "A7": "Revenue", "E7": 485599, "A11": "Segment operating income", "E11": 25158,
              "A17": "Total revenue", "E17": 713163, "A40": "Receivables", "E40": 11171, "A41": "Inventory",
              "E41": 58154}
    margin = 25158 / 485599
    days = 11171 / 713163 * 365
    fa = {**T, "A5": "Assumption", "B5": "Input",
          "A9": "Segment margin", "B9": "='SEC Source Ledger'!E11/'SEC Source Ledger'!E7" if linked
          else float(f"{margin:.10g}"),
          "A12": "Corporate overhead escalation", "B12": 0.04,
          "A16": "Receivables days", "B16": "='SEC Source Ledger'!E40/'SEC Source Ledger'!E17*365" if linked
          else float(f"{days:.10g}"),
          "A18": "Rounded margin", "B18": 0.0518}
    calc = {**T, "A3": "Use", "B3": "='Forecast Assumptions'!B9+'Forecast Assumptions'!B12+"
                                     "'Forecast Assumptions'!B16+'Forecast Assumptions'!B18"}
    return W({"SEC Source Ledger": ledger, "Forecast Assumptions": fa, "Calc": calc})


def test_typed_ratios_of_source_figures_are_found_with_their_formula(audit):
    r = result(_run(audit, _ratios(False), ["D-INP-004"]), "D-INP-004")
    assert r.status.value == "WARN"
    by = {e.location["cell"]: e.expected for e in r.evidence}
    assert set(by) == {"B9", "B16"}                    # 0.04 and the 4-digit 0.0518 are chosen numbers
    assert by["B9"] == "='SEC Source Ledger'!E11/'SEC Source Ledger'!E7"
    assert by["B16"] == "='SEC Source Ledger'!E40/'SEC Source Ledger'!E17*365"


def test_linked_ratios_pass(audit):
    assert result(_run(audit, _ratios(True), ["D-INP-004"]), "D-INP-004").status.value == "PASS"


# ------------------------------------------------------------------------------------------------ D-SIM-001
def _sim(name: str, pasted: bool) -> bytes:
    fa = {**T, "A3": "Base growth", "B3": 0.04, "A4": "Growth shock", "B4": 0.01}
    sim = {**T, "A4": "Trial" if "Sim" in name else "Day", "B4": "Growth draw" if "Sim" in name else "Daily return",
           "C4": "Revenue"}
    for i in range(600):
        r = 5 + i
        sim[f"A{r}"] = i + 1
        sim[f"B{r}"] = 0.04 + 0.01 * ((i * 7919) % 1000 / 500 - 1) if pasted else \
            f"=Inputs!$B$3+Inputs!$B$4*(MOD(A{r}*7919,1000)/500-1)"
        sim[f"C{r}"] = f"=100*(1+B{r})"
    return W({"Inputs": fa, name: sim})


def test_pasted_simulation_draws_are_found(audit):
    r = result(_run(audit, _sim("Risk Simulation", True), ["D-SIM-001"]), "D-SIM-001")
    assert r.status.value == "WARN"
    assert r.evidence[0].location["range"] == "B5:B604"           # the typed trial counter in A is not a draw


def test_generated_draws_and_price_histories_pass(audit):
    assert result(_run(audit, _sim("Risk Simulation", False), ["D-SIM-001"]), "D-SIM-001").status.value == "PASS"
    # 600 typed rows read by formulas on a sheet that is not a simulation: data, not draws
    assert result(_run(audit, _sim("Price History", True), ["D-SIM-001"]), "D-SIM-001").status.value == "PASS"


# ------------------------------------------------------------------------------------------------ F-DA-001
def _dcf(true_up: bool) -> bytes:
    inp = {**T, "A3": "EBIT margin", "B3": 0.05, "A4": "Tax rate", "B4": 0.25, "A5": "D&A / revenue", "B5": 0.03,
           "A6": "Capex / revenue", "B6": 0.04}
    earn = {**T, "A10": "Revenue", "A16": "Operating income (EBIT)"}
    cap = {**T, "A7": "Depreciation and amortisation"}
    ucf = {**T, "A6": "Operating income (EBIT)", "A8": "After-tax operating income (NOPAT)", "A9": "D&A add-back",
           "A12": "Unlevered free cash flow"}
    for i, c in enumerate("EFG"):
        earn[f"{c}10"] = 1000 * (1 + i)
        cap[f"{c}7"] = f"=Earnings!{c}10*Inputs!$B$5"
        if true_up:
            earn[f"{c}16"] = f"=Earnings!{c}10*Inputs!$B$3+Earnings!{c}10*Inputs!$B$5-'Capital'!{c}7"
        else:
            earn[f"{c}16"] = f"={c}10*Inputs!$B$3"
        ucf[f"{c}6"] = f"=Earnings!{c}16"
        ucf[f"{c}8"] = f"={c}6*(1-Inputs!$B$4)"
        ucf[f"{c}9"] = f"=Capital!{c}7"
        ucf[f"{c}12"] = f"={c}8+{c}9"
    return W({"Inputs": inp, "Earnings": earn, "Capital": cap, "Unlevered Cash Flow": ucf})


def test_fcf_adding_back_a_da_the_ebit_never_deducts_is_raised_for_review(audit):
    r = result(_run(audit, _dcf(False), ["F-DA-001"], "dcf"), "F-DA-001")
    assert r.status.value == "REVIEW_REQUIRED"
    assert _cells(r) == ["E12"]
    assert "3 column(s)" in str(r.evidence[0].observed)


def test_ebit_net_of_the_modelled_da_passes(audit):
    assert result(_run(audit, _dcf(True), ["F-DA-001"], "dcf"), "F-DA-001").status.value == "PASS"


def test_da_rule_runs_only_for_dcf_models(audit):
    assert "F-DA-001" in CATEGORIES["dcf"].rules
    assert result(_run(audit, _dcf(False), ["F-DA-001"]), "F-DA-001").status.value == "NOT_APPLICABLE"


# ------------------------------------------------------------------------------------------------ fixer defaults
def test_checks_are_not_turned_into_notes_unless_asked():
    assert "remove-ineffective-checks" in fixer.CLASSES
    assert "remove-ineffective-checks" not in fixer.DEFAULT_CLASSES
    for rid in ("F-CTL-002", "D-INP-004", "D-SIM-001", "F-DA-001"):
        assert rid in FIXES
