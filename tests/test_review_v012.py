"""v0.12.0: the finding types a reviewer reported on a rejected multi-tranche securitisation model (192 minutes),
the model categories and the estimate's honesty rules.

Each test builds a small TEST FILE workbook with the construct the reviewer named and checks it is found with the
exact cells, then the near-miss that must not be found.
"""
import pathlib

from test_finance import result

from eae import categories as CAT
from eae import fixer
from eae.profiles import load_profile, with_category
from eae.testing.fixtures import formula_workbook as W

T = {"Z1": "TEST FILE - synthetic"}
def deal(linked_years=False, headline_all=False, two_gates=False):
    inputs = {**T, "A2": "Input", "A3": "Acquisition year", "B3": 2026, "A4": "Case selector", "B4": 1,
              "A5": "Base revenue", "B5": 100, "A6": "Downside revenue", "B6": 80, "A7": "Fee rate", "B7": 0.1}
    annual = {**T, "A3": "Period", "A4": "Year", "A5": "Year", "A6": "Revenue", "H6": "=SUM(C6:G6)",
              "A8": "Purchase price", "B8": "=H6*(1-Inputs!$B$7)"}
    for i, c in enumerate("CDEFG"):
        annual[f"{c}3"] = i + 1
        annual[f"{c}4"] = f'=(Inputs!$B$3+{c}$3)&"E"' if linked_years else f"{2027 + i}E"
        annual[f"{c}5"] = f"={c}4"
        annual[f"{c}6"] = "=CHOOSE(Inputs!$B$4,Inputs!$B$5,Inputs!$B$5,Inputs!$B$6)"
    checks = {**T, "A2": "1 = pass, 0 = fail", "A3": "Revenue total check",
              "B3": "=IF(ABS(SUM(Annual!C6:G6)-Annual!H6)<0.01,1,0)",
              "A4": "Price check", "B4": "=IF(ABS(Annual!B8-Annual!H6*(1-Inputs!B7))<0.01,1,0)",
              "A6": "Overall check", "B6": ('=IF(SUM(B3:B4)=2,"OK","ERROR")', "OK")}
    audit = {**T, "A3": "Revenue audit check", "B3": ('=IF(ABS(Annual!H6-5*Annual!C6)<0.01,"OK","ERROR")', "OK"),
             "A4": "Price audit check", "B4": ('=IF(Annual!B8<=Annual!H6,"OK","ERROR")', "OK"),
             "A6": "Audit summary check", "B6": ('=IF(AND(B3="OK",B4="OK"),"PASS","FAIL")', "PASS")}
    cover = {**T, "A3": "Model status",
             "B3": '=IF(AND(Checks!B6="OK",Audit!B6="PASS"),"OK","ERROR")' if headline_all else ("=Checks!B6", "OK")}
    wf = {**T, "A3": "Class A balance", "A4": "Lock-up trigger", "A5": "Cover ratio", "A6": "Residual to equity"}
    if two_gates:
        wf["A7"] = "Cash trap test"
    for i, c in enumerate("CDEFG"):
        wf[f"{c}3"] = (f"={100 - 10 * i}+0", 100.0 - 10 * i)
        wf[f"{c}5"] = 1.5
        wf[f"{c}4"] = (f"=IF({c}5>1.2,1,0)", 1.0)
        if two_gates:
            wf[f"{c}7"] = (f"=IF({c}3<200,1,0)", 1.0)
            wf[f"{c}6"] = (f"=IF(AND({c}4=1,{c}7=1),10,0)", 10.0)
        else:
            wf[f"{c}6"] = (f"=IF({c}4=1,10,0)", 10.0)
    return W({"Cover": cover, "Inputs": inputs, "Annual": annual, "Checks": checks, "Audit": audit,
              "Waterfall": wf})


def _run(audit, data, rules, category=None):
    return audit(data, profile=with_category("general", category) if category else "general", only=list(rules))


def _cells(r):
    return [e.location.get("cell") for e in r.evidence]


def test_typed_year_headers_get_the_formula_of_the_start_year_input(audit):
    r = result(_run(audit, deal(), ["D-YEAR-001"]), "D-YEAR-001")
    assert r.status.value == "WARN" and _cells(r) == ["C4"]
    assert r.evidence[0].expected == '=(Inputs!$B$3+C$3)&"E"'
    assert "read by no formula" in r.evidence[0].note
    assert result(_run(audit, deal(linked_years=True), ["D-YEAR-001"]), "D-YEAR-001").status.value == "PASS"


def test_duplicate_header_row_is_found_and_matching_data_rows_are_not(audit):
    r = result(_run(audit, deal(), ["D-HDR-001"]), "D-HDR-001")
    assert r.status.value == "WARN" and _cells(r) == ["A5"]
    data = W({"S": {**T, "A1": "Item", "B1": 1, "C1": 2, "D1": 3, "A2": "Item", "B2": 1, "C2": 2, "D2": 3,
                    "E1": "=B1+C1"}})
    assert result(_run(audit, data, ["D-HDR-001"]), "D-HDR-001").status.value == "PASS"


