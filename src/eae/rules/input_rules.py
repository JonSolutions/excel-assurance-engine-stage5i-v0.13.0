"""v0.9.0: inputs and their use, from a submission reviewer's findings on two rejected models.

Dead inputs (a labelled value no formula reads), typed copies of an input used in its place, sensitivity axes
typed instead of tied to the base input, and defined names that resolve to an error. Each finding rests on the
formula graph: which cells formulas and names read, directly or inside a range.
"""
from __future__ import annotations

import re

from .. import formulas as FM
from ..context import AuditContext
from ..formula import n_to_col
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from ._common import SML_REF
from .formula_rules import TRACE, UNIT_CONSTANTS

FAST = "FAST Standard 02c, sections on inputs and on links"
ICAEW = "ICAEW Financial Modelling Code (2nd edition), sections on inputs and on sensitivities"
INPUT_SHEET = re.compile(r"input|assumption|driver|parameter|setting|scenario|control panel", re.I)
MAX_ROW_CONSTANTS = 2        # a single-value input row: the value, perhaps a typed copy beside it
DOC_SHEET = re.compile(r"source|ledger|\blog\b|histor|audited|\bdata\b|register|reference|notes|readme|"
                       r"documentation|benchmark|peer|comparable|quotation", re.I)
MAX_BLOCK_COLUMN = 50
BLOCK_PREFIX = "CONSTANTS MOVED OUT OF FORMULAS BY eae fix"
DATA_LIST_ROWS = 3          # unread labelled numbers stacked this deep off an input sheet are a data list        # a column holding more typed numbers than this is a data block, not a place for inputs


def sig_digits(v: float) -> int:
    s = f"{abs(v):.15g}"
    if "e" in s:
        s = s.split("e")[0]
    s = s.replace(".", "").lstrip("0").rstrip("0")
    return len(s)


def distinctive(v: float) -> bool:
    """A value unlikely to be typed in two places by coincidence."""
    if v != v or v == 0:
        return False
    if float(v).is_integer():
        return not (1900 <= abs(v) <= 2100) and str(int(abs(v))) not in UNIT_CONSTANTS and sig_digits(v) >= 2
    return sig_digits(v) >= (2 if abs(v) < 1 else 3)


def _loc(m: FM.FormulaModel, s: int, r: int, c: int) -> dict:
    sc = m.sheets[s]
    return {"part": sc.part, "sheet": sc.name, "cell": f"{n_to_col(c)}{r}"}


def _ref(m: FM.FormulaModel, s: int, r: int, c: int, from_sheet: int) -> str:
    """An absolute reference to (s, r, c) as written in a formula on from_sheet."""
    a = f"${n_to_col(c)}${r}"
    if s == from_sheet:
        return a
    name = m.sheets[s].name
    q = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) else "'" + name.replace("'", "''") + "'"
    return f"{q}!{a}"


