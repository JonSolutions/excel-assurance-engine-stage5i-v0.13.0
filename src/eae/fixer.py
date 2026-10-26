"""`eae fix`: write a corrected COPY of a workbook for the safe, mechanical finding classes, and prove each fix.

The original file is never opened for writing. Only changes that keep every formula's meaning and every input
value are applied automatically:

  remove-stale-calcchain   delete calcChain.xml when it points at missing sheets (Excel rebuilds it silently)
  remove-orphaned-parts    delete parts no relationship reaches (Excel never reads them)
  remove-macros-from-xlsx  delete a VBA project inside a macro-free .xlsx/.xltx (it can never run there)
  remove-saved-path        delete the x15ac:absPath element (the folder the file was last saved in)
  add-xlfn-prefix          store post-2007 functions as _xlfn.NAME (what Excel itself writes; users see NAME)
  store-results            store formula results the built-in evaluator recalculates exactly, where the stored
                           result is stale or missing (formulas unchanged; the change log lists old and new)

v0.10.0 adds classes that restructure the model without changing any stored result (see fix_model.py):

  extract-typed-numbers      numbers typed inside formulas move to labelled input cells (or link to the input that
                             already holds them); sensitivity axes become base + position x step
  retire-unused-inputs       a labelled input no formula reads becomes a visible note, so nobody edits it in vain
  remove-ineffective-checks  (opt-in, --class only) a check proven unable to fail is replaced by a note saying why

Everything else (broken checks, statement differences, external links...) changes numbers or business logic and
stays in the human fix plan. After applying, the copy is audited again: a class is
kept only if its findings went away and no rule got worse; otherwise the class is dropped and the copy rebuilt
without it. The fix log records every change and the before/after verdicts. A fix never turns an audit that is
not PASS into a claim of "no errors".
"""
from __future__ import annotations

import copy
import dataclasses
import io
import time
import json
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import Status

CLASSES = ("remove-stale-calcchain", "remove-orphaned-parts", "remove-macros-from-xlsx", "remove-saved-path",
           "add-xlfn-prefix", "store-results", "clear-personal-properties", "remove-broken-names",
           "link-typed-copies", "tie-sensitivity-centre", "restore-row-formula", "extract-typed-numbers",
           "retire-unused-inputs", "remove-ineffective-checks", "link-period-labels", "relabel-duplicate-rows",
           "wire-headline-status")
# Run only when asked for by name (--class): the reviewer rejected a copy whose checks had become labels. A check
# that cannot fail needs a person to rewrite it against an independent source; a note in its place is no better.
OPT_IN = ("remove-ineffective-checks",)
DEFAULT_CLASSES = tuple(c for c in CLASSES if c not in OPT_IN)
CLASS_RULES = {"remove-stale-calcchain": ("B-CALC-001",), "remove-orphaned-parts": ("B-PKG-001",),
               "remove-macros-from-xlsx": ("I-MAC-001",), "remove-saved-path": ("I-PII-001",),
               "add-xlfn-prefix": ("D-FN-002",), "store-results": ("E-REC-001", "D-CACHE-001"),
               "clear-personal-properties": ("I-PII-002",), "remove-broken-names": ("C-NAME-001",),
               "link-typed-copies": ("D-INP-002", "D-INP-001"), "tie-sensitivity-centre": ("D-SENS-001",),
               "restore-row-formula": ("D-INP-003",), "extract-typed-numbers": ("D-HC-001", "D-INP-001"),
               "retire-unused-inputs": ("D-INP-001",), "remove-ineffective-checks": ("F-CTL-001",),
               "link-period-labels": ("D-YEAR-001", "D-INP-001"), "relabel-duplicate-rows": ("D-HDR-001",),
               "wire-headline-status": ("F-STAT-001",)}
MAX_ROUNDS = 5
RANK = {"PASS": 0, "NOT_APPLICABLE": 0, "ACCEPTED_EXCEPTION": 1, "WARN": 2, "INCONCLUSIVE": 2, "NOT_TESTED": 2,
        "REVIEW_REQUIRED": 3, "ERROR_DURING_TEST": 4, "FAIL": 5}


class FixRefused(Exception):
    """The file must be repaired or rejected before anything can be fixed automatically."""


@dataclass
class Change:
    cls: str
    rule_id: str
    location: str
    before: str
    after: str
    note: str = ""

    def to_dict(self) -> dict[str, str]:
        d = {"class": self.cls, "rule_id": self.rule_id, "location": self.location, "before": self.before,
             "after": self.after}
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class Edits:
    delete: set[str] = field(default_factory=set)                       # parts to drop
    rels_drop: dict[str, set[str]] = field(default_factory=dict)        # rels part -> relationship ids
    overrides_drop: set[str] = field(default_factory=set)               # part names (no leading slash)
    cells: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)   # sheet part -> ref -> edit
    xml: dict[str, list[tuple[re.Pattern, bytes]]] = field(default_factory=dict)  # part -> regex replacements
    changes: list[Change] = field(default_factory=list)

    def empty(self) -> bool:
        return not (self.delete or self.rels_drop or self.overrides_drop or self.cells or self.xml)

    def merge(self, other: "Edits") -> None:
        """Add another class's edits (classes plan independent edits; two may touch one cell, e.g. a formula
        prefix and its refreshed stored result)."""
        self.delete |= other.delete
        self.overrides_drop |= other.overrides_drop
        for k, v in other.rels_drop.items():
            self.rels_drop.setdefault(k, set()).update(v)
        for part, refs in other.cells.items():
            for ref, e in refs.items():
                self.cells.setdefault(part, {}).setdefault(ref, {}).update(e)
        for part, subs in other.xml.items():
            self.xml.setdefault(part, []).extend(subs)
        self.changes.extend(other.changes)


