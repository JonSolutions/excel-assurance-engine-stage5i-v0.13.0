"""v0.9.0: the finding types a submission reviewer reported on two rejected models (a DCF and a comps model).

Each test builds a small TEST FILE workbook with the construct the reviewer named, checks it is found with the
exact cells, and checks the near-miss that must not be found (a coincidence, a timeline, a typed actual).
"""
import hashlib
import io
import zipfile

from conftest import statuses
from test_finance import result

from eae import fixer
from eae.remediation import REVIEWER_MINUTES, plan
from eae.testing.fixtures import formula_workbook as W

TITLE = {"Z1": "TEST FILE - synthetic"}


def _sheet(cells: dict) -> dict:
    return {**TITLE, **cells}


def _run(audit, data, *rules):
    return audit(data, profile="general", only=list(rules))


def _cells(r):
    return [e.location.get("cell") for e in r.evidence]


# A DCF-like layout: an assumptions sheet, a schedule with a dead input and its typed copy, a scenario table whose
# base row is typed, and a sensitivity grid whose growth axis is typed.
def _dcf(base_row_linked: bool = False, axis_linked: bool = False) -> bytes:
    fa = _sheet({"A5": "Assumption", "B5": "Input",
                 "A6": "US revenue growth", "B6": 0.045, "A7": "Intl revenue growth", "B7": 0.065,
                 "A19": "WACC", "B19": 0.078, "A20": "Perpetual growth rate", "B20": 0.025,
                 "A22": "Risk shock: segment growth", "B22": 0.0175, "A23": "Scenario margin floor", "B23": 0.005})
    capex = _sheet({"A4": "Year", "E4": 2027, "F4": 2028, "G4": 2029,
                    "A15": "Opening asset-pool D&A", "B15": 13500, "D15": 13500,
                    "E15": "=D15*$B$16", "F15": "=E15*$B$16", "G15": "=F15*$B$16",
                    "A16": "Old-vintage persistence", "B16": 0.985,
                    "A17": "Revenue", "E17": "=1000*(1+'Forecast Assumptions'!$B$6)",
                    "F17": "=E17*(1+'Forecast Assumptions'!$B$7)", "G17": "=F17*(1+'Forecast Assumptions'!$B$7)",
                    "D17": 1000, "A18": "Change in revenue", "D18": 1000, "E18": "=E17-D17", "F18": "=F17-E17",
                    "A20": "Typed actual", "D20": 950, "E20": "=E17*0.9", "F20": "=F17*0.9",
                    "A30": "Terminal value", "B30": "=G15/('Forecast Assumptions'!$B$19-'Forecast Assumptions'!$B$20)"})
    down = _sheet({"A6": "Case", "B6": "US growth", "C6": "Intl growth", "D6": "Perpetual g",
                   "A7": "Base", "B7": "='Forecast Assumptions'!$B$6" if base_row_linked else 0.045,
                   "C7": 0.065, "D7": 0.025,
                   "A8": "Slowdown", "B8": 0.015, "C8": 0.025, "D8": 0.017,
                   "E7": "=B7+C7+D7", "E8": "=B8+C8+D8"})
    sens = {"B6": "WACC / g", "B7": "='Forecast Assumptions'!$B$19-0.01",
            "B8": "='Forecast Assumptions'!$B$19"}
    for i, col in enumerate("CDEFG"):
        sens[f"{col}6"] = 0.015 + 0.005 * i
        sens[f"{col}7"] = f"=100/($B7-{col}$6)"
        sens[f"{col}8"] = f"=100/($B8-{col}$6)"
    if axis_linked:
        sens["E6"] = "='Forecast Assumptions'!$B$20"
    years = {f"{c}3": 2026 + i for i, c in enumerate("CDEFG")}
    years.update({f"{c}4": f"={c}3*2" for c in "CDEFG"})
    # a list of labelled survey shares on a live sheet that no formula reads: data, not dead inputs
    survey = _sheet({"A3": "Function", "B3": "Share", "A4": "Banking", "B4": 0.217, "A5": "Consulting",
                     "B5": 0.164, "A6": "Marketing", "B6": 0.101, "A8": "Total", "B8": "=0.5+B9", "B9": 0.25})
    return W({"Forecast Assumptions": fa, "Capital Investment": capex, "Downside Cases": down,
              "Value Sensitivities": _sheet(sens), "Timeline": _sheet({"A3": "Year", **years}), "Survey": survey})


def test_dead_inputs_and_their_typed_copy_are_found(audit):
    o = _run(audit, _dcf(), "D-INP-001", "D-INP-002")
    dead = result(o, "D-INP-001")
    assert dead.status.value == "WARN"
    assert sorted(_cells(dead)) == ["B15", "B22", "B23"]
    b15 = next(e for e in dead.evidence if e.location["cell"] == "B15")
    assert "typed copy at D15 is used instead" in b15.note
    cp = result(o, "D-INP-002")
    by = {e.location["cell"]: e.expected for e in cp.evidence}
    assert by["D15"] == "=$B$15"
    assert by["B7"] == "='Forecast Assumptions'!$B$6" and by["C7"] == "='Forecast Assumptions'!$B$7"
    assert by["D7"] == "='Forecast Assumptions'!$B$20"
    assert "C8" not in by                                         # 0.025 in a scenario row: a coincidence


