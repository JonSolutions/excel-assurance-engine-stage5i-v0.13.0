"""v0.10.0: `eae fix` classes that restructure a model without changing any result (fix_model.py), the evaluator's
YEARFRAC and PERCENTILE family, and the CLI's exit code for a missing file.

Each fix test builds a small TEST FILE workbook with the construct a reviewer flags, runs `eae fix`, and checks the
finding is gone, the formulas read as expected, every stored result is unchanged (the re-audit recalculates them),
and the near-miss that must not be touched is left alone.
"""
import io
import zipfile

import pytest

from eae import fixer
from eae.fixer import _insert_cells
from eae.testing.fixtures import formula_workbook as W

TITLE = {"Z1": "TEST FILE - synthetic"}


def _fix(tmp_path, data, classes=None, name="m.xlsx"):
    src = tmp_path / name
    src.write_bytes(data)
    log = fixer.fix(str(src), str(tmp_path / "out"), "general", classes)
    v = log["verification"]
    assert v["regressions"] == [], v["regressions"]
    if v["independent_diff"]:
        assert v["independent_diff"]["unexpected"] == {}, v["independent_diff"]
    return log


def _cells(tmp_path, sheet_no: int, name="m") -> str:
    with zipfile.ZipFile(tmp_path / "out" / f"{name}.fixed.xlsx") as z:
        return z.read(f"xl/worksheets/sheet{sheet_no}.xml").decode()


def _fixed(log, rid):
    return {x["rule_id"]: x for x in log["verification"]["fixed"]}.get(rid)


def _model(with_dead_floor=True) -> bytes:
    """An assumptions sheet, a WACC x g grid whose axes are written as base +/- typed offsets, and two cases whose
    WACC is the base plus a typed shock (one of them equal to the labelled 'WACC shock' input)."""
    fa = {**TITLE, "A5": "Assumption", "B5": "Input",
          "A6": "WACC", "B6": 0.08, "A7": "Perpetual growth rate", "B7": 0.025,
          "A8": "Risk shock: WACC", "B8": 0.012, "A9": "Base revenue", "B9": 1000}
    if with_dead_floor:
        fa.update({"A10": "Scenario margin floor", "B10": 0.0075})
    sens = {**TITLE, "B6": "WACC / g", "J5": "g step", "K5": 0.005}
    for k, col in enumerate("CDEFGHI"):
        off = k - 3
        v = 0.025 + off * 0.005
        f = "='Forecast Assumptions'!$B$7" if off == 0 else \
            f"='Forecast Assumptions'!$B$7{'+' if off > 0 else '-'}{abs(off)}*$K$5" if abs(off) > 1 else \
            f"='Forecast Assumptions'!$B$7{'+' if off > 0 else '-'}$K$5"
        sens[f"{col}6"] = (f, v)
    for r in range(7, 14):
        sens[f"A{r}"] = f"row {r}"
        sens[f"B{r}"] = (f"='Forecast Assumptions'!$B$6+({r}-10)*0.005", 0.08 + (r - 10) * 0.005)
        sens[f"C{r}"] = (f"='Forecast Assumptions'!$B$9/($B{r}-C$6)", 1000 / ((0.08 + (r - 10) * 0.005) - 0.01))
    cases = {**TITLE, "G6": "Case", "H6": "WACC", "G8": "Slowdown", "H8": ("='Forecast Assumptions'!$B$6+0.015", 0.095),
             "G9": "Upside", "H9": ("='Forecast Assumptions'!$B$6-0.012", 0.068)}
    return W({"Forecast Assumptions": fa, "Value Sensitivities": sens, "Downside Cases": cases})


