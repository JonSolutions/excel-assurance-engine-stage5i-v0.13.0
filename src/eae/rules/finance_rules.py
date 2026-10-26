"""Stage 5: financial-model controls and statement integrity.

Labels only decide where to look; every finding rests on the formulas and values: dependency analysis, fault
injection on in-memory copies, and recomputation with the engine's evaluator.
"""
from __future__ import annotations

import time
from collections import Counter

from .. import evaluator as E
from .. import formulas as FM
from ..context import AuditContext
from ..finance import controls as C
from ..formula import n_to_col
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from .formula_rules import _ev, _formula_text

ICAEW = "ICAEW Financial Modelling Code (2nd edition), section on checks and controls"
FAST = "FAST Standard 02c, section on error checks"
TOLERANCE_WARN = 0.01      # a tolerance above 1 % of the compared amounts can hide real errors


def _checks(ctx: AuditContext):
    """(model, labels, checks), built once per audit by the 'finance_checks' provider."""
    return ctx.get("finance_checks")


def _where(m, nid: int) -> str:
    fc = m.cells[nid]
    return f"{m.sheets[fc.sheet].name}!{n_to_col(fc.col)}{fc.row}"


def _fault_note(f: C.Fault) -> str:
    where = "read by both sides" if f.side == "both" else f"{f.side} side"
    return (f"{f.cell} ({where}) {E.show(f.original)} -> {E.show(f.injected)}: check gives "
            f"{E.show(f.result)}{' (detected)' if f.detected else ' (NOT detected)'}")


@rule(id="F-CTL-001", title="The model's checks can actually fail (control effectiveness)", layer="F",
      axis=Axis.FINANCIAL, category="controls", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A check that compares a value with itself, with a copy of itself, or with a tolerance wider than "
                "the amounts involved shows 'OK' whatever the model does. It gives false assurance.",
      detection="Checks are formulas that compare two quantities and are labelled as checks or return OK/Error "
                "text. A check that compares a cell with itself, or two cells that are copies of the same cell, "
                "cannot fail. Otherwise each compared side is evaluated separately, recording every input cell "
                "(constant or blank) it reads, and faults are injected into in-memory copies: one input at a time "
                "is raised by 50 % (at least +1), and lowered by the same amount if raising it changed nothing, "
                "and the check is recomputed, inputs read by only one side first, then inputs read by both. A check that no injected fault can change is ineffective; when both "
                "sides read the same inputs it is reported as two computations of the same quantity. A check that "
                "currently reports an error has shown it can fail. A check that currently returns its own 'N/A' "
                "outcome (IF(debt=0,\"N/A\",...)) is not applicable in that period and is counted, not tested. Typed 'OK' statuses next to check formulas are "
                "reported as manual statuses. Before any fault is injected, a check whose two sides are the same "
                "sum of the same cells once every linear formula they read is written out (differing at most by a "
                "constant, such as a tolerance) is proved unable to fail by algebra. Faults are spread across a "
                "register (one per distinct value of a column), and a fault counts only if it changed a formula "
                "the check reads.",
      remedy="Compare independently derived quantities (e.g. assets vs liabilities + equity, a register total vs "
             "the statement line), use a tolerance in proportion to rounding, and compute every status.",
      false_positives="Check discovery uses labels and OK/Error strings; an unlabelled check is not found (so not "
                      "assessed). The +50 % fault may be absorbed by deliberate caps or MIN/MAX logic; the evidence "
                      "lists every fault so this can be judged.",
      references=(ICAEW, FAST), needs=("formulas", "finance_checks"),
      reproduce="eae trace {file} '<sheet>!<cell>'  (then change one listed input on a copy in Excel)")
