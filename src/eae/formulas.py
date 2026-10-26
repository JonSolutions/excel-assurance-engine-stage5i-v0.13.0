"""Layer D: formula cell model, static analysis and the sparse dependency graph.

Every formula cell of every worksheet is collected by streaming the sheet XML. Shared-formula children are expanded
by shifting the master's relative references (they are never assumed equal to the master's cell). Each distinct
formula text is parsed once.

The dependency graph has one node per formula cell, per defined name and per distinct multi-cell range. A range node
points only at the *formula* cells inside it (constants cannot take part in a cycle), which keeps the graph sparse.
Strongly connected components (iterative Tarjan) are the circular references.

The analysis records exactly what it could not see: unparsable formulas, dynamic references (INDIRECT, OFFSET with
computed arguments, ranges built from functions), what-if data tables, unresolved structured references and edge or
cell limits. Rules use these to report INCONCLUSIVE instead of a clean result.
"""
from __future__ import annotations

import bisect
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from . import formula as F
from .functions import DYNAMIC_REF
from .opc import OpcModel
from .workbook import WorkbookInfo
from .xmlsafe import XmlResult, lname, stream

_CELL_RE = re.compile(r"^\$?([A-Z]{1,3})\$?(\d{1,7})$")
_AREA_RE = re.compile(r"^\$?([A-Z]{1,3})\$?(\d{1,7})(?::\$?([A-Z]{1,3})\$?(\d{1,7}))?$")
ARITH = {"+", "-", "*", "/", "^"}


def parse_area(ref: str | None) -> tuple[int, int, int, int] | None:
    m = _AREA_RE.match((ref or "").upper())
    if not m:
        return None
    r1, c1 = int(m.group(2)), F.col_to_n(m.group(1))
    r2, c2 = (int(m.group(4)), F.col_to_n(m.group(3))) if m.group(3) else (r1, c1)
    return min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)


def a1(r: int, c: int) -> str:
    return f"{F.n_to_col(c)}{r}"


# --------------------------------------------------------------------------------------------- collection
@dataclass(slots=True)
class FCell:
    sheet: int
    row: int
    col: int
    text: str | None          # formula text as stored, or the master's text for a shared child
    kind: str                 # normal | shared | array | dataTable
    origin: tuple[int, int] | None = None   # master position for a shared child (shift = this cell - origin)
    area: tuple[int, int, int, int] | None = None   # array / data-table output range
    cached: str | None = None
    cached_type: str = "n"
    extra: dict | None = None  # data-table attributes (r1, r2, dt2D, dtr)


class CellMap:
    """(row, col) -> value, keyed internally by one int per cell. A tuple key costs ~90 bytes per cell, which
    dominated memory on workbooks with millions of constants; the interface is that of the dict it replaces."""
    __slots__ = ("_d",)
    _SHIFT = 14                     # columns run to 16,384 = 2**14

    def __init__(self) -> None:
        self._d: dict[int, object] = {}

    def __setitem__(self, k: tuple[int, int], v) -> None:
        self._d[(k[0] << 14) | k[1]] = v

    def __getitem__(self, k: tuple[int, int]):
        return self._d[(k[0] << 14) | k[1]]

    def get(self, k: tuple[int, int], default=None):
        return self._d.get((k[0] << 14) | k[1], default)

    def __contains__(self, k) -> bool:
        return (k[0] << 14) | k[1] in self._d

    def __len__(self) -> int:
        return len(self._d)

    def __iter__(self):
        for k in self._d:
            yield k >> 14, k & 0x3FFF

    def keys(self):
        return iter(self)

    def items(self):
        for k, v in self._d.items():
            yield (k >> 14, k & 0x3FFF), v

    def values(self):
        return self._d.values()

    def packed(self) -> dict[int, object]:
        """The underlying {(row << 14) | col: value} dict, for scans that must not build a tuple per cell."""
        return self._d


_TYPES = {t: t for t in ("s", "str", "inlineStr", "b", "e", "n", "d")}   # one shared string per cell type


@dataclass
class SheetCells:
    index: int
    name: str
    part: str
    formulas: list[FCell] = field(default_factory=list)
    constants: CellMap = field(default_factory=CellMap)   # numeric constants (value as stored)
    text_cells: int = 0
    bool_cells: int = 0
    error_cells: int = 0
    constants_capped: bool = False
    other: CellMap = field(default_factory=CellMap)       # text/bool/error constants (t, raw)
    orphan_shared: list[tuple[int, int, str]] = field(default_factory=list)   # child cells whose master is missing
    hidden_rows: set[int] = field(default_factory=set)
    formulas_dropped: int = 0      # formula cells seen beyond max_formulas (not kept)
    max_formulas: int | None = None