def test_typed_axes_and_shocks_move_to_labelled_inputs_with_identical_results(tmp_path):
    log = _fix(tmp_path, _model(), ["extract-typed-numbers"])
    assert log["classes_applied"] == ["extract-typed-numbers"]
    assert _fixed(log, "D-HC-001")["after"] == "PASS"
    where = {c["location"]: c["after"] for c in log["changes"]}
    # the row axis already had a step cell: every cell becomes base + column offset x step
    assert {where[f"Value Sensitivities!{c}6"] for c in "CDEFGHI"} == \
        {"='Forecast Assumptions'!$B$7+(COLUMN()-COLUMN($F$1))*$K$5"}
    # the column axis typed its step: it moves to a new labelled input
    col = {where[f"Value Sensitivities!B{r}"] for r in range(7, 14)}
    assert len(col) == 1 and next(iter(col)).startswith("='Forecast Assumptions'!$B$6+(ROW()-ROW($A$10))*")
    # the shock equal to the labelled WACC shock links to it; the other becomes a new labelled input
    assert where["Downside Cases!H9"] == "='Forecast Assumptions'!$B$6-'Forecast Assumptions'!$B$8"
    assert where["Downside Cases!H8"].startswith("='Forecast Assumptions'!$B$6+'Forecast Assumptions'!$B$")
    fa = _cells(tmp_path, 1)
    assert "CONSTANTS MOVED OUT OF FORMULAS" in fa and "<v>0.015</v>" in fa and "<v>0.005</v>" in fa
    assert "Was typed in the formula at Downside Cases!H8" in fa
    # the margin floor equals no typed number and stays a (dead) input for the next class
    assert log["remaining_plan"]["human_minutes_estimate"] < log["plan_before"]["human_minutes_estimate"]


def test_unused_input_becomes_a_note_and_a_linked_one_is_left(tmp_path):
    log = _fix(tmp_path, _model())
    assert {"extract-typed-numbers", "retire-unused-inputs"} <= set(log["classes_applied"]), log
    where = {c["location"]: c for c in log["changes"]}
    note = where["Forecast Assumptions!B10"]
    assert note["before"] == "0.0075" and note["after"].startswith("0.0075 [not read by any formula")
    assert "Forecast Assumptions!B8" not in where          # read now: the WACC shock link
    assert _fixed(log, "D-INP-001")["after"] == "PASS"


def _controls() -> bytes:
    cap = {**TITLE, "A3": "Rate", "B3": 0.0365, "A5": "Revenue", "B5": 648125,
           "A6": "Pool", "B6": ("=B5*$B$3*0.5707", 648125 * 0.0365 * 0.5707), "A7": "Other", "B7": 703.1,
           "A8": "Total D&A", "B8": ("=SUM(B6:B7)", 648125 * 0.0365 * 0.5707 + 703.1),
           "A9": "D&A reconciliation check", "B9": ("=B8-B6-B7", 0.0),
           "A11": "Reported revenue", "B11": 648125, "A12": "Revenue from segments", "B12": 648120}
    ctl = {**TITLE, "A5": "Check", "B5": "Test", "C5": "Difference", "D5": "Result",
           "A6": "C01", "B6": "D&A ties components", "C6": ("=Capital!B8-Capital!B6-Capital!B7", 0.0),
           "D6": ('=IF(ABS(C6)<=0.001,"PASS","REVIEW")', "PASS"),
           "A7": "C02", "B7": "Revenue ties segments", "C7": ("=Capital!B11-Capital!B12", 5.0),
           "D7": ('=IF(ABS(C7)<=0.001,"PASS","REVIEW")', "REVIEW"),
           "A9": "Checks failing", "D9": ('=COUNTIF(D6:D7,"REVIEW")', 1)}
    return W({"Capital": cap, "Model Controls": ctl})


