"""Runs every registered rule against one input, isolates failures, applies waivers and computes verdicts."""
from __future__ import annotations

import re

import datetime as dt
import time
import traceback
from dataclasses import dataclass
from typing import Any

from . import memstat
from .categories import CATEGORY_RULES
from . import opc as opc_mod
from . import xmlsafe, zipscan
from .context import AuditContext, FactUnavailable
from .intake import Intake
from .models import (PROBLEM_STATUSES, Axis, Confidence, ResultInvariantError, RuleResult, Severity, Status,
                     Verdict, Waiver)
from .profiles import Profile
from .registry import REGISTRY, RuleMeta, load_all
from .workbook import read_workbook


# ------------------------------------------------------------------------------------------------ providers
@dataclass
class ZipParse:
    model: zipscan.ZipModel | None
    error: zipscan.ZipStructureError | None


@dataclass
class XmlSet:
    results: dict[str, xmlsafe.XmlResult]
    skipped: dict[str, str]


def _p_zip_parse(ctx: AuditContext) -> ZipParse | None:
    if ctx.intake.container != "zip":
        return None
    try:
        return ZipParse(zipscan.parse(ctx.intake.data, ctx.limits), None)
    except zipscan.ZipStructureError as exc:
        return ZipParse(None, exc)


def _p_zip(ctx: AuditContext) -> zipscan.ZipModel:
    zp = ctx.get("zip_parse")
    if zp is None:
        raise FactUnavailable(f"container is '{ctx.intake.container}', not ZIP (see A-INT-002)")
    if zp.error is not None:
        raise FactUnavailable(f"ZIP structure unreadable (see A-ZIP-001): {zp.error}")
    return zp.model


def _p_inflated(ctx: AuditContext) -> zipscan.ZipModel:
    import dataclasses

    from . import budget
    m = ctx.get("zip")
    lim = ctx.limits
    # Small parts held in memory may use at most an eighth of the memory budget; the rest are streamed.
    held = min(lim.max_retained_bytes, budget.limit_bytes(lim.worker_memory_mb) // 8)
    zipscan.inflate_all(ctx.intake.data, m, dataclasses.replace(lim, max_retained_bytes=held), ctx.deadline)
    return m


def _p_xml(ctx: AuditContext) -> XmlSet:
    m = ctx.get("inflated")
    results, skipped = {}, dict(m.retained_skipped)
    by_name = m.by_name()
    for name, e in by_name.items():
        if not name.lower().endswith(zipscan.RETAIN_SUFFIXES) or name in m.retained or name in m.streamed or \
                name in skipped:
            continue
        skipped[name] = e.inflate_error or e.inflate_skipped or "not decompressed"
    for name, data in m.retained.items():
        if time.monotonic() > ctx.deadline:
            skipped[name] = "time budget exceeded before parsing"
            continue
        results[name] = xmlsafe.parse(data, ctx.limits.max_xml_depth)
    raw = ctx.intake.data
    for name, e in m.streamed.items():
        if time.monotonic() > ctx.deadline:
            skipped[name] = "time budget exceeded before parsing"
            continue
        src = (lambda e=e: zipscan.reinflate(raw, e))
        head = next(src(), b"")
        results[name] = xmlsafe.parse(head[:4096], ctx.limits.max_xml_depth, source=src, size=e.actual_size or 0)
    return XmlSet(results, skipped)


def _p_opc(ctx: AuditContext) -> opc_mod.OpcModel:
    return opc_mod.build(ctx.get("inflated"), ctx.get("xml").results)


def _p_workbook(ctx: AuditContext):
    return read_workbook(ctx.get("opc"), ctx.get("xml").results)


def _p_inventory(ctx: AuditContext):
    from . import inventory
    xs = ctx.get("xml")
    return inventory.build(ctx.get("opc"), xs.results, ctx.get("workbook"), xs.skipped,
                           lambda: time.monotonic() < ctx.deadline)


def _p_formulas(ctx: AuditContext):
    from . import formulas
    wb = ctx.get("workbook")
    if wb is None:
        raise FactUnavailable("workbook part could not be read (see B-REL-001, A-XML-001)")
    from . import budget
    xs = ctx.get("xml")
    lim = ctx.limits
    limit = budget.limit_bytes(lim.worker_memory_mb)
    inv = ctx.fact("inventory")
    expected = sum(s.formulas for s in inv.value.sheets) if inv.state == "ok" else 0
    fit_formulas, max_constants = budget.model_caps(limit, ctx.intake.size_bytes, expected)
    cap = min(lim.max_formula_cells, fit_formulas)
    why = (f"max_formula_cells={lim.max_formula_cells}" if cap == lim.max_formula_cells else
           f"the {fit_formulas} formula cells the {limit // 2**20} MiB memory budget holds (raise it with "
           f"'eae audit --memory-mb N' or the profile limit worker_memory_mb)")
    if expected > cap:
        raise FactUnavailable(f"{expected} formula cells exceed {why}; the formula model was not built")
    try:
        return formulas.build(ctx.get("opc"), xs.results, wb, xs.skipped, cap, lim.max_graph_edges, ctx.deadline,
                              max_constants=max_constants)
    except formulas.TooManyFormulas as exc:
        raise FactUnavailable(f"{exc.args[0]} or more formula cells exceed {why}; the formula model was not "
                              "built") from None


def _p_second_engine(ctx: AuditContext):
    """LibreOffice recalculation of a private copy, parsed back with the engine's own readers."""
    import hashlib

    from . import budget as budget_mod
    from . import libreoffice as LO
    from .context import AuditContext as Ctx
    from .intake import Intake, sniff_container
    if ctx.profile.second_engine == "off":
        raise FactUnavailable(f"second engine disabled by profile '{ctx.profile.id}'")
    model = ctx.get("formulas")
    lim = ctx.limits
    budget = min(lim.second_engine_timeout_seconds, ctx.time_left() - 5)
    if budget < 10:
        raise FactUnavailable("not enough of the time budget left to run LibreOffice")
    try:
        run = LO.recalculate(ctx.intake.data, ctx.intake.extension, budget, lim.second_engine_memory_mb or
                             budget_mod.limit_bytes(lim.worker_memory_mb) // 2**20,
                             LO.network_exposure(ctx.get("opc"), model))
    except LO.EngineUnavailable as exc:
        raise FactUnavailable(str(exc)) from None
    data = run.output
    c, why = sniff_container(data)
    sub = Ctx(intake=Intake(path="(LibreOffice output)", file_name="recalculated.xlsx", extension=".xlsx",
                            size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), data=data, container=c,
                            container_evidence=why),
              profile=ctx.profile, providers=PROVIDERS, deadline=ctx.deadline)
    from . import formulas
    wb = sub.fact("workbook")
    xs = sub.fact("xml")
    if wb.state != "ok" or wb.value is None or xs.state != "ok":
        raise FactUnavailable(f"LibreOffice output could not be read: {wb.reason or xs.reason or 'no workbook part'}")
    # Only the recalculated formula results are kept, not a second formula model (that doubled peak memory).
    return run, formulas.stored_results(sub.get("opc"), xs.value.results, wb.value)