def _plan(o, cls: set[str]) -> tuple[Edits, list[str]]:
    ed = Edits()
    _plan_package(o, cls, ed)
    return ed, _plan_formulas(o, cls, ed)


# Facts an outcome keeps once its planning is done: what the report and the package classes read. The formula
# model and the finance facts are dropped: on a model with 12,000 scenario rows one audit holds about 5 GB, and
# `eae fix` keeps the original's results for the whole run.
_KEEP_FACTS = {"zip", "opc", "workbook", "intake", "category"}


def _slim(o) -> None:
    for k in [k for k in o.ctx.facts if k not in _KEEP_FACTS]:
        del o.ctx.facts[k]
    for k in ("_inputs_cache", "_year_cache", "_status_cache", "_selector_cache", "_sizing_cache"):
        o.ctx.__dict__.pop(k, None)


# ------------------------------------------------------------------------------------------------ planning
def _results(o) -> dict[str, Any]:
    return {m.id: r for m, r in o.results}


def _plan_package(o, cls: set[str], ed: Edits) -> None:
    res = _results(o)
    opc = o.ctx.facts["opc"].value if o.ctx.facts.get("opc") and o.ctx.facts["opc"].state == "ok" else None
    if opc is None:
        return

    def drop_part(part: str, c: str, rule: str, why: str) -> None:
        ed.delete.add(part)
        ed.overrides_drop.add(part)
        rels = _rels_of(part)
        if rels in opc.parts:
            ed.delete.add(rels)
        for r in opc.relationships:
            if r.resolved == part and not r.mode:
                ed.rels_drop.setdefault(r.rels_part, set()).add(r.id or "")
        ed.changes.append(Change(c, rule, part, "part present", "part removed", why))

    if "remove-stale-calcchain" in cls and res.get("B-CALC-001") and \
            res["B-CALC-001"].status in (Status.FAIL, Status.WARN):
        for r in opc.relationships:
            if r.short_type == "calcChain" and r.resolved and r.resolved in opc.parts:
                drop_part(r.resolved, "remove-stale-calcchain", "B-CALC-001",
                          "calculation chain refers to sheets that do not exist; Excel rebuilds it")
    if "remove-orphaned-parts" in cls and res.get("B-PKG-001") and res["B-PKG-001"].status is not Status.PASS:
        for e in res["B-PKG-001"].all_evidence():
            p = e.location.get("part")
            if p and p in opc.parts and p not in opc.reachable and not p.endswith(".rels") and \
                    p != "[Content_Types].xml":
                drop_part(p, "remove-orphaned-parts", "B-PKG-001", "no relationship reaches this part")
    if "remove-macros-from-xlsx" in cls and res.get("I-MAC-001") and res["I-MAC-001"].status is Status.FAIL and \
            o.intake.extension in (".xlsx", ".xltx"):
        parts = [p for p in opc.parts if p.lower().endswith(".bin") and "vba" in p.lower()]
        sheets = [p for p in opc.parts if "macrosheet" in p.lower()]
        if parts and not sheets:
            for p in parts:
                drop_part(p, "remove-macros-from-xlsx", "I-MAC-001",
                          f"VBA project in a macro-free {o.intake.extension} package (it can never run there)")
    if "remove-saved-path" in cls and res.get("I-PII-001") and res["I-PII-001"].status is not Status.PASS:
        wbp = opc.workbook_part
        if wbp and any(e.location.get("part") == wbp for e in res["I-PII-001"].evidence):
            ed.xml.setdefault(wbp, []).extend([(ABSPATH_BLOCK, b""), (ABSPATH, b"")])
            ed.changes.append(Change("remove-saved-path", "I-PII-001", wbp, "x15ac:absPath (folder last saved in)",
                                     "removed", "Excel writes it again only if the file is saved from a folder"))
    if "clear-personal-properties" in cls and res.get("I-PII-002") and res["I-PII-002"].status is not Status.PASS:
        core = "docProps/core.xml"
        keys = [k for k in ("creator", "lastModifiedBy") if any(
            e.location.get("part") == core and str(e.observed).startswith(k + ":") for e in res["I-PII-002"].evidence)]
        if keys and core in opc.parts:
            for k in keys:
                ed.xml.setdefault(core, []).append((PROP[k], rb"\1\3"))
                ed.changes.append(Change("clear-personal-properties", "I-PII-002", f"{core} {k}", "a person's name",
                                         "empty", "document property only; no cell, formula or value changes"))
    if "remove-broken-names" in cls and res.get("C-NAME-001") and res["C-NAME-001"].status is Status.WARN:
        wbp = opc.workbook_part
        for e in res["C-NAME-001"].all_evidence():
            name = e.location.get("name")
            if wbp and name and e.note.endswith("delete it"):
                pat = re.compile(rb"<(\w+:)?definedName\b[^>]*\bname=\"" + re.escape(_esc(name)) +
                                 rb"\"[^>]*(?:/>|>[^<]*</(\w+:)?definedName>)")
                ed.xml.setdefault(wbp, []).append((pat, b""))
                ed.changes.append(Change("remove-broken-names", "C-NAME-001", f"{wbp} name {name}",
                                         str(e.observed), "removed", "no formula or name uses it"))


PROP = {k: re.compile(rb"(<(?:\w+:)?" + k.encode() + rb"\b[^>/]*>)([^<]*)(</(?:\w+:)?" + k.encode() + rb">)")
        for k in ("creator", "lastModifiedBy")}

ABSPATH_BLOCK = re.compile(rb"<(\w+:)?AlternateContent\b[^>]*>\s*<(\w+:)?Choice\b[^>]*>\s*<[\w]+:absPath\b[^>]*/>"
                           rb"\s*</(\w+:)?Choice>\s*</(\w+:)?AlternateContent>")