def test_checks_that_cannot_fail_are_replaced_by_a_note_and_counts_do_not_move(tmp_path):
    log = _fix(tmp_path, _controls(), ["remove-ineffective-checks"])
    assert log["classes_applied"] == ["remove-ineffective-checks"], log
    where = {c["location"]: c for c in log["changes"]}
    assert where["Capital!B9"]["after"].startswith("Removed by eae fix")
    assert where["Model Controls!C6"]["after"].startswith("Removed by eae fix")
    assert where["Model Controls!D6"]["after"] == "(empty)"
    assert "Model Controls!C7" not in where and "Model Controls!D9" not in where   # a check that can fail stays
    assert _fixed(log, "F-CTL-001")["locations_cleared"] >= 2
    with zipfile.ZipFile(tmp_path / "out" / "m.fixed.xlsx") as z:
        assert "xl/calcChain.xml" not in z.namelist()
        ctl = z.read("xl/worksheets/sheet2.xml").decode()
    assert '<c r="D6"/>' in ctl and "<f>COUNTIF(D6:D7" in ctl


def test_a_check_another_result_depends_on_is_kept(tmp_path):
    data = _controls()
    # the dashboard counts results with COUNTA: removing the status would change it
    data = W({"Capital": dict(_cells_of(data, "Capital")),
              "Model Controls": {**_cells_of(data, "Model Controls"),
                                 "D10": ('=COUNTA(D6:D7)', 2)}})
    log = _fix(tmp_path, data, ["remove-ineffective-checks"])
    where = {c["location"] for c in log["changes"]}
    assert "Model Controls!D6" not in where and "Model Controls!C6" not in where
    assert any("kept because another formula" in n for n in log["not_applied"])


def _cells_of(data: bytes, sheet: str) -> dict:
    """Rebuild a builder sheet map from _controls() (the builder keeps no state, so rebuild the source map)."""
    cap = {**TITLE, "A3": "Rate", "B3": 0.0365, "A5": "Revenue", "B5": 648125,
           "A6": "Pool", "B6": ("=B5*$B$3*0.5707", 648125 * 0.0365 * 0.5707), "A7": "Other", "B7": 703.1,
           "A8": "Total D&A", "B8": ("=SUM(B6:B7)", 648125 * 0.0365 * 0.5707 + 703.1),
           "A9": "D&A reconciliation check", "B9": ("=B8-B6-B7", 0.0),
           "A11": "Reported revenue", "B11": 648125, "A12": "Revenue from segments", "B12": 648120}
    ctl = {**TITLE, "A5": "Check", "B5": "Test", "C5": "Difference", "D5": "Result",
           "A6": "C01", "B6": "D&A ties components", "C6": ("=Capital!B8-Capital!B6-Capital!B7", 0.0),
           "D6": ('=IF(ABS(C6)<=0.001,"PASS","REVIEW")', "PASS"),
           "A7": "C02", "B7": "Revenue ties segments", "C7": ("=Capital!B11-Capital!B12", 5.0),
           "D7": ('=IF(ABS(C7)<=0.001,"PASS","REVIEW")', "REVIEW"),
           "A9": "Checks failing", "D9": ('=COUNTIF(D6:D7,"REVIEW")', 1)}
    return cap if sheet == "Capital" else ctl


def test_skip_leaves_a_class_out(tmp_path):
    src = tmp_path / "m.xlsx"
    src.write_bytes(_controls())
    from eae.cli import main
    rc = main(["fix", str(src), "-o", str(tmp_path / "out"), "--skip", "remove-ineffective-checks"])
    assert rc in (0, 1, 4, 5, 6)
    import json
    log = json.loads((tmp_path / "out" / "m.fix-log.json").read_text())
    assert "remove-ineffective-checks" not in log["classes_applied"]


