"""v0.10.0: `eae fix` classes that restructure the model without changing any result.

  extract-typed-numbers      D-HC-001  a number typed inside formulas moves to a labelled input cell (or links to
                                       the existing input that holds it), and a sensitivity axis written as
                                       base + typed offsets becomes base + position offset x step
  retire-unused-inputs       D-INP-001 a labelled input no formula reads is turned into a note, so nobody edits it
                                       expecting the model to move (its value stays visible beside its label)
  remove-ineffective-checks  F-CTL-001 a check proven unable to fail (both sides computed from the same inputs, no
                                       injected fault changed it) is removed and a note left in its place

Every rewrite keeps every stored result: rewritten formulas are verified to give the stored value bit for bit
before they are planned, and the fixer's re-audit recalculates them again (E-REC-001) and drops the class on any
difference. Cells whose removal would change another formula's result are left alone.
"""
from __future__ import annotations

import re
import time
from typing import Any

from . import evaluator as E
from . import formula as F
from . import formulas as FM
from .formula import n_to_col
from .finance.controls import CHECK_SHEET
from .models import Status

AXIS_MIN = 3
NOTE_RETIRED = "not read by any formula; kept as a note by eae fix: link it into the model or delete it"
NOTE_CHECK = ("Removed by eae fix: both sides were computed from the same inputs, so it could never fail. "
              "Replace it with a comparison against an independent source if one exists.")
BLOCK_TITLE = "CONSTANTS MOVED OUT OF FORMULAS BY eae fix (rename each label to say what the number is)"
_WORD = re.compile(r"[a-z][a-z&]{2,}")
_STOP = {"the", "and", "for", "per", "with", "from", "rate", "annual", "input", "inputs", "value", "values", "total",
         "risk", "shock", "scenario", "case", "base", "model", "check", "usd", "mm", "year", "years"}


PLAN_SECONDS = 600.0


def _shown(raw) -> str:
    """A stored number as a person would type it (2.5000000000000001E-2 -> 0.025)."""
    try:
        f = float(raw)
    except (TypeError, ValueError):
        return str(raw)
    return f"{f:.15g}"


def plan_deadline() -> float:
    """Evaluations made while planning get their own time, not what is left of the audit's budget: an audit that
    used most of its budget would otherwise make every value check fail and every fix look unsafe."""
    return time.monotonic() + PLAN_SECONDS


# ------------------------------------------------------------------------------------------------ helpers
def cell_text(m: FM.FormulaModel, fc: FM.FCell) -> str | None:
    """The formula as it reads in this cell (a shared child's text shifted from its master)."""
    if fc.text is None:
        return None
    if fc.origin is None:
        return fc.text
    return F.shift_formula(fc.text, fc.row - fc.origin[0], fc.col - fc.origin[1])


def where(m: FM.FormulaModel, s: int, r: int, c: int) -> str:
    return f"{m.sheets[s].name}!{n_to_col(c)}{r}"


def ref_text(m: FM.FormulaModel, s: int, r: int, c: int, from_sheet: int, abs_row: bool = True) -> str:
    a = f"${n_to_col(c)}{'$' if abs_row else ''}{r}"
    if s == from_sheet:
        return a
    name = m.sheets[s].name
    q = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) else "'" + name.replace("'", "''") + "'"
    return f"{q}!{a}"


def flagged_literals(src: str) -> list[tuple[int, str, str]]:
    """(position, text, operator) of the numbers D-HC-001 flags in a formula (same exemptions as the rule)."""
    from .rules.formula_rules import _EXEMPT, UNIT_CONSTANTS, _norm
    try:
        toks = F.tokenize(src)
        node = F.parse_tokens(src, toks)
    except (F.FormulaSyntaxError, RecursionError):
        return []
    out = []
    stack: list[tuple[F.Node, F.Node | None]] = [(node, None)]
    while stack:
        n, parent = stack.pop()
        if n.kind == "num" and parent is not None and parent.kind == "binop" and parent.value in FM.ARITH:
            k, op = _norm(n.value), parent.value
            if not ((k, None) in _EXEMPT or (k, op) in _EXEMPT or (op in ("*", "/") and k in UNIT_CONSTANTS)):
                out.append((n.pos, n.value, op))
        for ch in n.args:
            stack.append((ch, n))
    return sorted(out)


def _words(*texts: str) -> set[str]:
    return {w for t in texts for w in _WORD.findall((t or "").lower()) if w not in _STOP}


class Ctx:
    """What the planners share for one audit outcome (built once, cached on the outcome)."""

    def __init__(self, o):
        self.o = o
        self.m: FM.FormulaModel = o.ctx.get("formulas")
        _m, self.labels, _checks = o.ctx.get("finance_checks")
        from .rules.input_rules import inputs_of
        self.inp = inputs_of(o.ctx)
        self.res = {mm.id: r for mm, r in o.results}
        self._texts: dict[int, str | None] = {}
        self._groups: dict[tuple[int, int, int], list[int]] | None = None
        self._links: dict | None = None
        self._ev: E.Evaluator | None = None

    def text(self, nid: int) -> str | None:
        if nid not in self._texts:
            self._texts[nid] = cell_text(self.m, self.m.cells[nid])
        return self._texts[nid]

    def ev(self) -> E.Evaluator:
        if self._ev is None:
            self._ev = E.Evaluator(self.m, deadline=plan_deadline(), local=True)
        return self._ev

    def value(self, s: int, r: int, c: int):
        try:
            return self.ev().cell(s, r, c)
        except (E.Unsupported, RecursionError):
            return None

    def shared_groups(self) -> dict[tuple[int, int, int], list[int]]:
        """(sheet, master row, master col) -> node ids of a shared formula's master and children."""
        if self._groups is None:
            g: dict[tuple[int, int, int], list[int]] = {}
            for nid, fc in enumerate(self.m.cells):
                if fc.origin is not None:
                    g.setdefault((fc.sheet, *fc.origin), []).append(nid)
            for key in list(g):
                master = self.m.pos_index[key[0]].get(key[1:])
                if master is not None:
                    g[key].append(master)
            self._groups = g
        return self._groups

    def label(self, s: int, r: int, c: int) -> str:
        parts = [self.labels.row_label(s, r, c), self.labels.col_header(s, r, c)]
        return " | ".join(p.strip() for p in parts if p and p.strip())