ABSPATH = re.compile(rb"<[\w]+:absPath\b[^>]*/>")


def _rels_of(part: str) -> str:
    d, _, base = part.rpartition("/")
    return f"{d}/_rels/{base}.rels" if d else f"_rels/{base}.rels"


def _plan_formulas(o, cls: set[str], ed: Edits) -> list[str]:
    """Formula-text and stored-result edits. Returns notes on what was not covered."""
    from . import evaluator as E
    from .formula import n_to_col
    from .rules.formula_rules import missing_prefix
    from .rules.recalc_rules import TIME_OR_ENV
    notes: list[str] = []
    f = o.ctx.facts.get("formulas")
    if not f or f.state != "ok":
        if cls & {"add-xlfn-prefix", "store-results"}:
            notes.append(f"formula classes not applied: {f.reason if f else 'formula model not built'}")
        return notes
    m = f.value
    res = _results(o)

    def cell_edit(fc) -> dict[str, Any]:
        sc = m.sheets[fc.sheet]
        return ed.cells.setdefault(sc.part, {}).setdefault(f"{n_to_col(fc.col)}{fc.row}", {})

    def where(fc) -> str:
        return f"{m.sheets[fc.sheet].name}!{n_to_col(fc.col)}{fc.row}"

    if "add-xlfn-prefix" in cls and res.get("D-FN-002") and res["D-FN-002"].status is Status.FAIL:
        done: set[tuple[int, int, int]] = set()
        for fc in m.cells:
            if not fc.text:
                continue
            p = m.parsed.get(fc.text)
            if p is None or p.toks is None:
                continue
            pos = [t.pos for t in p.toks if t.kind == "func" and missing_prefix(t.text)]
            if not pos:
                continue
            at = (fc.sheet, *(fc.origin or (fc.row, fc.col)))     # shared children inherit the master's text
            if at in done:
                continue
            done.add(at)
            new = fc.text
            for q in sorted(pos, reverse=True):
                new = new[:q] + "_xlfn." + new[q:]
            master = next((c for c in m.cells if (c.sheet, c.row, c.col) == at), fc) if fc.origin else fc
            cell_edit(master)["formula"] = new
            ed.changes.append(Change("add-xlfn-prefix", "D-FN-002", where(master), "=" + fc.text, "=" + new,
                                     "storage form only; Excel shows the same formula"))

    from .fix_model import PLANNERS
    for c, planner in PLANNERS.items():
        if c in cls:
            notes.extend(planner(o, ed))

    for c, rid in (("link-typed-copies", "D-INP-002"), ("tie-sensitivity-centre", "D-SENS-001"),
                   ("restore-row-formula", "D-INP-003")):
        if c not in cls or not res.get(rid) or res[rid].status is not Status.WARN:
            continue
        parts = {sc.name: sc.part for sc in m.sheets}
        for e in res[rid].all_evidence():
            target = e.expected if isinstance(e.expected, str) else ""
            sheet, cell = e.location.get("sheet"), e.location.get("cell")
            if not target.startswith("=") or sheet not in parts:
                continue                   # no unique source with the same value: left for a person
            ed.cells.setdefault(parts[sheet], {}).setdefault(cell, {})["add_formula"] = target[1:]
            ed.changes.append(Change(c, rid, f"{sheet}!{cell}", str(e.observed), target,
                                     "same value; the cell now follows its input"))

    if "store-results" in cls:
        rec, cache = res.get("E-REC-001"), res.get("D-CACHE-001")
        want_rec = rec is not None and rec.status is Status.FAIL
        want_fill = cache is not None and cache.status is Status.WARN
        if not (want_rec or want_fill):
            return notes
        wb = o.ctx.facts["workbook"].value
        if wb is not None and wb.calc_pr.get("fullPrecision") in ("0", "false"):
            notes.append("store-results not applied: 'precision as displayed' is on")
            return notes
        skip: set[int] = {n for comp in m.sccs for n in comp} | set(m.self_loops)
        for nid, fc in enumerate(m.cells):
            p = m.parsed.get(fc.text or "")
            if p is not None and p.ok and set(p.funcs) & TIME_OR_ENV:
                skip.add(nid)
        lo = {}
        se = o.ctx.facts.get("second_engine")
        if se and se.state == "ok":
            lo = se.value[1]
        local = E.Evaluator(m, deadline=_plan_deadline(), local=True)
        full = E.Evaluator(m, deadline=_plan_deadline(), local=False)
        local.skip.update({n: "excluded" for n in skip})
        full.skip.update({n: "excluded" for n in skip})
        stale: list[int] = []
        missing: list[int] = []
        stored: dict[int, Any] = {}
        never = 0
        for nid, fc in enumerate(m.cells):
            try:
                cv = E.cached_value(fc, m.shared_strings)
            except E.Unsupported:
                continue
            if nid in skip:
                never += cv is None and want_fill
                continue
            if cv is None:
                if want_fill:
                    missing.append(nid)
                continue
            stored[nid] = cv
            if not want_rec:
                continue
            try:
                v = local.check(nid)
            except (E.Unsupported, RecursionError):
                continue
            if not E.same_stored(fc, cv, v):
                lv = lo.get((m.sheets[fc.sheet].name.lower(), fc.row, fc.col))
                if lv is not None and lv != E.NAME and E.same_stored(fc, cv, lv):
                    continue            # LibreOffice reproduces the stored value: engines disagree, leave it
                stale.append(nid)
        # Recalculate the stale cells and everything downstream of them, so the copy is consistent in one pass.
        rev: dict[int, list[int]] = {}
        for a, lst in enumerate(m.adj):
            for b in lst:
                rev.setdefault(b, []).append(a)
        todo, seen = list(stale), set(stale)
        while todo:
            x = todo.pop()
            for y in rev.get(x, ()):
                if y not in seen and y < len(m.cells):
                    seen.add(y)
                    todo.append(y)
        targets = sorted((seen | set(missing)) - skip)
        unresolved = 0
        for nid in targets:
            fc = m.cells[nid]
            try:
                v = full.eval_cell(nid)
            except (E.Unsupported, RecursionError):
                if nid in stale:
                    try:
                        v = local.check(nid)     # its inputs could not all be recalculated: use them as stored
                    except (E.Unsupported, RecursionError):
                        unresolved += 1
                        continue
                else:
                    unresolved += 1
                    continue
            if v is E.BLANK:
                continue
            old = stored.get(nid)
            if old is not None and E.same_stored(fc, old, v):
                continue
            ce = cell_edit(fc)
            ce["value"] = v
            rule = "E-REC-001" if old is not None else "D-CACHE-001"
            ed.changes.append(Change("store-results", rule, where(fc),
                                     "no stored result" if old is None else E.show(old), E.show(v),
                                     f"formula ={fc.text} unchanged; result recalculated by the built-in evaluator"))
        if unresolved:
            notes.append(f"store-results: {unresolved} stale or missing result(s) the built-in evaluator cannot "
                         "recalculate exactly were left as they are (recalculate in Excel)")
        if never:
            notes.append(f"store-results: {never} missing result(s) in circular references or of time/random "
                         "functions are never filled (recalculate in Excel)")
    return notes


