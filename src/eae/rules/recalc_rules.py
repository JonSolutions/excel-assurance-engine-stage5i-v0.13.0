"""Stage 4: independent recalculation compared with the values Excel stored (E-REC-001).

Each formula cell is evaluated on its own, reading every other formula cell at the value the file stores for it.
That makes every finding self-contained and reproducible: "with the inputs this file shows, this formula gives X,
but the file shows Y". If every formula agrees with its stored inputs, the stored values are consistent as a whole.

Only constructs the evaluator reproduces exactly are evaluated; everything else is counted as unverified and named,
so partial coverage is INCONCLUSIVE, never PASS.
"""
from __future__ import annotations

from collections import Counter

from .. import evaluator as E
from .. import formulas as FM
from ..context import AuditContext
from ..formula import n_to_col, shift_area
from ..functions import VOLATILE
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from ._common import SML_REF
from .formula_rules import _ev, _formula_text

TIME_OR_ENV = VOLATILE - {"OFFSET", "INDIRECT"}
# Functions where LibreOffice is known to differ from Excel (number-format strings, address text, filtered-row
# handling, text-to-number coercion in AVERAGEA). Agreement with Excel's stored value still counts as
# corroboration; a disagreement is not informative and is reported as "not verified", not REVIEW_REQUIRED.
LO_DIVERGENT = {"TEXT", "DOLLAR", "FIXED", "ADDRESS", "SUBTOTAL", "AGGREGATE", "AVERAGEA", "CELL", "INFO"}
MS_RECALC = "Microsoft Learn: Change formula recalculation, iteration, or precision in Excel"
MAX_FINDINGS = 200


def _inputs(m: FM.FormulaModel, ev: E.Evaluator, nid: int, limit: int = 8) -> str:
    """Stored values of the direct cell precedents (what a reviewer needs to redo the arithmetic)."""
    out = []
    for p in m.adj[nid]:
        label = m.node_label[p]
        if p < len(m.cells):
            try:
                out.append(f"{label}={E.show(ev.stored(p))}")
            except E.Unsupported:
                out.append(f"{label}=(no stored value)")
        else:
            out.append(label)
        if len(out) >= limit:
            out.append("...")
            break
    return ", ".join(out)


def _constant_inputs(m: FM.FormulaModel, ev: E.Evaluator, nid: int, limit: int = 8) -> str:
    """Values of constant cells the formula reads directly (single-cell references only)."""
    fc = m.cells[nid]
    p = m.parsed.get(fc.text or "")
    if p is None or not p.ok:
        return ""
    dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
    out = []
    for ref in p.refs:
        if ref.area is None or not ref.area.single or ref.book:
            continue
        a = shift_area(ref.area, dr, dc)
        if a is None:
            continue
        s = m.sheet_index.get(ref.sheet.lower()) if ref.sheet else fc.sheet
        if s is None or m.pos_index[s].get((a.r1, a.c1)) is not None:
            continue
        try:
            v = ev.constant(s, a.r1, a.c1)
        except E.Unsupported:
            continue
        prefix = f"{m.sheets[s].name}!" if s != fc.sheet else ""
        out.append(f"{prefix}{n_to_col(a.c1)}{a.r1}={E.show(v)}")
        if len(out) >= limit:
            break
    return ", ".join(out)


def _digits(raw: str) -> int:
    """Significant digits written in a stored number ('396.8651707' -> 10, '0.12206927895361819' -> 17)."""
    mant = raw.strip().lstrip("+-").split("e")[0].split("E")[0].replace(".", "").lstrip("0")
    return len(mant.rstrip("0"))