def collect_sheet(index: int, name: str, part: str, data: "bytes | XmlResult", max_constants: int,
                  max_formulas: int | None = None) -> SheetCells:
    sc = SheetCells(index, name, part)
    sc.max_formulas = max_formulas
    masters: dict[str, tuple[int, int, str]] = {}
    pending: list[tuple[FCell, str]] = []
    cur: dict = {"row": 0, "col": 0, "t": "n", "f": None, "fa": None, "v": None, "in": None, "buf": [], "cell": False,
                 "is": None, "rph": False}

    def start(tag: str, a: dict) -> None:
        if tag == "row":
            r = a.get("r")
            cur["row"] = int(r) if r and r.isdigit() else cur["row"] + 1
            cur["col"] = 0
            if a.get("hidden") in ("1", "true"):
                sc.hidden_rows.add(cur["row"])
        elif tag == "c":
            m = _CELL_RE.match(a.get("r") or "")
            if m:
                cur["col"], cur["row"] = F.col_to_n(m.group(1)), int(m.group(2))
            else:
                cur["col"] += 1
            t = a.get("t", "n")
            cur.update(t=_TYPES.get(t, t), f=None, fa=None, v=None, cell=True)
            cur["is"] = None
        elif tag == "is" and cur["cell"]:
            cur["is"] = []
        elif tag == "rPh":
            cur["rph"] = True
        elif tag == "t" and cur["is"] is not None and not cur["rph"]:
            cur["in"], cur["buf"] = "t", []
        elif tag in ("f", "v") and cur["cell"]:
            cur["in"], cur["buf"] = tag, []
            if tag == "f":
                cur["fa"] = dict(a)
                cur["f"] = ""

    def text(s: str) -> None:
        if cur["in"]:
            cur["buf"].append(s)

    def end(tag: str) -> None:
        if tag in ("f", "v") and cur["in"] == tag:
            cur["f" if tag == "f" else "v"] = "".join(cur["buf"])
            cur["in"] = None
        elif tag == "t" and cur["in"] == "t":
            cur["is"].append("".join(cur["buf"]))
            cur["in"] = None
        elif tag == "rPh":
            cur["rph"] = False
        elif tag == "c" and cur["cell"]:
            cur["cell"] = False
            _finish(sc, cur, masters, pending, max_constants)

    stream(data, start, end, text)
    for fc, si in pending:
        m = masters.get(si)
        if m is None:
            sc.orphan_shared.append((fc.row, fc.col, si))
            fc.text = None
        else:
            fc.origin, fc.text = (m[0], m[1]), m[2]
    return sc


def _finish(sc: SheetCells, cur: dict, masters: dict, pending: list, max_constants: int) -> None:
    r, c, t, v = cur["row"], cur["col"], cur["t"], cur["v"]
    fa = cur["fa"]
    if fa is None:
        if t == "inlineStr" and cur["is"] is not None:
            sc.text_cells += 1
            if len(sc.other) < max_constants:
                sc.other[(r, c)] = ("inlineStr", "".join(cur["is"]))
            else:
                sc.constants_capped = True
            return
        if v is None or v == "":
            return
        if t in ("s", "str", "inlineStr", "b", "e"):
            if len(sc.other) < max_constants:
                sc.other[(r, c)] = (t, v)
            else:
                sc.constants_capped = True
        if t in ("s", "str", "inlineStr"):
            sc.text_cells += 1
        elif t == "b":
            sc.bool_cells += 1
        elif t == "e":
            sc.error_cells += 1
        elif t in ("n", "d"):
            if len(sc.constants) < max_constants:
                sc.constants[(r, c)] = v
            else:
                sc.constants_capped = True
        return
    ft = fa.get("t", "normal")
    text = cur["f"] or None
    fc = FCell(sc.index, r, c, text, ft if ft in ("shared", "array", "dataTable") else "normal", cached=v,
               cached_type=t)
    if ft in ("array", "dataTable"):
        fc.area = parse_area(fa.get("ref")) or (r, c, r, c)
        if ft == "dataTable":
            fc.extra = {k: fa[k] for k in ("r1", "r2", "dt2D", "dtr", "del1", "del2") if k in fa}
    elif ft == "shared":
        si = fa.get("si", "")
        if text:
            masters[si] = (r, c, text)
            fc.origin = (r, c)
        else:
            pending.append((fc, si))
    if sc.max_formulas is not None and len(sc.formulas) >= sc.max_formulas:
        sc.formulas_dropped += 1
        return
    sc.formulas.append(fc)


def read_shared_strings(opc: OpcModel, xml: dict[str, XmlResult], wb: WorkbookInfo) -> list[str] | None:
    """Shared string table, one entry per <si> (rich-text runs joined, phonetic runs excluded). None if absent."""
    part = next((r.resolved for r in opc.rels_from(wb.part) if r.short_type == "sharedStrings" and r.resolved), None)
    res = xml.get(part) if part else None
    if res is None or not res.parsed:
        return None
    out: list[str] = []
    st = {"si": None, "t": False, "rph": 0}

    def start(tag: str, a: dict) -> None:
        if tag == "si":
            st["si"] = []
        elif tag == "rPh":
            st["rph"] += 1
        elif tag == "t" and st["si"] is not None and not st["rph"]:
            st["t"] = True

    def text(x: str) -> None:
        if st["t"]:
            st["si"].append(x)

    def end(tag: str) -> None:
        if tag == "t":
            st["t"] = False
        elif tag == "rPh":
            st["rph"] -= 1
        elif tag == "si" and st["si"] is not None:
            out.append("".join(st["si"]))
            st["si"] = None
    stream(res, start, end, text)
    return out


# --------------------------------------------------------------------------------------------- tables
@dataclass
class TableDef:
    name: str
    sheet: int
    part: str
    area: tuple[int, int, int, int]
    header_rows: int
    totals_rows: int
    columns: list[str]


def read_tables(opc: OpcModel, xml: dict[str, XmlResult], sheet_parts: dict[str, int]) -> dict[str, TableDef]:
    out: dict[str, TableDef] = {}
    for part, idx in sheet_parts.items():
        for r in opc.rels_from(part):
            if r.short_type != "table" or not r.resolved:
                continue
            res = xml.get(r.resolved)
            if res is None or res.root is None:
                continue
            root = res.root
            area = parse_area(root.get("ref"))
            if area is None:
                continue
            cols = [el.get("name") or "" for el in root.iter() if lname(el.tag) == "tableColumn"]
            name = root.get("displayName") or root.get("name") or ""
            hdr = root.get("headerRowCount", "1")
            tot = root.get("totalsRowCount", "0")
            out[name.upper()] = TableDef(name, idx, r.resolved, area, int(hdr) if hdr.isdigit() else 1,
                                         int(tot) if tot.isdigit() else 0, cols)
    return out


_ITEM_RE = re.compile(r"\[((?:'.|[^\]'])*)\]")
_SPECIALS = {"#ALL", "#DATA", "#HEADERS", "#TOTALS", "#THIS ROW"}