# ------------------------------------------------------------------------------------------------ applying
_CELL = re.compile(rb"<((?:[A-Za-z_][\w.-]*:)?c)\b([^>]*?)(?:/>|>(.*?)</\1>)", re.S)
_R = re.compile(rb'\br="([A-Z]+[0-9]+)"')
_T = re.compile(rb'\s+t="[^"]*"')


def _esc(s: str) -> bytes:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").encode("utf-8")


def _value_xml(v) -> tuple[bytes, bytes]:
    """(t attribute, <v> text) for a recalculated value."""
    from . import evaluator as E
    if isinstance(v, E.XLErr):
        return b' t="e"', v.code.encode()
    if isinstance(v, bool):
        return b' t="b"', b"1" if v else b"0"
    if E.is_num(v):
        x = float(v)
        txt = str(int(x)) if x.is_integer() and abs(x) < 1e15 else repr(x)
        return b"", txt.encode()
    return b' t="str"', _esc(str(v))


def _edit_sheet(xml: bytes, edits: dict[str, dict[str, Any]]) -> tuple[bytes, set[str]]:
    done: set[str] = set()

    def sub(mt: re.Match) -> bytes:
        attrs = mt.group(2)
        r = _R.search(attrs)
        if not r:
            return mt.group(0)
        ref = r.group(1).decode()
        ed = edits.get(ref)
        if ed is None:
            return mt.group(0)
        tag, inner = mt.group(1), mt.group(3) or b""
        pre = tag.split(b":")[0] + b":" if b":" in tag else b""
        if ed.get("clear") or "text" in ed or "number" in ed or "text_formula" in ed:
            done.add(ref)
            return _cell_xml(tag, _T.sub(b"", attrs), pre, ed)
        if "set_formula" in ed:
            fm = re.search(rb"<(" + re.escape(pre) + rb"f)\b[^>]*?(?:/>|>.*?</\1>)", inner, re.S)
            if not fm:
                return mt.group(0)
            inner = inner[:fm.start()] + b"<" + pre + b"f>" + _esc(ed["set_formula"]) + b"</" + pre + b"f>" + \
                inner[fm.end():]
        if "add_formula" in ed:
            if re.search(rb"<" + re.escape(pre) + rb"f\b", inner) or re.search(rb'\bt="(s|str|inlineStr|b|e)"', attrs):
                return mt.group(0)          # not a typed number: leave it
            inner = b"<" + pre + b"f>" + _esc(ed["add_formula"]) + b"</" + pre + b"f>" + inner
        if "formula" in ed:
            fm = re.search(rb"<(" + re.escape(pre) + rb"f)\b([^>]*)>(.*?)</\1>", inner, re.S)
            if not fm:
                return mt.group(0)
            inner = inner[:fm.start(3)] + _esc(ed["formula"]) + inner[fm.end(3):]
        if "value" in ed:
            t, vtxt = _value_xml(ed["value"])
            attrs = _T.sub(b"", attrs) + t
            vm = re.search(rb"<(" + re.escape(pre) + rb"v)\b[^>]*?(?:/>|>.*?</\1>)", inner, re.S)
            vxml = b"<" + pre + b"v>" + vtxt + b"</" + pre + b"v>"
            if vm:
                inner = inner[:vm.start()] + vxml + inner[vm.end():]
            else:
                fm = re.search(rb"<(" + re.escape(pre) + rb"f)\b[^>]*?(?:/>|>.*?</\1>)", inner, re.S)
                if not fm:
                    return mt.group(0)
                inner = inner[:fm.end()] + vxml + inner[fm.end():]
        done.add(ref)
        return b"<" + tag + attrs + b">" + inner + b"</" + tag + b">"

    return _CELL.sub(sub, xml), done


def _cell_xml(tag: bytes, attrs: bytes, pre: bytes, ed: dict[str, Any]) -> bytes:
    """A cell holding a typed number, a text (inline string) or nothing; its style attribute is kept."""
    if "text_formula" in ed:
        f, v = ed["text_formula"]
        return (b"<" + tag + attrs + b' t="str"><' + pre + b"f>" + _esc(f) + b"</" + pre + b"f><" + pre + b"v>" +
                _esc(str(v)) + b"</" + pre + b"v></" + tag + b">")
    if "text" in ed:
        return (b"<" + tag + attrs + b' t="inlineStr"><' + pre + b"is><" + pre + b't xml:space="preserve">' +
                _esc(ed["text"]) + b"</" + pre + b"t></" + pre + b"is></" + tag + b">")
    if "number" in ed:
        return b"<" + tag + attrs + b"><" + pre + b"v>" + ed["number"].encode() + b"</" + pre + b"v></" + tag + b">"
    return b"<" + tag + attrs + b"/>"