def _p_finance_checks(ctx: AuditContext):
    from .finance import controls
    from .finance.labels import Labels
    m = ctx.get("formulas")
    labels = Labels(m)
    return m, labels, controls.find_checks(m, labels)


def _p_line_items(ctx: AuditContext):
    from .finance.lineitems import LineItemModel
    m, labels, _checks = ctx.get("finance_checks")
    return LineItemModel(m, labels)


def _p_category(ctx: AuditContext):
    """The model category: the profile's, or detected from sheet names and labels (Other when unsure)."""
    from . import categories as K
    want = ctx.profile.category
    detected = None
    try:
        m, labels, _checks = ctx.get("finance_checks")
        texts = [v for d in labels.text for v in d.values()]
        detected = K.detect([sc.name for sc in m.sheets], texts)
    except FactUnavailable:
        pass
    cid = want if want != "auto" else (detected["id"] if detected else K.OTHER)
    return K.summary(cid, detected, want)


PROVIDERS = {"zip_parse": _p_zip_parse, "zip": _p_zip, "inflated": _p_inflated, "xml": _p_xml, "opc": _p_opc,
             "workbook": _p_workbook, "inventory": _p_inventory, "formulas": _p_formulas,
             "second_engine": _p_second_engine, "finance_checks": _p_finance_checks,
             "line_items": _p_line_items, "category": _p_category}


# ------------------------------------------------------------------------------------------------ rule execution
RUN_LAST = ("F-CTL-001",)