def resolve_struct(text: str, tables: dict[str, TableDef], row: int | None, sheet: int | None
                   ) -> tuple[TableDef | None, tuple[int, int, int, int] | None, str]:
    """Resolve a structured reference to (table, area, problem). problem is '' when resolved.

    ``row``/``sheet`` are the referring cell's position; None for a defined name (no current row)."""
    k = text.find("[")
    tname, inner = text[:k], text[k + 1:-1]
    if not tname:
        if row is None or sheet is None:
            return None, None, "unqualified structured reference outside a table"
        cands = [t for t in tables.values() if t.sheet == sheet and t.area[0] <= row <= t.area[2]]
        if len(cands) != 1:
            return None, None, "unqualified structured reference outside a single table"
        tbl = cands[0]
    else:
        tbl = tables.get(tname.upper())
        if tbl is None:
            return None, None, f"table '{tname}' is not defined in this workbook"
    items = _ITEM_RE.findall(inner) if "[" in inner else ([inner] if inner else [])
    items = [re.sub(r"'(.)", r"\1", i).strip() for i in items]
    specials = [i.upper() for i in items if i.startswith("#")]
    cols = [i for i in items if not i.startswith("#")]
    if any(s not in _SPECIALS for s in specials):
        return tbl, None, f"unknown structured reference item in {text}"
    r1, c1, r2, c2 = tbl.area
    data_r1, data_r2 = r1 + tbl.header_rows, r2 - tbl.totals_rows
    if not specials or specials == ["#DATA"]:
        rows = (data_r1, data_r2)
    elif "#ALL" in specials:
        rows = (r1, r2)
    elif "#THIS ROW" in specials:
        if row is None:
            return tbl, None, "[#This Row] used outside a cell"
        rows = (row, row)
    else:
        # Sections are contiguous: headers, data, totals. Combinations select their union.
        spans = {"#HEADERS": (r1, data_r1 - 1), "#DATA": (data_r1, data_r2), "#TOTALS": (data_r2 + 1, r2)}
        chosen = [spans[s] for s in specials if s in spans]
        if any(a > b for a, b in chosen):
            return tbl, None, f"{text} selects no rows (empty header/totals area)"
        rows = (min(a for a, _ in chosen), max(b for _, b in chosen))
    if cols:
        upper = [cn.upper() for cn in tbl.columns]
        idx = []
        for cn in cols:
            if cn.upper() not in upper:
                return tbl, None, f"column '{cn}' is not in table '{tbl.name}'"
            idx.append(upper.index(cn.upper()))
        ca, cb = c1 + min(idx), c1 + max(idx)
    else:
        ca, cb = c1, c2
    if rows[0] > rows[1]:
        return tbl, None, f"{text} selects no rows (empty header/totals area)"
    return tbl, (rows[0], ca, rows[1], cb), ""


# --------------------------------------------------------------------------------------------- per-text analysis
@dataclass
class Parsed:
    """Facts derived once per distinct formula text (positions are relative to where the text is anchored)."""
    ok: bool
    error: str = ""
    error_offset: int | None = None
    toks: list[F.Tok] | None = None
    refs: list[F.RefSpec] = field(default_factory=list)
    weak_refs: list[F.RefSpec] = field(default_factory=list)      # address/shape-only arguments (ROW(A1) etc.)
    names: list[str] = field(default_factory=list)
    weak_names: list[str] = field(default_factory=list)
    structs: list[str] = field(default_factory=list)
    dde: list[str] = field(default_factory=list)
    funcs: Counter = field(default_factory=Counter)        # canonical names
    raw_funcs: dict[str, str] = field(default_factory=dict)  # canonical -> as written (first)
    errors: list[str] = field(default_factory=list)         # error literals written in the formula
    literals: list[tuple[str, str]] = field(default_factory=list)   # (number, operator) arithmetic operands
    dynamic: list[str] = field(default_factory=list)        # reasons the static graph is incomplete
    offsets: list[tuple[F.RefSpec, int, int, int | None, int | None]] = field(default_factory=list)
    hyperlink_targets: list[str] = field(default_factory=list)
    constant_only: bool = False      # no references, names or functions: the formula is a typed value (=5, =2/3)


# Functions that read a reference's address or shape, not its value. Excel does not treat these arguments as value
# dependencies, so a cycle that exists only through them is reported for review, never as a definite failure.
WEAK_REF_FUNCS = frozenset({"ROW", "COLUMN", "ROWS", "COLUMNS", "ISREF", "AREAS", "SHEET", "SHEETS"})


def analyse_text(text: str, allow_union: bool = False) -> Parsed:
    try:
        src = text[1:] if text.startswith("=") else text
        toks = F.tokenize(src)
        node = F.parse_tokens(src, toks, allow_union)
    except F.FormulaSyntaxError as exc:
        return Parsed(False, str(exc), exc.offset)
    except RecursionError:
        return Parsed(False, "formula nesting too deep", None)
    p = Parsed(True, toks=toks)
    stack: list[tuple[F.Node, F.Node | None, bool]] = [(node, None, False)]
    while stack:
        n, parent, weak = stack.pop()
        k = n.kind
        child_weak = [weak] * len(n.args)
        if k == "ref":
            (p.weak_refs if weak else p.refs).append(n.ref)
        elif k == "name":
            (p.weak_names if weak else p.names).append(n.value)
        elif k == "struct":
            p.structs.append(n.value)
        elif k == "dde":
            p.dde.append(n.value)
        elif k == "err":
            p.errors.append(n.value)
        elif k == "func":
            canon = F.func_name(n.value)
            p.funcs[canon] += 1
            p.raw_funcs.setdefault(canon, n.value)
            if canon in WEAK_REF_FUNCS:
                child_weak = [True] * len(n.args)
            elif canon == "OFFSET":
                p.offsets.append(_offset_args(n))
                if child_weak:
                    child_weak[0] = True
            elif canon == "INDIRECT" and _literal_indirect(n) is not None:
                (p.weak_refs if weak else p.refs).append(_literal_indirect(n))
            elif canon in DYNAMIC_REF:
                p.dynamic.append(f"{canon}() computes its reference at calculation time")
            if canon == "HYPERLINK" and n.args and n.args[0].kind == "str":
                p.hyperlink_targets.append(n.args[0].value[1:-1].replace('""', '"'))
        elif k == "binop" and n.value == ":" and any(a.kind not in ("ref", "paren") for a in n.args):
            p.dynamic.append("range operator ':' applied to a computed reference")
        elif k == "num" and parent is not None and parent.kind == "binop" and parent.value in ARITH:
            p.literals.append((n.value, parent.value))
        for ch, w in zip(reversed(n.args), reversed(child_weak)):
            stack.append((ch, n, w))
    p.constant_only = not (p.refs or p.weak_refs or p.names or p.weak_names or p.structs or p.dde or p.funcs
                           or p.errors)
    return p