def ctx_of(o) -> Ctx:
    c = getattr(o, "_fix_model_ctx", None)
    if c is None:
        c = Ctx(o)
        o._fix_model_ctx = c
    return c


class Writer:
    """Collects cell edits for the fixer's Edits, keeping shared formulas intact."""

    def __init__(self, cx: Ctx, ed, cls: str, rule_id: str):
        self.cx, self.ed, self.cls, self.rule = cx, ed, cls, rule_id
        self.formula_cells: set[int] = set()

    def _cell(self, s: int, r: int, c: int) -> dict[str, Any]:
        part = self.cx.m.sheets[s].part
        return self.ed.cells.setdefault(part, {}).setdefault(f"{n_to_col(c)}{r}", {})

    def _detach(self, nid: int) -> None:
        """Before a member of a shared formula changes, every member gets its own explicit formula text."""
        fc = self.cx.m.cells[nid]
        key = (fc.sheet, *(fc.origin or (fc.row, fc.col)))
        members = self.cx.shared_groups().get(key)
        if not members and fc.kind != "shared":
            return
        for other in members or [nid]:
            o = self.cx.m.cells[other]
            e = self._cell(o.sheet, o.row, o.col)
            if not ({"set_formula", "clear", "text", "number"} & e.keys()):
                t = self.cx.text(other)
                if t is None:
                    raise ValueError("shared formula member without readable text")
                e["set_formula"] = t
                e["materialised"] = True

    def set_formula(self, nid: int, text: str, note: str) -> None:
        fc = self.cx.m.cells[nid]
        self._detach(nid)
        e = self._cell(fc.sheet, fc.row, fc.col)
        e.pop("materialised", None)
        e["set_formula"] = text
        self.formula_cells.add(nid)
        self.ed.changes.append(self._change(where(self.cx.m, fc.sheet, fc.row, fc.col),
                                            "=" + (self.cx.text(nid) or ""), "=" + text, note))

    def clear(self, nid: int, note: str, text: str | None = None) -> None:
        fc = self.cx.m.cells[nid]
        self._detach(nid)
        e = self._cell(fc.sheet, fc.row, fc.col)
        for k in ("set_formula", "materialised"):
            e.pop(k, None)
        if text is None:
            e["clear"] = True
        else:
            e["text"] = text
        self.ed.changes.append(self._change(where(self.cx.m, fc.sheet, fc.row, fc.col),
                                            "=" + (self.cx.text(nid) or ""), text if text is not None else "(empty)",
                                            note))

    def put(self, s: int, r: int, c: int, value: str, kind: str, note: str, style_from: str | None = None,
            before: str = "(empty)") -> None:
        e = self._cell(s, r, c)
        e[kind] = value
        if style_from:
            e["style_from"] = style_from
        self.ed.changes.append(self._change(where(self.cx.m, s, r, c), before, value, note))

    def _change(self, loc, before, after, note):
        from .fixer import Change
        return Change(self.cls, self.rule, loc, before, after, note)


def _drop_calcchain(o, ed, cls: str, rule_id: str) -> None:
    """Formulas removed: the calculation chain would list cells that no longer calculate. Excel rebuilds it."""
    from .fixer import Change, _rels_of
    f = o.ctx.facts.get("opc")
    if not f or f.state != "ok":
        return
    opc = f.value
    for r in opc.relationships:
        if r.short_type == "calcChain" and r.resolved and r.resolved in opc.parts and r.resolved not in ed.delete:
            ed.delete.add(r.resolved)
            ed.overrides_drop.add(r.resolved)
            rels = _rels_of(r.resolved)
            if rels in opc.parts:
                ed.delete.add(rels)
            ed.rels_drop.setdefault(r.rels_part, set()).add(r.id or "")
            ed.changes.append(Change(cls, rule_id, r.resolved, "part present", "part removed",
                                     "formulas were removed; Excel rebuilds the calculation chain silently"))


# ------------------------------------------------------------------------------------------------ extract
def _axis_runs(cx: Ctx, cand: set[int]) -> list[dict[str, Any]]:
    """Sensitivity axes written as base +/- typed offset x step: runs of 3+ adjacent formula cells along a row or
    column that read the same one or two cells, contain only + - * and numbers, and whose stored values are
    exactly base + (position - centre) x step. The centre cell is the one whose value equals the base."""
    m = cx.m
    simple: dict[int, tuple[str, ...]] = {}

    def refs_of(nid: int) -> tuple[str, ...] | None:
        if nid in simple:
            return simple[nid]
        t = cx.text(nid)
        out = None
        if t:
            try:
                toks = [x for x in F.tokenize(t) if x.kind != "ws"]
            except F.FormulaSyntaxError:
                toks = []
            ok = bool(toks) and all(x.kind in ("ref", "num", "lparen", "rparen") or
                                    (x.kind == "op" and x.text in "+-*") for x in toks)
            refs = tuple(sorted({x.text for x in toks if x.kind == "ref"}))
            if ok and 1 <= len(refs) <= 2 and all(":" not in x for x in refs):
                out = refs
        simple[nid] = out
        return out

    runs, seen = [], set()
    for nid in sorted(cand):
        if nid in seen or refs_of(nid) is None:
            continue
        fc = m.cells[nid]
        pos = m.pos_index[fc.sheet]
        whole = set(refs_of(nid))

        def fits(x: int) -> bool:          # the centre may read only the base; the others base and step
            rx = refs_of(x)
            return rx is not None and x not in seen and set(rx) <= whole
        for dr, dc in ((1, 0), (0, 1)):
            r0, c0 = fc.row, fc.col
            while (r0 - dr, c0 - dc) in pos and fits(pos[(r0 - dr, c0 - dc)]):
                r0, c0 = r0 - dr, c0 - dc
            run = []
            r, c = r0, c0
            while (r, c) in pos and fits(pos[(r, c)]):
                run.append(pos[(r, c)])
                r, c = r + dr, c + dc
            if len(run) < AXIS_MIN:
                continue
            fit = _fit_axis(cx, run, refs_of(nid), dr == 1)
            if fit:
                runs.append(fit)
                seen.update(run)
                break
    return runs