_SHEETDATA = re.compile(rb"<((?:[A-Za-z_][\w.-]*:)?)sheetData\b[^>]*?(/?)>")
_ROW = re.compile(rb'<((?:[A-Za-z_][\w.-]*:)?row)\b([^>]*?)(/?)>')
_ROW_R = re.compile(rb'\br="(\d+)"')
_SPANS = re.compile(rb'\s+spans="[^"]*"')
_DIM = re.compile(rb'(<(?:[A-Za-z_][\w.-]*:)?dimension\b[^>]*\bref=")([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?(")')


def _insert_cells(xml: bytes, new: dict[str, dict[str, Any]]) -> tuple[bytes, set[str]]:
    """Add cells that do not exist yet (typed numbers and texts), in row and column order, creating rows as needed.
    A new cell may copy the style of an existing cell on the sheet (`style_from`)."""
    from .formula import col_to_n, n_to_col
    sd = _SHEETDATA.search(xml)
    if not sd or not new:
        return xml, set()
    pre = sd.group(1)
    tag = pre + b"c"

    def style(ref: str | None) -> bytes:
        if not ref:
            return b""
        mm = re.search(rb'<(?:[A-Za-z_][\w.-]*:)?c\b[^>]*\br="' + ref.encode() + rb'"[^>]*>', xml)
        st = re.search(rb'\bs="(\d+)"', mm.group(0)) if mm else None
        return b' s="' + st.group(1) + b'"' if st else b""

    cells: dict[int, list[tuple[int, bytes]]] = {}
    for ref, ed in new.items():
        mt = re.fullmatch(r"([A-Z]{1,3})(\d+)", ref)
        r, c = int(mt.group(2)), col_to_n(mt.group(1))
        cells.setdefault(r, []).append((c, _cell_xml(tag, f' r="{ref}"'.encode() + style(ed.get("style_from")),
                                                     pre, ed)))
    for v in cells.values():
        v.sort()
    ops: list[tuple[int, int, bytes]] = []          # (start, end, replacement)
    if sd.group(2) == b"/":
        body = b"".join(b"<" + pre + b'row r="' + str(r).encode() + b'">' + b"".join(x for _c, x in cells[r]) +
                        b"</" + pre + b"row>" for r in sorted(cells))
        ops.append((sd.start(), sd.end(), b"<" + pre + b"sheetData>" + body + b"</" + pre + b"sheetData>"))
    else:
        end = xml.find(b"</" + pre + b"sheetData>", sd.end())
        rows = []
        for rm in _ROW.finditer(xml, sd.end(), end):
            rr = _ROW_R.search(rm.group(2))
            if rr:
                rows.append((int(rr.group(1)), rm))
        by_r = {r: rm for r, rm in rows}
        for r in sorted(cells):
            add = cells[r]
            rm = by_r.get(r)
            if rm is None:
                nxt = next((x for rr, x in rows if rr > r), None)
                at = nxt.start() if nxt else end
                ops.append((at, at, b"<" + pre + b'row r="' + str(r).encode() + b'">' + b"".join(x for _c, x in add) +
                            b"</" + pre + b"row>"))
                continue
            head = b"<" + rm.group(1) + _SPANS.sub(b"", rm.group(2)) + b">"
            if rm.group(3) == b"/":
                ops.append((rm.start(), rm.end(), head + b"".join(x for _c, x in add) + b"</" + rm.group(1) + b">"))
                continue
            close = xml.find(b"</" + rm.group(1) + b">", rm.end())
            ops.append((rm.start(), rm.end(), head))
            existing = []
            for cm in _CELL.finditer(xml, rm.end(), close):
                rr = _R.search(cm.group(2))
                if rr:
                    existing.append((col_to_n(re.match(r"[A-Z]+", rr.group(1).decode()).group(0)), cm.start()))
            for c, x in add:
                at = next((p for cc, p in existing if cc > c), close)
                ops.append((at, at, x))
    out, last = [], 0
    for a, b, rep in sorted(ops, key=lambda t: (t[0], t[1])):
        out.append(xml[last:a])
        out.append(rep)
        last = b
    out.append(xml[last:])
    xml = b"".join(out)
    dm = _DIM.search(xml)
    if dm and dm.group(4):
        r2 = max(int(dm.group(5)), max(cells))
        c2 = max(col_to_n(dm.group(4).decode()), max(c for v in cells.values() for c, _x in v))
        xml = xml[:dm.start()] + dm.group(1) + dm.group(2) + dm.group(3) + b":" + n_to_col(c2).encode() + \
            str(r2).encode() + dm.group(6) + xml[dm.end():]
    return xml, set(new)


def _drop_rels(xml: bytes, ids: set[str]) -> bytes:
    for i in ids:
        xml = re.sub(rb"<(\w+:)?Relationship\b[^>]*\bId=\"" + re.escape(i.encode()) + rb"\"[^>]*/>", b"", xml)
    return xml


def _drop_overrides(xml: bytes, parts: set[str]) -> bytes:
    for p in parts:
        xml = re.sub(rb"<(\w+:)?Override\b[^>]*\bPartName=\"/" + re.escape(p.encode()) + rb"\"[^>]*/>", b"", xml,
                     flags=re.I)
    return xml