def _literal_indirect(n: F.Node) -> F.RefSpec | None:
    """INDIRECT("Sheet1!B9") with a constant A1-style text is a static reference."""
    if not n.args or n.args[0].kind != "str" or len(n.args) > 2:
        return None
    if len(n.args) == 2 and not (n.args[1].kind == "bool" and n.args[1].value == "TRUE"):
        return None
    try:
        toks = [t for t in F.tokenize(n.args[0].value[1:-1].replace('""', '"')) if t.kind != "ws"]
    except F.FormulaSyntaxError:
        return None
    if len(toks) == 1 and toks[0].kind == "ref" and toks[0].ref.area is not None and toks[0].ref.book is None:
        return toks[0].ref
    return None


def _offset_args(n: F.Node) -> tuple:
    """OFFSET(base, rows, cols, [height], [width]): static only when every argument after base is a literal."""
    args = n.args
    base = args[0] if args else None
    if base is None or base.kind != "ref" or base.ref is None or base.ref.area is None:
        return (None, 0, 0, None, None)

    def lit(i):
        if i >= len(args) or args[i].kind == "missing":
            return 0 if i < 3 else None
        a = args[i]
        neg = 1
        if a.kind == "unop" and a.value == "-" and a.args and a.args[0].kind == "num":
            a, neg = a.args[0], -1
        if a.kind == "num":
            try:
                v = float(a.value) * neg
            except ValueError:
                return "x"
            return int(v) if v == int(v) else "x"
        return "x"
    vals = [lit(i) for i in range(1, 5)]
    if "x" in vals:
        return (None, 0, 0, None, None)
    return (base.ref, vals[0], vals[1], vals[2], vals[3])


# --------------------------------------------------------------------------------------------- model + graph
@dataclass
class Unresolved:
    sheet: int
    row: int
    col: int
    what: str      # unknown-sheet | undefined-name | ref-error | struct | struct-undefined | dde
    detail: str
    node: int = -1


@dataclass
class FormulaModel:
    sheets: list[SheetCells]
    sheet_index: dict[str, int]                 # lower-case sheet name -> index into sheets
    failures: dict[str, str]                    # sheet part -> why it was not collected
    tables: dict[str, TableDef]
    parsed: dict[str, Parsed]                   # by formula text
    name_parsed: dict[tuple[int | None, str], tuple[str, Parsed]]   # (scope, NAME) -> (text, Parsed)
    cells: list[FCell]                          # node id == index for formula cells
    node_label: list[str]                       # node id -> label (cells, names, ranges)
    adj: list[list[int]]                        # node -> precedents
    unresolved: list[Unresolved]
    dynamic_cells: dict[int, list[str]]         # formula node -> reasons its precedents are incomplete
    external_refs: list[tuple[int, str]]        # (node, ref text)
    sccs: list[list[int]]                       # cycles (formula-cell node ids only), largest first
    self_loops: list[int]
    ambiguous_dynamic: list[int]                # dynamic cells that have dependents (could hide a cycle)
    incomplete: list[str]                       # graph-wide reasons (limits)
    edges: int
    name_nodes: dict[tuple[int | None, str], int]
    pos_index: list[dict[tuple[int, int], int]]
    weak_sccs: list[list[int]] = field(default_factory=list)     # cycles that exist only through ROW(A1)-style args
    shared_strings: list[str] | None = None
    date1904: bool = False
    weak_edges: list[tuple[int, int]] = field(default_factory=list)
    read_cells: set[tuple[int, int, int]] = field(default_factory=set)      # (sheet, row, col) read by a formula
    read_ranges: list[tuple[int, int, int, int, int]] = field(default_factory=list)   # (sheet, r1, c1, r2, c2)

    def cell_label(self, nid: int) -> str:
        return self.node_label[nid]

    def text_of(self, fc: FCell) -> str | None:
        return fc.text

    def summary(self) -> dict:
        return {"formula_cells": len(self.cells), "distinct_formula_texts": len(self.parsed),
                "unparsed_formula_texts": sum(1 for p in self.parsed.values() if not p.ok),
                "graph_nodes": len(self.adj), "graph_edges": self.edges, "circular_groups": len(self.sccs),
                "self_references": len(self.self_loops), "dynamic_reference_cells": len(self.dynamic_cells),
                "external_reference_cells": len({n for n, _ in self.external_refs}), "tables": len(self.tables),
                "graph_incomplete_reasons": list(self.incomplete)}


MAX_READ_CELLS = 2_000_000


def is_read(model: "FormulaModel", s: int, r: int, c: int, by_sheet: dict | None = None) -> bool:
    """Whether any formula or name reads this cell (directly or inside a range it reads). Address-only arguments
    (ROW(A1)) are not reads. Dynamic references (INDIRECT, OFFSET with computed text) are not resolved here."""
    if (s, r, c) in model.read_cells:
        return True
    rngs = by_sheet.get(s, ()) if by_sheet is not None else [x[1:] for x in model.read_ranges if x[0] == s]
    return any(r1 <= r <= r2 and c1 <= c <= c2 for r1, c1, r2, c2 in rngs)