def _resolve(cx: Ctx, nid: int, ref: str) -> tuple[int, int, int] | None:
    fc = cx.m.cells[nid]
    try:
        tok = next(t for t in F.tokenize(ref) if t.kind == "ref")
    except (StopIteration, F.FormulaSyntaxError):
        return None
    spec = tok.ref
    if spec is None or spec.area is None or not spec.area.single:
        return None
    s = fc.sheet
    if spec.sheet:
        s = cx.m.sheet_index.get(spec.sheet.lower())
        if s is None:
            return None
    return s, spec.area.r1, spec.area.c1


def _fit_axis(cx: Ctx, run: list[int], refs: tuple[str, ...], vertical: bool) -> dict[str, Any] | None:
    m = cx.m
    vals = []
    for n in run:
        try:
            v = E.cached_value(m.cells[n], m.shared_strings)
        except E.Unsupported:
            return None
        if not E.is_num(v) or isinstance(v, bool):
            return None
        vals.append(float(v))
    lits = set()
    for n in run:
        for t in F.tokenize(cx.text(n) or ""):
            if t.kind == "num":
                lits.add(t.text)
    nonint = [x for x in lits if not float(x).is_integer()]
    options = []
    for base in refs:
        loc_b = _resolve(cx, run[0], base)
        bv = cx.value(*loc_b) if loc_b else None
        if not E.is_num(bv) or isinstance(bv, bool):
            continue
        others = [x for x in refs if x != base]
        if others:
            if nonint:
                continue
            loc_s = _resolve(cx, run[0], others[0])
            sv = cx.value(*loc_s) if loc_s else None
            if not E.is_num(sv) or isinstance(sv, bool):
                continue
            options.append((base, float(bv), others[0], float(sv), None))
        elif len(nonint) == 1:
            options.append((base, float(bv), None, float(nonint[0]), nonint[0]))
    for base, bv, step_ref, sv, step_lit in options:
        centres = [i for i, v in enumerate(vals) if E.same(v, bv)]
        if len(centres) != 1 or sv == 0:
            continue
        ci = centres[0]
        # the rewritten formula performs the same floating-point operations; stored values may carry the writer's
        # rounding, so they are compared as E-REC-001 compares them
        if all(E.same(bv + (i - ci) * sv, v) for i, v in enumerate(vals)):
            return {"run": run, "base": base, "step_ref": step_ref, "step": sv, "step_lit": step_lit,
                    "centre": run[ci], "vertical": vertical}
    return None


def _int_sequences(cx: Ctx, cand: set[int], skip: set[int]) -> list[tuple[list[int], int, bool, list[int]]]:
    """Copies of one formula along a row or column that differ only in one whole number, which grows by one per
    cell (an exponent 1, 2, 3 ... per year): (cells, token index, vertical, values)."""
    m = cx.m
    toks_of: dict[int, list | None] = {}

    def toks(nid):
        if nid not in toks_of:
            try:
                toks_of[nid] = [t for t in F.tokenize(cx.text(nid) or "") if t.kind != "ws"]
            except F.FormulaSyntaxError:
                toks_of[nid] = None
        return toks_of[nid]

    sigs: dict[tuple[int, int], tuple | None] = {}
    seen_runs: set[tuple[int, int, int]] = set()      # (cell, token, direction) already inside a run looked at

    def sig(nid, i):
        """Token kinds and texts with token i blanked and references made relative to the cell."""
        if (nid, i) in sigs:
            return sigs[(nid, i)]
        sigs[(nid, i)] = v = _sig(nid, i)
        return v

    def _sig(nid, i):
        fc = m.cells[nid]
        ts = toks(nid)
        if ts is None:
            return None
        return tuple("#" if j == i else (F.signature([t], fc.row, fc.col) if t.kind == "ref" else t.text)
                     for j, t in enumerate(ts))

    out, used = [], set(skip)
    for nid in sorted(cand):
        if nid in used:
            continue
        ts = toks(nid)
        if not ts:
            continue
        fc = m.cells[nid]
        pos = m.pos_index[fc.sheet]
        flagged = {p for p, _t, _o in flagged_literals(cx.text(nid) or "")}
        done = False
        for i, t in enumerate(ts):
            if done or t.kind != "num" or t.pos not in flagged or not float(t.text).is_integer():
                continue
            key = sig(nid, i)
            for dr, dc in ((0, 1), (1, 0)):
                if (nid, i, dr) in seen_runs:
                    continue                  # its run was already found and rejected from another cell
                def same(n2):
                    t2 = toks(n2)
                    return t2 is not None and len(t2) == len(ts) and t2[i].kind == "num" and sig(n2, i) == key \
                        and float(t2[i].text).is_integer()
                r0, c0 = fc.row, fc.col
                while (r0 - dr, c0 - dc) in pos and same(pos[(r0 - dr, c0 - dc)]):
                    r0, c0 = r0 - dr, c0 - dc
                run, r, c = [], r0, c0
                while (r, c) in pos and same(pos[(r, c)]):
                    run.append(pos[(r, c)])
                    r, c = r + dr, c + dc
                seen_runs.update((n, i, dr) for n in run)
                if len(run) < AXIS_MIN:
                    continue
                ks = [int(float(toks(n)[i].text)) for n in run]
                if any(b - a != 1 for a, b in zip(ks, ks[1:])):
                    continue
                out.append((run, i, dr == 1, ks))
                used.update(run)
                done = True
                break
    return out