def stored_precision(m: FM.FormulaModel) -> int | None:
    """Significant digits the saving application kept, when it rounded stored results below double precision.

    Excel writes up to 17 significant digits. When at least 50 non-integer stored results exist, 80 % of them have
    at most N digits (8 <= N <= 12) and at least a fifth have exactly N, the file was saved with N-digit results;
    returns N. Otherwise None. (80 %, not all: a copy where `eae fix` refreshed some results at full precision is
    still recognised; only results with at most N digits are compared loosely.)"""
    counts: Counter = Counter()
    for fc in m.cells:
        raw = fc.cached
        if fc.cached_type not in ("n", "", None) or not raw or ("." not in raw and "e" not in raw.lower()):
            continue
        counts[_digits(raw)] += 1
    total = sum(counts.values())
    if total < 50:
        return None
    run = 0
    for d in sorted(counts):
        run += counts[d]
        if run >= 0.8 * total:
            # a rounding writer leaves many results at exactly N digits; short decimals alone (0.05) are not that
            return d if 8 <= d <= 12 and counts[d] >= 0.2 * total else None
    return None


def _downstream(rev: dict[int, list[int]], nid: int, n_cells: int, cap: int = 100_000) -> int:
    seen, stack, n = {nid}, list(rev.get(nid, ())), 0
    while stack and n < cap:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        n += x < n_cells
        stack.extend(rev.get(x, ()))
    return n


@rule(id="E-REC-001", title="Stored formula results match an independent recalculation", layer="E",
      axis=Axis.NUMERICAL, category="recalculation", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Viewers, previews, importers and printed copies show the values stored in the file, not freshly "
                "calculated ones. A stored result that does not follow from its formula and stored inputs means the "
                "numbers a reader sees are stale or were edited by something other than Excel's calculation.",
      detection="Every formula cell with a stored value is evaluated by the engine's own evaluator with every "
                "other formula cell read at its stored value, and compared with the stored result (numbers within "
                "1e-9 relative; when the application that saved the file rounded 80 % of stored results to N <= 12 "
                "significant digits, results with at most N digits are compared within 10^-(N-4) and counted "
                "separately). The evaluator implements a measured subset of Excel semantics and raises "
                "'unsupported' for anything it cannot reproduce exactly (volatile functions, multi-cell arrays, "
                "3-D and external references, unimplemented functions or TEXT formats, unsorted approximate "
                "lookups, ...). Its agreement with Excel is measured in the test suite against Excel-computed "
                "results in the real-file corpus.",
      remedy="Open the workbook in Excel, recalculate fully (Ctrl+Alt+F9) with automatic calculation on, and save. "
             "If the stored values were typed over formula results by another tool, fix that tool.",
      false_positives="A workbook saved with manual calculation or 'precision as displayed' can legitimately store "
                      "values that differ from a full recalculation; the finding notes these settings when present.",
      references=(SML_REF, MS_RECALC), needs=("formulas", "workbook"),
      reproduce="eae trace {file} '<sheet>!<cell>'  (shows the formula, stored value and inputs)")