def ranges_by_sheet(model: "FormulaModel") -> dict[int, list[tuple[int, int, int, int]]]:
    out: dict[int, list[tuple[int, int, int, int]]] = {}
    for s, r1, c1, r2, c2 in model.read_ranges:
        out.setdefault(s, []).append((r1, c1, r2, c2))
    return out


class TooManyFormulas(Exception):
    """More formula cells than the model may hold (args[0]: the count reached when collection stopped)."""


def build(opc: OpcModel, xml: dict[str, XmlResult], wb: WorkbookInfo | None, skipped: dict[str, str],
          max_formula_cells: int, max_edges: int, deadline: float, max_constants: int = 2_000_000) -> FormulaModel:
    """Formula cells beyond max_formula_cells raise TooManyFormulas (collection stops there, so memory stays
    bounded); stored constants beyond max_constants (whole workbook) are counted but not kept, and the sheets
    concerned are marked constants_capped."""
    sheets: list[SheetCells] = []
    failures: dict[str, str] = {}
    sheet_index: dict[str, int] = {}
    sheet_parts: dict[str, int] = {}
    order: list[str | None] = []     # workbook tab order (None for non-worksheets) for 3-D references
    if wb is not None:
        rels = {r.id: r for r in opc.rels_from(wb.part)}
        for s in wb.sheets:
            r = rels.get(s.rid)
            if r is None or r.short_type != "worksheet" or not r.resolved:
                order.append(None)
                continue
            res = xml.get(r.resolved)
            if time.monotonic() > deadline:
                failures[r.resolved] = "time budget exhausted"
            elif res is None:
                failures[r.resolved] = skipped.get(r.resolved, "part missing or not decompressed")
            elif not res.parsed:
                failures[r.resolved] = "part failed XML safety/well-formedness checks (see A-XML rules)"
            else:
                idx = len(sheets)
                used_f = sum(len(x.formulas) for x in sheets)
                used_k = sum(len(x.constants) + len(x.other) for x in sheets)
                sc = collect_sheet(idx, s.name or "", r.resolved, res, max(max_constants - used_k, 0),
                                   max_formulas=max_formula_cells - used_f)
                if sc.formulas_dropped:
                    raise TooManyFormulas(used_f + len(sc.formulas) + sc.formulas_dropped)
                sheets.append(sc)
                sheet_index[(s.name or "").lower()] = idx
                sheet_parts[r.resolved] = idx
                order.append((s.name or "").lower())
                continue
            order.append(None)
    tables = read_tables(opc, xml, sheet_parts)
    g = _Graph(sheets, sheet_index, order, tables, max_edges, deadline)
    cells: list[FCell] = [fc for sc in sheets for fc in sc.formulas]
    incomplete: list[str] = []
    g.add_cells(cells)
    g.add_names(wb)
    g.link_all()
    incomplete.extend(g.incomplete)
    sccs, loops, weak_sccs = [], [], []
    if not g.incomplete_hard:
        sccs, loops = _cycles(g.adj, len(cells))
        if g.weak_edges:
            full = [list(x) for x in g.adj]
            for a_, b_ in g.weak_edges:
                full[a_].append(b_)
            fs, fl = _cycles(full, len(cells))
            strong = {c for comp in sccs for c in comp} | set(loops)
            weak_sccs = [comp for comp in fs if not set(comp) <= strong]
            weak_sccs += [[v] for v in fl if v not in strong]
    ambiguous = _dynamic_with_dependents(g.adj, g.dynamic, len(cells)) if g.dynamic else []
    return FormulaModel(sheets, sheet_index, failures, tables, g.parsed, g.name_parsed, cells, g.labels, g.adj,
                        g.unresolved, g.dynamic, g.external, sccs, loops, ambiguous, incomplete, g.edges,
                        g.name_nodes, g.pos, weak_sccs=weak_sccs, weak_edges=g.weak_edges,
                        shared_strings=read_shared_strings(opc, xml, wb) if wb is not None else None,
                        date1904=wb.date1904 if wb is not None else False,
                        read_cells=g.read_cells, read_ranges=list(g.range_nodes))


def stored_results(opc: OpcModel, xml: dict[str, XmlResult], wb: WorkbookInfo | None):
    """(sheet name lower-cased, row, col) -> stored formula result, streaming one sheet at a time and keeping no
    constants and no graph: what a second engine's output is read for. Unreadable values are left out."""
    from . import evaluator as E
    out: dict[tuple[str, int, int], object] = {}
    if wb is None:
        return out
    sst = read_shared_strings(opc, xml, wb)
    rels = {r.id: r for r in opc.rels_from(wb.part)}
    for s in wb.sheets:
        r = rels.get(s.rid)
        if r is None or r.short_type != "worksheet" or not r.resolved:
            continue
        res = xml.get(r.resolved)
        if res is None or not res.parsed:
            continue
        sc = collect_sheet(0, s.name or "", r.resolved, res, 0)
        name = (s.name or "").lower()
        for fc in sc.formulas:
            try:
                v = E.cached_value(fc, sst)
            except E.Unsupported:
                continue
            if v is not None:
                out[(name, fc.row, fc.col)] = v
    return out