def link_targets(cx: Ctx) -> dict[tuple[int, float], tuple[int, int, int, str]]:
    """(formula node, number) -> the labelled input that holds exactly that number and whose label shares
    a word with the formula's context (the labels of the cells it reads, its row label and column header). The
    value must be distinctive and held by one labelled input only."""
    if cx._links is not None:
        return cx._links
    from .rules.input_rules import distinctive
    m = cx.m
    by_val: dict[float, list] = {}
    for s, r, c, v, label in cx.inp.inputs:
        by_val.setdefault(v, []).append((s, r, c, label))
    out: dict[tuple[int, float], tuple[int, int, int, str]] = {}
    r = cx.res.get("D-HC-001")
    if r is None or r.status is not Status.WARN:
        cx._links = out
        return out
    for nid in sorted(_candidates(cx)):
        fc = m.cells[nid]
        t = cx.text(nid)
        if not t:
            continue
        lits = flagged_literals(t)
        if not lits:
            continue
        ctx_words = None
        for p, txt, _op in lits:
            v = float(txt)
            cands = by_val.get(v, [])
            if len(cands) != 1 or not distinctive(v):
                continue
            s, rr, cc, label = cands[0]
            if ctx_words is None:
                texts = [cx.label(fc.sheet, fc.row, fc.col)]
                for tok in F.tokenize(t):
                    if tok.kind == "ref":
                        loc = _resolve(cx, nid, tok.text)
                        if loc:
                            texts.append(cx.labels.row_label(*loc))
                ctx_words = _words(*texts)
            if ctx_words & _words(label):
                out[(nid, v)] = (s, rr, cc, label)
    cx._links = out
    return out


def _input_sheet(cx: Ctx) -> tuple[int, int] | None:
    """(sheet, value column) where new inputs go: the input sheet holding the most labelled inputs."""
    from .rules.input_rules import INPUT_SHEET
    count: dict[int, dict[int, int]] = {}
    for s, _r, c, _v, _l in cx.inp.inputs:
        if INPUT_SHEET.search(cx.m.sheets[s].name):
            count.setdefault(s, {}).setdefault(c, 0)
            count[s][c] += 1
    if not count:
        return None
    s = max(count, key=lambda k: (sum(count[k].values()), -k))
    col = max(count[s], key=lambda k: (count[s][k], -k))
    return (s, col) if col > 1 else None


def _last_row(cx: Ctx, s: int) -> int:
    sc = cx.m.sheets[s]
    rows = [r for r, _ in sc.constants.keys()] + [r for r, _ in sc.other.keys()] + \
        [r for r, _ in cx.labels.text[s].keys()] + [f.row for f in sc.formulas]
    return max(rows, default=0)


def _style_source(cx: Ctx, s: int, col: int, value: float) -> str | None:
    """An existing input cell of the same kind (fraction or whole number) whose formatting the new input copies."""
    best = None
    for s2, r, c, v, _l in cx.inp.inputs:
        if s2 == s and c == col and (abs(v) < 1 and not float(v).is_integer()) == \
                (abs(value) < 1 and not float(value).is_integer()):
            best = f"{n_to_col(c)}{r}"
    return best


def _anchor(cx: Ctx, s: int, row: int | None = None, col: int | None = None) -> str | None:
    """An absolute reference that ROW()/COLUMN() can measure from: a cell in the given row (or column) that holds
    no formula, so the address-only reference can never form a loop."""
    pos = cx.m.pos_index[s]
    if row is not None:
        for c in [*range(col or 1, 0, -1), *range((col or 1) + 1, (col or 1) + 30)] if col else range(1, 30):
            if (row, c) not in pos:
                return f"${n_to_col(c)}${row}"
        return None
    for r in range(1, 1000):
        if (r, col) not in pos:
            return f"${n_to_col(col)}${r}"
    return None


def _candidates(cx: Ctx) -> set[int]:
    """Formula cells with a number D-HC-001 flags (decided once per distinct formula text)."""
    from .rules.formula_rules import _flagged
    hit: dict[str, bool] = {}
    out = set()
    for nid, fc in enumerate(cx.m.cells):
        if fc.text is None or fc.kind in ("array", "dataTable"):
            continue
        if fc.text not in hit:
            p = cx.m.parsed.get(fc.text)
            hit[fc.text] = bool(p is not None and p.ok and _flagged(p)[0])
        if hit[fc.text]:
            out.add(nid)
    return out