def control_effectiveness(ctx: AuditContext, meta):
    m, labels, checks = _checks(ctx)
    manual = C.manual_statuses(m, labels, checks)
    if not checks and not manual:
        return ctx.not_applicable(meta, "No check formulas were found (formulas comparing two amounts that are "
                                  "labelled as checks or return OK/Error text).")
    # 90 s, or up to a third of the audit's remaining time budget (which grows with the file) when that is more
    now = time.monotonic()
    deadline = min(ctx.deadline, now + min(600.0, max(90.0, (ctx.deadline - now) / 3)))
    fails, warns, untested, effective, inactive = [], [], [], [], 0
    analysed = 0
    verdicts: Counter = Counter()
    shared = E.Evaluator(m)            # checks share precedents (register totals): evaluate each once
    shared.deps = {}
    todo = checks[:C.MAX_CHECKS]
    # algebra first: checks whose sides are the same sum of the same cells need no fault injection, and settling
    # them first leaves the time for the checks that do
    # (a check that reads a whole simulation is too large for algebra: evaluating it alone can take the time of many
    # small checks, so it waits for its turn below)
    cost = {c.nid: C.cone_size(m, c.nid) for c in todo}
    proved = {chk.nid: r for chk in todo
              if cost[chk.nid] < C.CONE_CAP and time.monotonic() < deadline
              and (r := C.prove(m, chk, shared)) is not None}
    left = len(todo) - len(proved)
    # cheapest first: a check that reads a whole simulation is evaluated last, so it cannot use up the time of the
    # many small checks; the ones the time does not reach are listed and charged in the fix plan
    order = [c for c in todo if c.nid in proved] + sorted((c for c in todo if c.nid not in proved),
                                                          key=lambda c: cost[c.nid])
    for chk in order:
        now = time.monotonic()
        if now > deadline:
            break
        analysed += 1
        r = proved.get(chk.nid)
        if r is None:
            # a fair share of what is left (at least 10 s), so one check on a large register cannot starve the rest
            share = min(deadline, now + max(10.0, (deadline - now) / max(left, 1)))
            left -= 1
            r = C.analyse(m, chk, share, shared)
        verdicts[r.verdict] += 1
        fc = m.cells[chk.nid]
        head = f"check '{chk.label}'" if chk.label else "check"
        if r.verdict in ("equivalent", "copy", "ineffective"):
            note = f"{head}: {r.detail}"
            if r.faults:
                note += "; faults: " + "; ".join(_fault_note(f) for f in r.faults)
            fails.append(_ev(m, chk.nid, _formula_text(fc), "a check that fails when one side is wrong", note))
        elif r.verdict == "inactive":
            inactive += 1
        elif r.verdict == "untestable":
            untested.append(_ev(m, chk.nid, _formula_text(fc), note=f"{head}: not tested: {r.detail}"))
        else:
            effective.append(chk.nid)
            if r.tolerance_ratio is not None and r.tolerance_ratio > TOLERANCE_WARN:
                warns.append(_ev(m, chk.nid, _formula_text(fc), f"tolerance at most {TOLERANCE_WARN:.0%} of the "
                                 "compared amounts", f"{head}: tolerance is {r.tolerance_ratio:.1%} of the larger "
                                 "compared amount; faults: " + "; ".join(_fault_note(f) for f in r.faults)))
    for s, r_, c, text, beside in manual:
        loc = {"part": m.sheets[s].part, "sheet": m.sheets[s].name, "cell": f"{n_to_col(c)}{r_}"}
        ev = Evidence("cell", loc, f"typed text '{text}'", "a computed status",
                      "status typed as a constant" + (" next to check formulas" if beside else
                                                      " in a row or column labelled as a check"))
        (fails if beside else warns).append(ev)
    skipped = len(checks) - analysed
    rest = (order + checks[len(order):])[analysed:]
    for chk in rest:
        fc = m.cells[chk.nid]
        head = f"check '{chk.label}'" if chk.label else "check"
        why = "the check limit" if analysed >= C.MAX_CHECKS else "the time limit"
        untested.append(_ev(m, chk.nid, _formula_text(fc), note=f"{head}: not tested: {why} was reached before "
                            "its turn (checks are tested cheapest first; this one depends on "
                            f"{'at least ' if cost.get(chk.nid, 0) >= C.CONE_CAP else ''}{cost.get(chk.nid, 0)} "
                            "cells and ranges)"))
    cannot = verdicts["equivalent"] + verdicts["copy"] + verdicts["ineffective"]
    summary = (f"{len(checks)} check formula(s) found; {len(effective)} shown effective by fault injection or by "
               f"currently reporting an error; {cannot} cannot fail; {verdicts['untestable']} could not be tested")
    if skipped > 0:
        # every check found is either tested or counted here, whatever the verdict
        why_skip = "the check limit" if analysed >= C.MAX_CHECKS else "the time limit"
        summary += f"; {skipped} not tested ({why_skip}; the first untested is {_where(m, (order + checks[len(order):])[analysed].nid)})"
    if inactive:
        summary += (f"; {inactive} return the model's own 'N/A' outcome in their period (not applicable there, "
                    "so not fault-tested)")
    if fails:
        return ctx.make(meta, Status.FAIL, f"{len(fails)} check(s) or status(es) cannot detect an error. "
                        f"{summary}.", fails + warns + untested)
    if warns:
        return ctx.make(meta, Status.WARN, f"{len(warns)} check(s) with a loose tolerance or typed status. "
                        f"{summary}.", warns + untested)
    if untested or skipped > 0:
        why = (f"{len(untested)} check(s) could not be tested" if untested else
               f"{skipped} check(s) not tested within the limits")
        return ctx.make(meta, Status.INCONCLUSIVE, f"{why}. {summary}.", untested, reason=why)
    return ctx.passed(meta, f"Every one of the {len(checks)} check formula(s) found either changed its result when "
                      "a fault was injected into an input, or currently reports an error.")