def test_sensitivity_axis_centred_on_the_base_input_is_found_and_timelines_are_not(audit):
    o = _run(audit, _dcf(), "D-SENS-001")
    r = result(o, "D-SENS-001")
    assert r.status.value == "WARN" and _cells(r) == ["E6"]
    assert r.evidence[0].expected == "='Forecast Assumptions'!$B$20"
    o2 = _run(audit, _dcf(axis_linked=True), "D-SENS-001")
    assert result(o2, "D-SENS-001").status.value != "WARN"


def test_calculated_value_typed_by_hand_is_found_but_typed_actuals_are_not(audit):
    o = _run(audit, _dcf(), "D-INP-003")
    r = result(o, "D-INP-003")
    assert r.status.value == "WARN" and _cells(r) == ["D18"]
    assert r.evidence[0].expected == "=D17-C17"


def test_broken_names_are_found_and_marked_used_or_unused(audit):
    data = W({"S": _sheet({"A1": 1, "B1": "=Good*2", "C1": "=Bad+1"})},
             names=(("Good", "S!$A$1"), ("Bad", "#REF!"), ("_xlfn.SUMIFS", "#NAME?")))
    o = _run(audit, data, "C-NAME-001", "D-REF-001")
    r = result(o, "C-NAME-001")
    assert r.status.value == "WARN" and "1 broken name(s) used by formulas" in r.message
    notes = {e.location["name"]: e.note for e in r.evidence}
    assert notes["_xlfn.SUMIFS"].endswith("delete it")
    assert "Good" not in notes and "Bad" not in notes             # Bad is used: one home, D-REF-001
    ref = result(o, "D-REF-001")
    assert ref.status.value == "FAIL" and [e.location.get("name") for e in ref.evidence if e.kind == "defined-name"] == ["Bad"]


def _with_authors(data: bytes) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for i in src.infolist():
            body = src.read(i.filename)
            if i.filename == "docProps/core.xml":
                body = body.replace(b"</cp:coreProperties>", b"<dc:creator>Jane Example</dc:creator>"
                                    b"<cp:lastModifiedBy>John Example</cp:lastModifiedBy></cp:coreProperties>")
            z.writestr(i, body)
        if "docProps/core.xml" not in src.namelist():
            return data
    return out.getvalue()


def test_eae_fix_links_copies_restores_row_formulas_and_keeps_every_value(tmp_path):
    data = _with_authors(_dcf())
    src = tmp_path / "dcf.xlsx"
    src.write_bytes(data)
    h = hashlib.sha256(data).hexdigest()
    v09 = [c for c in fixer.CLASSES if c not in ("extract-typed-numbers", "retire-unused-inputs",
                                                  "remove-ineffective-checks")]
    log = fixer.fix(str(src), str(tmp_path / "out"), "general", v09)
    assert hashlib.sha256(src.read_bytes()).hexdigest() == h
    applied = set(log["classes_applied"])
    assert {"link-typed-copies", "tie-sensitivity-centre", "restore-row-formula"} <= applied, log
    where = {c["location"]: c for c in log["changes"]}
    assert where["Capital Investment!D15"]["after"] == "=$B$15"
    assert where["Value Sensitivities!E6"]["after"] == "='Forecast Assumptions'!$B$20"
    assert where["Capital Investment!D18"]["after"] == "=D17-C17"
    v = log["verification"]
    assert v["regressions"] == [] and v["independent_diff"]["unexpected"] == {}
    assert "D-INP-002" in log["plan_before"]["auto_fixable"]
    assert log["remaining_plan"]["human_minutes_estimate"] <= log["plan_before"]["human_minutes_estimate"]
    assert "before the fix" in fixer.render({**log, "paths": {"fixed": None, "log": "x"}})
    assert set(v["independent_diff"]["counts"]) <= {"formula-added", "stored-result-changed"}
    with zipfile.ZipFile(tmp_path / "out" / "dcf.fixed.xlsx") as z:
        sheet = z.read("xl/worksheets/sheet2.xml").decode()
        assert '<c r="D15"><f>$B$15</f><v>13500</v></c>' in sheet
        assert b"Jane Example" in z.read("docProps/core.xml")    # general profile: author names are not a finding
    assert "clear-personal-properties" not in applied


def test_eae_fix_clears_author_names_only_under_strict_privacy(tmp_path):
    src = tmp_path / "dcf.xlsx"
    src.write_bytes(_with_authors(_dcf()))
    log = fixer.fix(str(src), str(tmp_path / "out"), "submission")
    assert "clear-personal-properties" in log["classes_applied"], log
    with zipfile.ZipFile(tmp_path / "out" / "dcf.fixed.xlsx") as z:
        core = z.read("docProps/core.xml")
    assert b"Jane Example" not in core and b"John Example" not in core
    assert b"<dc:creator></dc:creator>" in core
    assert log["verification"]["regressions"] == []