def plan_extract(o, ed) -> list[str]:
    cx = ctx_of(o)
    r = cx.res.get("D-HC-001")
    if r is None or r.status is not Status.WARN:
        return []
    m = cx.m
    notes: list[str] = []
    cand = _candidates(cx)
    if not cand:
        return []
    home = _input_sheet(cx)
    new_inputs: list[tuple[str, str, str]] = []          # (literal text, label, origin), in row order
    slot: dict[tuple, tuple[int, int, int]] = {}         # key -> (sheet, row, col) of the new input
    text: dict[int, str] = {}                            # rewritten formulas
    why: dict[int, str] = {}

    def new_input(key: tuple, lit: str, label: str, origin: str) -> tuple[int, int, int] | None:
        if key not in slot:
            if home is None:
                return None
            hs, col = home
            slot[key] = (hs, _last_row(cx, hs) + 3 + len(new_inputs), col)
            new_inputs.append((lit, label, origin))
        return slot[key]

    # 1. sensitivity axes written as base + typed offset x step
    for ax in _axis_runs(cx, cand):
        run, centre = ax["run"], m.cells[ax["centre"]]
        s = centre.sheet
        step = ax["step_ref"]
        if step is None:
            first, last = m.cells[run[0]], m.cells[run[-1]]
            rng = f"{m.sheets[s].name}!{n_to_col(first.col)}{first.row}:{n_to_col(last.col)}{last.row}"
            loc = new_input(("axis", s, run[0]), ax["step_lit"],
                            f"{cx.label(s, centre.row, centre.col) or m.sheets[s].name}: step of the axis {rng}", rng)
            if loc is None:
                continue
            step = ref_text(m, *loc, s)
        fn = "ROW" if ax["vertical"] else "COLUMN"
        anchor = _anchor(cx, s, row=centre.row, col=centre.col - 1) if ax["vertical"] else \
            _anchor(cx, s, col=centre.col)
        if anchor is None:
            continue
        for n in run:
            text[n] = f"{ax['base']}+({fn}()-{fn}({anchor}))*{step}"
            why[n] = "same value: the axis is the base input plus the cell's distance from the centre times the step"

    # 2. whole numbers that count up by one along a row or column (an exponent per year)
    for run, i, vertical, ks in _int_sequences(cx, cand, set(text)):
        fn = "ROW" if vertical else "COLUMN"
        planned = {}
        for n, k in zip(run, ks):
            fc = m.cells[n]
            ar, ac = (fc.row - k, fc.col) if vertical else (fc.row, fc.col - k)
            anchor = None
            if ar >= 1 and ac >= 1:
                anchor = _anchor(cx, fc.sheet, row=ar, col=fc.col - 1) if vertical else \
                    _anchor(cx, fc.sheet, col=ac)
            if anchor is None:
                planned = {}
                break
            t = cx.text(n) or ""
            tk = [x for x in F.tokenize(t) if x.kind != "ws"][i]
            planned[n] = t[:tk.pos] + f"({fn}()-{fn}({anchor}))" + t[tk.pos + len(tk.text):]
        for n, t in planned.items():
            text[n] = t
            why[n] = (f"same value: the counter is the cell's position in its {'column' if vertical else 'row'} "
                      "instead of a typed number")

    # 3. every other typed number: link to the labelled input that holds it, or move it to a new labelled input
    links = link_targets(cx)
    seen_keys: set[tuple] = set()
    parent: dict[tuple, tuple] = {}

    def find(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    todo: list[tuple[int, int, str, tuple]] = []
    held = {"exponent": 0, "check": 0}
    for nid in sorted(cand):
        fc = m.cells[nid]
        on_checks = bool(CHECK_SHEET.search(m.sheets[fc.sheet].name))
        for p, txt, op in flagged_literals(text.get(nid) or cx.text(nid) or ""):
            # v0.13.0: a typed exponent is a period count (it belongs to the model's year-index row) and a number in
            # a check is its tolerance or limit (it belongs beside the check): moving either into an input block
            # labelled "number typed in the formula" is what the reviewer rejected. Both stay for a person.
            if op == "^":
                held["exponent"] += 1
                continue
            if on_checks:
                held["check"] += 1
                continue
            key = (fc.sheet, float(txt), fc.row, fc.col)
            todo.append((nid, p, txt, key))
            seen_keys.add(key)
            for nb in ((fc.sheet, float(txt), fc.row - 1, fc.col), (fc.sheet, float(txt), fc.row, fc.col - 1)):
                if nb in seen_keys:
                    parent[find(key)] = find(nb)
    subs: dict[int, list[tuple[int, str, str, bool]]] = {}
    for nid, p, txt, key in todo:
        fc = m.cells[nid]
        tgt = links.get((nid, float(txt)))
        if tgt is not None:
            subs.setdefault(nid, []).append((p, txt, ref_text(m, tgt[0], tgt[1], tgt[2], fc.sheet), True))
            continue
        loc = new_input(("lit", find(key)), txt, (cx.label(fc.sheet, fc.row, fc.col) or m.sheets[fc.sheet].name) +
                        ": number typed in the formula", where(m, fc.sheet, fc.row, fc.col))
        if loc is None:
            continue
        subs.setdefault(nid, []).append((p, txt, ref_text(m, *loc, fc.sheet), False))
    for nid, lst in subs.items():
        t = text.get(nid) or cx.text(nid) or ""
        for p, txt, ref, _l in sorted(lst, reverse=True):
            t = t[:p] + ref + t[p + len(txt):]
        text[nid] = t
        linked = any(x[3] for x in lst)
        why[nid] = ("same value: the typed number now comes from " +
                    ("the labelled input that already holds it" if linked else "a new labelled input cell"))
    if home is None and any(flagged_literals(text.get(n) or cx.text(n) or "") for n in cand):
        notes.append("extract-typed-numbers: no input sheet was found to hold new labelled inputs; typed numbers no "
                     "existing input holds were left in their formulas")
    if held["exponent"]:
        notes.append(f"extract-typed-numbers: {held['exponent']} typed exponent(s) left in place: link them to the "
                     "model's year-index row by hand")
    if held["check"]:
        notes.append(f"extract-typed-numbers: {held['check']} number(s) in check formulas left in place: give each "
                     "check a tolerance or limit cell beside it by hand")
    w = Writer(cx, ed, "extract-typed-numbers", "D-HC-001")
    for nid in sorted(text):
        w.set_formula(nid, text[nid], why[nid])
    if new_inputs:
        hs, col = home
        top = _last_row(cx, hs) + 2
        w.put(hs, top, col - 1, BLOCK_TITLE, "text", "heading of the new inputs block")
        for k, (lit, label, origin) in enumerate(new_inputs):
            row = top + 1 + k
            w.put(hs, row, col - 1, label[:250], "text", "label of a new input")
            w.put(hs, row, col, lit, "number", f"new labelled input; was typed in the formula at {origin}",
                  style_from=_style_source(cx, hs, col, float(lit)))
            w.put(hs, row, col + 1, f"Was typed in the formula at {origin} (moved by eae fix)", "text",
                  "where the number came from")
    return notes


# ------------------------------------------------------------------------------------------------ retire
def plan_retire(o, ed) -> list[str]:
    cx = ctx_of(o)
    r = cx.res.get("D-INP-001")
    if r is None or r.status is not Status.WARN:
        return []
    m = cx.m
    linked = {(s, rr, cc) for s, rr, cc, _l in link_targets(cx).values()}
    # a start-year input that typed year headers should follow is about to be read (link-period-labels): turning
    # it into a note would leave those headers reading text
    yr = cx.res.get("D-YEAR-001")
    if yr is not None and yr.status in (Status.WARN, Status.REVIEW_REQUIRED):
        from .rules.review_rules import year_findings
        found, _starts = year_findings(o.ctx)
        linked |= {tuple(f.start[:3]) for f in found}
    w = Writer(cx, ed, "retire-unused-inputs", "D-INP-001")
    for e in r.all_evidence():
        sheet, cell = e.location.get("sheet"), e.location.get("cell")
        s = m.sheet_index.get((sheet or "").lower())
        mt = re.fullmatch(r"([A-Z]{1,3})(\d+)", cell or "")
        if s is None or not mt or "typed copy" in (e.note or ""):
            continue
        rr, cc = int(mt.group(2)), F.col_to_n(mt.group(1))
        if (s, rr, cc) in linked or FM.is_read(m, s, rr, cc) or (rr, cc) in m.pos_index[s]:
            continue
        raw = m.sheets[s].constants.get((rr, cc))
        if raw is None:
            continue
        w.put(s, rr, cc, f"{_shown(raw)} [{NOTE_RETIRED}]", "text",
              "the value stays visible, but no longer looks like a model input", before=str(raw))
    return []


# ------------------------------------------------------------------------------------------------ checks
_CANNOT = re.compile(r"none of \d+ injected fault\(s\) changed the check's result|algebraically identical")
_PASS_WORDS = {"PASS", "OK", "TRUE", "YES", "✓", "CHECK OK", "BALANCED", "TIES", "MATCH"}


def _passing(m: FM.FormulaModel, nid: int) -> bool:
    """The cell shows a passing check today (zero difference or a pass word). A check that reports a failure is
    never removed, even when no injected fault moves it: it is telling the reader something."""
    try:
        v = E.cached_value(m.cells[nid], m.shared_strings)
    except E.Unsupported:
        return False
    if isinstance(v, bool):
        return v
    if E.is_num(v):
        return abs(float(v)) <= 1e-6
    return isinstance(v, str) and v.strip().upper() in _PASS_WORDS


def plan_checks(o, ed) -> list[str]:
    cx = ctx_of(o)
    r = cx.res.get("F-CTL-001")
    if r is None or r.status not in (Status.FAIL, Status.WARN):
        return []
    m = cx.m
    notes: list[str] = []
    cand: set[int] = set()
    for e in r.all_evidence():
        note = e.note or ""
        if not _CANNOT.search(note) or "not tested" in note:
            continue
        s = m.sheet_index.get((e.location.get("sheet") or "").lower())
        mt = re.fullmatch(r"([A-Z]{1,3})(\d+)", e.location.get("cell") or "")
        if s is None or not mt:
            continue
        nid = m.pos_index[s].get((int(mt.group(2)), F.col_to_n(mt.group(1))))
        if nid is not None and _passing(m, nid) and m.cells[nid].kind not in ("array", "dataTable"):
            cand.add(nid)
    if not cand:
        return []
    n_cells = len(m.cells)
    rev: dict[int, list[int]] = {}
    for a, lst in enumerate(m.adj):
        for b in lst:
            rev.setdefault(b, []).append(a)

    def dependents(nid: int) -> set[int]:
        """Formula cells that read nid, directly or through a range."""
        out, todo = set(), [nid]
        seen = {nid}
        while todo:
            x = todo.pop()
            for y in rev.get(x, ()):
                if y in seen:
                    continue
                seen.add(y)
                if y < n_cells:
                    out.add(y)
                else:
                    todo.append(y)        # a range node: its readers
        return out

    # the rest of each check row: formula cells in the same row that only the removed cells read
    grow = True
    while grow:
        grow = False
        for nid in list(cand):
            fc = m.cells[nid]
            for p in m.adj[nid]:
                if p < n_cells and p not in cand:
                    pc = m.cells[p]
                    if pc.sheet == fc.sheet and pc.row == fc.row and _passing(m, p) and \
                            pc.kind not in ("array", "dataTable") and dependents(p) <= cand:
                        cand.add(p)
                        grow = True
    # a check may be the only reader of a labelled input: removing it would leave a dead input (D-INP-001), so
    # such rows stay for a person
    def direct(nid: int) -> set[tuple[int, int, int]]:
        try:
            refs = {x.text for x in F.tokenize(cx.text(nid) or "") if x.kind == "ref"}
        except F.FormulaSyntaxError:
            return set()
        return {at for ref in refs if (at := _resolve(cx, nid, ref)) is not None}
    rng = FM.ranges_by_sheet(m)
    targets: dict[tuple[int, int, int], set[int]] = {}
    for n in cand:
        for at in direct(n) & cx.inp.read:
            if not any(r1 <= at[1] <= r2 and c1 <= at[2] <= c2 for r1, c1, r2, c2 in rng.get(at[0], ())):
                targets.setdefault(at, set()).add(n)
    if targets:
        pat = re.compile("|".join(sorted({rf"\$?{n_to_col(c)}\$?{r}(?!\d)" for _s, r, c in targets})))
        for n in range(n_cells):
            if n in cand:
                continue
            t = cx.text(n)
            if t and pat.search(t):
                for at in direct(n) & targets.keys():
                    targets.pop(at, None)
                if not targets:
                    break
    rows_in = {(m.cells[n].sheet, m.cells[n].row) for ns in targets.values() for n in ns}
    if rows_in:
        cand = {n for n in cand if (m.cells[n].sheet, m.cells[n].row) not in rows_in}
        notes.append(f"remove-ineffective-checks: {len(rows_in)} check row(s) kept because they are the only "
                     "reader of a labelled input (removing them would leave that input unused)")
        if not cand:
            return notes
    # removal must not change any other formula's result: each row's first cell becomes the note text, the rest
    # are blank, exactly as written below
    ev = E.Evaluator(m, deadline=plan_deadline(), local=True)

    def written(c: set[int]) -> dict[tuple[int, int, int], Any]:
        first: dict[tuple[int, int], int] = {}
        for n in c:
            k = (m.cells[n].sheet, m.cells[n].row)
            if k not in first or m.cells[n].col < m.cells[first[k]].col:
                first[k] = n
        heads = set(first.values())
        return {(m.cells[n].sheet, m.cells[n].row, m.cells[n].col): NOTE_CHECK if n in heads else E.BLANK
                for n in c}
    while True:
        outside = set().union(*(dependents(n) for n in cand)) - cand
        ev.overrides = written(cand)
        bad = set()
        for d in outside:
            try:
                v = ev.check(d)
                old = E.cached_value(m.cells[d], m.shared_strings)
            except (E.Unsupported, RecursionError):
                v, old = None, object()
            if old is None or not E.same_stored(m.cells[d], old, v):
                bad.add(d)
        if not bad:
            break
        drop = {n for n in cand if dependents(n) & bad}
        rows = {(m.cells[n].sheet, m.cells[n].row) for n in drop}
        cand = {n for n in cand if (m.cells[n].sheet, m.cells[n].row) not in rows}
        readers = sorted({where(m, m.cells[d].sheet, m.cells[d].row, m.cells[d].col) for d in bad})
        notes.append(f"remove-ineffective-checks: {len(rows)} check row(s) kept because another formula's result "
                     f"depends on them ({', '.join(readers[:6])}{' ...' if len(readers) > 6 else ''})")
        if not cand:
            return notes
    w = Writer(cx, ed, "remove-ineffective-checks", "F-CTL-001")
    by_row: dict[tuple[int, int], list[int]] = {}
    for n in cand:
        by_row.setdefault((m.cells[n].sheet, m.cells[n].row), []).append(n)
    for (_s, _r), nids in sorted(by_row.items()):
        nids.sort(key=lambda n: m.cells[n].col)
        w.clear(nids[0], "proven unable to fail (F-CTL-001 evidence): replaced by a note", NOTE_CHECK)
        for n in nids[1:]:
            w.clear(n, "part of the same check row; nothing else reads it")
    _drop_calcchain(o, ed, "remove-ineffective-checks", "F-CTL-001")
    return notes


# ------------------------------------------------------------------------------------------------ v0.12.0
def eval_text(ev: E.Evaluator, s: int, r: int, c: int, text: str):
    """What a formula would give if written into (s, r, c), evaluated with the evaluator's values."""
    env = E._Env(ev, s, r, c, 0, 0, array=False)            # noqa: SLF001
    return env.final(env.ev(E._ast(text)))                  # noqa: SLF001


def plan_period_labels(o, ed) -> list[str]:
    """link-period-labels (D-YEAR-001): the first typed header row that has a period counter becomes a formula of
    the start-year input and the counter; every other typed header row links to it, column by column. Labels keep
    their text exactly; which year period 1 is stays a question for the modeller (the rule still asks it)."""
    from .rules.review_rules import year_findings, abs_ref
    cx = ctx_of(o)
    r = cx.res.get("D-YEAR-001")
    if r is None or r.status not in (Status.WARN, Status.REVIEW_REQUIRED):
        return []
    m = cx.m
    found, _starts = year_findings(o.ctx)
    typed = [f for f in found if not f.run.linked]
    if not typed:
        return []
    masters = [f for f in typed if f.offset is not None]
    if not masters:
        return ["link-period-labels not applied: no typed header row has a period counter beside it"]
    # the master: a row whose counter is typed (the model's own timeline), else the first
    def typed_counter(f):
        return all((f.run.counter_row, c) not in m.pos_index[f.run.sheet] for c in f.run.cols)
    master = sorted(masters, key=lambda f: (not typed_counter(f), f.run.sheet, f.run.row))[0]
    w = Writer(cx, ed, "link-period-labels", "D-YEAR-001")
    ev = cx.ev()
    notes: list[str] = []
    run, st = master.run, master.start
    planned: dict[tuple[int, int, int], tuple[str, Any]] = {}
    for c in run.cols:
        body = f"{abs_ref(m, st[0], st[1], st[2], run.sheet)}+{n_to_col(c)}${run.counter_row}" + \
            (f"{master.offset:+d}" if master.offset else "")
        if run.numeric:
            text = body
        else:
            text = (f"\"{run.pre}\"&" if run.pre else "") + f"({body})" + (f"&\"{run.suf}\"" if run.suf else "")
            if not run.pre and not run.suf:
                text = f"({body})&\"\""
        planned[(run.sheet, run.row, c)] = (text, None)
    targets = {(run.sheet, run.row, c): c for c in run.cols}
    for f in typed:
        if f is master:
            continue
        rr = f.run
        if set(rr.cols) - set(run.cols) or any(
                rr.texts[i] != run.texts[run.cols.index(c)] for i, c in enumerate(rr.cols)) or rr.numeric != run.numeric:
            notes.append(f"link-period-labels: {m.sheets[rr.sheet].name} row {rr.row} not linked (its labels differ "
                         f"from {m.sheets[run.sheet].name} row {run.row})")
            continue
        for c in rr.cols:
            planned[(rr.sheet, rr.row, c)] = (abs_ref(m, run.sheet, run.row, c, rr.sheet, row_abs=True,
                                                       col_abs=False), None)
    # verify: every planned formula gives today's label exactly (the master's against the input and counter)
    for (s_, r_, c_), (text, _) in planned.items():
        want = _value_label(cx, s_, r_, c_)
        if (s_, r_) != (run.sheet, run.row):
            got = want if planned.get((run.sheet, run.row, c_)) else None
        else:
            try:
                got = eval_text(ev, s_, r_, c_, text)
            except (E.Unsupported, RecursionError):
                got = None
        if got is None or (got != want and not (E.is_num(got) and E.is_num(want) and E.same(got, want))):
            return [f"link-period-labels not applied: {where(m, s_, r_, c_)} would show {E.show(got)} instead of "
                    f"{E.show(want)}"]
    for (s_, r_, c_), (text, _) in sorted(planned.items()):
        want = _value_label(cx, s_, r_, c_)
        kind = "add_formula" if isinstance(want, float) else "text_formula"
        w.put(s_, r_, c_, text if kind == "add_formula" else (text, want), kind,
              "same label; it now follows the start-year input" if (s_, r_) == (run.sheet, run.row) else
              f"same label; linked to {m.sheets[run.sheet].name} row {run.row}",
              before=E.show(want))
        ed.changes[-1].after = "=" + text
    return notes


def _value_label(cx: Ctx, s: int, r: int, c: int):
    v = cx.labels.text[s].get((r, c))
    if v is not None:
        return v
    x = cx.m.sheets[s].constants.get((r, c))
    return float(x) if x is not None else None


def plan_duplicate_rows(o, ed) -> list[str]:
    """relabel-duplicate-rows (D-HDR-001): the copy's label says what it is; nothing else changes."""
    from .rules.review_rules import duplicate_rows
    cx = ctx_of(o)
    r = cx.res.get("D-HDR-001")
    if r is None or r.status is not Status.WARN:
        return []
    w = Writer(cx, ed, "relabel-duplicate-rows", "D-HDR-001")
    for s, r1, r2, lc, lab, _n in duplicate_rows(cx.m, cx.labels):
        new = f"{lab} (copy of row {r1}, kept because formulas read it)" if _read_row(cx.m, s, r2) else \
            f"{lab} (copy of row {r1})"
        w.put(s, r2, lc, new, "text", f"the row repeats row {r1}; its label now says so", before=lab)
    return []


def _read_row(m: FM.FormulaModel, s: int, r: int) -> bool:
    """Whether any formula (or range a formula reads) reads a formula cell of this row."""
    ids = {nid for (rr, _cc), nid in m.pos_index[s].items() if rr == r}
    return any(x in ids for lst in m.adj for x in lst)


def plan_headline_status(o, ed) -> list[str]:
    """wire-headline-status (F-STAT-001): the headline reads every top-level check summary, in its own words
    (=IF(AND(<summary>=ok, <missing>=ok), ok, error)), so today's text is unchanged when everything passes."""
    from .finance import controls as C
    from .rules.review_rules import status_gaps, abs_ref
    cx = ctx_of(o)
    r = cx.res.get("F-STAT-001")
    if r is None or r.status is not Status.FAIL:
        return []
    got = status_gaps(o.ctx)
    if not got:
        return []
    gaps, _n = got
    m = cx.m
    _m, _labels, checks = o.ctx.get("finance_checks")
    by = {c.nid: c for c in checks}
    w = Writer(cx, ed, "wire-headline-status", "F-STAT-001")
    notes = []
    ev = cx.ev()

    def ok_err(nid):
        ch = by.get(nid)
        outs = [x for x in (ch.outcomes if ch else ()) if isinstance(x, str)]
        ok = [x for x in outs if x.strip().upper() in C.OK_WORDS]
        bad = [x for x in outs if x.strip().upper() in C.ERR_WORDS]
        return (ok[0], bad[0]) if ok and bad else None
    for gp in gaps:
        h = m.cells[gp.headline]
        if gp.headline in by:
            notes.append(f"wire-headline-status: {where(m, h.sheet, h.row, h.col)} is itself a check; left for a "
                         "person")
            continue
        shown = gp.shows[0]
        words = ok_err(shown)
        miss = [(x, ok_err(x)) for x in gp.missing]
        if words is None or any(wd is None for _x, wd in miss) or len(gp.shows) != 1:
            notes.append(f"wire-headline-status: {where(m, h.sheet, h.row, h.col)} not rewritten (the summaries "
                         "do not return OK/error text)")
            continue
        sc = m.cells[shown]
        conds = [f"{abs_ref(m, sc.sheet, sc.row, sc.col, h.sheet)}=\"{words[0]}\""] + [
            f"{abs_ref(m, m.cells[x].sheet, m.cells[x].row, m.cells[x].col, h.sheet)}=\"{wd[0]}\"" for x, wd in miss]
        text = f"IF(AND({','.join(conds)}),\"{words[0]}\",\"{words[1]}\")"
        try:
            got_v = eval_text(ev, h.sheet, h.row, h.col, text)
            stored = E.cached_value(h, m.shared_strings)
            if stored is None:
                stored = ev.cell(h.sheet, h.row, h.col)      # no saved result: compare with today's calculation
        except (E.Unsupported, RecursionError) as exc:
            notes.append(f"wire-headline-status: {where(m, h.sheet, h.row, h.col)} could not be evaluated ({exc})")
            continue
        if got_v != stored:
            notes.append(f"wire-headline-status: {where(m, h.sheet, h.row, h.col)} would change from "
                         f"{E.show(stored)} to {E.show(got_v)}; left for a person (a summary fails today)")
            continue
        w.set_formula(gp.headline, text, "same result today; the headline now also reads "
                      + ", ".join(where(m, m.cells[x].sheet, m.cells[x].row, m.cells[x].col) for x in gp.missing))
    return notes


PLANNERS = {"extract-typed-numbers": plan_extract, "retire-unused-inputs": plan_retire,
            "remove-ineffective-checks": plan_checks, "link-period-labels": plan_period_labels,
            "relabel-duplicate-rows": plan_duplicate_rows, "wire-headline-status": plan_headline_status}