def _run_rule(ctx: AuditContext, meta: RuleMeta, fn) -> RuleResult:
    profile = ctx.profile
    if meta.id in profile.disabled_rules:
        return RuleResult(meta.id, Status.NOT_TESTED, f"Disabled by profile '{profile.id}'.",
                          reason=f"disabled by profile '{profile.id}' v{profile.version}")
    if fn is None:
        return RuleResult(meta.id, Status.NOT_TESTED, f"Not implemented in this build. {meta.follow_up}".strip(),
                          reason="capability not implemented in this build")
    if time.monotonic() > ctx.deadline:
        return RuleResult(meta.id, Status.NOT_TESTED, "Time budget exhausted before this rule ran.",
                          reason="time budget exhausted")
    for need in meta.needs:
        f = ctx.fact(need)
        if f.state == "error":
            return RuleResult(meta.id, Status.ERROR_DURING_TEST, "A prerequisite failed inside the engine.",
                              reason=f.reason)
        if f.state == "unavailable":
            return RuleResult(meta.id, Status.NOT_TESTED, f"Prerequisite unavailable: {f.reason}", reason=f.reason)
    try:
        out = fn(ctx, meta)
    except FactUnavailable as exc:
        return RuleResult(meta.id, Status.NOT_TESTED, f"Prerequisite unavailable: {exc}", reason=str(exc))
    except ResultInvariantError as exc:
        return RuleResult(meta.id, Status.ERROR_DURING_TEST, "The rule produced an invalid result.",
                          reason=f"invariant violated: {exc}")
    except MemoryError:
        raise                 # the worker reports which stage ran out of memory and falls back
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exception_only(type(exc), exc)[-1].strip()
        return RuleResult(meta.id, Status.ERROR_DURING_TEST, "The rule raised an exception.", reason=tb)
    if not isinstance(out, RuleResult) or out.rule_id != meta.id:
        return RuleResult(meta.id, Status.ERROR_DURING_TEST, "The rule returned an invalid object.",
                          reason=f"expected one RuleResult for {meta.id}, got {type(out).__name__}")
    return out


def _category_of(ctx: AuditContext) -> dict | None:
    f = ctx.facts.get("category")
    if f is None:
        try:
            return ctx.get("category")
        except FactUnavailable:
            return None
    return f.value if f.state == "ok" else None


def _in_category(ctx: AuditContext, rule_id: str) -> bool:
    cat = _category_of(ctx)
    return bool(cat) and rule_id in cat["rules"]


def _category_note(ctx: AuditContext, rule_id: str) -> str:
    from .categories import CATEGORIES
    cats = [c.name for c in CATEGORIES.values() if rule_id in c.rules]
    cat = _category_of(ctx)
    return (f"Applies to {', '.join(cats)} models; this workbook is filed as "
            f"{cat['name'] if cat else 'unknown'} (set it with --category).")


def _finalise(ctx: AuditContext, meta: RuleMeta, r: RuleResult) -> RuleResult:
    cat = _category_of(ctx) if ctx.facts.get("category") is not None else None
    from .categories import CATEGORIES
    by_cat = CATEGORIES[cat["id"]].severity.get(meta.id) if cat else None
    r.severity = ctx.profile.severity_overrides.get(meta.id, Severity(by_cat) if by_cat else
                                                    (r.severity or meta.severity))
    r.confidence = r.confidence or meta.confidence
    lim = ctx.limits.max_evidence_per_rule
    if len(r.evidence) > lim:
        r.evidence_full = list(r.evidence)
        r.evidence_truncated = len(r.evidence) - lim
        r.evidence = representative(r.evidence, lim)
    return r


def _group_key(e) -> tuple:
    """Items that are one finding repeated (copies of one formula along a row, the same note for another cell)."""
    loc = e.location or {}
    note = re.sub(r"\$?\b[A-Z]{1,3}\$?\d+\b|\d+(?:\.\d+)?", "#", e.note or "")[:80]
    return loc.get("sheet") or loc.get("part"), e.kind, note


def representative(items: list, lim: int) -> list:
    """`lim` items, in report order, with every distinct kind of finding shown before any is shown twice: a
    report cut at 50 items must not drop the 51st kind of finding because the first kind had 50 copies."""
    first, seen = [], set()
    for i, e in enumerate(items):
        k = _group_key(e)
        if k not in seen:
            seen.add(k)
            first.append(i)
    keep = set(first[:lim])
    for i in range(len(items)):
        if len(keep) >= lim:
            break
        keep.add(i)
    return [items[i] for i in sorted(keep)]