class _Graph:
    def __init__(self, sheets, sheet_index, order, tables, max_edges, deadline):  # noqa: ANN001
        self.sheets: list[SheetCells] = sheets
        self.sheet_index = sheet_index
        self.order = order
        self.tables = tables
        self.max_edges = max_edges
        self.deadline = deadline
        self.parsed: dict[str, Parsed] = {}
        self.name_parsed: dict = {}
        self.labels: list[str] = []
        self.adj: list[list[int]] = []
        self.pos: list[dict[tuple[int, int], int]] = [dict() for _ in sheets]
        self.cols: list[dict[int, list[int]]] = [defaultdict(list) for _ in sheets]
        self.col_keys: list[list[int]] = [[] for _ in sheets]
        self.areas: list[list[tuple[int, int, int, int, int]]] = [[] for _ in sheets]
        self.range_nodes: dict[tuple, int] = {}
        self.name_nodes: dict[tuple[int | None, str], int] = {}
        self.unresolved: list[Unresolved] = []
        self.dynamic: dict[int, list[str]] = {}
        self.external: list[tuple[int, str]] = []
        self.edges = 0
        self.incomplete: list[str] = []
        self.incomplete_hard = False
        self.cells: list[FCell] = []
        self.weak = False
        self.weak_edges: list[tuple[int, int]] = []
        self.read_cells: set[tuple[int, int, int]] = set()     # single non-formula cells formulas read (capped)

    # nodes ---------------------------------------------------------------------------------------------------
    def _node(self, label: str) -> int:
        self.labels.append(label)
        self.adj.append([])
        return len(self.adj) - 1

    def add_cells(self, cells: list[FCell]) -> None:
        self.cells = cells
        for nid, fc in enumerate(cells):
            self._node(f"{self.sheets[fc.sheet].name}!{a1(fc.row, fc.col)}")
            self.pos[fc.sheet][(fc.row, fc.col)] = nid
            self.cols[fc.sheet][fc.col].append(fc.row)
            if fc.area is not None and fc.area != (fc.row, fc.col, fc.row, fc.col):
                self.areas[fc.sheet].append((*fc.area, nid))
        for s in range(len(self.sheets)):
            for rows in self.cols[s].values():
                rows.sort()
            self.col_keys[s] = sorted(self.cols[s])

    def add_names(self, wb: WorkbookInfo | None) -> None:
        if wb is None:
            return
        for name, text, local in wb.defined_names:
            scope = None
            if local is not None and local.isdigit() and int(local) < len(wb.sheets):
                scope = self.sheet_index.get((wb.sheets[int(local)].name or "").lower())
            key = (scope, name.upper())
            self.name_nodes[key] = self._node(f"name:{name}" + (f" ({self.sheets[scope].name})"
                                                                  if scope is not None else ""))
            self.name_parsed[key] = (text, analyse_text(text, allow_union=True) if text.strip() else Parsed(False, "empty name"))

    # parsing -------------------------------------------------------------------------------------------------
    def parsed_for(self, text: str) -> Parsed:
        p = self.parsed.get(text)
        if p is None:
            p = self.parsed[text] = analyse_text(text)
        return p

    # linking -------------------------------------------------------------------------------------------------
    def link_all(self) -> None:
        for nid, fc in enumerate(self.cells):
            if nid % 2000 == 0 and time.monotonic() > self.deadline:
                self._hard("time budget exhausted while building the dependency graph")
                return
            if self.incomplete_hard:
                return
            if fc.kind == "dataTable":
                self.dynamic[nid] = ["what-if data table: precedents are computed by Excel's TABLE() and not "
                                     "modelled"]
                ex = fc.extra or {}
                for k in ("r1", "r2"):
                    if ex.get(k):
                        m = _CELL_RE.match(ex[k].upper())
                        if m:
                            self._link_area(nid, fc.sheet, (int(m.group(2)), F.col_to_n(m.group(1)),
                                                            int(m.group(2)), F.col_to_n(m.group(1))))
                continue
            if fc.text is None:
                self._dyn(nid, "shared formula child whose master formula is missing")
                continue
            p = self.parsed_for(fc.text)
            if not p.ok:
                self._dyn(nid, f"formula could not be parsed ({p.error})")
                continue
            dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
            self._link_parsed(nid, p, fc.sheet, fc.row, dr, dc, local_scope=fc.sheet)
        for (scope, nm), nid in self.name_nodes.items():
            if self.incomplete_hard:
                return
            text, p = self.name_parsed[(scope, nm)]
            if p.ok:
                self._link_parsed(nid, p, scope, None, 0, 0, local_scope=scope, is_name=True)
            elif text.strip():
                self._dyn(nid, f"defined name could not be parsed ({p.error})")

    def _hard(self, why: str) -> None:
        if not self.incomplete_hard:
            self.incomplete.append(why)
        self.incomplete_hard = True

    def _unresolved(self, nid: int, what: str, detail: str) -> None:
        if nid < len(self.cells):
            fc = self.cells[nid]
            self.unresolved.append(Unresolved(fc.sheet, fc.row, fc.col, what, detail, nid))
        else:
            self.unresolved.append(Unresolved(-1, 0, 0, what, detail, nid))

    def _dyn(self, nid: int, why: str) -> None:
        lst = self.dynamic.setdefault(nid, [])
        if why not in lst:
            lst.append(why)

    def _link_parsed(self, nid: int, p: Parsed, sheet: int | None, row: int | None, dr: int, dc: int,
                     local_scope: int | None, is_name: bool = False) -> None:
        for why in p.dynamic:
            self._dyn(nid, why)
        if "#REF!" in p.errors:
            self._unresolved(nid, "ref-error", "the definition is #REF! (its target was deleted)" if is_name
                             else "#REF! written in the formula (a deleted reference)")
        for ref, rows, cols, h, w in p.offsets:
            if ref is None:
                self._dyn(nid, "OFFSET() with computed arguments")
                continue
            self._link_ref(nid, ref, sheet, dr, dc, is_name, offset=(rows, cols, h, w))
        for ref in p.refs:
            self._link_ref(nid, ref, sheet, dr, dc, is_name)
        for nm in p.names:
            self._link_name(nid, nm, local_scope)
        self.weak = True
        for ref in p.weak_refs:
            self._link_ref(nid, ref, sheet, dr, dc, is_name)
        for nm in p.weak_names:
            self._link_name(nid, nm, local_scope)
        self.weak = False
        for st in p.structs:
            tbl, area, problem = resolve_struct(st, self.tables, row, sheet)
            if problem:
                kind = "struct-undefined" if tbl is None or "column" in problem else "struct"
                self._unresolved(nid, kind, problem)
                if kind == "struct":
                    self._dyn(nid, f"structured reference not resolved: {problem}")
                continue
            self._link_area(nid, tbl.sheet, area)
        for d in p.dde:
            self._unresolved(nid, "dde", d)

    def _link_name(self, nid: int, nm: str, scope: int | None) -> None:
        u = nm.upper()
        if u.startswith("_XLPM."):
            return      # LET / LAMBDA parameter
        tgt = self.name_nodes.get((scope, u)) if scope is not None else None
        if tgt is None:
            tgt = self.name_nodes.get((None, u))
        if tgt is None and u in self.tables:
            t = self.tables[u]
            r1, c1, r2, c2 = t.area
            self._link_area(nid, t.sheet, (r1 + t.header_rows, c1, r2 - t.totals_rows, c2))
            return
        if tgt is None:
            self._unresolved(nid, "undefined-name", nm)
            return
        self._out(nid, tgt)

    def _sheets_for(self, ref: F.RefSpec, sheet: int | None) -> list[int] | str:
        if ref.sheet is None:
            return [sheet] if sheet is not None else "unqualified reference in a workbook-level name"
        a, b = ref.sheet.lower(), (ref.sheet2 or ref.sheet).lower()
        if a not in self.sheet_index or b not in self.sheet_index:
            missing = ref.sheet if a not in self.sheet_index else ref.sheet2
            return f"sheet '{missing}' does not exist in this workbook"
        if ref.sheet2 is None:
            return [self.sheet_index[a]]
        ia, ib = self.order.index(a), self.order.index(b)
        lo, hi = min(ia, ib), max(ia, ib)
        return [self.sheet_index[x] for x in self.order[lo:hi + 1] if x is not None]

    def _link_ref(self, nid: int, ref: F.RefSpec, sheet: int | None, dr: int, dc: int, is_name: bool,
                  offset: tuple | None = None) -> None:
        if ref.book is not None:
            self.external.append((nid, (f"[{ref.book}]" if ref.book else "") + (ref.sheet or "") + "!" +
                                  (ref.area.a1() if ref.area else (ref.name or ""))))
            return
        if ref.ref_error:
            self._unresolved(nid, "ref-error", f"{ref.sheet or ''}!#REF!" if ref.sheet else "#REF!")
            return
        if ref.area is None:          # Sheet1!LocalName
            sh = self.sheet_index.get((ref.sheet or "").lower())
            if sh is None:
                self._unresolved(nid, "unknown-sheet", f"sheet '{ref.sheet}' does not exist in this workbook")
                return
            self._link_name(nid, ref.name or "", sh)
            return
        targets = self._sheets_for(ref, sheet)
        if isinstance(targets, str):
            if targets.startswith("unqualified"):
                self._dyn(nid, targets)
            else:
                self._unresolved(nid, "unknown-sheet", targets)
            return
        area = ref.area
        if dr or dc:
            area = F.shift_area(area, dr, dc)
            if area is None:
                self._unresolved(nid, "ref-error", "shared formula reference shifted off the grid")
                return
        b = area.bounds()
        if offset is not None:
            rows, cols, h, w = offset
            hh = h if h is not None else b[2] - b[0] + 1
            ww = w if w is not None else b[3] - b[1] + 1
            r1, c1 = b[0] + rows, b[1] + cols
            b = (r1, c1, r1 + hh - 1, c1 + ww - 1)
            if hh < 1 or ww < 1 or r1 < 1 or c1 < 1 or b[2] > F.MAX_ROW or b[3] > F.MAX_COL:
                self._unresolved(nid, "ref-error", "OFFSET() result leaves the grid")
                return
        for s in targets:
            self._link_area(nid, s, b)

    def _edge(self, a: int, b: int) -> None:
        self.adj[a].append(b)
        self.edges += 1
        if self.edges > self.max_edges:
            self._hard(f"dependency graph exceeded max_graph_edges={self.max_edges}")

    def _out(self, nid: int, target: int) -> None:
        """Edge from a referring node; address-only references go to the weak edge list."""
        if self.weak:
            self.weak_edges.append((nid, target))
        else:
            self._edge(nid, target)

    def _link_area(self, nid: int, s: int, b: tuple[int, int, int, int]) -> None:
        if self.incomplete_hard:
            return
        r1, c1, r2, c2 = b
        if r1 == r2 and c1 == c2:
            t = self.pos[s].get((r1, c1))
            if t is not None:
                self._out(nid, t)
                return
            if not self.weak and len(self.read_cells) < MAX_READ_CELLS:
                self.read_cells.add((s, r1, c1))
            for ar in self.areas[s]:
                if ar[0] <= r1 <= ar[2] and ar[1] <= c1 <= ar[3]:
                    self._out(nid, ar[4])
                    return
            return
        key = (s, r1, c1, r2, c2)
        rn = self.range_nodes.get(key)
        if rn is None:
            rn = self.range_nodes[key] = self._node(f"{self.sheets[s].name}!{a1(r1, c1)}:{a1(r2, c2)}")
            keys = self.col_keys[s]
            lo = bisect.bisect_left(keys, c1)
            hi = bisect.bisect_right(keys, c2)
            for col in keys[lo:hi]:
                rows = self.cols[s][col]
                for r in rows[bisect.bisect_left(rows, r1):bisect.bisect_right(rows, r2)]:
                    self._edge(rn, self.pos[s][(r, col)])
                    if self.incomplete_hard:
                        return
            for ar in self.areas[s]:
                if ar[0] <= r2 and r1 <= ar[2] and ar[1] <= c2 and c1 <= ar[3]:
                    self._edge(rn, ar[4])
        self._out(nid, rn)