def apply(data: bytes, ed: Edits) -> tuple[bytes, list[str]]:
    """Rebuild the package with the edits; entries keep their order, names, dates and compression."""
    problems: list[str] = []
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", allowZip64=True) as dst:
        for info in src.infolist():
            name = info.filename
            if name in ed.delete:
                continue
            body = src.read(name)
            if name == "[Content_Types].xml" and ed.overrides_drop:
                body = _drop_overrides(body, ed.overrides_drop)
            if name in ed.rels_drop:
                body = _drop_rels(body, ed.rels_drop[name])
            for pat, rep in ed.xml.get(name, []):
                body = pat.sub(rep, body)
            if name in ed.cells:
                body, done = _edit_sheet(body, ed.cells[name])
                fresh = {ref: e for ref, e in ed.cells[name].items()
                         if ref not in done and ("text" in e or "number" in e)}
                if fresh:
                    body, added = _insert_cells(body, fresh)
                    done |= added
                for ref in sorted(set(ed.cells[name]) - done):
                    problems.append(f"{name} {ref}: cell element not found or not editable; left unchanged")
            zi = zipfile.ZipInfo(name, date_time=info.date_time)
            zi.compress_type, zi.external_attr, zi.create_system = info.compress_type, info.external_attr, \
                info.create_system
            dst.writestr(zi, body, compress_type=info.compress_type)
    return out.getvalue(), problems


# ------------------------------------------------------------------------------------------------ driver
def _audit(data: bytes, name: str, profile, workdir: Path):
    from .runner import audit_in_process
    p = workdir / name
    p.write_bytes(data)
    return audit_in_process(str(p), profile, None, [])


def _status_map(o) -> dict[str, str]:
    return {m.id: r.status.value for m, r in o.results}


_OFFSETS = {"char_offset", "byte_offset", "line", "column", "entry_index", "local_header_offset",
            "central_directory_offset"}


def _locations(o, rule_id: str) -> set[str]:
    """Where a rule's findings are, ignoring offsets (removing bytes earlier in a part shifts later offsets)."""
    r = _results(o).get(rule_id)
    if r is None or r.status in (Status.PASS, Status.NOT_APPLICABLE):
        return set()
    return {json.dumps({k: v for k, v in e.location.items() if k not in _OFFSETS}, sort_keys=True)
            for e in r.evidence if e.location}


def _count(o, rid: str) -> int:
    r = _results(o).get(rid)
    if r is None or r.status in (Status.PASS, Status.NOT_APPLICABLE):
        return 0
    return sum(1 for e in r.evidence if e.location) + r.evidence_truncated


def _timed(o, rid: str) -> bool:
    """The rule ran out of time on the original, so a copy audited with more room may simply test more and list
    more; a count that grows then says nothing about the fix (a status that rises, or a finding at an edited cell,
    still does)."""
    r = _results(o).get(rid)
    if r is None:
        return False
    texts = [r.message or ""] + [e.note or "" for e in r.evidence] + [str(getattr(e, "observed", "") or "") for e in r.evidence]
    return any(w in t for t in texts for w in ("time limit", "time share", "time budget"))


def _touched(loc: dict[str, Any], changes: list[Change]) -> bool:
    keys = {c.location for c in changes}
    if "cell" in loc:
        return f"{loc.get('sheet', '')}!{loc['cell']}" in keys
    return loc.get("part") in keys


def _regressions(before, after, changes: list[Change] | None = None) -> list[str]:
    """A rule got worse: its status rose, it now lists more findings, or it reports a cell/part the fix edited.
    (Rules list a capped number of locations, so a location merely appearing is not enough on its own.)"""
    out = []
    b, a = _status_map(before), _status_map(after)
    for rid, st in a.items():
        if RANK.get(st, 0) > RANK.get(b.get(rid, "PASS"), 0):
            # a copy whose audit ran this rule out of time can only say 'not decided': that is the clock, not the
            # fix (the plan still charges it, and the copy's report says so)
            if not (st in ("INCONCLUSIVE", "NOT_TESTED") and _timed(after, rid) and not _timed(before, rid)):
                why = (_results(after).get(rid).message or "")[:240] if _results(after).get(rid) is not None else ""
                out.append(f"{rid}: {b.get(rid)} -> {st}" + (f" ({why})" if why else ""))
                continue
        if _count(after, rid) > _count(before, rid) and not _timed(before, rid):
            out.append(f"{rid}: {_count(before, rid)} -> {_count(after, rid)} findings")
            continue
        r = _results(after).get(rid)
        new = _locations(after, rid) - _locations(before, rid)
        if r is not None and new and changes:
            hit = [json.loads(x) for x in new if _touched(json.loads(x), changes)]
            if hit:
                out.append(f"{rid}: reports {len(hit)} location(s) the fix changed")
    return out


def _build(data: bytes, name: str, profile, cls: set[str], workdir: Path, original, first: dict):
    """Apply the classes in rounds until nothing is left to apply. Returns (bytes, outcome, changes, notes).
    Round one uses `first`, each class's edits planned once on the original; later rounds plan on the re-audited
    copy. Only one full audit of a copy is held at a time."""
    cur, o, changes, notes = data, original, [], []
    for rnd in range(MAX_ROUNDS):
        if rnd == 0:
            ed = Edits()
            for c in sorted(cls):
                e1, n1 = first[c]
                ed.merge(copy.deepcopy(e1))
                notes.extend(n for n in n1 if n not in notes)
        else:
            ed, n1 = _plan(o, cls)
            notes.extend(n for n in n1 if n not in notes)
        if ed.empty():
            break
        cur, problems = apply(cur, ed)
        notes.extend(problems)
        changes.extend(ed.changes)
        o = None                      # free the previous copy's audit before the next one is built
        o = _audit(cur, name, profile, workdir)
    return cur, o, changes, notes


def _roomy(profile, size: int, elapsed: float):
    budget = profile.limits.time_budget(size)
    need = max(budget, 2.0 * elapsed + 60.0)
    if need <= budget:
        return profile
    return dataclasses.replace(profile, limits=dataclasses.replace(profile.limits, time_budget_seconds=need))