def test_insert_cells_keeps_row_and_column_order():
    xml = (b'<worksheet><dimension ref="A1:C3"/><sheetData><row r="1" spans="1:3"><c r="A1"><v>1</v></c>'
           b'<c r="C1"><v>3</v></c></row><row r="3"/><row r="9"><c r="A9" s="4"><v>9</v></c></row></sheetData>'
           b'</worksheet>')
    out, done = _insert_cells(xml, {"B1": {"number": "2"}, "A3": {"text": "x & y"}, "B5": {"number": "5",
                                                                                         "style_from": "A9"}})
    assert done == {"B1", "A3", "B5"}
    s = out.decode()
    assert '<row r="1"><c r="A1"><v>1</v></c><c r="B1"><v>2</v></c><c r="C1">' in s
    assert '<row r="3"><c r="A3" t="inlineStr"><is><t xml:space="preserve">x &amp; y</t></is></c></row>' in s
    assert s.index('<row r="5">') < s.index('<row r="9">') and '<c r="B5" s="4"><v>5</v></c>' in s
    assert '<dimension ref="A1:C5"/>' in s          # widened to the new cells (row 9 was already outside it)
    empty, _ = _insert_cells(b"<worksheet><sheetData/></worksheet>", {"A1": {"number": "1"}})
    assert empty == b'<worksheet><sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData></worksheet>'


# ------------------------------------------------------------------------------------------------ evaluator
@pytest.mark.parametrize("basis,expected", [(0, 0.58055556), (1, 0.57650273), (2, 0.58611111), (3, 0.57808219),
                                            (4, 0.58055556)])
def test_yearfrac_matches_excels_documented_example(basis, expected):
    """Microsoft's YEARFRAC example: 2012-01-01 to 2012-07-30."""
    from eae import evaluator as E
    data = W({"S": {"A1": 40909, "A2": 41120, "B1": f"=YEARFRAC(A1,A2,{basis})", "B2": f"=YEARFRAC(A2,A1,{basis})"}})
    v = _eval(data, ["B1", "B2"])
    assert v[0] == pytest.approx(expected, abs=5e-9) and v[1] == v[0]
    assert E.SUPPORTED >= {"YEARFRAC", "PERCENTILE", "PERCENTILE.INC", "PERCENTILE.EXC", "QUARTILE"}


def test_yearfrac_actual_actual_across_years_and_leap_days():
    """Excel's actual/actual: a span of at most one year uses 366 days when it contains a Feb 29; a longer span
    divides by the average year length of the calendar years it touches (2023-02-28 to 2024-02-29 is longer than
    a year by Excel's test, so it averages 365 and 366)."""
    data = W({"S": {"A1": 44985, "A2": 45351, "A3": 43831, "A4": 44927, "A5": 44986,
                    "B1": "=YEARFRAC(A1,A2,1)", "B2": "=YEARFRAC(A3,A4,1)", "B3": "=YEARFRAC(A1,A2,9)",
                    "B4": "=YEARFRAC(A5,A2,1)"}})
    v = _eval(data, ["B1", "B2", "B3", "B4"])
    assert v[0] == pytest.approx(366 / 365.5)
    assert v[1] == pytest.approx(1096 / ((366 + 365 + 365 + 365) / 4))
    assert str(v[2]) == "#NUM!"
    assert v[3] == pytest.approx(365 / 366)


def test_percentile_family():
    cells = {f"A{i}": x for i, x in enumerate([15, 20, 35, 40, 50], 1)}
    cells.update({"B1": "=PERCENTILE(A1:A5,0.4)", "B2": "=_xlfn.PERCENTILE.EXC(A1:A5,0.4)",
                  "B3": "=QUARTILE(A1:A5,1)", "B4": "=_xlfn.PERCENTILE.EXC(A1:A5,0.1)", "B5": "=PERCENTILE(A1:A5,1.2)"})
    v = _eval(W({"S": cells}), ["B1", "B2", "B3", "B4", "B5"])
    assert v[0] == pytest.approx(29) and v[1] == pytest.approx(26) and v[2] == pytest.approx(20)
    assert str(v[3]) == "#NUM!" and str(v[4]) == "#NUM!"


def _eval(data: bytes, refs):
    from eae import evaluator as E
    from eae.profiles import load_profile
    from eae.runner import audit_in_process
    import tempfile, os
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "x.xlsx")
        open(p, "wb").write(data)
        o = audit_in_process(p, load_profile("general"), ["E-REC-001"], [])
        m = o.ctx.get("formulas")
        ev = E.Evaluator(m)
        out = []
        for ref in refs:
            col, row = ref[0], int(ref[1:])
            out.append(ev.eval_cell(m.pos_index[0][(row, ord(col) - 64)]))
        return out