# ------------------------------------------------------------------------------------------------ waivers
def apply_waivers(results: dict[str, RuleResult], waivers: list[Waiver], sha256: str,
                  today: dt.date) -> list[dict[str, Any]]:
    """Turn matching problem results into ACCEPTED_EXCEPTION; return the waivers that were not applied."""
    ignored = []
    for w in waivers:
        r = results.get(w.rule_id)
        why = ""
        try:
            expires = dt.date.fromisoformat(w.expires)
        except ValueError:
            expires = None
            why = f"invalid expiry date '{w.expires}'"
        if not why and expires < today:
            why = f"expired on {w.expires}"
        elif not why and w.file_sha256.lower() != sha256:
            why = "file SHA-256 does not match (waivers are bound to exact file bytes)"
        elif not why and (not w.reason.strip() or not w.approver.strip()):
            why = "reason and approver are required"
        elif not why and r is None:
            why = "rule did not run"
        elif not why and r.status not in PROBLEM_STATUSES:
            why = f"rule status is {r.status.value}; only FAIL, WARN and REVIEW_REQUIRED can be waived"
        elif not why and w.scope and not all(e.location.get("part") == w.scope for e in r.evidence):
            why = f"scope '{w.scope}' does not cover all evidence for this rule"
        if why:
            ignored.append({**w.to_dict(), "ignored_because": why})
            continue
        r.original_status, r.waiver, r.status = r.status, w, Status.ACCEPTED_EXCEPTION
        r.validate()
    return ignored


# ------------------------------------------------------------------------------------------------ verdicts
ORDER = [Verdict.FAIL, Verdict.ERROR_DURING_TEST, Verdict.REVIEW_REQUIRED, Verdict.INCONCLUSIVE,
         Verdict.INCOMPLETE, Verdict.NOT_TESTED, Verdict.PASS_WITH_WARNINGS, Verdict.PASS]


def axis_verdict(results: list[RuleResult], accepted_not_tested: set[str]) -> Verdict:
    st = [r.status for r in results]
    executed = [s for s in st if s not in (Status.NOT_TESTED, Status.NOT_APPLICABLE)]
    if Status.FAIL in st:
        return Verdict.FAIL
    if Status.ERROR_DURING_TEST in st:
        return Verdict.ERROR_DURING_TEST
    if Status.REVIEW_REQUIRED in st:
        return Verdict.REVIEW_REQUIRED
    if Status.INCONCLUSIVE in st:
        return Verdict.INCONCLUSIVE
    if not executed:
        return Verdict.NOT_TESTED
    if any(r.status is Status.NOT_TESTED and r.rule_id not in accepted_not_tested for r in results):
        return Verdict.INCOMPLETE
    if Status.WARN in st:
        return Verdict.PASS_WITH_WARNINGS
    return Verdict.PASS


def overall_verdict(axis_verdicts: dict[Axis, Verdict], required: tuple[Axis, ...]) -> Verdict:
    worst = Verdict.PASS
    for axis, v in axis_verdicts.items():
        if axis in required:
            v = Verdict.INCOMPLETE if v is Verdict.NOT_TESTED else v
        elif v not in (Verdict.FAIL, Verdict.ERROR_DURING_TEST, Verdict.REVIEW_REQUIRED, Verdict.INCONCLUSIVE):
            continue   # coverage of non-required axes does not gate the verdict; their failures always do
        if ORDER.index(v) < ORDER.index(worst):
            worst = v
    return worst


# ------------------------------------------------------------------------------------------------ entry point
@dataclass
class AuditOutcome:
    intake: Intake
    profile: Profile
    results: list[tuple[RuleMeta, RuleResult]]
    axis_verdicts: dict[Axis, Verdict]
    overall: Verdict
    waivers_ignored: list[dict[str, Any]]
    ctx: AuditContext
    evaluation_date: str | None


# Facts whose size grows with the model's formulas; light mode skips every rule that needs one.
HEAVY_FACTS = {"formulas", "second_engine", "finance_checks", "line_items"}