def recalculation(ctx: AuditContext, meta):
    m: FM.FormulaModel = ctx.get("formulas")
    wb = ctx.get("workbook")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    calc = wb.calc_pr
    iterate = calc.get("iterate") in ("1", "true")
    settings = []
    if calc.get("calcMode") == "manual":
        settings.append("calculation mode is manual (calcPr calcMode=\"manual\"), a common cause of stale values")
    if calc.get("fullPrecision") in ("0", "false"):
        settings.append("'precision as displayed' is on (calcPr fullPrecision=\"0\"); stored values are rounded to "
                        "their display format, which this check does not model")
    if calc.get("fullCalcOnLoad") in ("1", "true"):
        settings.append("calcPr fullCalcOnLoad=\"1\": Excel recalculates on open, but other readers show the stored "
                        "values")

    ev = E.Evaluator(m, deadline=ctx.deadline, local=True)
    no_engine: dict[int, str] = {}       # cells neither engine may judge
    for comp in m.sccs:
        for nid in comp:
            no_engine[nid] = "member of a circular reference" + (" (iterative calculation)" if iterate else "")
    for nid in m.self_loops:
        no_engine[nid] = "refers to its own cell"
    if calc.get("fullPrecision") in ("0", "false"):
        for nid in range(len(m.cells)):
            no_engine[nid] = "'precision as displayed' is on"
    volatile: set[int] = set()
    for nid, fc in enumerate(m.cells):
        p = m.parsed.get(fc.text or "")
        vol = sorted(set(p.funcs) & TIME_OR_ENV) if p is not None and p.ok else []
        if vol and nid not in no_engine:
            no_engine[nid] = f"volatile function {vol[0]} (value depends on when/where it is calculated)"
            volatile.add(nid)
    ev.skip.update(no_engine)
    lo_unusable: dict[int, str] = {}
    for nid, _txt in m.external_refs:
        if nid < len(m.cells):
            lo_unusable[nid] = "reads another workbook (LibreOffice is run with link updates disabled)"
    for nid, fc in enumerate(m.cells):
        p = m.parsed.get(fc.text or "")
        if p is None or not p.ok or nid in lo_unusable:
            continue
        if any(f.startswith("_XLL.") or "!" in f for f in p.raw_funcs.values()) or \
                any(k.startswith("_XLL.") for k in p.funcs):
            lo_unusable[nid] = "calls an add-in function"
        else:
            div = sorted(set(p.funcs) & LO_DIVERGENT)
            if div:
                lo_unusable[nid] = f"LibreOffice is known to differ from Excel for {div[0]}"

    # Pass 1: built-in evaluator, each cell from its stored inputs -------------------------------------------
    precision = stored_precision(m)
    # A file whose stored results were rounded to N significant digits cannot be compared at 1e-9: its stored
    # inputs carry rounding of 10^-N, which division and subtraction amplify. Within 10^-(N-4) relative, a result
    # is counted as matching the file's own precision (and counted separately in the message).
    loose = 10.0 ** -(precision - 4) if precision else None
    within_precision = 0
    stored: dict[int, object] = {}
    py_match: set[int] = set()
    py_diff: dict[int, object] = {}
    py_why: dict[int, str] = {}
    for nid, fc in enumerate(m.cells):
        try:
            cv = E.cached_value(fc, m.shared_strings)
        except E.Unsupported as exc:
            py_why[nid] = str(exc)
            continue
        if cv is None:
            continue
        stored[nid] = cv
        try:
            v = ev.check(nid)
        except E.Unsupported as exc:
            py_why[nid] = str(exc).split(" (")[0] if nid not in no_engine else no_engine[nid]
            continue
        except RecursionError:
            py_why[nid] = "formula nesting too deep for the evaluator"
            continue
        if E.same_stored(fc, cv, v):
            py_match.add(nid)
        elif loose and E.is_num(cv) and E.is_num(v) and not isinstance(cv, bool) and not isinstance(v, bool) \
                and _digits(fc.cached or "") <= precision and abs(cv - v) <= loose * max(abs(cv), abs(v)):
            py_match.add(nid)
            within_precision += 1
        else:
            py_diff[nid] = v
    if not stored and not py_why:
        return ctx.not_applicable(meta, f"None of the {len(m.cells)} formula cells has a stored value, so there is "
                                  "nothing to compare (the file was probably written by a library that does not "
                                  "calculate). Values will appear only after an application recalculates.")

    # Pass 2: LibreOffice, only when something is unverified or a difference needs corroboration ---------------
    lo_vals: dict[int, object] = {}
    lo_note = ""
    lo_run = None
    if py_diff or py_why:
        f = ctx.fact("second_engine")
        if f.state == "ok":
            lo_run, lo_results = f.value
            for nid in stored:
                fc = m.cells[nid]
                lv = lo_results.get((m.sheets[fc.sheet].name.lower(), fc.row, fc.col))
                if lv == E.NAME:
                    # LibreOffice gives #NAME? for a function or name it does not know (FILTER before 24.8, add-in
                    # functions): that confirms nothing, even when the file also stores #NAME?
                    lo_unusable.setdefault(nid, "LibreOffice does not recognise a function or name in it (#NAME?)")
                elif lv is not None:
                    lo_vals[nid] = lv
            lo_note = f"{lo_run.version} ({lo_run.isolation})"     # no timing: report.json stays deterministic
        else:
            lo_note = f"LibreOffice not used: {f.reason}"
    lo_differs = {nid for nid, lv in lo_vals.items()
                  if nid not in no_engine and not E.same_stored(m.cells[nid], stored[nid], lv)}

    def lo_root(nid: int) -> bool:
        # a cell that reads a RAND/NOW cell is not a root: LibreOffice drew its own random numbers
        return not any(q in lo_differs or q in volatile for q in FM.precedents(m, nid))

    fails, disputes, reviews, lo_only_noise = [], [], [], []
    lo_verified: set[int] = set()
    unverified: Counter = Counter()
    examples: dict[str, int] = {}
    downstream_of_review = 0
    excluded = 0
    for nid in stored.keys() | py_why.keys():
        if nid in volatile:
            excluded += 1           # any stored value is legitimate: it is whatever the clock/RNG gave at save time
        elif nid in py_diff:
            lv = lo_vals.get(nid)
            if lv is not None and nid not in lo_differs:
                disputes.append(nid)        # LibreOffice reproduces the stored value: our evaluator is suspect
            else:
                fails.append(nid)
        elif nid in py_match:
            if nid in lo_differs and lo_root(nid) and nid not in lo_unusable:
                lo_only_noise.append(nid)
        elif nid in lo_vals and nid not in no_engine and nid in stored:
            if nid not in lo_differs:
                lo_verified.add(nid)
            elif nid in lo_unusable:
                r = f"{py_why.get(nid, 'not evaluated')}; LibreOffice result not usable: {lo_unusable[nid]}"
                unverified[r] += 1
                examples.setdefault(r, nid)
            elif lo_root(nid):
                reviews.append(nid)
            elif "time budget" in py_why.get(nid, ""):
                # the built-in evaluator ran out of time before this cell: a LibreOffice difference here is not a
                # cell 'the evaluator cannot reproduce', only one nobody has checked yet
                r = "not evaluated within the time budget; LibreOffice differs (unconfirmed)"
                unverified[r] += 1
                examples.setdefault(r, nid)
            elif any(q in volatile for q in FM.precedents(m, nid)):
                r = ("LibreOffice differs, but the cell reads a time/random function (LibreOffice drew its own "
                     "values)")
                unverified[r] += 1
                examples.setdefault(r, nid)
            else:
                downstream_of_review += 1
                r = "LibreOffice differs, but only downstream of another reported difference"
                unverified[r] += 1
                examples.setdefault(r, nid)
        else:
            r = py_why.get(nid, "not evaluated")
            unverified[r] += 1
            examples.setdefault(r, nid)

    rev: dict[int, list[int]] = {}
    for a, lst in enumerate(m.adj):
        for b in lst:
            rev.setdefault(b, []).append(a)
    out: list[Evidence] = []

    def cell_note(nid: int, head: str) -> str:
        note = f"formula {_formula_text(m.cells[nid])}; {head}"
        ins = _inputs(m, ev, nid)
        consts = _constant_inputs(m, ev, nid)
        if ins:
            note += f"; formula-cell inputs (stored): {ins}"
        if consts:
            note += f"; constant inputs: {consts}"
        down = _downstream(rev, nid, len(m.cells))
        if down:
            note += f"; {down} formula cell(s) read this value directly or indirectly"
        if settings:
            note += "; " + "; ".join(settings)
        return note

    for nid in sorted(fails)[:MAX_FINDINGS]:
        lv = lo_vals.get(nid)
        corr = ((f"LibreOffice full recalculation also gives {E.show(lv)}" if E.same(lv, py_diff[nid]) else
                 f"LibreOffice full recalculation gives {E.show(lv)} (it also recalculates the inputs)")
                if lv is not None else
                ("LibreOffice gave no value for this cell" if lo_run else lo_note or "LibreOffice not needed"))
        out.append(_ev(m, nid, E.show(stored[nid]), E.show(py_diff[nid]),
                       cell_note(nid, f"recalculated from the stored inputs by the built-in evaluator: "
                                      f"{E.show(py_diff[nid])}; {corr}")))
    for nid in sorted(reviews)[:MAX_FINDINGS]:
        out.append(_ev(m, nid, E.show(stored[nid]), E.show(lo_vals[nid]),
                       cell_note(nid, f"not reproducible by the built-in evaluator ({py_why.get(nid, '?')}); "
                                      f"LibreOffice full recalculation gives {E.show(lo_vals[nid])}. LibreOffice is "
                                      "not Excel: confirm in Excel before treating this as a defect")))
    for nid in sorted(disputes)[:MAX_FINDINGS]:
        out.append(_ev(m, nid, E.show(stored[nid]), E.show(py_diff[nid]),
                       cell_note(nid, f"built-in evaluator gives {E.show(py_diff[nid])}, but LibreOffice reproduces "
                                      "the stored value; the engines disagree, so this is not reported as a defect")))
    for r, n in unverified.most_common(25):
        nid = examples.get(r)
        ex = f" e.g. {m.node_label[nid]} {_formula_text(m.cells[nid])}" if nid is not None else ""
        out.append(Evidence("file", {}, f"{n} cell(s): {r}", note=f"not verified by either engine{ex}"))
    if len(unverified) > 25:
        out.append(Evidence("file", {}, f"{sum(n for _, n in unverified.most_common()[25:])} more cell(s) "
                            f"for {len(unverified) - 25} other reason(s)", note="not verified by either engine"))
    for nid in sorted(lo_only_noise)[:20]:
        out.append(_ev(m, nid, E.show(stored[nid]), E.show(lo_vals[nid]),
                       note=f"formula {_formula_text(m.cells[nid])}; the built-in evaluator reproduces the stored "
                            "value but LibreOffice does not; recorded as a LibreOffice difference, not a workbook "
                            "defect"))

    n_unv = sum(unverified.values())
    with_value = len(stored)
    coverage = (f"{len(py_match) + len(py_diff)} of {with_value} stored results recalculated by the built-in "
                f"evaluator" + (f", {len(lo_verified)} more confirmed by LibreOffice" if lo_verified else "")
                + (f", {len(reviews)} where only LibreOffice disagrees" if reviews else "")
                + (f", {n_unv} not verified" if n_unv else "")
                + (f" ({within_precision} of the recalculated results match only within the {precision} significant "
                   f"digits this file stores, so they are compared at {loose:g} relative)" if within_precision
                   else "")
                + (f", {excluded} excluded because they use a time/random/environment function (TODAY, NOW, "
                   "RAND, ...) whose stored value is whatever it was when the file was saved" if excluded else "")
                + (f"; {len(m.cells) - with_value - len(py_why.keys() - stored.keys())} formula cell(s) have no "
                   "stored value" if len(m.cells) > with_value + len(py_why.keys() - stored.keys()) else ""))
    engine = f" Second engine: {lo_note}." if lo_note else ""
    if fails:
        more = f" (first {MAX_FINDINGS} listed)" if len(fails) > MAX_FINDINGS else ""
        return ctx.make(meta, Status.FAIL, f"{len(fails)} formula cell(s) store a value that does not follow from "
                        f"the formula and its stored inputs{more}. Coverage: {coverage}.{engine}", out)
    if reviews:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"LibreOffice disagrees with {len(reviews)} stored result(s) "
                        f"the built-in evaluator cannot reproduce. Coverage: {coverage}.{engine}", out)
    if disputes or n_unv:
        why = []
        if disputes:
            why.append(f"{len(disputes)} cell(s) where the two engines disagree")
        if n_unv:
            why.append(f"{n_unv} cell(s) not verified by either engine")
        return ctx.make(meta, Status.INCONCLUSIVE, f"No confirmed disagreement, but {' and '.join(why)}. "
                        f"Coverage: {coverage}.{engine}", out, reason="; ".join(why))
    return ctx.passed(meta, f"Every stored formula result was reproduced independently. Coverage: {coverage}."
                      f"{engine}", out)