class Inputs:
    """Labelled single-value numeric inputs and what reads them, computed once per audit."""

    def __init__(self, m: FM.FormulaModel, labels):
        self.m, self.labels = m, labels
        self.rng = FM.ranges_by_sheet(m)
        self.inputs: list[tuple[int, int, int, float, str]] = []   # (sheet, row, col, value, label)
        self.read: set[tuple[int, int, int]] = set()
        self.col_counts: list[dict[int, int]] = []
        for s, sc in enumerate(m.sheets):
            consts: dict[int, list[int]] = {}
            cols: dict[int, int] = {}
            # the block `eae fix` writes (one labelled input per row) is inputs, not a column of typed data: it
            # must not hide the inputs above it in the same column
            block = min((r for (r, _c), t in labels.text[s].items() if t.startswith(BLOCK_PREFIX)), default=None)
            for (r, c) in sc.constants.keys():
                consts.setdefault(r, []).append(c)
                if block is None or r < block:
                    cols[c] = cols.get(c, 0) + 1
            self.col_counts.append(cols)
            if DOC_SHEET.search(sc.name):
                continue                          # sourced or reference values are documentation, not drivers
            pos = m.pos_index[s]
            for (r, c), v in sc.constants.items():
                row = consts[r]
                if len(row) > MAX_ROW_CONSTANTS or c != min(row) or isinstance(v, bool) or \
                        cols.get(c, 0) > MAX_BLOCK_COLUMN:
                    continue
                if any((r, cc) in pos for cc in range(1, c)) or (r, c + 1) in pos:
                    continue                      # a formula before or right after it: a calculation row
                label = labels.row_label(s, r, c)
                if not label:
                    continue
                self.inputs.append((s, r, c, float(v), label))
                if FM.is_read(m, s, r, c, self.rng):
                    self.read.add((s, r, c))

    def is_read(self, s: int, r: int, c: int) -> bool:
        return (s, r, c) in self.read or FM.is_read(self.m, s, r, c, self.rng)

    def dead(self) -> list[tuple[int, int, int, float, str]]:
        """Inputs nothing reads, on sheets named as input sheets or where other inputs are read. Off input sheets,
        a column run of DATA_LIST_ROWS or more unread labelled numbers is a data list (survey results, a price
        list), not inputs."""
        live_sheets = {s for s, *_ in self.read}
        out = [x for x in self.inputs if (x[0], x[1], x[2]) not in self.read and
               (INPUT_SHEET.search(self.m.sheets[x[0]].name) or x[0] in live_sheets)]
        at = {(s, r, c) for s, r, c, *_ in out}

        def run(s, r, c):
            up = down = 0
            while (s, r - up - 1, c) in at:
                up += 1
            while (s, r + down + 1, c) in at:
                down += 1
            return up + down + 1
        return [x for x in out if INPUT_SHEET.search(self.m.sheets[x[0]].name) or run(x[0], x[1], x[2]) <
                DATA_LIST_ROWS]

    def live(self) -> list[tuple[int, int, int, float, str]]:
        return [x for x in self.inputs if (x[0], x[1], x[2]) in self.read]

    def copies(self) -> list[tuple[tuple, tuple]]:
        """(copy, source) pairs: a typed constant that formulas read, equal to exactly one input elsewhere that
        is on an input sheet or is itself dead. The value must be distinctive (see `distinctive`)."""
        dead = {(s, r, c) for s, r, c, *_ in self.dead()}
        sources: dict[float, list[tuple]] = {}
        for x in self.inputs:
            s, r, c, v, _label = x
            if distinctive(v) and (INPUT_SHEET.search(self.m.sheets[s].name) or (s, r, c) in dead):
                sources.setdefault(v, []).append(x)
        out = []
        if not sources:
            return out
        for s, sc in enumerate(self.m.sheets):
            if INPUT_SHEET.search(sc.name) or DOC_SHEET.search(sc.name):
                continue                          # values on input or data sheets are inputs or data, not copies
            pos = self.m.pos_index[s]
            rows: dict[int, list] = {}
            typed: dict[int, int] = {}
            for (r, c), v in sc.constants.items():
                if isinstance(v, bool):
                    continue
                typed[r] = typed.get(r, 0) + 1
                if float(v) not in sources:
                    continue
                if self.col_counts[s].get(c, 0) > MAX_BLOCK_COLUMN or (s, r, c) in self.axis_cells():
                    continue                      # inside a block of typed data a match is a coincidence
                cands = [y for y in sources.get(float(v), ()) if (y[0], y[1], y[2]) != (s, r, c)]
                if len(cands) > 1:               # several inputs hold it: the one the model reads, if only one
                    cands = [y for y in cands if (y[0], y[1], y[2]) in self.read]
                if len(cands) != 1:
                    continue
                calc_row = any((r, cc) in pos for cc in (c + 1, c + 2))
                if not (calc_row or self.is_read(s, r, c)):
                    continue                      # an isolated value nothing reads or shows in a calculation
                rows.setdefault(r, []).append(((s, r, c, float(v), self.labels.row_label(s, r, c)), cands[0]))
            for r, items in rows.items():
                # a row of several typed values is a copied base row only if most of them match inputs
                if typed.get(r, 0) >= 3 and len(items) * 2 < typed[r]:
                    continue
                out.extend(items)
        return out

    def axis_cells(self) -> set[tuple[int, int, int]]:
        if not hasattr(self, "_axis_cells"):
            self._axis_cells = {(s, r, c) for s, run, _st, _al in _axes(self.m) for r, c in run}
        return self._axis_cells

    def typed_in_calc(self) -> list[tuple[int, int, int, float, str, str, str]]:
        """Non-zero typed numbers that start a row of formulas and equal what the row's formula gives when copied
        into their cell: a calculated value typed by hand. (sheet, row, col, value, label, next cell, formula)."""
        from .. import evaluator as E
        from ..formula import shift_formula
        ev = E.Evaluator(self.m, local=True)
        out = []
        for s, sc in enumerate(self.m.sheets):
            if INPUT_SHEET.search(sc.name) or DOC_SHEET.search(sc.name):
                continue
            pos = self.m.pos_index[s]
            typed_in_row: dict[int, int] = {}
            for (r, _c) in sc.constants.keys():
                typed_in_row[r] = typed_in_row.get(r, 0) + 1
            for (r, c), raw in sc.constants.items():
                try:
                    v = float(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(raw, bool) or v == 0 or typed_in_row[r] != 1 or \
                        self.col_counts[s].get(c, 0) > MAX_BLOCK_COLUMN:
                    continue                      # one typed number in an otherwise calculated row
                a = pos.get((r, c + 1))
                if a is None or (r, c + 2) not in pos or (r, c - 1) in pos:
                    continue                      # not the start of a formula row
                try:
                    w = ev.eval_copied(a, r, c)
                except Exception:                 # noqa: BLE001 - any failure: no claim
                    continue
                if not (E.is_num(w) and E.same(v, float(w))):
                    continue
                if self._self_derived(a, s, r, c, v, float(w)):
                    continue                      # the formula's inputs are derived from this very value
                fc = self.m.cells[a]
                o = fc.origin or (fc.row, fc.col)
                text = shift_formula(fc.text or "", r - o[0], c - o[1])
                if not text:
                    continue
                out.append((s, r, c, v, self.labels.row_label(s, r, c), f"{n_to_col(fc.col)}{fc.row}", text))
        return out

    def _self_derived(self, nid: int, s: int, r: int, c: int, v: float, w: float) -> bool:
        """Whether the copied formula's result moves when this typed value moves (growth rates computed from the
        actuals they would recreate): then the match proves nothing."""
        from .. import evaluator as E
        const = self.m.sheets[s].constants
        old = const[(r, c)]
        try:
            const[(r, c)] = v * 1.5 + 1
            w2 = E.Evaluator(self.m, local=True).eval_copied(nid, r, c)
        except Exception:                         # noqa: BLE001 - cannot tell: treat as derived (no claim)
            return True
        finally:
            const[(r, c)] = old
        return not (E.is_num(w2) and E.same(w, float(w2)))


def inputs_of(ctx: AuditContext) -> Inputs:
    m, labels, _checks = ctx.get("finance_checks")
    if not hasattr(ctx, "_inputs_cache"):
        ctx._inputs_cache = Inputs(m, labels)         # noqa: SLF001 - one per audit context
    return ctx._inputs_cache


def _dynamic_note(m: FM.FormulaModel) -> str:
    n = len(m.dynamic_cells)
    return (f" {n} formula cell(s) build references at run time (INDIRECT, OFFSET with computed text); a value "
            "they reach would look unread here, so each item needs a look before it is deleted.") if n else ""


@rule(id="D-INP-001", title="Every labelled input is used by the model", layer="D", axis=Axis.NUMERICAL,
      category="inputs", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A labelled input that no formula reads looks like a model driver, but changing it changes "
                "nothing. A reviewer reads it as a dead input, often with a typed copy used in its place.",
      detection="The first typed number in a row with a text label to its left, no formula before it, at most "
                "one other typed number in the row (a typed copy) and not inside a column of typed data, on "
                "sheets whose name says input/assumption/driver/parameter/scenario or where other such inputs "
                "are read. Source, ledger, history, register and benchmark sheets hold documentation, not drivers, "
                "and are skipped. An input is used when any formula or "
                "defined name reads it, directly or inside a range. Address-only arguments (ROW(A1)) do not "
                "count as use.",
      remedy="Link the model to the input, or delete it (and its label). If a typed copy is used instead, "
             "replace the copy with a link to the input (see D-INP-002).",
      false_positives="Inputs read only through INDIRECT/OFFSET text that cannot be resolved statically (the "
                      "result is then REVIEW_REQUIRED), notes typed as numbers, and inputs kept for documentation.",
      references=(FAST, ICAEW), needs=("formulas", "finance_checks"), reproduce=TRACE)
def dead_inputs(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    if len(m.read_cells) >= FM.MAX_READ_CELLS:
        return ctx.not_tested(meta, f"more than {FM.MAX_READ_CELLS} single cells are read; the read set was capped")
    inp = inputs_of(ctx)
    capped = [sc.name for sc in m.sheets if sc.constants_capped]
    dead = inp.dead()
    copies = {(src[0], src[1], src[2]): cp for cp, src in inp.copies()}
    ev = []
    for s, r, c, v, label in dead:
        cp = copies.get((s, r, c))
        note = f"label '{label[:80]}'; no formula or name reads it"
        if cp:
            note += f"; the typed copy at {_ref(m, cp[0], cp[1], cp[2], s).replace('$', '')} is used instead"
        ev.append(Evidence("cell", _loc(m, s, r, c), f"{v:g}", "read by the model", note))
    tail = (f" Constants on {', '.join(capped)} were capped, so inputs there were not all seen." if capped else "")
    if ev:
        status = Status.REVIEW_REQUIRED if m.dynamic_cells else Status.WARN
        return ctx.make(meta, status, f"{len(ev)} labelled input(s) that no formula reads (of {len(inp.inputs)} "
                        "labelled single-value inputs)." + _dynamic_note(m) + tail, ev)
    if capped:
        return ctx.make(meta, Status.INCONCLUSIVE, "No unused inputs among those seen." + tail)
    return ctx.passed(meta, f"All {len(inp.inputs)} labelled single-value inputs are read by the model.")


@rule(id="D-INP-002", title="Inputs are linked, not typed again", layer="D", axis=Axis.NUMERICAL,
      category="inputs", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A calculation that uses a typed copy of an input stops following the input: change the input "
                "and the model silently keeps the old value.",
      detection="A numeric constant that formulas read, outside input sheets, whose value equals exactly one "
                "labelled input that is on an input sheet or is itself unread (D-INP-001). Only values unlikely to "
                "match by coincidence count: non-integers with two or more significant digits, integers with three "
                "or more (years excluded).",
      remedy="Replace the copy with a link to the input (`eae fix` does this when the match is unique: the value "
             "stays the same, so no result changes).",
      false_positives="Two inputs that are genuinely independent but happen to hold the same value today.",
      references=(FAST, ICAEW), needs=("formulas", "finance_checks"), reproduce=TRACE)
def typed_copies(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    inp = inputs_of(ctx)
    ev = []
    for (s, r, c, v, _label), (ys, yr, yc, _yv, ylabel) in inp.copies():
        ev.append(Evidence("cell", _loc(m, s, r, c), f"typed {v:g}",
                           f"={_ref(m, ys, yr, yc, s)}",
                           f"same value as the input '{ylabel[:60]}' at {_ref(m, ys, yr, yc, -1).replace('$', '')}; "
                           "link it so the model follows the input"))
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} typed copy(ies) of an input used in its place.", ev)
    return ctx.passed(meta, "No typed copy of an input is used in its place (unique, distinctive matches only).")


@rule(id="D-INP-003", title="No calculated values typed by hand", layer="D", axis=Axis.NUMERICAL,
      category="inputs", severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="A number typed where the row calculates (the first period of a row of formulas) stops following "
                "its inputs; if they change, this period silently keeps the old figure.",
      detection="A non-zero typed number that starts a row of formulas (outside input, source and data sheets) "
                "and equals, to 1e-9, what the next cell's formula gives when copied into it, evaluated with the "
                "workbook's stored values. Only exact reproductions are reported: typed actuals and timeline "
                "starts differ from the copied formula and are not.",
      remedy="Replace the typed number with the row's formula (`eae fix` does this: the value stays the same).",
      false_positives="A deliberate hard-coded override that happens to equal the formula today.",
      references=(FAST, ICAEW), needs=("formulas", "finance_checks"), reproduce=TRACE)
def typed_in_calc(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    inp = inputs_of(ctx)
    copied = {(cp[0], cp[1], cp[2]) for cp, _src in inp.copies()}
    ev = [Evidence("cell", _loc(m, s, r, c), f"typed {v:g}", f"={text}",
                   f"label '{label[:60]}'; the row's formula (as in {nxt}) gives the same value here")
          for s, r, c, v, label, nxt, text in inp.typed_in_calc() if (s, r, c) not in copied]
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} calculated value(s) typed by hand where the row's formula "
                        "gives the same number.", ev)
    return ctx.passed(meta, "No typed value equals what its row's formula would give in its place.")


# ------------------------------------------------------------------------------------------------ sensitivities
MAX_AXIS = 50              # a longer equal-step run is a data column, not a sensitivity axis
MIN_AXIS = 5


def _axes(m: FM.FormulaModel):
    """Runs of >= 5 typed numbers in a row or column with one equal, non-zero step, heading a block of formulas
    (the cells next to the run, along the other axis, are formulas). Yields (sheet, cells, step, along).

    Walks the packed (row << 14 | col) keys: a run is followed only from its first cell, so nothing per cell is
    kept, and runs longer than MAX_AXIS (data columns, not an axis) are left after MAX_AXIS + 1 steps."""
    shift = FM.CellMap._SHIFT
    last_col = (1 << shift) - 1
    for s, sc in enumerate(m.sheets):
        pos = m.pos_index[s]
        d = sc.constants.packed()
        for k in d:
            for step, along in ((1, "row"), (1 << shift, "column")):
                if k - step in d and (step != 1 or k & last_col):
                    continue                      # not the first cell of its run
                run = [k]
                while run[-1] + step in d and len(run) <= MAX_AXIS and (step != 1 or run[-1] & last_col != last_col):
                    run.append(run[-1] + step)
                if not MIN_AXIS <= len(run) <= MAX_AXIS:
                    continue
                vals = [float(d[x]) for x in run]
                steps = {round(b - a, 12) for a, b in zip(vals, vals[1:])}
                if len(steps) != 1 or 0 in steps:
                    continue
                if all(float(v).is_integer() for v in vals) and abs(next(iter(steps))) == 1:
                    continue                      # years, periods or case numbers: a timeline, not a sensitivity
                cells = [(x >> shift, x & last_col) for x in run]
                # the block: cells one step across (below a row axis, right of a column axis) are formulas
                nx, ny = (1, 0) if along == "row" else (0, 1)
                if sum(1 for (rr, cc) in cells if (rr + nx, cc + ny) in pos) < len(cells) - 1:
                    continue
                yield s, cells, steps.pop(), along


@rule(id="D-SENS-001", title="Sensitivity axes are tied to the base inputs", layer="D", axis=Axis.FINANCIAL,
      category="sensitivities", severity=Severity.MINOR, confidence=Confidence.MEDIUM,
      rationale="A sensitivity table whose axis values are typed stays centred on the old base case when the "
                "input changes: the 'base' column no longer shows the base.",
      detection="A run of five or more typed numbers with one equal step heading a block of formulas (a "
                "sensitivity grid; whole-number runs with step 1 are timelines and are skipped). Flagged when its "
                "centre equals exactly one labelled input the model reads: the axis shows the base case today "
                "but will not follow it. Axes centred on no input value (relative shocks) are counted only.",
      remedy="Link the centre to the base input (`eae fix` does this when the value is equal and the match "
             "unique), then write the other axis values as the centre plus or minus the step.",
      false_positives="Axes that are meant to be fixed (a standard grid independent of the base case).",
      references=(ICAEW,), needs=("formulas", "finance_checks"), reproduce=TRACE)
def sensitivity_axes(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    inp = inputs_of(ctx)
    by_val: dict[float, list[tuple]] = {}
    for x in inp.live():                          # an input the model reads: the base case the axis should show
        by_val.setdefault(x[3], []).append(x)
    ev, n, loose = [], 0, 0
    for s, run, step, along in _axes(m):
        n += 1
        mid = run[len(run) // 2]
        v = float(m.sheets[s].constants[mid])
        cands = [y for y in by_val.get(v, ()) if (y[0], y[1], y[2]) != (s, *mid) and
                 not (y[0] == s and y[1:3] in run)] if distinctive(v) else []
        first, last = run[0], run[-1]
        rng = f"{n_to_col(first[1])}{first[0]}:{n_to_col(last[1])}{last[0]}"
        if len(cands) == 1:
            ys, yr, yc, _yv, ylabel = cands[0]
            ev.append(Evidence("cell", _loc(m, s, *mid), f"typed {v:g} (centre of the {along} axis {rng}, step "
                               f"{step:g})", f"={_ref(m, ys, yr, yc, s)}",
                               f"equals the input '{ylabel[:60]}'; link the centre, then write the others as the "
                               "centre plus or minus the step"))
        else:
            loose += 1
    other = (f" {loose} typed axis(es) whose centre equals no single input the model reads (relative shocks or "
             "fixed grids) are not flagged." if loose else "")
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} sensitivity axis(es) centred on a base input's value but "
                        "typed rather than linked." + other, ev)
    if n == 0:
        return ctx.not_applicable(meta, "No sensitivity grid with a typed, evenly stepped axis was found.")
    return ctx.passed(meta, "No typed sensitivity axis is centred on a base input's value." + other)


# ------------------------------------------------------------------------------------------------ defined names
_ERR_NAME = re.compile(r"^\s*=?\s*#(REF!|NAME\?|VALUE!|N/A|NULL!|DIV/0!)\s*$|#REF!")


@rule(id="C-NAME-001", title="No broken defined names are left unused", layer="C", axis=Axis.NUMERICAL,
      category="names", severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="A defined name that refers to #REF!, #NAME? or another error, to a missing sheet or to an "
                "undefined name is broken; hidden ones are invisible in Name Manager's default view yet show in "
                "any review tool. One that no formula uses is clutter that a reviewer still counts.",
      detection="Every definedName in xl/workbook.xml is checked: its text is an error value or contains #REF!, or "
                "the formula graph cannot resolve it (missing sheet, undefined name, missing table). Names that a "
                "formula reaches, directly or through other names, are left to D-REF-001 (FAIL there); the unused "
                "ones are reported here.",
      remedy="Delete the unused broken names (`eae fix` does this): Formulas > Name Manager, filter 'Names with "
             "Errors'.",
      false_positives="Names Excel writes for newer functions when an older version saves the file "
                      "(_xlfn.SUMIFS = #NAME?) are harmless to recalculation but still read as broken.",
      references=(SML_REF,), needs=("workbook", "formulas"), reproduce="unzip -p {file} xl/workbook.xml | "
      "grep -o '<definedName[^<]*</definedName>'")
def broken_names(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if not wb.defined_names:
        return ctx.not_applicable(meta, "The workbook defines no names.")
    m = ctx.get("formulas")
    used = FM.name_users(m)
    unresolved = {u.node: u.detail for u in m.unresolved if u.sheet < 0}
    nodes = dict(m.name_nodes)
    ev, in_use = [], 0
    for name, text, local in wb.defined_names:
        scope = None
        if local is not None and local.isdigit() and int(local) < len(wb.sheets):
            scope = m.sheet_index.get((wb.sheets[int(local)].name or "").lower())
        nid = nodes.get((scope, name.upper()))
        why = ("the definition is an error value" if _ERR_NAME.search(text or "") else unresolved.get(nid))
        if not why:
            continue
        if nid is not None and nid in used:
            in_use += 1
            continue
        ev.append(Evidence("part", {"part": wb.part, "name": name}, f"{name} = {text[:80]}",
                           "a name that resolves", f"{why}; no formula or name uses it: delete it"))
    used_note = f" {in_use} broken name(s) used by formulas are reported under D-REF-001." if in_use else ""
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} broken defined name(s) that nothing uses.{used_note}", ev)
    return ctx.passed(meta, f"No unused broken name among {len(wb.defined_names)} defined name(s).{used_note}")
