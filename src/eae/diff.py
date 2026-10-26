"""Workbook-to-workbook comparison for save round-trips (``eae diff ORIGINAL RESAVED``).

Typical use: open a file in Excel (or another application), save it under a new name, and check that nothing the
reader depends on changed. Both files are read with the same parsers the audit uses; neither is modified.

Compared: sheet names, order and visibility; defined names (normalised formula text); per-cell formulas (by R1C1
signature, so shared/expanded formulas compare equal); constant values; stored formula results; the 1904 date
system; calculation settings. Not compared (and listed in the output): styles and number formats, column widths,
charts, drawings, comments, data validation, conditional formatting, pivot tables, macros.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field

from . import evaluator as E
from . import formulas as FM
from .context import AuditContext
from .formula import n_to_col
from .intake import read_input
from .orchestrator import PROVIDERS
from .profiles import Profile
from .runner import network_blocked

NOT_COMPARED = ("styles and number formats", "row heights and column widths", "charts and drawings", "comments",
                "data validation", "conditional formatting", "pivot tables", "VBA projects", "external link caches")
# calcPr attributes and their ECMA-376 defaults (an absent attribute means the default).
CALC_DEFAULTS = {"calcMode": "auto", "fullCalcOnLoad": "false", "fullPrecision": "true", "iterate": "false",
                 "iterateCount": "100", "iterateDelta": "0.001", "refMode": "A1"}


def _calc(pr: dict, k: str) -> str:
    v = pr.get(k, CALC_DEFAULTS[k])
    if v in ("1", "0") and CALC_DEFAULTS[k] in ("true", "false"):
        return "true" if v == "1" else "false"
    if k == "iterateDelta":
        try:
            return repr(float(v))
        except ValueError:
            return v
    return v


def _canon_sig(sig: str) -> str:
    """Signature with spellings Excel treats as identical folded together (TRUE() and TRUE)."""
    return sig.replace("TRUE ( )", "TRUE").replace("FALSE ( )", "FALSE")


@dataclass
class Side:
    path: str
    sha256: str
    wb: object = None
    model: FM.FormulaModel | None = None
    problem: str = ""


@dataclass
class DiffResult:
    a: Side
    b: Side
    differences: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    truncated: int = 0

    def to_dict(self) -> dict:
        return {"original": {"path": self.a.path, "sha256": self.a.sha256, "problem": self.a.problem},
                "resaved": {"path": self.b.path, "sha256": self.b.sha256, "problem": self.b.problem},
                "identical_in_compared_scope": not self.differences and not (self.a.problem or self.b.problem),
                "compared": ["sheets", "defined names", "formulas", "constant values", "stored formula results",
                             "date system", "calculation settings"],
                "not_compared": list(NOT_COMPARED), "counts": self.counts, "differences": self.differences,
                "differences_not_listed": self.truncated}


def _load(path: str, profile: Profile) -> Side:
    with network_blocked():
        intake = read_input(path, profile.limits.max_file_bytes)
        ctx = AuditContext(intake=intake, profile=profile, providers=PROVIDERS,
                           deadline=time.monotonic() + profile.limits.time_budget(intake.size_bytes))
        side = Side(path, hashlib.sha256(intake.data).hexdigest())
        wf = ctx.fact("workbook")
        mf = ctx.fact("formulas")
    if wf.state != "ok" or wf.value is None:
        side.problem = f"workbook part unreadable: {wf.reason}"
        return side
    side.wb = wf.value
    if mf.state != "ok":
        side.problem = f"cells unreadable: {mf.reason}"
    else:
        side.model = mf.value
    return side


def _values(m: FM.FormulaModel, s: int) -> dict[tuple[int, int], object]:
    sc = m.sheets[s]
    out: dict[tuple[int, int], object] = {}
    for (r, c), raw in sc.constants.items():
        try:
            out[(r, c)] = float(raw)
        except ValueError:
            out[(r, c)] = raw
    ev = E.Evaluator(m)
    for (r, c) in sc.other:
        try:
            out[(r, c)] = ev.constant(s, r, c)
        except E.Unsupported as exc:
            out[(r, c)] = f"<{exc}>"
    return out


def compare(path_a: str, path_b: str, profile: Profile, limit: int = 500) -> DiffResult:
    a, b = _load(path_a, profile), _load(path_b, profile)
    res = DiffResult(a, b)
    counts = res.counts

    def add(kind: str, where: str, before, after, note: str = "") -> None:
        counts[kind] = counts.get(kind, 0) + 1
        if len(res.differences) < limit:
            res.differences.append({"kind": kind, "where": where, "original": before, "resaved": after,
                                    **({"note": note} if note else {})})
        else:
            res.truncated += 1

    if a.wb is None or b.wb is None:
        return res
    # workbook level ------------------------------------------------------------------------------------------
    sa = [(s.name, s.state) for s in a.wb.sheets]
    sb = [(s.name, s.state) for s in b.wb.sheets]
    if [n for n, _ in sa] != [n for n, _ in sb]:
        add("sheet-list", "workbook", [n for n, _ in sa], [n for n, _ in sb])
    for (n1, st1) in sa:
        st2 = dict(sb).get(n1)
        if st2 is not None and st1 != st2:
            add("sheet-visibility", n1, st1, st2)
    if a.wb.date1904 != b.wb.date1904:
        add("date-system", "workbook", "1904" if a.wb.date1904 else "1900", "1904" if b.wb.date1904 else "1900",
            "every date shifts by 1,462 days")
    for k in CALC_DEFAULTS:
        if _calc(a.wb.calc_pr, k) != _calc(b.wb.calc_pr, k):
            add("calc-setting", f"calcPr/@{k}", _calc(a.wb.calc_pr, k), _calc(b.wb.calc_pr, k),
                "absent attributes are shown with their ECMA-376 default")
    na = {(n, sc): t.strip() for n, t, sc in a.wb.defined_names}
    nb = {(n, sc): t.strip() for n, t, sc in b.wb.defined_names}
    for key in sorted(na.keys() | nb.keys(), key=lambda k: (k[0].lower(), k[1] or "")):
        if na.get(key) != nb.get(key):
            label = key[0] + (f" (sheet scope {key[1]})" if key[1] is not None else "")
            add("defined-name", label, na.get(key), nb.get(key))
    if a.model is None or b.model is None:
        return res
    # cells ---------------------------------------------------------------------------------------------------
    ma, mb = a.model, b.model
    siga, sigb = FM.signatures(ma), FM.signatures(mb)
    for sa_i, sca in enumerate(ma.sheets):
        sb_i = mb.sheet_index.get(sca.name.lower())
        if sb_i is None:
            continue
        scb = mb.sheets[sb_i]
        fa = {(f.row, f.col): i for i, f in enumerate(ma.cells) if f.sheet == sa_i}
        fb = {(f.row, f.col): i for i, f in enumerate(mb.cells) if f.sheet == sb_i}
        va, vb = _values(ma, sa_i), _values(mb, sb_i)

        def cell(rc: tuple[int, int]) -> str:
            return f"{sca.name}!{n_to_col(rc[1])}{rc[0]}"
        for rc in sorted(fa.keys() | fb.keys()):
            ia, ib = fa.get(rc), fb.get(rc)
            if ia is None:
                add("formula-added", cell(rc), E.show(va.get(rc, E.BLANK)), "=" + (mb.cells[ib].text or "?"))
                continue
            if ib is None:
                add("formula-removed", cell(rc), "=" + (ma.cells[ia].text or "?"), E.show(vb.get(rc, E.BLANK)),
                    "the formula was replaced by a value" if rc in vb else "")
                continue
            if siga[ia] != sigb[ib]:
                if _canon_sig(siga[ia]) == _canon_sig(sigb[ib]):
                    add("formula-rewritten-equivalent", cell(rc), "=" + (ma.cells[ia].text or "?"),
                        "=" + (mb.cells[ib].text or "?"), "same calculation, different spelling")
                else:
                    add("formula-changed", cell(rc), "=" + (ma.cells[ia].text or "?"),
                        "=" + (mb.cells[ib].text or "?"))
            try:
                ca = E.cached_value(ma.cells[ia], ma.shared_strings)
                cb = E.cached_value(mb.cells[ib], mb.shared_strings)
            except E.Unsupported as exc:
                if (ma.cells[ia].cached, ma.cells[ia].cached_type) == (mb.cells[ib].cached, mb.cells[ib].cached_type):
                    continue                     # stored exactly as before: unchanged, whatever it means
                add("result-unreadable", cell(rc), ma.cells[ia].cached, mb.cells[ib].cached, str(exc))
                continue
            if (ca is None) != (cb is None) or (ca is not None and not E.same(ca, cb)):
                add("stored-result-changed", cell(rc), E.show(ca) if ca is not None else "(none)",
                    E.show(cb) if cb is not None else "(none)")
        for rc in sorted((va.keys() | vb.keys()) - fa.keys() - fb.keys()):
            x, y = va.get(rc, E.BLANK), vb.get(rc, E.BLANK)
            if not (x == y or (E.is_num(x) and E.is_num(y) and E.same(x, y))):
                add("value-changed", cell(rc), E.show(x), E.show(y))
    for sca in ma.sheets:
        if mb.sheet_index.get(sca.name.lower()) is None:
            add("sheet-cells-not-compared", sca.name, "present", "missing")
    return res


def render_text(r: DiffResult) -> str:
    d = r.to_dict()
    lines = [f"original: {r.a.path}  sha256 {r.a.sha256[:16]}…",
             f"resaved : {r.b.path}  sha256 {r.b.sha256[:16]}…"]
    for side, name in ((r.a, "original"), (r.b, "resaved")):
        if side.problem:
            lines.append(f"  {name} could not be fully read: {side.problem}")
    if d["identical_in_compared_scope"]:
        lines.append("No differences in the compared scope.")
    else:
        lines.append(f"{sum(r.counts.values())} difference(s): "
                     + ", ".join(f"{k} {v}" for k, v in sorted(r.counts.items())))
        for x in r.differences:
            note = f"  ({x['note']})" if x.get("note") else ""
            lines.append(f"  [{x['kind']}] {x['where']}: {x['original']!s} -> {x['resaved']!s}{note}")
        if r.truncated:
            lines.append(f"  ... {r.truncated} more not listed")
    lines.append("Compared: " + ", ".join(d["compared"]) + ".")
    lines.append("NOT compared: " + ", ".join(d["not_compared"]) + ".")
    return "\n".join(lines)
