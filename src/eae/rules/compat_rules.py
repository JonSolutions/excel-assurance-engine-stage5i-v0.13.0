"""Stage 4: Excel version and platform compatibility of the functions a workbook uses (J-CMP-001)."""
from __future__ import annotations

from collections import defaultdict

from .. import formulas as FM
from ..context import AuditContext
from ..functions import EXCEL_VERSIONS, FUTURE, MIN_VERSION, WINDOWS_ONLY
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from .formula_rules import _ev, _formula_text

MS_FUNCS = "Microsoft Support: Excel functions (by category) and per-function availability notes"


def _rank(v: str) -> int:
    return EXCEL_VERSIONS.index(v)


@rule(id="J-CMP-001", title="Functions used are available in the target Excel version and platforms", layer="J",
      axis=Axis.TECHNICAL, category="compatibility", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A function newer than the reader's Excel shows #NAME? (or a stale cached value until the next "
                "recalculation); Windows-only functions fail on Mac and on the web.",
      detection="Every function in every parsed formula and defined name is looked up in a hand-maintained table of "
                "the first Excel for Windows version providing it (post-2007 functions only; earlier functions are "
                "treated as Excel 2007) and in a list of Windows-only functions. The table follows Microsoft's "
                "function reference; it is data, not a test of a real Excel installation.",
      remedy="Replace the newer functions (e.g. XLOOKUP with INDEX/MATCH) or raise the declared target version.",
      false_positives="Version boundaries for perpetual-licence Excel vs Microsoft 365 can shift as Microsoft ships "
                      "features; confidence is MEDIUM. Unparsed formulas are not covered (see D-FRM-001).",
      references=(MS_FUNCS,), needs=("formulas",),
      reproduce="eae trace {file} '<sheet>!<cell>'")
def compatibility(ctx: AuditContext, meta):
    m: FM.FormulaModel = ctx.get("formulas")
    uses: dict[str, list[int | str]] = defaultdict(list)       # function -> cells (node ids) or name labels
    for nid, fc in enumerate(m.cells):
        p = m.parsed.get(fc.text or "")
        if p is None or not p.ok:
            continue
        for f in p.funcs:
            if len(uses[f]) < 3:
                uses[f].append(nid)
    for (scope, name), (_text, p) in m.name_parsed.items():
        if p.ok:
            for f in p.funcs:
                if len(uses[f]) < 3:
                    uses[f].append(f"defined name {name}")
    if not uses:
        return ctx.not_applicable(meta, "No functions are used in formulas or defined names.")
    unknown = sorted(f for f in uses if f in FUTURE and f not in MIN_VERSION)
    versions = {f: MIN_VERSION.get(f, "2007") for f in uses if f not in unknown}
    need = max(versions.values(), key=_rank) if versions else "2007"
    windows = sorted(f for f in uses if f in WINDOWS_ONLY)
    target = ctx.profile.compat_target

    def where(f: str) -> str:
        return ", ".join(m.node_label[x] if isinstance(x, int) else x for x in uses[f])

    def evidence(funcs, why) -> list[Evidence]:
        out = []
        for f in funcs:
            first = uses[f][0]
            if isinstance(first, int):
                out.append(_ev(m, first, f, why(f), note=f"{_formula_text(m.cells[first])}; used in {where(f)}"))
            else:
                out.append(Evidence("defined-name", {"part": "xl/workbook.xml", "name": first}, f, why(f)))
        return out

    newer = sorted((f for f, v in versions.items() if v != "2007"), key=lambda f: (-_rank(versions[f]), f))
    summary = f"Minimum Excel for Windows version required by the functions used: {need}" + \
              (f" ({', '.join(newer[:5])}{'...' if len(newer) > 5 else ''})" if newer else "") + "."
    if windows:
        summary += f" Windows-only functions (not Excel for Mac or the web): {', '.join(windows)}."
    if not target:
        ev = evidence(newer, lambda f: f"Excel {versions[f]} or later") + \
            evidence(windows, lambda f: "Excel for Windows only")
        return ctx.make(meta, Status.NOT_APPLICABLE, f"No compatibility target is declared in profile "
                        f"'{ctx.profile.id}' (key compat_target). {summary}", ev,
                        reason="no compatibility target declared")
    too_new = [f for f in newer if _rank(versions[f]) > _rank(target)]
    if too_new or windows:
        ev = evidence(too_new, lambda f: f"available from Excel {versions[f]}; target is Excel {target}") + \
            evidence(windows, lambda f: "Excel for Windows only")
        what = []
        if too_new:
            what.append(f"{len(too_new)} function(s) newer than the target Excel {target}")
        if windows:
            what.append(f"{len(windows)} Windows-only function(s)")
        return ctx.make(meta, Status.WARN, f"{' and '.join(what)}. {summary}", ev)
    if unknown:
        return ctx.make(meta, Status.INCONCLUSIVE, f"The version that introduced {', '.join(unknown)} is not in the "
                        f"engine's table, so compatibility with Excel {target} cannot be confirmed. {summary}",
                        evidence(unknown, lambda f: "version unknown"), reason="function version unknown")
    return ctx.passed(meta, f"All functions used are available in Excel {target}. {summary}")