def test_missing_file_is_a_usage_error_not_a_crash(tmp_path, capsys):
    from eae.cli import main
    assert main(["audit", str(tmp_path / "nope.xlsx")]) == 2
    assert "not in list" not in capsys.readouterr().err


def test_retired_numbers_are_written_as_typed():
    from eae.fix_model import _shown
    assert _shown("2.5000000000000001E-2") == "0.025" and _shown("703") == "703" and _shown("abc") == "abc"


def test_a_check_read_as_a_number_elsewhere_is_kept(tmp_path):
    # another formula reads the difference as a number: a note in its place would give #VALUE!, a blank would not
    data = _controls()
    data = W({"Capital": {**_cells_of(data, "Capital"), "A16": "Adjusted base",
                          "B16": ("=ABS('Model Controls'!C6)+B5", 648125)},
              "Model Controls": dict(_cells_of(data, "Model Controls"))})
    log = _fix(tmp_path, data, ["remove-ineffective-checks"])
    where = {c["location"] for c in log["changes"]}
    assert "Model Controls!C6" not in where
    assert log["verification"]["regressions"] == []


def test_a_check_that_reads_an_input_directly_is_kept(tmp_path):
    data = _controls()
    cap = {**_cells_of(data, "Capital"), "A14": "Rate floor", "B14": 0.01}
    ctl = {**_cells_of(data, "Model Controls"),
           "A8": "C03", "B8": "Rate floor holds", "C8": ("=Capital!B14-Capital!B14", 0.0),
           "D8": ('=IF(ABS(C8)<=0.001,"PASS","REVIEW")', "PASS")}
    log = _fix(tmp_path, W({"Capital": cap, "Model Controls": ctl}), ["remove-ineffective-checks"])
    where = {c["location"] for c in log["changes"]}
    assert "Model Controls!C8" not in where
    assert any("only reader of a labelled input" in n for n in log["not_applied"])


def test_the_removal_note_does_not_read_as_a_check_header():
    """The note sits above the rows below it; a check word in it would make them look like checks."""
    from eae.finance.controls import CHECK_WORDS
    from eae.fix_model import NOTE_CHECK
    assert not CHECK_WORDS.search(NOTE_CHECK)


def test_a_rule_that_ran_out_of_time_is_not_a_regression_by_count_alone():
    from types import SimpleNamespace as NS
    from eae import fixer
    from eae.models import Status
    def outcome(n, note):
        ev = [NS(location={"sheet": "S", "cell": f"A{i}"}, note=note) for i in range(n)]
        r = NS(status=Status.FAIL, evidence=ev, evidence_truncated=0, message="m")
        return NS(results=[(NS(id="F-CTL-001"), r)])
    assert fixer._regressions(outcome(2, "not tested: its time share ran out"), outcome(3, "x")) == []
    assert fixer._regressions(outcome(2, "x"), outcome(3, "x"))


def test_a_copy_that_ran_a_rule_out_of_time_is_undecided_not_worse():
    """v0.12.0: on a 9 MB model the copy's recalculation hit the time budget; 'not decided' there is the clock."""
    from types import SimpleNamespace as NS
    from eae import fixer
    from eae.models import Status

    def outcome(st, observed):
        ev = [NS(location={}, note="not verified by either engine", observed=observed)]
        return NS(results=[(NS(id="E-REC-001"), NS(status=st, evidence=ev, evidence_truncated=0, message="m"))])
    before = outcome(Status.PASS, "")
    timed = outcome(Status.INCONCLUSIVE, "40 cell(s): time budget exhausted")
    assert fixer._regressions(before, timed) == []
    assert fixer._regressions(before, outcome(Status.INCONCLUSIVE, "40 cell(s): unsupported function"))
    assert fixer._regressions(before, outcome(Status.REVIEW_REQUIRED, "40 cell(s): time budget exhausted"))