def _cycles(adj: list[list[int]], n_cells: int) -> tuple[list[list[int]], list[int]]:
    """Iterative Tarjan. Returns (components with >1 formula cell or any cycle, self-loop cells)."""
    n = len(adj)
    index = [-1] * n
    low = [0] * n
    on = [False] * n
    stack: list[int] = []
    out: list[list[int]] = []
    loops = [v for v in range(n_cells) if v in adj[v]]
    counter = 0
    for root in range(n):
        if index[root] != -1:
            continue
        work = [(root, 0)]
        while work:
            v, i = work[-1]
            if i == 0:
                index[v] = low[v] = counter
                counter += 1
                stack.append(v)
                on[v] = True
            recurse = False
            nbrs = adj[v]
            while i < len(nbrs):
                w = nbrs[i]
                i += 1
                if index[w] == -1:
                    work[-1] = (v, i)
                    work.append((w, 0))
                    recurse = True
                    break
                if on[w]:
                    low[v] = min(low[v], index[w])
            if recurse:
                continue
            work.pop()
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on[w] = False
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    cells = sorted(x for x in comp if x < n_cells)
                    if cells:
                        out.append(cells)
    out.sort(key=lambda c: (-len(c), c[0]))
    return out, loops


def _dynamic_with_dependents(adj: list[list[int]], dynamic: dict[int, list[str]], n_cells: int) -> list[int]:
    """Dynamic cells that some formula depends on (directly or through ranges/names): only those can hide a cycle."""
    has_dep: set[int] = set()
    rev: dict[int, list[int]] = defaultdict(list)
    for a, lst in enumerate(adj):
        for b in lst:
            rev[b].append(a)
    for d in dynamic:
        seen, stack = {d}, list(rev.get(d, ()))
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            if x < n_cells:
                has_dep.add(d)
                break
            stack.extend(rev.get(x, ()))
    return sorted(has_dep)