def fix(path: str, out_dir: str, profile_ref: str, classes: list[str] | None = None) -> dict[str, Any]:
    from .profiles import load_profile
    from .remediation import plan
    from .report import build_report
    from .runner import audit_in_process
    src = Path(path)
    profile = load_profile(profile_ref)
    cls = set(classes or DEFAULT_CLASSES)
    unknown = cls - set(CLASSES)
    if unknown:
        raise ValueError(f"unknown fix class(es): {sorted(unknown)}; available: {', '.join(CLASSES)}")
    # The original is audited with twice the usual time, and copies with at least as much: a rule cut short on
    # one side and not the other would look like a change the fix made.
    profile = _roomy(profile, src.stat().st_size, profile.limits.time_budget(src.stat().st_size))
    t_start = time.monotonic()
    before = audit_in_process(str(src), profile, None, [])
    # Copies are audited with room to finish: a copy whose audit runs out of time would report rules NOT_TESTED
    # that the original passed, and every class would be dropped for a timing accident, not for its edits.
    profile = _roomy(profile, src.stat().st_size, time.monotonic() - t_start)
    # copies are filed under the original's category: a label the fix writes must not re-file the model
    cat = before.ctx.facts.get("category")
    if getattr(profile, "category", "auto") == "auto" and cat is not None and getattr(cat, "value", None):
        profile = dataclasses.replace(profile, category=cat.value["id"])
    rep_before = build_report(before)
    fp = rep_before["fix_plan"]
    from .remediation import FIXES, REPAIR
    if before.intake.container != "zip" or any(
            r["status"] == "FAIL" and (FIXES.get(r["rule_id"]) is REPAIR or
                                       getattr(FIXES.get(r["rule_id"]), "kind", "") == "reject")
            for r in rep_before["results"]):
        raise FixRefused("the package itself fails structural or security checks; repair or replace the file "
                         "first (see the fix plan): " + fp["statement"])
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{src.stem}.fixed{src.suffix}"
    if dest.resolve() == src.resolve():
        raise FixRefused("the output would overwrite the input")
    first = {c: _plan(before, {c}) for c in sorted(cls)}
    _slim(before)                     # results, intake and package facts stay; rep_before already holds the rest
    with tempfile.TemporaryDirectory(prefix="eae-fix-") as td:
        work = Path(td)
        data = before.intake.data
        dropped: dict[str, list[str]] = {}
        after = None
        for _attempt in range(len(CLASSES) + 1):
            after = None
            cur, after, changes, notes = _build(data, src.name, profile, cls, work, before, first)
            regs = _regressions(before, after, changes) if changes else []
            if not regs:
                break
            # Find the classes that cause a regression on their own and drop them.
            bad = set()
            for c in sorted({ch.cls for ch in changes}):
                # a class whose edits make stored results stale is judged together with the class that refreshes them
                after = None
                _, o1, ch1, _ = _build(data, src.name, profile, {c} | (COUPLED.get(c, set()) & cls), work, before,
                                       first)
                r1 = _regressions(before, o1, ch1) if ch1 else []
                o1 = None
                if r1:
                    bad.add(c)
                    dropped[c] = r1
            if not bad:            # only the combination regresses: keep nothing rather than guess
                dropped.update({c: regs for c in {ch.cls for ch in changes}})
                bad = {ch.cls for ch in changes}
            cls -= bad
        else:
            cur, after, changes, notes = data, before, [], notes
        diff = _independent_diff(src, cur, changes, profile, work) if changes else None
        if diff and diff["unexpected"]:
            # Something other than what the classes may change differs: write nothing.
            dropped.update({c: [f"independent diff found {diff['unexpected']}"] for c in {ch.cls for ch in changes}})
            cur, after, changes = data, before, []
    if not changes:
        cur, after = data, before
    rep_after = rep_before if after is before else build_report(after)
    st_b, st_a = _status_map(before), _status_map(after)
    verified = []
    for c in sorted({ch.cls for ch in changes}):
        for rid in CLASS_RULES[c]:
            if st_b.get(rid) in ("FAIL", "WARN", "REVIEW_REQUIRED") and (
                    st_b[rid] != st_a.get(rid) or _locations(before, rid) - _locations(after, rid)):
                verified.append({"class": c, "rule_id": rid, "before": st_b.get(rid), "after": st_a.get(rid),
                                 "locations_cleared": len(_locations(before, rid) - _locations(after, rid))})
    log = {
        "input": {"file_name": src.name, "sha256": before.intake.sha256},
        "output": {"file_name": dest.name if changes else None,
                   "sha256": __import__("hashlib").sha256(cur).hexdigest() if changes else None},
        "classes_applied": sorted({ch.cls for ch in changes}),
        "classes_dropped_after_verification": dropped,
        "changes": [c.to_dict() for c in changes],
        "not_applied": notes,
        "verification": {"before": {"overall": rep_before["verdict"]["overall"], "counts": rep_before["counts"]},
                         "after": {"overall": rep_after["verdict"]["overall"], "counts": rep_after["counts"]},
                         "fixed": verified, "regressions": _regressions(before, after, changes) if changes else [],
                         "independent_diff": diff},
        "plan_before": {"human_minutes_estimate": fp["human_minutes_estimate"],
                        "auto_fixable": fp["auto_fixable"], "reviewer_style": fp["reviewer_style"],
                        "human_minutes_range": fp.get("human_minutes_range"), "calibrated": fp.get("calibrated")},
        # the findings this engine cannot see are the same before and after the fix: keep the count from before
        "remaining_plan": plan(rep_after, auto_available=False,
                               invisible=(fp.get("calibrated") or {}).get("invisible_findings_estimate")),
        "statement": _statement(changes, rep_before, rep_after),
        "copy_audit_time_budget_seconds": round(profile.limits.time_budget(src.stat().st_size), 1),
    }
    if changes:
        dest.write_bytes(cur)
        from .report import dumps
        from .runner import write_outputs
        write_outputs(rep_after, {"fix_of": src.name}, str(out / "after"))
        (out / f"{src.stem}.fix-log.json").write_text(dumps(log), encoding="utf-8")
    else:
        from .report import dumps
        (out / f"{src.stem}.fix-log.json").write_text(dumps(log), encoding="utf-8")
    log["paths"] = {"fixed": str(dest) if changes else None, "log": str(out / f"{src.stem}.fix-log.json")}
    return log


