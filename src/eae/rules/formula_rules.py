"""Stage 3 rules: formula parsing, the static dependency graph (circular references, broken references), function
checks, copied-formula pattern breaks, hard-coded values and sheet roles.

Nothing is evaluated. Every finding names the cell, the formula exactly as stored and, for graph findings, the
reference path, so it can be reproduced with ``eae trace`` or in Excel (Formulas > Trace Precedents / Error Checking).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .. import formulas as FM
from ..context import AuditContext
from ..formula import func_name, n_to_col
from ..functions import EXECUTES, FETCHES, FUTURE, KNOWN, VOLATILE
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from ._common import SML_REF

MS_CIRC = "Microsoft Support: Remove or allow a circular reference in Excel"
MS_NAME = "Microsoft Support: How to correct a #NAME? error"
MS_REF = "Microsoft Support: How to correct a #REF! error"
MS_INCONSISTENT = "Microsoft Support: Detect errors in formulas (error checking rule 'Formulas inconsistent with " \
                  "other formulas in the region')"
MS_VOLATILE = "Microsoft Learn: Excel recalculation (volatile functions)"
OPENPYXL_XLFN = "openpyxl documentation: Simple usage > Using formulae (_xlfn. prefix for newer functions)"
FAST = "FAST Standard (Flexible, Appropriate, Structured, Transparent) for financial modelling"
TRACE = "eae trace {file} '<sheet>!<cell>'"


def _ev(model: FM.FormulaModel, nid: int, observed, expected=None, note: str = "") -> Evidence:
    fc = model.cells[nid]
    sc = model.sheets[fc.sheet]
    loc = {"part": sc.part, "sheet": sc.name, "cell": f"{n_to_col(fc.col)}{fc.row}"}
    return Evidence("cell", loc, observed, expected, note)


def _formula_text(fc: FM.FCell) -> str:
    if fc.text is None:
        return "(shared formula child; master missing)"
    if fc.origin and fc.origin != (fc.row, fc.col):
        return f"={fc.text}  [shared formula anchored at {n_to_col(fc.origin[1])}{fc.origin[0]}, shifted]"
    return "=" + fc.text


def _cached(fc: FM.FCell) -> str:
    return "no cached value" if fc.cached in (None, "") else f"cached value {fc.cached!r} (t={fc.cached_type})"


def _label(model: FM.FormulaModel, nid: int) -> str:
    return model.node_label[nid]


def _no_formulas(model: FM.FormulaModel) -> bool:
    return not model.cells and not model.name_parsed


# ------------------------------------------------------------------------------------------------ D-FRM-001
@rule(id="D-FRM-001", title="Every formula and defined name was parsed", layer="D", axis=Axis.NUMERICAL,
      category="formula-graph", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Static checks (cycles, broken references, function checks) only cover formulas the engine could "
                "parse; anything it could not read must be visible as a gap.",
      detection="Each distinct formula text (shared-formula children use their master's text) and each defined name "
                "is tokenized and parsed with the stored-formula grammar of ECMA-376 Part 1 §18.17. The tokenizer's "
                "reference and function extraction is cross-checked in the test suite against openpyxl's "
                "independent tokenizer on every formula of the real-file corpus.",
      remedy="Inspect the listed formulas; if Excel accepts them, report the formula so the parser can be extended.",
      false_positives="A failure here is usually a parser limitation, not a workbook defect; it is reported as "
                      "INCONCLUSIVE, never FAIL.",
      references=(SML_REF,), needs=("formulas",), reproduce=TRACE)
def formulas_parsed(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if m.failures:
        return ctx.make(meta, Status.INCONCLUSIVE, f"{len(m.failures)} worksheet(s) could not be read for formulas.",
                        [Evidence("package-part", {"part": p}, why) for p, why in sorted(m.failures.items())],
                        reason="some worksheets were not analysed")
    if _no_formulas(m):
        return ctx.not_applicable(meta, "The workbook contains no formulas or defined names.")
    ev = []
    bad_texts = {t for t, p in m.parsed.items() if not p.ok}
    first: dict[str, int] = {}
    counts: Counter = Counter()
    for nid, fc in enumerate(m.cells):
        if fc.text in bad_texts:
            counts[fc.text] += 1
            first.setdefault(fc.text, nid)
        elif fc.text is None and fc.kind == "shared":
            ev.append(_ev(m, nid, "shared formula child without a master formula (si not found)",
                          "a master <f t=\"shared\"> with the same si"))
    for t in sorted(first, key=lambda x: first[x]):
        ev.append(_ev(m, first[t], f"={t}", "a parsable formula",
                      note=f"{m.parsed[t].error}; {counts[t]} cell(s) use this text"))
    for (scope, nm), (text, p) in sorted(m.name_parsed.items(), key=lambda kv: kv[0][1]):
        if not p.ok and text.strip():
            ev.append(Evidence("defined-name", {"part": "xl/workbook.xml", "name": nm}, text, "a parsable definition",
                               p.error))
    if m.incomplete:
        ev.extend(Evidence("file", {}, why) for why in m.incomplete)
    if ev:
        return ctx.make(meta, Status.INCONCLUSIVE, f"{len(ev)} formula text(s), name(s) or limit(s) were not "
                        "analysed; checks that depend on them are incomplete.", ev,
                        reason="unparsed formulas or graph limits")
    return ctx.passed(meta, f"All {len(m.cells)} formula cells ({len(m.parsed)} distinct texts) and "
                      f"{len(m.name_parsed)} defined names were parsed.")


# ------------------------------------------------------------------------------------------------ D-CYC-001
@rule(id="D-CYC-001", title="No circular references", layer="D", axis=Axis.NUMERICAL, category="formula-graph",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="A circular reference has no well-defined result unless iterative calculation is deliberately "
                "enabled and converges; with iteration off Excel returns 0 or the last value and warns on open.",
      detection="Sparse dependency graph over formula cells, defined names and distinct ranges (ranges point only at "
                "the formula cells inside them); strongly connected components by iterative Tarjan. Shared formulas "
                "are expanded per cell. Arguments that only read an address (ROW, COLUMN, ROWS, COLUMNS, ISREF, "
                "AREAS, SHEET, SHEETS, OFFSET's base) are kept separate: a loop that exists only through them is "
                "REVIEW_REQUIRED. A cell whose references are computed (INDIRECT, OFFSET with non-literal "
                "arguments, ranges built from functions, data tables, unparsed formulas) and that other formulas "
                "depend on makes the result INCONCLUSIVE, because a hidden loop cannot be excluded.",
      remedy="Break the loop (move the feedback into an explicit input or a copy-paste-values step), or enable "
             "iterative calculation deliberately and document convergence.",
      false_positives="Deliberate circularity (interest on average cash balance) with iterative calculation enabled "
                      "is reported as REVIEW_REQUIRED, not FAIL.",
      references=(MS_CIRC, SML_REF), needs=("formulas", "workbook"), reproduce=TRACE)
def circular_refs(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if _no_formulas(m):
        return ctx.not_applicable(meta, "The workbook contains no formulas or defined names.")
    hard_incomplete = [w for w in m.incomplete]
    iterate = (ctx.get("workbook").calc_pr.get("iterate") in ("1", "true"))
    ev = []
    for k, comp in enumerate(m.sccs, 1):
        path = FM.cycle_path(m, comp)
        chain = " -> ".join(_label(m, x) for x in path)
        for nid in comp[:10]:
            fc = m.cells[nid]
            ev.append(_ev(m, nid, _formula_text(fc), "no dependency on itself",
                          note=f"circular group {k} of {len(m.sccs)} ({len(comp)} cells): {chain}"))
    for nid in m.self_loops:
        if not any(nid in c for c in m.sccs):
            ev.append(_ev(m, nid, _formula_text(m.cells[nid]), "no dependency on itself",
                          note="the formula refers to its own cell"))
    if ev:
        if iterate:
            return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(m.sccs) + len(m.self_loops)} circular reference "
                            "group(s) with iterative calculation enabled; confirm they are intended and converge.",
                            ev)
        return ctx.make(meta, Status.FAIL, f"{len(m.sccs) + len(m.self_loops)} circular reference group(s) with "
                        "iterative calculation off.", ev)
    if hard_incomplete:
        return ctx.make(meta, Status.INCONCLUSIVE, "The dependency graph is incomplete; cycles cannot be excluded.",
                        [Evidence("file", {}, w) for w in hard_incomplete], reason="; ".join(hard_incomplete))
    if m.weak_sccs:
        wev = []
        for comp in m.weak_sccs:
            for nid in comp[:10]:
                wev.append(_ev(m, nid, _formula_text(m.cells[nid]), note="loop only through an address-reading "
                               "argument (e.g. ROW(own cell)); Excel may or may not report it as circular"))
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(m.weak_sccs)} loop(s) exist only through "
                        "address-reading arguments.", wev)
    if m.ambiguous_dynamic:
        dev = []
        for nid in m.ambiguous_dynamic:
            reasons = "; ".join(m.dynamic_cells[nid])
            if nid < len(m.cells):
                dev.append(_ev(m, nid, _formula_text(m.cells[nid]), note=reasons))
            else:
                dev.append(Evidence("defined-name", {"part": "xl/workbook.xml", "name": _label(m, nid)}, reasons))
        return ctx.make(meta, Status.INCONCLUSIVE, f"No cycle in the static graph, but {len(m.ambiguous_dynamic)} "
                        "cell(s)/name(s) with computed references feed other formulas, so a hidden cycle cannot be "
                        "excluded.", dev, reason="computed references (INDIRECT/OFFSET/etc.) have dependents")
    note = ""
    if m.dynamic_cells:
        note = f" {len(m.dynamic_cells)} cell(s) use computed references but nothing depends on them, so they " \
               "cannot close a loop."
    return ctx.passed(meta, f"No circular references among {len(m.cells)} formula cells "
                      f"({m.edges} graph edges).{note}")


# ------------------------------------------------------------------------------------------------ D-REF-001
_BROKEN = {"ref-error": "#REF! (deleted reference)", "unknown-sheet": "reference to a sheet that does not exist",
           "undefined-name": "name that is not defined (#NAME?)",
           "struct-undefined": "structured reference to a missing table or column"}


@rule(id="D-REF-001", title="Formula references resolve inside the workbook", layer="D", axis=Axis.NUMERICAL,
      category="formula-graph", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="#REF! fragments, references to sheets that do not exist, undefined names and structured "
                "references to missing tables or columns all evaluate to errors, sometimes hidden by IFERROR.",
      detection="Every reference in every formula (shared formulas expanded) and every defined name is resolved "
                "against the workbook's sheets, defined names (with sheet scope) and table definitions. A broken "
                "defined name counts here when a formula uses it; broken names nothing uses are C-NAME-001.",
      remedy="Repoint or delete the broken reference; delete unused broken names (Formulas > Name Manager).",
      false_positives="References to external workbooks ([1]Sheet!A1) are not resolved here; see I-EXT-001.",
      references=(MS_REF, MS_NAME, SML_REF), needs=("formulas",), reproduce=TRACE)
def broken_refs(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if _no_formulas(m):
        return ctx.not_applicable(meta, "The workbook contains no formulas or defined names.")
    used = FM.name_users(m)
    hard, soft = [], []
    for u in m.unresolved:
        if u.what not in _BROKEN:
            continue
        if u.sheet >= 0:
            fc = m.cells[u.node]
            hard.append(_ev(m, u.node, _formula_text(fc), "references that resolve",
                            note=f"{_BROKEN[u.what]}: {u.detail}; {_cached(fc)}"))
        else:
            label = m.node_label[u.node].removeprefix("name:")
            text = next((t for k, (t, _) in m.name_parsed.items() if m.name_nodes[k] == u.node), "")
            in_use = u.node in used
            if not in_use:
                soft.append(label)          # reported (and deleted by `eae fix`) under C-NAME-001
                continue
            hard.append(Evidence(
                "defined-name", {"part": "xl/workbook.xml", "name": label}, text, "a definition that resolves",
                f"{_BROKEN[u.what]}: {u.detail}" + ("; used by formulas" if in_use else "; not used by any formula")))
    unused = f" {len(soft)} broken name(s) that nothing uses are reported under C-NAME-001." if soft else ""
    if hard:
        return ctx.make(meta, Status.FAIL, f"{len(hard)} broken reference(s) in formulas or used names.{unused}",
                        hard)
    ext = len({n for n, _ in m.external_refs})
    return ctx.passed(meta, "Every reference a formula uses resolves to an existing sheet, name or table"
                      + (f" ({ext} cell(s)/name(s) refer to external workbooks; see I-EXT-001)." if ext else ".")
                      + unused)


# ------------------------------------------------------------------------------------------------ D-FN-001/002
def _func_uses(m: FM.FormulaModel):
    """Yield (canonical, raw, first node id, count) over formula cells; names are reported with node -1."""
    first: dict[str, tuple[str, int]] = {}
    count: Counter = Counter()
    for nid, fc in enumerate(m.cells):
        if fc.text is None:
            continue
        p = m.parsed.get(fc.text)
        if p is None or not p.ok:
            continue
        for canon, n in p.funcs.items():
            count[canon] += n
            if canon not in first:
                first[canon] = (p.raw_funcs[canon], nid)
    for canon, (raw, nid) in first.items():
        yield canon, raw, nid, count[canon]


@rule(id="D-FN-001", title="Functions are known Excel worksheet functions", layer="D", axis=Axis.NUMERICAL,
      category="functions", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A function Excel does not know evaluates to #NAME?; add-in (_xll.) and external user functions "
                "only work where that add-in or workbook is installed.",
      detection="Function names (without _xlfn./_xlws. storage prefixes) are compared with this engine's catalogue "
                "of Excel worksheet functions and with the workbook's defined names (LAMBDA functions).",
      remedy="Replace the function, or document the add-in the workbook requires.",
      false_positives="The catalogue can lag behind new Excel releases, so unknown names are REVIEW_REQUIRED, not "
                      "FAIL.", references=(MS_NAME,), needs=("formulas",), reproduce=TRACE)
def unknown_functions(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    names = {nm for _, nm in m.name_nodes}
    ev = []
    for canon, raw, nid, n in sorted(_func_uses(m)):
        if canon in KNOWN or canon in names or canon.startswith("_XLPM."):
            continue
        if canon.startswith("_XLL."):
            why = "add-in function: works only where the add-in is installed"
        elif "!" in canon:
            why = "function defined in an external workbook or add-in"
        else:
            why = "not in this engine's Excel function catalogue"
        ev.append(_ev(m, nid, f"{raw}() used {n} time(s); first: {_formula_text(m.cells[nid])}", "a known function",
                      note=f"{why}; {_cached(m.cells[nid])}"))
    if ev:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(ev)} function name(s) need confirmation.", ev)
    n = len({c for c, *_ in _func_uses(m)})
    return ctx.passed(meta, f"All {n} distinct functions are known." if n else "No function calls in formulas.")


def missing_prefix(token: str) -> bool:
    """True for a post-2007 function token stored without _xlfn. (XLOOKUP, _xlws.FILTER)."""
    u = token.upper()
    return not u.startswith("_XLFN.") and func_name(u) in FUTURE


@rule(id="D-FN-002", title="Newer functions are stored with the _xlfn. prefix", layer="D", axis=Axis.NUMERICAL,
      category="functions", severity=Severity.CRITICAL, confidence=Confidence.MEDIUM,
      rationale="Functions added after Excel 2007 (XLOOKUP, IFS, TEXTJOIN, FILTER, STDEV.S ...) are stored as "
                "_xlfn.NAME. A file that stores the bare name (typical of generated workbooks) shows #NAME? in "
                "Excel until each formula is re-entered.",
      detection="Function tokens whose canonical name is in the post-2007 list but were written without the "
                "_xlfn. prefix (including worksheet-function forms such as _xlws.FILTER, which Excel stores as "
                "_xlfn._xlws.FILTER).",
      remedy="Write the function as _xlfn.NAME in the file (the user still sees NAME), or have Excel re-save it.",
      false_positives="Other spreadsheet applications may accept the bare name; Excel is the reference here.",
      references=(OPENPYXL_XLFN, SML_REF), needs=("formulas",), reproduce=TRACE)
def missing_xlfn(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    ev = []
    for nid, fc in enumerate(m.cells):
        if fc.text is None:
            continue
        p = m.parsed.get(fc.text)
        if p is None or p.toks is None:
            continue
        for t in p.toks:
            if t.kind == "func" and missing_prefix(t.text):
                ev.append(_ev(m, nid, _formula_text(fc), f"_xlfn.{t.text}(",
                              note=f"{t.text}( stored without the _xlfn. prefix; {_cached(fc)}"))
                break
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} formula cell(s) store a newer function without _xlfn.", ev)
    return ctx.passed(meta, "No post-2007 function is stored without its _xlfn. prefix.")


# ------------------------------------------------------------------------------------------------ D-VOL-001
@rule(id="D-VOL-001", title="Volatile functions", layer="D", axis=Axis.NUMERICAL, category="functions",
      severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="NOW, TODAY, RAND, OFFSET, INDIRECT, INFO and CELL recalculate on every change: saved results "
                "cannot be reproduced from the inputs alone, and large models slow down.",
      detection="Function calls in formula cells (shared formulas counted per cell).",
      remedy="Replace OFFSET/INDIRECT with INDEX; put the valuation date in an input cell instead of TODAY().",
      references=(MS_VOLATILE,), needs=("formulas",), reproduce=TRACE)
def volatile(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    ev = []
    for canon, raw, nid, n in sorted(_func_uses(m)):
        if canon in VOLATILE:
            ev.append(_ev(m, nid, f"{raw}() in {n} place(s); first: {_formula_text(m.cells[nid])}",
                          "non-volatile equivalent"))
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} volatile function(s) in use.", ev)
    return ctx.passed(meta, "No volatile functions.")


# ------------------------------------------------------------------------------------------------ I-FRM-001
_SAFE_LINK = re.compile(r"^(?:https?://|mailto:|#)", re.I)


@rule(id="I-FRM-001", title="Formulas that execute code or reach outside the workbook", layer="I",
      axis=Axis.SECURITY, category="formula-security", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="DDE references (app|'topic'!item) and CALL/REGISTER.ID can start programs or load code when the "
                "workbook recalculates; WEBSERVICE, RTD, IMAGE, STOCKHISTORY and CUBE functions contact external "
                "services; HYPERLINK to non-web targets can open local files.",
      detection="DDE tokens, function calls and literal HYPERLINK targets in every formula cell.",
      remedy="Remove DDE and CALL/REGISTER.ID formulas; review every external data function.",
      false_positives="Legitimate market-data workbooks use RTD/STOCKHISTORY; these are REVIEW_REQUIRED, not FAIL.",
      references=("OWASP: CSV Injection", "Microsoft Support: Block or unblock external content (DDE)"),
      needs=("formulas",), reproduce=TRACE)
def formula_security(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    hard, review = [], []
    seen_text: set[str] = set()
    for nid, fc in enumerate(m.cells):
        if fc.text is None or fc.text in seen_text:
            continue
        seen_text.add(fc.text)
        p = m.parsed.get(fc.text)
        if p is None or not p.ok:
            if fc.text and "|" in fc.text:
                review.append(_ev(m, nid, _formula_text(fc), note="unparsed formula containing '|' (possible DDE)"))
            continue
        for d in p.dde:
            hard.append(_ev(m, nid, _formula_text(fc), "no DDE", note=f"DDE remote reference {d}"))
        for canon in p.funcs:
            if canon in EXECUTES:
                hard.append(_ev(m, nid, _formula_text(fc), f"no {canon}()", note="calls code in a DLL/XLL"))
            elif canon in FETCHES:
                review.append(_ev(m, nid, _formula_text(fc), note=f"{canon}() contacts an external service"))
        for tgt in p.hyperlink_targets:
            if not _SAFE_LINK.match(tgt.strip()):
                review.append(_ev(m, nid, _formula_text(fc), "http(s), mailto or in-workbook target",
                                  note=f"HYPERLINK target {tgt!r}"))
    if hard:
        return ctx.make(meta, Status.FAIL, f"{len(hard)} formula(s) can execute code.", hard + review)
    if review:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(review)} formula(s) reach outside the workbook.", review)
    return ctx.passed(meta, "No DDE, code-calling or external-data functions in formulas.")


# ------------------------------------------------------------------------------------------------ patterns
def _neighbours(r: int, c: int):
    return (("column", (r - 1, c), (r + 1, c)), ("row", (r, c - 1), (r, c + 1)))


MAX_BLOCK_STRIDE = 400


def _block_start(pos: dict, sigs: list[str], r: int, c: int, axis: str) -> int | None:
    """Stride k when this cell starts a repeated block (scenario or case blocks stacked down a sheet): the cell and
    the one after it repeat the cells k before them, and the cell k before also starts a block. None otherwise."""
    dr, dc = (1, 0) if axis == "column" else (0, 1)
    here, nxt = pos.get((r, c)), pos.get((r + dr, c + dc))
    if here is None or nxt is None:
        return None
    for k in range(2, MAX_BLOCK_STRIDE + 1):
        a = pos.get((r - k * dr, c - k * dc))
        if a is None or sigs[a] != sigs[here]:
            continue
        b = pos.get((r + dr - k * dr, c + dc - k * dc))
        if b is None or sigs[b] != sigs[nxt]:
            continue
        before = pos.get((r - (k + 1) * dr, c - (k + 1) * dc))
        if before is None or sigs[before] != sigs[a]:
            return k
    return None


_AGGREGATES = {"SUM", "SUBTOTAL", "AGGREGATE", "AVERAGE", "COUNT", "COUNTA", "MAX", "MIN", "PRODUCT"}


def _is_subtotal(m: FM.FormulaModel, fc: FM.FCell, before: tuple[int, int]) -> bool:
    """A total row/column: an aggregate over a range of this sheet that ends at the preceding neighbour."""
    p = m.parsed.get(fc.text or "")
    if p is None or not p.ok or not (set(p.funcs) & _AGGREGATES):
        return False
    dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
    for ref in p.refs:
        if ref.area is None or ref.area.single or ref.book is not None:
            continue
        if ref.sheet and m.sheet_index.get(ref.sheet.lower()) != fc.sheet:
            continue
        area = FM.F.shift_area(ref.area, dr, dc) if (dr or dc) else ref.area
        if area is None:
            continue
        r1, c1, r2, c2 = area.bounds()
        if (r2, c2) == before or (before[0] == r2 and c1 <= before[1] <= c2) or \
                (before[1] == c2 and r1 <= before[0] <= r2):
            return True
    return False


@rule(id="D-PAT-001", title="Copied formulas are consistent with their neighbours", layer="D", axis=Axis.NUMERICAL,
      category="patterns", severity=Severity.MAJOR, confidence=Confidence.LOW,
      rationale="A formula that differs from identical formulas directly above and below it (or left and right) is "
                "the classic sign of an overwritten or mis-copied cell.",
      detection="Formulas are compared in R1C1 form (references relative to the cell). A cell is flagged when both "
                "neighbours in a column (or row) share one R1C1 formula and the cell's differs. 'Same structure' "
                "means only the references differ (the most suspicious case). A cell that starts a repeated block "
                "(it and the next cell repeat the cells k rows or columns before, which also start a block: "
                "scenario or case blocks stacked down a sheet) is a layout, not a break, and is counted, not "
                "flagged. So is a cell that differs from the cells above and below but matches the cell beside it "
                "in its own row (or column): a separate line item, such as a row of periods.",
      remedy="Re-copy the formula from its neighbour, or document why this cell is different.",
      false_positives="Deliberate one-off adjustments. Total rows/columns (SUM, SUBTOTAL ... over the range that ends "
                      "at the preceding neighbour) are recognised and not flagged.",
      references=(MS_INCONSISTENT, FAST), needs=("formulas",), reproduce=TRACE)
def pattern_breaks(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    sigs = FM.signatures(m)
    ev = []
    blocks: Counter = Counter()
    lines: Counter = Counter()
    for nid, fc in enumerate(m.cells):
        if fc.kind in ("array", "dataTable"):
            continue
        pos = m.pos_index[fc.sheet]
        for axis, a, b in _neighbours(fc.row, fc.col):
            na, nb = pos.get(a), pos.get(b)
            if na is None or nb is None or sigs[na] != sigs[nb] or sigs[nid] == sigs[na]:
                continue
            same_shape = FM.shape(sigs[nid]) == FM.shape(sigs[na])
            if not same_shape and _is_subtotal(m, fc, a):
                continue
            k = _block_start(pos, sigs, fc.row, fc.col, axis)
            if k is not None:
                blocks[(m.sheets[fc.sheet].name, axis, k)] += 1
                break
            # the cell continues its own line the other way (a row of periods that differs from the rows above and
            # below): a separate line item, not a break
            o1, o2 = ((fc.row, fc.col - 1), (fc.row, fc.col + 1)) if axis == "column" else \
                ((fc.row - 1, fc.col), (fc.row + 1, fc.col))
            if any(pos.get(o) is not None and sigs[pos[o]] == sigs[nid] for o in (o1, o2)):
                lines[(m.sheets[fc.sheet].name, axis)] += 1
                break
            nbr = m.cells[na]
            ev.append(_ev(m, nid, _formula_text(fc), f"like {n_to_col(nbr.col)}{nbr.row}: {_formula_text(nbr)}",
                          note=f"{'same structure, different references' if same_shape else 'different structure'}"
                               f" from both {axis} neighbours"))
            break
    layout = ""
    if blocks:
        layout = " Not flagged: " + "; ".join(
            f"{n} cell(s) starting repeated {k}-{'row' if axis == 'column' else 'column'} blocks on '{sheet}'"
            for (sheet, axis, k), n in sorted(blocks.items())) + " (each repeats the block before it)."
    if lines:
        layout += (" Not flagged: " if not blocks else " Also not flagged: ") + "; ".join(
            f"{n} cell(s) on '{sheet}'" for (sheet, _), n in sorted(lines.items())) + (
            " that differ from the lines on either side but match their own row or column (separate line items).")
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} formula(s) break the pattern of their neighbours." + layout,
                        ev)
    return ctx.passed(meta, f"No pattern breaks among {len(m.cells)} formula cells." + layout)


@rule(id="D-PAT-002", title="No typed numbers inside runs of copied formulas", layer="D", axis=Axis.NUMERICAL,
      category="patterns", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A constant sitting between identical formulas is usually a formula overwritten with a typed value; "
                "it stops updating when inputs change.",
      detection="Numeric constant cells whose two neighbours in a column (or row) carry the same R1C1 formula.",
      remedy="Restore the formula, or move the override to a clearly marked input cell.",
      false_positives="Deliberate, documented overrides.", references=(MS_INCONSISTENT, FAST), needs=("formulas",),
      reproduce=TRACE)
def constants_in_runs(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    sigs = FM.signatures(m)
    ev = []
    capped = [sc.name for sc in m.sheets if sc.constants_capped]
    for sc in m.sheets:
        pos = m.pos_index[sc.index]
        for (r, c), val in sc.constants.items():
            for axis, a, b in _neighbours(r, c):
                na, nb = pos.get(a), pos.get(b)
                if na is not None and nb is not None and sigs[na] == sigs[nb]:
                    nbr = m.cells[na]
                    ev.append(Evidence("cell", {"part": sc.part, "sheet": sc.name, "cell": f"{n_to_col(c)}{r}"},
                                       f"constant {val}", f"formula like {n_to_col(nbr.col)}{nbr.row}: "
                                       f"{_formula_text(nbr)}", f"between identical formulas in its {axis}"))
                    break
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} typed number(s) inside formula runs.", ev)
    if capped:
        return ctx.make(meta, Status.INCONCLUSIVE, "More stored constants than the memory budget keeps; not every "
                        "cell was checked (raise it with 'eae audit --memory-mb N').",
                        [Evidence("sheet", {"sheet": s}, "constant cells beyond what the memory budget keeps")
                         for s in capped], reason="constants capped by the memory budget")
    return ctx.passed(meta, "No typed numbers between identical formulas.")


_EXEMPT = {("0", None), ("1", None), ("2", "^"), ("100", "*"), ("100", "/")}
# Unit and calendar conversions used to multiply or divide (hours per year, days per year, months, scale to
# thousands/millions). Not flagged; counted and listed in the result so the exemption can be reviewed.
UNIT_CONSTANTS = {"7", "12", "24", "52", "60", "360", "365", "366", "3600", "8760", "8784", "86400", "1000",
                  "1000000", "1000000000", "0.001", "1e-06", "1e-09"}


def _flagged(p) -> tuple[list[str], list[str]]:
    """(flagged literals, unit constants set aside) of a parsed formula."""
    flagged, units = [], []
    for v, op in p.literals:
        n = _norm(v)
        if (n, None) in _EXEMPT or (n, op) in _EXEMPT:
            continue
        (units if op in ("*", "/") and n in UNIT_CONSTANTS else flagged).append(v)
    return flagged, units


_SIG_NUM = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?")


def _pattern(sig: str) -> str:
    """R1C1 signature with typed numbers blanked (references kept): copies of one formula that differ only in a
    typed number (=X^3, =X^4, ... one per row) share a pattern, so they are one fix."""
    out, last = [], 0
    for mt in FM._SIG_REF.finditer(sig):
        out.append(_SIG_NUM.sub("#", sig[last:mt.start()]))
        out.append(mt.group(0))
        last = mt.end()
    out.append(_SIG_NUM.sub("#", sig[last:]))
    return "".join(out)


@rule(id="D-HC-001", title="Hard-coded numbers in formulas", layer="D", axis=Axis.NUMERICAL, category="patterns",
      severity=Severity.MINOR, confidence=Confidence.LOW,
      rationale="Numbers typed into formulas (=B5*1.17) are invisible assumptions: they are not labelled, not "
                "sourced and are missed when inputs change.",
      detection="Numeric literals that are operands of + - * / ^ (function arguments such as ROUND(x,2) are not "
                "counted; 0 and 1, squaring (^2) and percentage scaling by 100 are exempt; unit and calendar "
                "conversions used to multiply or divide (8760 hours, 365 days, 12 months, 1000, 1000000 ...) are "
                "counted separately and not flagged), and formulas that are only a typed value (=5, =2/3). Findings "
                "are grouped by pattern: copies of one formula that differ only in a typed number (an exponent "
                "typed 3, 4, 5 ... down a column) are one finding with every value listed.",
      remedy="Move the number into a labelled input cell and reference it; for a number that changes from row to "
             "row, reference the column that holds it (a period counter, a year).",
      false_positives="Physical constants and other conversions not in the unit list; review the list. The unit "
                      "list is shown in the result.",
      references=(FAST,), needs=("formulas",), reproduce=TRACE)
def hard_coded(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    sigs = FM.signatures(m)
    unit_uses: Counter = Counter()
    flagged: dict[tuple[int, int, int], int] = {}
    for nid, fc in enumerate(m.cells):
        if fc.text is None:
            continue
        p = m.parsed.get(fc.text)
        if p is None or not p.ok:
            continue
        lits, units = _flagged(p)
        for u in set(units):
            unit_uses[_norm(u)] += 1
        if lits or p.constant_only:
            flagged[(fc.sheet, fc.row, fc.col)] = nid
    # One finding per root cause: cells with one pattern (copies differing only in typed numbers), joined with cells
    # in the same column or row that have the same shape (a formula rewritten by hand on every row, each reading a
    # different column and typing a different number).
    parent = {nid: nid for nid in flagged.values()}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    first: dict[tuple, int] = {}
    for (sh, r, c), nid in flagged.items():
        if m.parsed[m.cells[nid].text].constant_only:
            union(nid, first.setdefault((sh, sigs[nid]), nid))
            continue
        union(nid, first.setdefault((sh, _pattern(sigs[nid])), nid))
        shp = FM.shape(_pattern(sigs[nid]))
        union(nid, first.setdefault((sh, "col", c, shp), nid))
        union(nid, first.setdefault((sh, "row", r, shp), nid))
    groups: dict[int, list[int]] = defaultdict(list)
    for key in sorted(flagged):                         # sheet, row, column order: the first cell leads
        groups[find(flagged[key])].append(flagged[key])
    ev = []
    distinct = 0
    for _, nids in sorted(groups.items(), key=lambda kv: kv[1][0]):
        fc = m.cells[nids[0]]
        p = m.parsed[fc.text]
        variants = {sigs[n] for n in nids}
        distinct += len(variants)
        if p.constant_only:
            what = "the formula is only a typed value"
        else:
            vals: list[str] = []
            for n in nids:
                for v in _flagged(m.parsed[m.cells[n].text])[0]:
                    if v not in vals:
                        vals.append(v)
            shown = ", ".join(vals[:12]) + (f", ... ({len(vals)} values)" if len(vals) > 12 else "")
            what = f"literal(s) {shown}"
            if len(variants) > 1:
                what += (f"; {len(variants)} hand-written variants of one formula (one fix: write it once, "
                         "referencing the cells that hold the numbers, and copy it)")
        ev.append(_ev(m, nids[0], _formula_text(fc), "references to labelled inputs",
                      note=f"{what}; {len(nids)} cell(s) share this pattern"))
    units = ""
    if unit_uses:
        units = (" Unit and calendar conversions not flagged: " +
                 ", ".join(f"{u} in {n} formula cell(s)" for u, n in sorted(unit_uses.items(), key=lambda x: -x[1]))
                 + ".")
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} pattern(s) of hard-coded numbers ({distinct} distinct "
                        f"formula(s), {sum(len(v) for v in groups.values())} cells).{units}", ev)
    return ctx.passed(meta, "No hard-coded numbers in arithmetic." + units)


def _norm(v: str) -> str:
    try:
        f = float(v)
    except ValueError:
        return v
    return str(int(f)) if f == int(f) else repr(f)


# ------------------------------------------------------------------------------------------------ C-ROLE-001
ROLES = ("input", "calculation", "output", "data", "documentation", "mixed", "empty")
_HINTS = [("input", r"input|assumption|driver|param|scenario"), ("calculation", r"calc|work|model|engine"),
          ("output", r"output|summary|dashboard|report|result|kpi"), ("data", r"data|raw|import|extract|source"),
          ("documentation", r"cover|readme|notes?|instruction|content|toc|index|about|change ?log")]


def sheet_roles(m: FM.FormulaModel, declared: dict[str, str]) -> list[dict]:
    incoming: Counter = Counter()
    outgoing: Counter = Counter()
    for fc in m.cells:
        p = m.parsed.get(fc.text or "")
        if p is None or not p.ok:
            continue
        for ref in p.refs:
            if ref.sheet and ref.book is None:
                t = m.sheet_index.get(ref.sheet.lower())
                if t is not None and t != fc.sheet:
                    incoming[t] += 1
                    outgoing[fc.sheet] += 1
    out = []
    for sc in m.sheets:
        f, k, t = len(sc.formulas), len(sc.constants), sc.text_cells
        if sc.name in declared:
            out.append({"sheet": sc.name, "role": declared[sc.name], "confidence": "DECLARED",
                        "basis": "declared in the profile"})
            continue
        if f + k + t == 0:
            role = "empty"
        elif f == 0 and k == 0:
            role = "documentation"
        elif f == 0:
            role = "data" if k >= 500 and not incoming[sc.index] else "input"
        elif f / (f + k) >= 0.8:
            role = "output" if incoming[sc.index] == 0 and outgoing[sc.index] > 0 else "calculation"
        else:
            role = "mixed"
        hint = next((r for r, rx in _HINTS if re.search(rx, sc.name, re.I)), None)
        conf = "MEDIUM" if hint is None else ("HIGH" if hint == role else "LOW")
        basis = (f"{f} formulas, {k} numeric constants, {t} text cells; referenced {incoming[sc.index]} time(s) from "
                 f"other sheets, refers to other sheets {outgoing[sc.index]} time(s)")
        if hint and hint != role:
            basis += f"; the sheet name suggests '{hint}'"
        out.append({"sheet": sc.name, "role": role, "confidence": conf, "basis": basis})
    return out


@rule(id="C-ROLE-001", title="Sheet roles discovered", layer="C", axis=Axis.TECHNICAL, category="inventory",
      severity=Severity.INFO, confidence=Confidence.LOW,
      rationale="Financial checks need to know which sheets are inputs, calculations and outputs; mixed sheets "
                "(typed inputs among formulas) are a common source of error.",
      detection="Per sheet: share of formulas among numeric cells, text cells, and cross-sheet references in and "
                "out; compared with the sheet name. Confidence is HIGH when structure and name agree, LOW when they "
                "disagree. Roles declared in the profile (sheet_roles) override discovery.",
      remedy="Declare roles in the profile when discovery is LOW confidence.",
      false_positives="This is a classification, not a finding; it never fails.",
      references=(FAST,), needs=("formulas",), reproduce="eae audit {file} --json | jq .inventory.sheet_roles")
def roles(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.sheets:
        return ctx.not_applicable(meta, "No worksheets were analysed.")
    rs = sheet_roles(m, ctx.profile.sheet_roles)
    ev = [Evidence("sheet", {"sheet": r["sheet"]}, f"role={r['role']} confidence={r['confidence']}",
                   note=r["basis"]) for r in rs]
    low = sum(1 for r in rs if r["confidence"] == "LOW")
    return ctx.passed(meta, f"{len(rs)} sheet(s) classified" + (f"; {low} with LOW confidence (declare them in "
                      "the profile's sheet_roles)." if low else "."), ev)