def precedents(model: FormulaModel, nid: int) -> list[int]:
    """Formula cells a node depends on directly (through range and name nodes)."""
    out, seen, stack = [], set(), list(model.adj[nid])
    n_cells = len(model.cells)
    while stack:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        if x < n_cells:
            out.append(x)
        else:
            stack.extend(model.adj[x])
    return sorted(out)


def find_cell(model: FormulaModel, sheet: str, cell: str) -> int | None:
    s = model.sheet_index.get(sheet.lower())
    m = _CELL_RE.match(cell.upper())
    if s is None or not m:
        return None
    return model.pos_index[s].get((int(m.group(2)), F.col_to_n(m.group(1))))


def signatures(model: FormulaModel) -> list[str]:
    """R1C1-style signature per formula cell (copies of one formula share a signature). Cached on the model."""
    cached = getattr(model, "_sigs", None)
    if cached is not None:
        return cached
    out: list[str] = []
    memo: dict[tuple[str, int, int], str] = {}
    for fc in model.cells:
        if fc.text is None:
            out.append(f"<missing shared master @{fc.row},{fc.col}>")
            continue
        anchor = fc.origin or (fc.row, fc.col)
        key = (fc.text, anchor[0], anchor[1])
        sig = memo.get(key)
        if sig is None:
            p = model.parsed.get(fc.text)
            if p is not None and p.toks is not None:
                sig = F.signature(p.toks, anchor[0], anchor[1])
            else:
                sig = f"<unparsed {fc.text}>"
            memo[key] = sig
        out.append(sig)
    model._sigs = out  # type: ignore[attr-defined]
    return out


_SIG_REF = re.compile(r"(?:\S*!)?R(?:\[-?\d+\]|\d+)?C(?:\[-?\d+\]|\d+)?(?::R(?:\[-?\d+\]|\d+)?C(?:\[-?\d+\]|\d+)?)?")


def shape(sig: str) -> str:
    """Signature with references blanked: same shape + different signature = same formula, different references."""
    return _SIG_REF.sub("<ref>", sig)


def name_users(model: FormulaModel) -> set[int]:
    """Name nodes reachable (as precedents) from at least one formula cell."""
    n_cells = len(model.cells)
    used: set[int] = set()
    stack = [b for a in range(n_cells) for b in model.adj[a] if b >= n_cells]
    stack += [b for a, b in model.weak_edges if a < n_cells and b >= n_cells]
    while stack:
        x = stack.pop()
        if x in used:
            continue
        used.add(x)
        stack.extend(y for y in model.adj[x] if y >= n_cells)
    return used


def cycle_path(model: FormulaModel, comp: list[int], limit: int = 12) -> list[int]:
    """One concrete cycle through formula cells of a strongly connected component (for reproducible evidence)."""
    members = set(comp)
    start = comp[0]
    prev: dict[int, int] = {}
    frontier = [start]
    seen = {start}
    while frontier:
        nxt = []
        for v in frontier:
            for w in precedents(model, v):
                if w == start:
                    path = [v]
                    while path[-1] != start:
                        path.append(prev[path[-1]])
                    path.reverse()
                    return (path + [start])[:limit + 1]
                if w in members and w not in seen:
                    seen.add(w)
                    prev[w] = v
                    nxt.append(w)
        frontier = nxt
    return comp[:limit]


def dependents(model: FormulaModel, nid: int) -> list[int]:
    """Formula cells that depend on a node directly (through range and name nodes)."""
    rev: dict[int, list[int]] = defaultdict(list)
    for a, lst in enumerate(model.adj):
        for b in lst:
            rev[b].append(a)
    n_cells = len(model.cells)
    out, seen, stack = [], set(), list(rev.get(nid, ()))
    while stack:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        if x < n_cells:
            out.append(x)
        else:
            stack.extend(rev.get(x, ()))
    return sorted(out)