# Classes judged together: changing how a formula is stored changes its result, which store-results then refreshes.
COUPLED = {"add-xlfn-prefix": {"store-results"}}
DIFF_KINDS = {"store-results": {"stored-result-changed"}, "add-xlfn-prefix": {"formula-changed"},
              "link-typed-copies": {"formula-added"}, "tie-sensitivity-centre": {"formula-added"},
              "restore-row-formula": {"formula-added"},
              "remove-broken-names": {"defined-name"},
              "extract-typed-numbers": {"formula-changed", "formula-rewritten-equivalent", "value-changed"},
              "retire-unused-inputs": {"value-changed"},
              "remove-ineffective-checks": {"formula-removed", "value-changed"},
              "link-period-labels": {"formula-added"}, "relabel-duplicate-rows": {"value-changed"},
              "wire-headline-status": {"formula-changed"}}
# kinds of difference that must sit on a cell the applied classes edited
LOCATED = ("formula-changed", "formula-rewritten-equivalent", "value-changed", "formula-removed")


def _independent_diff(src: Path, data: bytes, changes: list[Change], profile, work: Path) -> dict[str, Any]:
    """Compare original and copy with `eae diff` (sheets, names, formulas, constants, stored results, calculation
    settings): only the kinds of difference the applied classes may cause are allowed, at the cells they edited."""
    from . import diff as D
    p = work / ("diff-copy" + src.suffix)
    p.write_bytes(data)
    r = D.compare(str(src), str(p), profile, limit=10**6)
    allowed = set().union(*(DIFF_KINDS.get(c.cls, set()) for c in changes))
    unexpected = {k: n for k, n in r.counts.items() if k not in allowed}
    edited = {c.location.replace("'", "") for c in changes if c.cls == "store-results"}
    stray = [d["where"] for d in r.differences if d["kind"] == "stored-result-changed"
             and d["where"].replace("'", "") not in edited]
    if stray:
        unexpected["stored-result-changed outside the edited cells"] = len(stray)
    linked = {c.location.replace("'", "") for c in changes
              if c.cls in ("link-typed-copies", "tie-sensitivity-centre", "restore-row-formula", "link-period-labels")}
    stray_f = [d["where"] for d in r.differences if d["kind"] == "formula-added"
               and d["where"].replace("'", "") not in linked]
    if stray_f:
        unexpected["formula-added outside the linked cells"] = len(stray_f)
    touched = {c.location.replace("'", "") for c in changes}
    stray_c = [d["where"] for d in r.differences if d["kind"] in LOCATED
               and d["where"].replace("'", "") not in touched]
    if stray_c:
        unexpected["cell changed outside the edited cells"] = len(stray_c)
    return {"counts": r.counts, "unexpected": unexpected,
            "problems": [x for x in (r.a.problem, r.b.problem) if x]}


def _statement(changes, rb, ra) -> str:
    if not changes:
        return "No automatic fix applied: nothing in the safe classes was found, or every candidate was dropped " \
               "by verification. The original file is unchanged."
    s = (f"{len(changes)} change(s) written to a copy; the copy was audited again: {rb['verdict']['overall']} -> "
         f"{ra['verdict']['overall']}. The original file is unchanged.")
    if ra["verdict"]["overall"] != "PASS":
        s += " The copy is not a PASS, so it cannot be called error-free; the remaining plan lists what is left."
    return s


def render(log: dict[str, Any]) -> str:
    from .remediation import render_text
    lines = [log["statement"]]
    if log["paths"]["fixed"]:
        lines.append(f"Corrected copy: {log['paths']['fixed']}")
    lines.append(f"Change log:     {log['paths']['log']}")
    by: dict[str, int] = {}
    for c in log["changes"]:
        by[c["class"]] = by.get(c["class"], 0) + 1
    for c, n in sorted(by.items()):
        lines.append(f"  {c}: {n} change(s)")
    shown = set()
    for v in log["verification"]["fixed"]:
        if v["rule_id"] in shown:
            continue
        shown.add(v["rule_id"])
        lines.append(f"  verified {v['rule_id']}: {v['before']} -> {v['after']} ({v['locations_cleared']} location(s) "
                     "cleared)")
    for c, why in log["classes_dropped_after_verification"].items():
        lines.append(f"  dropped {c}: {'; '.join(why)[:200]}")
    for n in log["not_applied"]:
        lines.append(f"  not applied: {n}")
    pb, pa = log.get("plan_before"), log["remaining_plan"]
    if pb and pb.get("human_minutes_estimate") is not None:
        lines.append(f"  human minutes (estimate): ~{pb['human_minutes_estimate']:g} before the fix, "
                     f"~{pa['human_minutes_estimate']:g} after; reviewer-style count "
                     f"~{pb['reviewer_style']['minutes_estimate']:g} -> ~{pa['reviewer_style']['minutes_estimate']:g}")
    return "\n".join(lines) + "\n" + render_text(log["remaining_plan"])


def _plan_deadline() -> float:
    from .fix_model import plan_deadline
    return plan_deadline()