def test_eae_fix_deletes_only_unused_broken_names(tmp_path):
    data = W({"S": _sheet({"A1": 1, "C1": "=Bad+1"})}, names=(("Bad", "#REF!"), ("_xlfn.SUMIFS", "#NAME?")))
    src = tmp_path / "n.xlsx"
    src.write_bytes(data)
    log = fixer.fix(str(src), str(tmp_path / "out"), "general")
    assert "remove-broken-names" in log["classes_applied"]
    with zipfile.ZipFile(tmp_path / "out" / "n.fixed.xlsx") as z:
        wb = z.read("xl/workbook.xml")
    assert b"_xlfn.SUMIFS" not in wb and b'name="Bad"' in wb


def test_reviewer_style_count_uses_the_inferred_prices(audit):
    o = audit(_dcf(), profile="general")
    from eae.report import build_report
    fp = build_report(o)["fix_plan"]
    rv = fp["reviewer_style"]
    assert rv["minutes_estimate"] == (rv["critical"] + rv["warning"]) * REVIEWER_MINUTES["warning"] + \
        rv["minor"] * REVIEWER_MINUTES["minor"]
    assert "Inferred, not published" in rv["basis"]
    assert statuses(o)["D-INP-002"] == "WARN"
    assert "D-INP-002" in fp["auto_fixable"]


def test_reviewer_pricing_reproduces_the_one_published_total():
    """16 warnings and 9 minor findings were priced at 283 minutes in the review this pricing is inferred from."""
    assert abs(16 * REVIEWER_MINUTES["warning"] + 9 * REVIEWER_MINUTES["minor"] - 283) <= 2
    assert plan({"results": [], "verdict": {"overall": "FAIL"}})["reviewer_style"]["minutes_estimate"] == 0


def test_check_that_only_moves_by_rounding_noise_cannot_fail(audit):
    """Capital Investment row 38 in the reviewed DCF: E7 = SUM(E36:E37) and the check is E7-E36-E37. A fault
    moves it by about 1e-12 (float noise on 13,500), which is not a detection."""
    s = _sheet({"A3": "Rate", "B3": 0.0365, "A5": "Revenue", "B5": 648125,
                "A6": "Pool", "B6": "=B5*$B$3*0.5707", "A7": "Other", "B7": 703.1,
                "A8": "Total D&A", "B8": "=SUM(B6:B7)",
                "A9": "D&A reconciliation check", "B9": "=B8-B6-B7"})
    o = _run(audit, W({"Capital": s}), "F-CTL-001")
    r = result(o, "F-CTL-001")
    assert r.status.value == "FAIL" and _cells(r) == ["B9"], r.message


def test_incremental_fault_evaluation_gives_the_same_results_as_fresh_evaluation(monkeypatch):
    """F-CTL-001 re-evaluates only what a fault can reach; every fault result must equal a full recalculation."""
    from test_finance import analyse_all

    from eae.finance import controls as C
    from eae.testing.fixtures import FIXTURES
    books = [_dcf(), FIXTURES["finance_defects"][1](), FIXTURES["valid_three_statement"][1](), W({"Capital": _sheet({
        "A3": "Rate", "B3": 0.0365, "A5": "Revenue", "B5": 648125, "A6": "Pool", "B6": "=B5*$B$3*0.5707",
        "A7": "Other", "B7": 703.1, "A8": "Total", "B8": "=SUM(B6:B7)", "A9": "Reconciliation check",
        "B9": "=B8-B6-B7", "A10": "Range check", "B10": "=SUM(B5:B8)-B5-B6-B7-B8"})})]
    import time

    from test_finance import model_of

    from eae import evaluator as E
    from eae.finance.labels import Labels

    def shared_run(data):                    # as F-CTL-001 runs it: one evaluator for all checks
        m = model_of(data)
        sh = E.Evaluator(m)
        sh.deps = {}
        out = {}
        for chk in C.find_checks(m, Labels(m)):
            fc = m.cells[chk.nid]
            out[f"{m.sheets[fc.sheet].name}!{C.F.n_to_col(fc.col)}{fc.row}"] = C.analyse(
                m, chk, time.monotonic() + 60, sh)
        return out

    compared = 0
    for data in books:
        fast = shared_run(data)
        monkeypatch.setattr(C, "INCREMENTAL", False)
        slow = analyse_all(data)
        monkeypatch.setattr(C, "INCREMENTAL", True)
        assert fast.keys() == slow.keys()
        compared += sum(len(r.faults) for r in fast.values())
        for k in fast:
            a, b = fast[k], slow[k]
            assert (a.verdict, [(f.cell, f.injected, f.detected) for f in a.faults]) == \
                (b.verdict, [(f.cell, f.injected, f.detected) for f in b.faults]), k
            assert all(C._moved(x.result, y.result, 0) is False for x, y in zip(a.faults, b.faults)), k
    assert compared >= 20, compared