def test_headline_status_that_ignores_a_check_summary_fails_and_the_complete_one_passes(audit):
    r = result(_run(audit, deal(), ["F-STAT-001"]), "F-STAT-001")
    assert r.status.value == "FAIL" and [(e.location["sheet"], e.location["cell"]) for e in r.evidence] == \
        [("Cover", "B3")]                                    # the sheets' own summaries are not headlines
    assert "Audit!B6" in r.evidence[0].expected
    assert result(_run(audit, deal(headline_all=True), ["F-STAT-001"]), "F-STAT-001").status.value == "PASS"


def test_flag_checks_on_a_checks_sheet_are_found_and_the_restated_one_cannot_fail(audit):
    r = result(_run(audit, deal(), ["F-CTL-001"]), "F-CTL-001")
    assert r.status.value == "FAIL"
    assert ("Checks", "B3") in [(e.location["sheet"], e.location["cell"]) for e in r.evidence]
    assert "algebraically identical" in r.evidence[0].note


def test_sizing_cell_that_moves_with_the_scenario_selector_is_for_review(audit):
    r = result(_run(audit, deal(), ["F-SCN-001"]), "F-SCN-001")
    assert r.status.value == "REVIEW_REQUIRED" and _cells(r) == ["B8"]
    assert "3: 360 (-20.0%)" in r.evidence[0].observed.replace("360.0", "360")
    assert "Inputs!B4" in r.evidence[0].note


def test_lock_up_question_runs_only_for_its_categories(audit):
    r = result(_run(audit, deal(), ["F-WF-001"], "multi_tranche"), "F-WF-001")
    assert r.status.value == "REVIEW_REQUIRED" and _cells(r) == ["C6"]
    assert "gated only by 'Lock-up trigger'" in r.evidence[0].note
    two = result(_run(audit, deal(two_gates=True), ["F-WF-001"], "multi_tranche"), "F-WF-001")
    assert two.status.value == "PASS"
    assert result(_run(audit, deal(), ["F-WF-001"], "dcf"), "F-WF-001").status.value == "NOT_APPLICABLE"


def test_category_option_detection_and_calibration():
    assert CAT.resolve("Multi-Tranche Returns") == "multi_tranche" and CAT.resolve("PF") == "project_finance"
    assert load_profile(with_category("general", "comps")).category == "comps"
    got = CAT.detect(["Cover", "Waterfall", "Class A Notes", "Debt Schedule"],
                     ["Class A balance", "Class B notes", "senior tranche", "junior tranche", "waterfall step"])
    assert got["id"] == "multi_tranche" and got["reliable"]
    assert CAT.detect(["Sheet1"], ["Total"])["id"] == CAT.OTHER
    mt = CAT.calibration("multi_tranche")
    assert not mt["pooled"] and mt["reviewer_minutes_per_finding"] == 24.0
    op = CAT.calibration("operating")
    assert op["pooled"] and len(op["cases"]) == 4         # v0.13.0 added the Walmart `eae fix` copy


def test_fix_links_labels_relabels_the_copy_and_wires_the_headline(tmp_path):
    src = pathlib.Path(tmp_path) / "deal.xlsx"
    src.write_bytes(deal())
    log = fixer.fix(str(src), str(tmp_path / "out"), "general",
                    ["link-period-labels", "relabel-duplicate-rows", "wire-headline-status"])
    where = {c["location"]: c for c in log["changes"]}
    assert where["Annual!C4"]["after"] == '=(Inputs!$B$3+C$3)&"E"'
    assert where["Annual!A5"]["after"] == "Year (copy of row 4)"
    assert where["Cover!B3"]["after"] == '=IF(AND(Checks!$B$6="OK",Audit!$B$6="PASS"),"OK","ERROR")'
    fixed = {f["rule_id"] for f in log["verification"]["fixed"]}
    assert {"D-YEAR-001", "D-HDR-001", "F-STAT-001"} <= fixed
    rp = log["remaining_plan"]
    low, high = rp["human_minutes_range"]
    assert low <= rp["human_minutes_estimate"] <= high       # judgement widens the range; it never narrows it


def test_full_fix_keeps_the_start_year_its_headers_now_read_and_the_category(tmp_path):
    src = pathlib.Path(tmp_path) / "deal.xlsx"
    src.write_bytes(deal())
    log = fixer.fix(str(src), str(tmp_path / "out"), "general")
    assert not log["classes_dropped_after_verification"], log["classes_dropped_after_verification"]
    retired = [c["location"] for c in log["changes"] if c["class"] == "retire-unused-inputs"]
    assert "Inputs!B3" not in retired                         # link-period-labels makes the headers read it
    assert "link-period-labels" in log["classes_applied"]


def test_inputs_above_the_block_eae_fix_writes_are_still_inputs(audit):
    inp = {**T, "A3": "Growth rate", "B3": 0.0375, "A4": "Unused margin", "B4": 0.1234,
           "A10": "CONSTANTS MOVED OUT OF FORMULAS BY eae fix (rename each label to say what the number is)"}
    calc = {**T}
    for i in range(60):
        inp[f"A{11 + i}"] = f"Moved constant {i + 1} (from Calc!B{i + 1})"
        inp[f"B{11 + i}"] = 1.5 + i
        calc[f"B{i + 1}"] = f"=Inputs!$B${11 + i}*Inputs!$B$3"
    r = result(_run(audit, W({"Inputs": inp, "Calc": calc}), ["D-INP-001"]), "D-INP-001")
    assert r.status.value == "WARN" and _cells(r) == ["B4"]