@rule(id="F-CHK-001", title="The model's own checks report no errors", layer="F", axis=Axis.FINANCIAL,
      category="controls", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A model whose own balance or reconciliation checks show an error is internally inconsistent.",
      detection="For each check formula found by F-CTL-001's discovery, the stored result is read (and recomputed "
                "for confirmation). OK/Error text, TRUE/FALSE (with the comparison's direction) and zero "
                "differences decide the state. For IF(test, \"OK\", difference), a result other than the OK text "
                "came from the other branch and is an error. 'N/A' counts as not applicable only when the formula "
                "itself returns that text. A business-test outcome the formula itself returns (BREACH, CASH "
                "SHORTFALL, LOCK-UP ...) is a result of the case modelled: listed for confirmation (WARN), not "
                "counted as an integrity error. Anything else is 'unknown' and reported as such.",
      remedy="Trace the failing check to the line items it compares and fix the model, not the check.",
      false_positives="Polarity is inferred from the formula; an inverted check (TRUE = error) written as '=' is "
                      "rare but would be misread. The formula is shown so this can be judged.",
      references=(ICAEW, FAST), needs=("formulas", "finance_checks"), reproduce="eae trace {file} '<sheet>!<cell>'")
def own_checks(ctx: AuditContext, meta):
    m, _labels, checks = _checks(ctx)
    if not checks:
        return ctx.not_applicable(meta, "No check formulas were found.")
    failing, unknown, outcomes, ok, na = [], [], [], 0, 0
    ev = E.Evaluator(m)            # one evaluator: checks share their precedents (a 100,000-row register total)
    for chk in checks:
        fc = m.cells[chk.nid]
        try:
            stored = E.cached_value(fc, m.shared_strings)
        except E.Unsupported:
            stored = None
        try:
            recalc = ev.eval_cell(chk.nid)
        except E.Unsupported:
            recalc = None
        value = stored if stored is not None else recalc
        if value is None:
            unknown.append(_ev(m, chk.nid, _formula_text(fc), note="no stored value and not evaluable"))
            continue
        state = C.baseline_state(chk, value)
        note = f"check '{chk.label}': stored {E.show(stored) if stored is not None else '(none)'}" + \
               (f", recalculated {E.show(recalc)}" if recalc is not None else "")
        if state == "not-applicable":
            na += 1
        elif state == "outcome":
            outcomes.append(_ev(m, chk.nid, E.show(value), note=f"{_formula_text(fc)}; {note}; a result of the case "
                                "modelled (a covenant or liquidity test), not an integrity error"))
        elif state == "failing":
            failing.append(_ev(m, chk.nid, E.show(value), "the check's OK state", f"{_formula_text(fc)}; {note}"))
        elif state == "unknown":
            unknown.append(_ev(m, chk.nid, E.show(value), note=f"{_formula_text(fc)}; {note}; cannot tell whether "
                               "this result means OK"))
        else:
            ok += 1
    na_note = (f" {na} return the model's own 'N/A' outcome (the formula declares the check not applicable in that "
               "period)." if na else "")
    if failing:
        return ctx.make(meta, Status.FAIL, f"{len(failing)} of {len(checks)} check(s) currently report an error."
                        + na_note, failing + unknown)
    if outcomes:
        kinds = Counter(e.observed for e in outcomes)
        na_note += (f" {len(outcomes)} business test(s) report an outcome of the case modelled ("
                    + ", ".join(f"{k} x{n}" for k, n in kinds.most_common()) + "); these are results, not "
                    "integrity errors, and need confirming as expected.")
    if unknown:
        return ctx.make(meta, Status.INCONCLUSIVE, f"{ok} check(s) report OK; the state of {len(unknown)} could not "
                        "be interpreted." + na_note, unknown + outcomes, reason="check result polarity unknown")
    if outcomes:
        head = f"All {ok} integrity check(s) report OK." if ok else "No integrity check reports an error."
        return ctx.make(meta, Status.WARN, head + na_note, outcomes)
    if not ok:
        return ctx.not_applicable(meta, f"Every one of the {na} check formula(s) returns the model's own 'N/A' "
                                  "outcome; none is active.")
    return ctx.passed(meta, f"All {ok} active check formula(s) report OK." + na_note)


def _side_ev(lim, side, role: str) -> Evidence:
    m = lim.m
    loc = side.item.where(m, side.col)
    sign = "minus " if side.sign < 0 else ""
    unit = f" ({side.block.unit})" if side.block.unit else ""
    return Evidence("cell", loc, E.show(side.value), None,
                    f"{role}: {sign}'{side.item.label}'{unit}" + (" (formula)" if side.item.formulas.get(side.col)
                                                                  else " (typed constant)"))