def audit(intake: Intake, profile: Profile, only: list[str] | None = None, waivers: list[Waiver] | None = None,
          today: dt.date | None = None, light: str = "") -> AuditOutcome:
    """light: when non-empty (the reason), run only rules that need no formula-scale facts."""
    load_all()
    memstat.reset()
    ctx = AuditContext(intake=intake, profile=profile, providers=PROVIDERS,
                       deadline=time.monotonic() + profile.limits.time_budget(intake.size_bytes))
    selected = set(only or [])
    unknown = selected - set(REGISTRY.rules)
    if unknown:
        raise KeyError(f"unknown rule id(s): {sorted(unknown)}")
    results: dict[str, RuleResult] = {}
    metas: dict[str, RuleMeta] = {}
    # v0.13.0: fault injection (F-CTL-001) spends whatever time is left on a large model; run it last so the cheap
    # rules after it in id order (other checks, security, privacy) are not starved of the budget.
    for meta, fn in sorted(REGISTRY.all(), key=lambda x: x[0].id in RUN_LAST):
        metas[meta.id] = meta
        if selected and meta.id not in selected:
            r = RuleResult(meta.id, Status.NOT_TESTED, "Not selected (--only).", reason="excluded by --only")
        elif light and fn is not None and HEAVY_FACTS & set(meta.needs):
            r = RuleResult(meta.id, Status.NOT_TESTED, f"Not tested in light mode: {light}",
                           reason=f"light mode after the full audit failed: {light}")
        elif light and meta.id == "K-ENG-001":
            r = RuleResult(meta.id, Status.ERROR_DURING_TEST, "The full audit did not complete; only the package, "
                           "security and inventory checks were run (light mode).", reason=light)
        elif meta.id in CATEGORY_RULES and not _in_category(ctx, meta.id):
            r = RuleResult(meta.id, Status.NOT_APPLICABLE, _category_note(ctx, meta.id),
                           reason="category-specific rule")
        else:
            t0 = memstat.enter(f"running rule {meta.id}")
            r = _run_rule(ctx, meta, fn)
            memstat.record(f"rule {meta.id}", t0, always=False)
            try:
                r.validate()
            except ResultInvariantError as exc:
                r = RuleResult(meta.id, Status.ERROR_DURING_TEST, "The rule produced an invalid result.",
                               reason=f"invariant violated: {exc}")
        results[meta.id] = _finalise(ctx, meta, r)
    if not light:
        _category_of(ctx)             # recorded for the report and the fix plan's calibration
    ignored: list[dict[str, Any]] = []
    eval_date = None
    if waivers:
        today = today or dt.date.today()
        eval_date = today.isoformat()
        ignored = apply_waivers(results, waivers, intake.sha256, today)
    accepted = set(profile.accepted_not_tested)
    if selected:
        accepted |= set(metas) - selected  # explicitly scoped run; the report still lists every unselected rule
    by_axis: dict[Axis, list[RuleResult]] = {a: [] for a in Axis}
    for rid, r in results.items():
        by_axis[metas[rid].axis].append(r)
    axis_v = {a: axis_verdict(rs, accepted) for a, rs in by_axis.items()}
    overall = overall_verdict(axis_v, profile.required_axes)
    if selected and overall in (Verdict.PASS, Verdict.PASS_WITH_WARNINGS):
        overall = Verdict.INCOMPLETE   # a partial (--only) run can never be a pass
    ordered = [(metas[k], results[k]) for k in sorted(results)]
    return AuditOutcome(intake, profile, ordered, axis_v, overall, ignored, ctx, eval_date)


def severity_rank(s: Severity) -> int:
    return list(Severity).index(s)


__all__ = ["audit", "AuditOutcome", "axis_verdict", "overall_verdict", "apply_waivers", "Confidence"]


def failed_outcome(intake: Intake, profile: Profile, reason: str) -> AuditOutcome:
    """Outcome used when the isolated worker died: K-ENG-001 is an error and nothing else counts as tested."""
    load_all()
    ctx = AuditContext(intake=intake, profile=profile, providers=PROVIDERS, deadline=0.0)
    results: list[tuple[RuleMeta, RuleResult]] = []
    for meta, _ in REGISTRY.all():
        if meta.id == "K-ENG-001":
            r = RuleResult(meta.id, Status.ERROR_DURING_TEST, "The audit worker did not complete.", reason=reason)
        else:
            r = RuleResult(meta.id, Status.NOT_TESTED, "Not tested: the audit worker did not complete.",
                           reason=f"worker terminated: {reason}")
        results.append((meta, _finalise(ctx, meta, r)))
    by_axis: dict[Axis, list[RuleResult]] = {a: [] for a in Axis}
    for meta, r in results:
        by_axis[meta.axis].append(r)
    axis_v = {a: axis_verdict(rs, set(profile.accepted_not_tested)) for a, rs in by_axis.items()}
    return AuditOutcome(intake, profile, results, axis_v, overall_verdict(axis_v, profile.required_axes), [], ctx,
                        None)