@rule(id="F-FIN-001", title="Financial statements are internally consistent", layer="F", axis=Axis.FINANCIAL,
      category="statements", severity=Severity.CRITICAL, confidence=Confidence.MEDIUM,
      rationale="A balance sheet that does not balance, cash that does not roll forward, or an opening balance that "
                "differs from the previous closing balance means the statements are wrong, whatever the checks say.",
      detection="Line items are found where periods run across columns (years, FY labels or period-end dates in a "
                "header row) and a label sits to the left. The values a reader sees (constants and stored formula "
                "results) are then tested against: total assets = total liabilities + equity; closing cash = "
                "opening cash + net change; every opening balance = the previous period's closing balance; "
                "balance-sheet cash = cash-flow closing cash; retained earnings = previous + net income - "
                "dividends. Unit captions such as 'USD 000' are applied before comparing across blocks. Tolerance: "
                "1e-6 relative.",
      remedy="Trace the unbalanced period to the line that breaks the identity (the evidence lists every cell on "
             "both sides) and correct the model.",
      false_positives="Line items are typed by their labels; an unusual label is simply not tested and is listed. "
                      "A deliberately different presentation (e.g. cash including restricted cash on one statement "
                      "only) is reported and needs judgement.",
      references=(ICAEW, "IAS 1 Presentation of Financial Statements; IAS 7 Statement of Cash Flows"),
      needs=("formulas", "finance_checks", "line_items"), reproduce="eae trace {file} '<sheet>!<cell>'")
def statement_integrity(ctx: AuditContext, meta):
    from ..finance import statements as ST
    lim = ctx.get("line_items")
    if not lim.blocks:
        return ctx.not_applicable(meta, "No period-based line items were found (no header row with three or more "
                                  "increasing years or period-end dates and labelled rows beneath it).")
    res = ST.check(lim)
    kinds = sorted({it.kind for b in lim.blocks for it in b.items if it.kind})
    if not res.tested and not res.not_identified and not kinds:
        return ctx.not_applicable(meta, f"{sum(len(b.items) for b in lim.blocks)} period-based line item(s) were "
                                  "found, but none is labelled as a statement line this rule recognises (total "
                                  "assets, total liabilities/equity, opening/closing cash, net change in cash, net "
                                  "income, retained earnings, dividends). Statements with other labels are not "
                                  "tested.")
    tested = ", ".join(f"{k} ({n} period(s))" for k, n in sorted(res.tested.items()))
    ni = [Evidence("rule", {"part": "(model)"}, n, None, "not tested") for n in res.not_identified]
    if res.findings:
        # One root cause per identity and difference: a balance sheet off by exactly -1.0 in every period is one
        # plug or one missing line, not one error per period. Each group lists its first period with the cells of
        # both sides, then its other periods.
        groups: dict[tuple[str, str], list] = {}
        for f in res.findings:
            groups.setdefault((f.identity, f"{f.lhs_value - f.rhs_value:.6g}"), []).append(f)
        firsts, rest = [], []
        for (_, _), fs in groups.items():
            for i, f in enumerate(fs):
                head = (f"{f.identity}, {f.period}: left {E.show(f.lhs_value)} vs right {E.show(f.rhs_value)} "
                        f"(difference {E.show(f.lhs_value - f.rhs_value)})" + (f"; {f.hint}" if f.hint else ""))
                if i == 0 and len(fs) > 1:
                    head += (f"; the same difference in {len(fs)} period(s) ("
                             + ", ".join(g.period for g in fs[:12]) + (", ..." if len(fs) > 12 else "") + ")")
                e = Evidence("identity", {"part": "(model)"}, E.show(f.lhs_value), E.show(f.rhs_value), head)
                if i == 0:
                    firsts += [e] + [_side_ev(lim, x, "left") for x in f.lhs] + \
                        [_side_ev(lim, x, "right") for x in f.rhs]
                else:
                    rest.append(e)
        return ctx.make(meta, Status.FAIL, f"{len(res.findings)} identity failure(s) with {len(groups)} distinct "
                        f"difference(s). Tested: {tested}.", firsts + rest + ni)
    if not res.tested:
        why = (f"statement lines were found ({', '.join(k.replace('_', ' ') for k in kinds)}) but none of the "
               "identities could be assembled from them")
        return ctx.make(meta, Status.INCONCLUSIVE, f"Not tested: {why}" + (f" ({len(ni)} partial statement(s) "
                        "listed)" if ni else "") + ".", ni, reason=why)
    if ni:
        why = f"{len(ni)} statement(s) only partly identified"
        return ctx.make(meta, Status.INCONCLUSIVE, f"No identity failures in what was tested ({tested}); {why}.",
                        ni, reason=why)
    return ctx.passed(meta, f"Every identity that could be assembled holds: {tested}.")
