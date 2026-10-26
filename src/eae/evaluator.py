"""Independent formula evaluator for a measured subset of Excel (layer E, tier 1).

Purpose: recompute formula results from the workbook's own inputs and compare them with the values Excel cached in
the file. It is deliberately conservative: anything it cannot reproduce *exactly* the way Excel does raises
``Unsupported`` and the cell is reported as not verified (never as matching). That includes volatile functions,
multi-cell array formulas, locale-dependent text-to-number or date parsing, approximate lookups over unsorted data,
number-to-text conversions that would need scientific notation, and every function not implemented here.

Excel semantics implemented here follow Microsoft's function documentation; each behaviour that is easy to get wrong
(rounding half away from zero on the 15-digit decimal value, MOD sign, blank/text/boolean coercion, comparison type
order, the 1900 leap-year serial, wildcard matching) has a test, and the evaluator is checked against the values
Excel itself cached in the real-file corpus.
"""
from __future__ import annotations

import calendar
import datetime as dt
import math
import re
import statistics
import time
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from typing import Any, Callable

from . import formula as F
from . import formulas as FM
from .functions import FUTURE, VOLATILE
from .inventory import TEXT_ERROR_CODES as TEXT_ERRORS


class Unsupported(Exception):
    """The evaluator cannot reproduce Excel's result for this construct; the cell is not verified."""


@dataclass(frozen=True)
class XLErr:
    code: str

    def __str__(self) -> str:
        return self.code


DIV0, VALUE, REF, NAME, NUM, NA, NULL = (XLErr(c) for c in ("#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!",
                                                           "#N/A", "#NULL!"))
BLANK = None
MAX_RANGE_CELLS = 5_000_000
MAX_ARRAY_CELLS = 2_000_000        # element-wise array results larger than this are refused, not built
RV_CACHE_CELLS = 4_000_000         # range values kept for reuse, counted in cell slots (memory bound)
ARRAY_ARG_FUNCS = {"SUMPRODUCT", "FILTER"}   # Excel evaluates these functions' arguments as arrays in any formula
# Scalar functions applied element by element when given an array in an array context (LN(1+FILTER(...)) inside
# SUMPRODUCT). Arguments must be single values or arrays of one shape.
LIFTED = {"LN", "EXP", "ABS", "SQRT", "LOG10", "LOG", "INT", "ROUND", "ROUNDUP", "ROUNDDOWN", "SIGN", "MOD", "POWER",
          "ISNUMBER", "ISTEXT", "ISBLANK", "ISERROR", "ISNA", "N"}


class _Unverified:
    def __init__(self, reason: str):
        self.reason = reason


@dataclass(frozen=True)
class Rng:
    sheet: int
    r1: int
    c1: int
    r2: int
    c2: int

    @property
    def single(self) -> bool:
        return self.r1 == self.r2 and self.c1 == self.c2

    @property
    def shape(self) -> tuple[int, int]:
        return self.r2 - self.r1 + 1, self.c2 - self.c1 + 1


@dataclass
class Arr:
    rows: list[list[Any]]

    @property
    def shape(self) -> tuple[int, int]:
        return len(self.rows), (len(self.rows[0]) if self.rows else 0)


def is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# ------------------------------------------------------------------------------------------------ coercion
_NUM_TEXT = re.compile(r"^\s*([+-]?)(\d+(?:\.\d*)?|\.\d+)(?:[eE]([+-]?\d+))?\s*(%?)\s*$")


def text_to_number(s: str) -> float | XLErr:
    m = _NUM_TEXT.match(s)
    if m:
        v = float(m.group(1) + m.group(2) + (("e" + m.group(3)) if m.group(3) else ""))
        return v / 100 if m.group(4) else v
    if not s.strip():
        return VALUE
    if re.search(r"\d", s):
        # dates, times, currency and thousands separators are locale-dependent in Excel
        raise Unsupported(f"text-to-number conversion of {s!r} depends on locale")
    return VALUE


def num_text(x: float) -> str:
    """Excel's General conversion of a number to text (as in ="" & x), for the cases that are unambiguous."""
    if x == 0:
        return "0"
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    s = f"{x:.15g}"
    if "e" in s:
        raise Unsupported("number-to-text conversion needing scientific notation")
    return s


def to_text(v) -> str | XLErr:
    if isinstance(v, XLErr):
        return v
    if v is BLANK:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if is_num(v):
        return num_text(v)
    return v


def to_number(v) -> float | XLErr:
    if isinstance(v, XLErr):
        return v
    if v is BLANK:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if is_num(v):
        return float(v)
    return text_to_number(v)


def to_bool(v) -> bool | XLErr:
    if isinstance(v, XLErr):
        return v
    if v is BLANK:
        return False
    if isinstance(v, bool):
        return v
    if is_num(v):
        return v != 0
    u = v.strip().upper()
    if u in ("TRUE", "FALSE"):
        return u == "TRUE"
    return VALUE


def _excel_round(x: float, digits: int, mode) -> float:
    """Round on the 15-significant-digit decimal value, as Excel does (ROUND(2.675,2) = 2.68)."""
    try:
        d = Decimal(format(x, ".15g"))
        q = Decimal(1).scaleb(-digits)
        return float(d.quantize(q, rounding=mode)) if digits >= 0 else \
            float((d / Decimal(10) ** (-digits)).quantize(Decimal(1), rounding=mode) * Decimal(10) ** (-digits))
    except InvalidOperation:
        raise Unsupported("rounding overflow") from None


# ------------------------------------------------------------------------------------------------ comparison
def _type_rank(v) -> int:
    if is_num(v):
        return 0
    if isinstance(v, str):
        return 1
    if isinstance(v, bool):
        return 2
    return 3


def compare(a, b) -> int | XLErr:
    """Excel comparison: numbers < text < logicals; text case-insensitive; blank takes the other side's type."""
    if isinstance(a, XLErr):
        return a
    if isinstance(b, XLErr):
        return b
    if a is BLANK:
        a = "" if isinstance(b, str) else (False if isinstance(b, bool) else 0.0)
    if b is BLANK:
        b = "" if isinstance(a, str) else (False if isinstance(a, bool) else 0.0)
    ra, rb = _type_rank(a), _type_rank(b)
    if ra != rb:
        return -1 if ra < rb else 1
    if isinstance(a, str):
        a, b = a.lower(), b.lower()
    return (a > b) - (a < b)


# ------------------------------------------------------------------------------------------------ dates
def _base(date1904: bool) -> dt.date:
    return dt.date(1904, 1, 1) if date1904 else dt.date(1899, 12, 31)


def serial_to_date(n: float, date1904: bool) -> dt.date:
    n = int(math.floor(n))
    if n < 0 or (not date1904 and n == 60):
        raise Unsupported("date serial 60 (1900-02-29) or negative date")
    if not date1904 and n > 60:
        n -= 1          # Excel's 1900 leap-year bug: serial 60 is the non-existent 1900-02-29
    return _base(date1904) + dt.timedelta(days=n)


def date_to_serial(d: dt.date, date1904: bool) -> float:
    n = (d - _base(date1904)).days
    if not date1904 and n >= 60:
        n += 1
    return float(n)


# ------------------------------------------------------------------------------------------------ wildcards
def _wild(pattern: str) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "~" and i + 1 < len(pattern) and pattern[i + 1] in "*?~":
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "*" else "." if ch == "?" else re.escape(ch))
        i += 1
    return re.compile("^" + "".join(out) + "$", re.I | re.S)


def _has_wild(s: str) -> bool:
    return any(c in s for c in "*?~")


# ------------------------------------------------------------------------------------------------ criteria
_CRIT = re.compile(r"^(<=|>=|<>|=|<|>)?(.*)$", re.S)


def criterion(c) -> Callable[[Any], bool]:
    """SUMIF/COUNTIF criteria."""
    if isinstance(c, XLErr):
        return lambda v: isinstance(v, XLErr) and v == c
    if c is BLANK:
        c = ""
    if is_num(c) or isinstance(c, bool):
        target = c
        return lambda v: (type(v) is type(target) or (is_num(v) and is_num(target))) and v == target
    m = _CRIT.match(c)
    op, rhs = m.group(1) or "=", m.group(2)
    num = None
    if _NUM_TEXT.match(rhs):
        num = text_to_number(rhs)
    elif re.search(r"\d[/\-.:]\d", rhs):
        raise Unsupported(f"criterion {c!r} may be a locale-dependent date")
    up = rhs.upper()
    if op == "=" and num is None and rhs == "":
        return lambda v: v is BLANK or v == ""
    if op == "<>" and rhs == "":
        return lambda v: not (v is BLANK or v == "")
    if num is not None:
        def numcmp(v):
            if is_num(v):
                x = v
            elif isinstance(v, str) and op in ("=", "<>") and _NUM_TEXT.match(v):
                x = text_to_number(v)
            else:
                return op == "<>"
            return {"=": x == num, "<>": x != num, "<": x < num, ">": x > num, "<=": x <= num, ">=": x >= num}[op]
        return numcmp
    if up in ("TRUE", "FALSE"):
        b = up == "TRUE"
        return lambda v: (isinstance(v, bool) and v == b) if op == "=" else \
            (not (isinstance(v, bool) and v == b) if op == "<>" else False)
    if op in ("=", "<>"):
        rx = _wild(rhs) if _has_wild(rhs) else None

        def txt(v):
            hit = isinstance(v, str) and (rx.match(v) is not None if rx else v.lower() == rhs.lower())
            return hit if op == "=" else not hit
        return txt

    def txtcmp(v):
        if not isinstance(v, str):
            return False
        a, b = v.lower(), rhs.lower()
        return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
    return txtcmp


# ------------------------------------------------------------------------------------------------ evaluator
class Evaluator:
    def __init__(self, model: FM.FormulaModel, deadline: float | None = None, local: bool = False):
        """local=True: other formula cells are read at their stored (cached) values, so each formula is checked
        on its own against exactly the inputs the file shows. local=False: precedents are recalculated."""
        self.m = model
        self.local = local
        self.skip: dict[int, str] = {}      # node id -> why it is not evaluated (e.g. member of a cycle)
        self.overrides: dict[tuple[int, int, int], Any] = {}   # fault injection: cell -> value used instead
        self.trace: set[tuple[int, int, int]] | None = None     # when a set, every cell read is recorded
        self.memo: dict[tuple[int, int, int], Any] = {}
        self.active: set[tuple[int, int, int]] = set()
        # when a dict: formula cell -> the cells and ranges (as Rng) its own evaluation read, for re-evaluating only
        # what an injected fault can reach (see finance.controls)
        self.deps: dict[tuple[int, int, int], set] | None = None
        self._stack: list[tuple[int, int, int]] = []
        cached = getattr(model, "_eval_layout", None)
        if cached is None:
            bounds: list[tuple[int, int]] = []
            for sc in model.sheets:
                rows = [r for r, _ in sc.constants] + [r for r, _ in sc.other] + [f.row for f in sc.formulas] + \
                       [f.area[2] for f in sc.formulas if f.area]
                cols = [c for _, c in sc.constants] + [c for _, c in sc.other] + [f.col for f in sc.formulas] + \
                       [f.area[3] for f in sc.formulas if f.area]
                bounds.append((max(rows, default=0), max(cols, default=0)))
            arrays: list[list[tuple[int, int, int, int, int]]] = [[] for _ in model.sheets]
            for nid, fc in enumerate(model.cells):
                if fc.area and fc.area[:2] == (fc.row, fc.col) and fc.area != (fc.row, fc.col, fc.row, fc.col):
                    arrays[fc.sheet].append((*fc.area, nid))
            cached = (bounds, arrays)
            try:
                model._eval_layout = cached       # computed once per model; evaluators are created often
            except AttributeError:
                pass
        self.bounds, self.arrays = cached
        self.deadline = deadline
        self.rv_cache: dict[tuple[Rng, bool, bool], list[list[Any]]] = {}
        self.rv_cells = 0
        from . import budget
        # About 24 bytes per cached slot; the cache may use a sixteenth of the memory budget.
        self.rv_limit = min(RV_CACHE_CELLS, max(250_000, budget.limit_bytes() // (16 * 24)))

    # cells -------------------------------------------------------------------------------------------------
    def constant(self, s: int, r: int, c: int):
        sc = self.m.sheets[s]
        v = sc.constants.get((r, c))
        if v is not None:
            try:
                return float(v)
            except ValueError:
                raise Unsupported(f"unreadable numeric constant {v!r}") from None
        o = sc.other.get((r, c))
        if o is None:
            return BLANK
        t, raw = o
        if t == "s":
            sst = self.m.shared_strings
            if sst is None or not raw.isdigit() or int(raw) >= len(sst):
                raise Unsupported("shared string index cannot be resolved")
            return sst[int(raw)]
        if t in ("str", "inlineStr"):
            return raw
        if t == "b":
            return raw.strip() in ("1", "true")
        if t == "e":
            return XLErr(raw.strip())
        return BLANK

    def cell(self, s: int, r: int, c: int, _dep: bool = True):
        key = (s, r, c)
        if self.trace is not None:
            self.trace.add(key)
        if _dep and self.deps is not None and self._stack:
            self.deps[self._stack[-1]].add(key)
        if key in self.overrides:
            return self.overrides[key]
        if key in self.memo:
            v = self.memo[key]
            if isinstance(v, _Unverified):
                raise Unsupported(f"depends on {self.m.sheets[s].name}!{F.n_to_col(c)}{r} ({v.reason})")
            return v
        if self.m.sheets[s].constants_capped:
            raise Unsupported("this sheet holds more stored constants than the memory budget keeps (raise it with "
                              "'eae audit --memory-mb N' or the profile limit worker_memory_mb)")
        nid = self.m.pos_index[s].get((r, c))
        if nid is not None and self.local:
            return self.stored(nid)
        if nid is None:
            if self.local:
                return self.constant(s, r, c)      # cells of a multi-cell array formula hold their stored values
            for ar in self.arrays[s]:
                if ar[0] <= r <= ar[2] and ar[1] <= c <= ar[3]:
                    raise Unsupported("cell inside a multi-cell array formula")
            return self.constant(s, r, c)
        return self.eval_cell(nid)

    def stored(self, nid: int):
        """The value the file stores for a formula cell (local mode input)."""
        fc = self.m.cells[nid]
        v = cached_value(fc, self.m.shared_strings)
        if v is None:
            raise Unsupported(f"input {self.m.node_label[nid]} has no stored value")
        return v

    def check(self, nid: int):
        """Evaluate one formula cell (local mode: inputs at their stored values). Raises Unsupported."""
        why = self.skip.get(nid)
        if why:
            raise Unsupported(why)
        if self.local:
            fc = self.m.cells[nid]
            if self.deadline is not None and time.monotonic() > self.deadline:
                raise Unsupported("time budget exhausted")
            return self._eval_cell(nid, fc)
        return self.eval_cell(nid)

    def eval_cell(self, nid: int):
        fc = self.m.cells[nid]
        key = (fc.sheet, fc.row, fc.col)
        if key in self.memo:
            v = self.memo[key]
            if isinstance(v, _Unverified):
                raise Unsupported(f"depends on {self.m.node_label[nid]} ({v.reason})")
            return v
        if key in self.active:
            raise Unsupported("circular reference")
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise Unsupported("time budget exhausted")
        self.active.add(key)
        if self.deps is not None:
            self.deps.setdefault(key, set())
            self._stack.append(key)
        try:
            v = self._eval_cell(nid, fc)
        except Unsupported as exc:
            self.memo[key] = _Unverified(str(exc))
            raise
        finally:
            self.active.discard(key)
            if self.deps is not None:
                self._stack.pop()
        self.memo[key] = v
        return v

    def eval_copied(self, nid: int, row: int, col: int):
        """Cell nid's formula as if it were copied to (row, col) on its sheet (relative references move), evaluated
        without storing anything. Used to test whether a typed value equals what its row's formula gives."""
        fc = self.m.cells[nid]
        if fc.text is None or fc.kind != "normal" and fc.kind != "shared":
            raise Unsupported("not a plain formula")
        p = self.m.parsed.get(fc.text)
        if p is None or not p.ok or set(p.funcs) & VOLATILE:
            raise Unsupported("formula not parsed or volatile")
        dr0, dc0 = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
        env = _Env(self, fc.sheet, row, col, dr0 + row - fc.row, dc0 + col - fc.col, array=False)
        return env.final(env.ev(_ast(fc.text)))

    def _eval_cell(self, nid: int, fc: FM.FCell):
        if fc.kind == "dataTable":
            raise Unsupported("what-if data table")
        if fc.text is None:
            raise Unsupported("shared formula without master")
        if fc.area and fc.area != (fc.row, fc.col, fc.row, fc.col):
            raise Unsupported("multi-cell array formula")
        p = self.m.parsed.get(fc.text)
        if p is None or not p.ok:
            raise Unsupported("formula not parsed")
        vol = set(p.funcs) & VOLATILE - {"OFFSET", "INDIRECT"}
        if vol:
            raise Unsupported(f"volatile function {sorted(vol)[0]}")
        node = _ast(fc.text)
        dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
        env = _Env(self, fc.sheet, fc.row, fc.col, dr, dc, array=fc.kind == "array")
        v = env.ev(node)
        return env.final(v)

    def range_values(self, rg: Rng, clip_rows: bool = False, clip_cols: bool = False) -> list[list[Any]]:
        """Values of a range as rows. Rows/columns past the sheet's used area are blank; callers for which
        trailing blanks cannot change the result (lookups) may clip them."""
        key = (rg, clip_rows, clip_cols)
        if self.deps is not None and self._stack:
            self.deps[self._stack[-1]].add(rg)
        hit = self.rv_cache.get(key)
        if hit is not None:
            return hit
        maxr, maxc = self.bounds[rg.sheet]
        r2, c2 = min(rg.r2, maxr), min(rg.c2, maxc)
        rows_n = (max(r2, rg.r1) if clip_rows else rg.r2) - rg.r1 + 1
        cols_n = (max(c2, rg.c1) if clip_cols else rg.c2) - rg.c1 + 1
        if max(r2 - rg.r1 + 1, 0) * max(c2 - rg.c1 + 1, 0) > MAX_RANGE_CELLS:
            raise Unsupported("range too large to evaluate")
        out = []
        pad = [BLANK] * cols_n
        for r in range(rg.r1, min(r2, rg.r1 + rows_n - 1) + 1):
            out.append([self.cell(rg.sheet, r, c, False) if c <= c2 else BLANK for c in range(rg.c1, rg.c1 + cols_n)])
        if len(out) < rows_n:
            out.extend([pad] * (rows_n - len(out)))     # shared row object: callers never mutate rows
        cost = rows_n + min(len(out), max(r2 - rg.r1 + 1, 0)) * cols_n
        if self.rv_cells + cost > self.rv_limit:
            self.rv_cache.clear()
            self.rv_cells = 0
        if cost <= self.rv_limit:
            self.rv_cache[key] = out
            self.rv_cells += cost
        return out

    def range_cells(self, rg: Rng):
        """Values of a range, clipped to the sheet's used area (for aggregates that ignore blanks)."""
        maxr, maxc = self.bounds[rg.sheet]
        r2, c2 = min(rg.r2, maxr), min(rg.c2, maxc)
        if r2 < rg.r1 or c2 < rg.c1:
            return
        if (r2 - rg.r1 + 1) * (c2 - rg.c1 + 1) > MAX_RANGE_CELLS:
            raise Unsupported("range too large to evaluate")
        if self.deps is not None and self._stack:
            self.deps[self._stack[-1]].add(rg)
        for r in range(rg.r1, r2 + 1):
            for c in range(rg.c1, c2 + 1):
                yield self.cell(rg.sheet, r, c, False)


_AST_CACHE: dict[str, F.Node] = {}


def _ast(text: str) -> F.Node:
    n = _AST_CACHE.get(text)
    if n is None:
        if len(_AST_CACHE) > 200_000:
            _AST_CACHE.clear()
        n = _AST_CACHE[text] = F.parse(text)
    return n


class _Env:
    def __init__(self, ev: Evaluator, sheet: int, row: int, col: int, dr: int, dc: int, array: bool):
        self.E, self.sheet, self.row, self.col, self.dr, self.dc, self.array = ev, sheet, row, col, dr, dc, array
        self.names: list[dict[str, Any]] = []

    # result ------------------------------------------------------------------------------------------------
    def final(self, v):
        v = self.scalar(v) if not isinstance(v, Arr) else (v.rows[0][0] if v.rows and v.rows[0] else BLANK)
        if isinstance(v, Rng):
            v = self.scalar(v)
        return 0.0 if v is BLANK else v

    def scalar(self, v):
        """Value in a single-cell context (implicit intersection for ranges, top-left for arrays)."""
        if isinstance(v, Rng):
            if v.single:
                return self.E.cell(v.sheet, v.r1, v.c1)
            if self.array:
                raise Unsupported("range in array context")
            # Implicit intersection uses the formula cell's row/column even when the range is on another sheet.
            if v.c1 == v.c2 and v.r1 <= self.row <= v.r2:
                return self.E.cell(v.sheet, self.row, v.c1)
            if v.r1 == v.r2 and v.c1 <= self.col <= v.c2:
                return self.E.cell(v.sheet, v.r1, self.col)
            return VALUE
        if isinstance(v, Arr):
            if self.array:
                raise Unsupported("array result in scalar position")
            return v.rows[0][0] if v.rows and v.rows[0] else BLANK
        return v

    def values2d(self, v, clip_rows: bool = False, clip_cols: bool = False) -> list[list[Any]]:
        if isinstance(v, Rng):
            return self.E.range_values(v, clip_rows, clip_cols)
        if isinstance(v, Arr):
            return v.rows
        return [[v]]

    def flat(self, v):
        """Values of an argument for aggregate functions; yields (value, from_reference)."""
        if isinstance(v, Rng):
            for x in self.E.range_cells(v):
                yield x, True
        elif isinstance(v, Arr):
            for row in v.rows:
                for x in row:
                    yield x, True
        else:
            yield v, False

    # evaluation --------------------------------------------------------------------------------------------
    def ev(self, n: F.Node):
        k = n.kind
        if k == "num":
            return float(n.value)
        if k == "str":
            return n.value[1:-1].replace('""', '"')
        if k == "bool":
            return n.value.upper() == "TRUE"
        if k == "err":
            return XLErr(n.value.upper())
        if k == "missing":
            return BLANK
        if k == "paren":
            return self.ev(n.args[0])
        if k == "ref":
            if n.spill:
                raise Unsupported("spilled range reference (#)")
            return self.ref(n.ref)
        if k == "name":
            return self.name(n.value)
        if k == "struct":
            tbl, area, problem = FM.resolve_struct(n.value, self.E.m.tables, self.row, self.sheet)
            if problem:
                raise Unsupported(f"structured reference: {problem}")
            return Rng(tbl.sheet, *area)
        if k == "array":
            return Arr([[self.ev(c) for c in row.args] for row in n.args])
        if k == "unop":
            if n.value == "@":
                return self.scalar(self.ev(n.args[0]))
            return self.arith(n.value, None, self.ev(n.args[0]), unary=True)
        if k == "postfix":
            return self.arith("/", self.ev(n.args[0]), 100.0)
        if k == "binop":
            op = n.value
            if op in (":", " ", ","):
                return self.refop(op, n)
            a, b = self.ev(n.args[0]), self.ev(n.args[1])
            if op == "&":
                return self.elementwise(a, b, self._concat)
            if op in ("=", "<>", "<", ">", "<=", ">="):
                return self.elementwise(a, b, lambda x, y: self._cmp(op, x, y))
            return self.arith(op, a, b)
        if k == "func":
            return self.call(n)
        if k == "dde":
            raise Unsupported("DDE reference")
        raise Unsupported(f"node {k}")

    def ref(self, ref: F.RefSpec) -> Rng:
        if ref.book is not None:
            raise Unsupported("external workbook reference")
        if ref.ref_error:
            return REF
        if ref.area is None:
            raise Unsupported("sheet-qualified defined name")
        if ref.sheet2 is not None:
            raise Unsupported("3-D reference")
        s = self.sheet if ref.sheet is None else self.E.m.sheet_index.get(ref.sheet.lower())
        if s is None:
            return REF
        a = F.shift_area(ref.area, self.dr, self.dc) if (self.dr or self.dc) else ref.area
        if a is None:
            return REF
        r1, c1, r2, c2 = a.bounds()
        return Rng(s, r1, c1, r2, c2)

    def name(self, nm: str):
        u = nm.upper()
        for scope in reversed(self.names):
            if u in scope:
                return scope[u]
        m = self.E.m
        key = (self.sheet, u) if (self.sheet, u) in m.name_parsed else (None, u)
        if key not in m.name_parsed:
            if u in m.tables:
                t = m.tables[u]
                r1, c1, r2, c2 = t.area
                return Rng(t.sheet, r1 + t.header_rows, c1, r2 - t.totals_rows, c2)
            return NAME
        text, p = m.name_parsed[key]
        if not p.ok:
            raise Unsupported("defined name not parsed")
        node = _ast(text)
        if node.kind == "ref" and node.ref.area is not None and node.ref.sheet is not None:
            sub = _Env(self.E, self.sheet, self.row, self.col, 0, 0, self.array)
            return sub.ref(node.ref)
        if node.kind == "ref" and node.ref.ref_error:
            return REF
        if node.kind in ("num", "str", "bool"):
            return self.ev(node)
        raise Unsupported("defined name with a formula")

    def refop(self, op: str, n: F.Node):
        a, b = self.ev(n.args[0]), self.ev(n.args[1])
        for x in (a, b):
            if isinstance(x, XLErr):
                return x
        if not (isinstance(a, Rng) and isinstance(b, Rng)):
            return VALUE
        if op == ",":
            raise Unsupported("union of references")
        if a.sheet != b.sheet:
            return VALUE
        if op == ":":
            return Rng(a.sheet, min(a.r1, b.r1), min(a.c1, b.c1), max(a.r2, b.r2), max(a.c2, b.c2))
        r1, c1, r2, c2 = max(a.r1, b.r1), max(a.c1, b.c1), min(a.r2, b.r2), min(a.c2, b.c2)
        if r1 > r2 or c1 > c2:
            return NULL
        return Rng(a.sheet, r1, c1, r2, c2)

    # operators ---------------------------------------------------------------------------------------------
    def elementwise(self, a, b, fn):
        if self.array and (isinstance(a, (Rng, Arr)) or isinstance(b, (Rng, Arr))):
            A, B = self.values2d(a) if isinstance(a, (Rng, Arr)) else None, \
                self.values2d(b) if isinstance(b, (Rng, Arr)) else None
            rows = max(len(A) if A else 1, len(B) if B else 1)
            cols = max(len(A[0]) if A else 1, len(B[0]) if B else 1)
            if rows * cols > MAX_ARRAY_CELLS:
                raise Unsupported(f"array operation over {rows * cols:,} cells")

            def at(M, s, i, j):
                if M is None:
                    return s
                ri = 0 if len(M) == 1 else i
                cj = 0 if len(M[0]) == 1 else j
                if ri >= len(M) or cj >= len(M[0]):
                    return NA
                return M[ri][cj]

            def row_of(M, i):
                return None if M is None or (len(M) != 1 and i >= len(M)) else M[0 if len(M) == 1 else i]
            # Rows past a sheet's used area are one shared blank row object; computing each distinct pair of
            # input rows once keeps whole-column operations small (the result shares rows the same way).
            done: dict[tuple[int, int], list] = {}
            out = []
            for i in range(rows):
                ra, rb = row_of(A, i), row_of(B, i)
                key = (id(ra), id(rb))
                hit = done.get(key) if ra is not None and rb is not None or (A is None or B is None) else None
                if hit is None:
                    hit = [fn(at(A, a, i, j), at(B, b, i, j)) for j in range(cols)]
                    if (A is None or ra is not None) and (B is None or rb is not None):
                        done[key] = hit
                out.append(hit)
            return Arr(out)
        return fn(self.scalar(a), self.scalar(b))

    def arith(self, op, a, b, unary=False):
        if unary:
            if self.array and isinstance(b, (Rng, Arr)):
                m = self.values2d(b)
                if len(m) * (len(m[0]) if m else 0) > MAX_ARRAY_CELLS:
                    raise Unsupported(f"array operation over {len(m) * len(m[0]):,} cells")
                done: dict[int, list] = {}
                out = []
                for row in m:
                    hit = done.get(id(row))
                    if hit is None:
                        hit = done[id(row)] = [self._arith1(op, x) for x in row]
                    out.append(hit)
                return Arr(out)
            return self._arith1(op, self.scalar(b))
        return self.elementwise(a, b, lambda x, y: self._arith2(op, x, y))

    @staticmethod
    def _arith1(op, x):
        if op == "+":
            return x          # unary plus is a no-op in Excel: =+"a" is "a"
        x = to_number(x)
        if isinstance(x, XLErr):
            return x
        return -x

    @staticmethod
    def _arith2(op, x, y):
        x, y = to_number(x), to_number(y)
        if isinstance(x, XLErr):
            return x
        if isinstance(y, XLErr):
            return y
        try:
            if op == "+":
                return _fix(x + y, x, y)
            if op == "-":
                return _fix(x - y, x, -y)
            if op == "*":
                return x * y
            if op == "/":
                return DIV0 if y == 0 else x / y
            if op == "^":
                if x == 0 and y == 0:
                    return NUM
                if x == 0 and y < 0:
                    return DIV0
                if x < 0 and y != int(y):
                    return NUM
                r = x ** y
                return NUM if isinstance(r, complex) or math.isinf(r) else r
        except OverflowError:
            return NUM
        raise Unsupported(f"operator {op}")

    @staticmethod
    def _concat(x, y):
        x, y = to_text(x), to_text(y)
        if isinstance(x, XLErr):
            return x
        if isinstance(y, XLErr):
            return y
        return x + y

    @staticmethod
    def _cmp(op, x, y):
        c = compare(x, y)
        if isinstance(c, XLErr):
            return c
        return {"=": c == 0, "<>": c != 0, "<": c < 0, ">": c > 0, "<=": c <= 0, ">=": c >= 0}[op]

    # functions ---------------------------------------------------------------------------------------------
    def call(self, n: F.Node):
        name = F.func_name(n.value)
        if name.startswith("_XLL.") or "!" in name:
            raise Unsupported(f"add-in function {name}")
        if name in FUTURE and not n.value.upper().startswith("_XLFN."):
            # Excel shows #NAME? for a post-2007 function stored without its prefix until the formula is re-entered;
            # other applications compute it. Which one the reader sees depends on the application: not verified.
            raise Unsupported(f"{name} is stored without the _xlfn. prefix (see D-FN-002)")
        lazy = LAZY.get(name)
        if lazy is not None:
            return lazy(self, n.args)
        impl = FUNCS.get(name)
        if impl is None:
            m = self.E.m
            if (self.sheet, name) in m.name_parsed or (None, name) in m.name_parsed:
                raise Unsupported(f"LAMBDA function {name}")
            raise Unsupported(f"function {name} not implemented")
        if name in ARRAY_ARG_FUNCS and not self.array:
            sub = _Env(self.E, self.sheet, self.row, self.col, self.dr, self.dc, True)
            sub.names = self.names
            args = [sub.ev(a) for a in n.args]
        else:
            args = [self.ev(a) for a in n.args]
        if self.array and name in LIFTED:
            arrs = [Arr(self.values2d(a)) if isinstance(a, Rng) and not a.single else a for a in args]
            shapes = {a.shape for a in arrs if isinstance(a, Arr)}
            if shapes:
                if len(shapes) > 1:
                    raise Unsupported(f"{name} over arrays of different shapes")
                (nr, nc), = shapes
                return Arr([[impl(self, [a.rows[i][j] if isinstance(a, Arr) else a for a in arrs])
                             for j in range(nc)] for i in range(nr)])
        return impl(self, args)


def _fix(r: float, a: float, b: float) -> float:
    """Excel sets a sum to exactly 0 when it cancels to within floating-point noise of its operands."""
    if r != 0 and abs(r) < 1e-15 * max(abs(a), abs(b)):
        return 0.0
    return r


# ------------------------------------------------------------------------------------------------ function helpers
def _err_first(vals):
    for v in vals:
        if isinstance(v, XLErr):
            return v
    return None


def _nums(env: _Env, args, count_text_direct=True):
    """Numbers for SUM/AVERAGE/MIN/MAX: references ignore text/bools/blanks; direct args are coerced."""
    out = []
    for a in args:
        for v, from_ref in env.flat(a):
            if isinstance(v, XLErr):
                return v
            if from_ref:
                if is_num(v):
                    out.append(v)
            else:
                if v is BLANK:
                    continue
                x = to_number(v)
                if isinstance(x, XLErr):
                    return x
                out.append(x)
    return out


def _agg(fn, empty=None):
    def impl(env, args):
        xs = _nums(env, args)
        if isinstance(xs, XLErr):
            return xs
        if not xs:
            return empty if empty is not None else 0.0
        return fn(xs)
    return impl


def _sum(xs):
    t = 0.0
    for x in xs:          # left-to-right, like Excel (not compensated summation)
        t += x
    return t


def _average(env, args):
    xs = _nums(env, args)
    if isinstance(xs, XLErr):
        return xs
    return DIV0 if not xs else _sum(xs) / len(xs)


def _count(env, args):
    n = 0
    for a in args:
        for v, from_ref in env.flat(a):
            if is_num(v):
                n += 1
            elif not from_ref and v is not BLANK and not isinstance(v, XLErr):
                if isinstance(v, bool) or (isinstance(v, str) and _NUM_TEXT.match(v)):
                    n += 1
    return float(n)


def _counta(env, args):
    n = 0
    for a in args:
        for v, from_ref in env.flat(a):
            if v is not BLANK:
                n += 1
            elif not from_ref and isinstance(a, type(None)):
                n += 1
    return float(n)


def _countblank(env, args):
    rg = args[0]
    if not isinstance(rg, Rng):
        return VALUE
    vals = env.E.range_values(rg)
    return float(sum(1 for row in vals for v in row if v is BLANK or v == ""))


def _scalars(env, args, n_min, n_max=None):
    if len(args) < n_min or (n_max is not None and len(args) > n_max):
        raise Unsupported("unexpected argument count")
    return [env.scalar(a) for a in args]


def _num_args(env, args, n_min, n_max=None, defaults=()):
    vs = _scalars(env, args, n_min, n_max)
    out = []
    for i, v in enumerate(vs):
        if v is BLANK and i < len(defaults) + n_min and i >= n_min and defaults:
            v = defaults[i - n_min]
        x = to_number(v)
        if isinstance(x, XLErr):
            return x
        out.append(x)
    return out


def _f1(fn):
    def impl(env, args):
        xs = _num_args(env, args, 1, 1)
        if isinstance(xs, XLErr):
            return xs
        try:
            r = fn(xs[0])
        except (ValueError, OverflowError, ZeroDivisionError):
            return NUM
        return r
    return impl


def _round_fn(mode):
    def impl(env, args):
        xs = _num_args(env, args, 1, 2)
        if isinstance(xs, XLErr):
            return xs
        digits = int(xs[1]) if len(xs) > 1 else 0
        x = xs[0]
        if mode in (ROUND_UP, ROUND_DOWN):
            return _excel_round(x, digits, mode)
        return _excel_round(x, digits, ROUND_HALF_UP)
    return impl


def _int(env, args):
    xs = _num_args(env, args, 1, 1)
    return xs if isinstance(xs, XLErr) else float(math.floor(xs[0]))


def _trunc(env, args):
    xs = _num_args(env, args, 1, 2)
    if isinstance(xs, XLErr):
        return xs
    return _excel_round(xs[0], int(xs[1]) if len(xs) > 1 else 0, ROUND_DOWN)


def _mod(env, args):
    xs = _num_args(env, args, 2, 2)
    if isinstance(xs, XLErr):
        return xs
    n, d = xs
    if d == 0:
        return DIV0
    return n - d * math.floor(n / d)


def _power(env, args):
    xs = _num_args(env, args, 2, 2)
    return xs if isinstance(xs, XLErr) else _Env._arith2("^", xs[0], xs[1])


def _sqrt(x):
    if x < 0:
        raise ValueError
    return math.sqrt(x)


def _ln(x):
    if x <= 0:
        raise ValueError
    return math.log(x)


def _log(env, args):
    xs = _num_args(env, args, 1, 2)
    if isinstance(xs, XLErr):
        return xs
    x, base = xs[0], (xs[1] if len(xs) > 1 else 10.0)
    if x <= 0 or base <= 0:
        return NUM
    if base == 1:
        return DIV0
    return math.log10(x) if base == 10 else math.log(x) / math.log(base)


def _sign(x):
    return float((x > 0) - (x < 0))


def _product(env, args):
    xs = _nums(env, args)
    if isinstance(xs, XLErr):
        return xs
    if not xs:
        return 0.0
    r = 1.0
    for x in xs:
        r *= x
    return r


def _sumproduct(env, args):
    mats = [env.values2d(a) for a in args]
    if not mats:
        return VALUE
    if all(len(m) == 1 and len(m[0]) == 1 for m in mats):
        # All single cells: Excel uses value semantics, so non-numeric text is #VALUE! rather than 0
        # (observed in Excel's cached results, FormulaEvalTestData_Copy.xlsx EverythingTests!J1328).
        prod = 1.0
        for m in mats:
            x = m[0][0]
            if isinstance(x, XLErr):
                return x
            if isinstance(x, str):
                return VALUE        # even numeric-looking text (same evidence)
            if isinstance(x, bool):
                raise Unsupported("SUMPRODUCT of single-cell booleans")
            prod *= x if is_num(x) else 0.0
        return prod
    shape = (len(mats[0]), len(mats[0][0]) if mats[0] else 0)
    for m in mats:
        if (len(m), len(m[0]) if m else 0) != shape:
            return VALUE
    total = []
    seen: dict[tuple[int, ...], list] = {}
    for i in range(shape[0]):
        key = tuple(id(m[i]) for m in mats)      # shared blank rows past the used area: compute once
        row = seen.get(key)
        if row is None:
            row = []
            for j in range(shape[1]):
                p = 1.0
                for m in mats:
                    v = m[i][j]
                    if isinstance(v, XLErr):
                        return v
                    p *= v if is_num(v) else 0.0
                row.append(p)
            seen[key] = row
        total.extend(row)
    return _sum(total)


def _sumsq(env, args):
    xs = _nums(env, args)
    return xs if isinstance(xs, XLErr) else _sum([x * x for x in xs])


def _minmax(fn):
    def impl(env, args):
        xs = _nums(env, args)
        if isinstance(xs, XLErr):
            return xs
        return fn(xs) if xs else 0.0
    return impl


def _median(env, args):
    xs = _nums(env, args)
    if isinstance(xs, XLErr):
        return xs
    return NUM if not xs else float(statistics.median(xs))


def _kth(largest):
    def impl(env, args):
        if len(args) != 2:
            raise Unsupported("argument count")
        xs = _nums(env, [args[0]])
        if isinstance(xs, XLErr):
            return xs
        k = to_number(env.scalar(args[1]))
        if isinstance(k, XLErr):
            return k
        k = math.ceil(k)
        if k < 1 or k > len(xs):
            return NUM
        return sorted(xs, reverse=largest)[k - 1]
    return impl


def _percentile(exclusive: bool, quartile: bool = False):
    """PERCENTILE / PERCENTILE.INC / PERCENTILE.EXC and QUARTILE(.INC/.EXC): linear interpolation between ranks."""
    def impl(env, args):
        if len(args) != 2:
            raise Unsupported("argument count")
        xs = _nums(env, [args[0]])
        if isinstance(xs, XLErr):
            return xs
        k = to_number(env.scalar(args[1]))
        if isinstance(k, XLErr):
            return k
        if quartile:
            q = math.floor(k)
            if q < (1 if exclusive else 0) or q > (3 if exclusive else 4):
                return NUM
            k = q / 4.0
        n = len(xs)
        if not xs or k < 0 or k > 1:
            return NUM
        xs = sorted(xs)
        if exclusive:
            pos = k * (n + 1)
            if pos < 1 or pos > n:
                return NUM
            pos -= 1
        else:
            pos = k * (n - 1)
        lo = int(math.floor(pos))
        frac = pos - lo
        if lo + 1 >= n or frac == 0:
            return float(xs[min(lo, n - 1)])
        return xs[lo] + frac * (xs[lo + 1] - xs[lo])
    return impl


def _stdev(sample, var=False):
    def impl(env, args):
        xs = _nums(env, args)
        if isinstance(xs, XLErr):
            return xs
        if len(xs) < (2 if sample else 1):
            return DIV0
        v = statistics.variance(xs) if sample else statistics.pvariance(xs)
        return float(v) if var else math.sqrt(v)
    return impl


def _pairs(env, args):
    """The (x, y) pairs of two equally sized arrays where both are numbers (Excel's CORREL/SLOPE family: text,
    logical values and blanks in either array drop the pair; an error in either array is returned)."""
    if len(args) != 2:
        raise Unsupported("argument count")
    a, b = ([x for row in env.values2d(n) for x in row] for n in args)
    if len(a) != len(b):
        return NA
    out = []
    for x, y in zip(a, b):
        if isinstance(x, XLErr):
            return x
        if isinstance(y, XLErr):
            return y
        if is_num(x) and is_num(y) and not isinstance(x, bool) and not isinstance(y, bool):
            out.append((float(x), float(y)))
    return out


def _paired(kind):
    def impl(env, args):
        ps = _pairs(env, args)
        if isinstance(ps, XLErr):
            return ps
        n = len(ps)
        if n < (2 if kind in ("CORREL", "SLOPE", "INTERCEPT", "RSQ", "COVARIANCE.S") else 1):
            return DIV0
        mx = math.fsum(x for x, _ in ps) / n
        my = math.fsum(y for _, y in ps) / n
        sxy = math.fsum((x - mx) * (y - my) for x, y in ps)
        if kind in ("COVAR", "COVARIANCE.P"):
            return sxy / n
        if kind == "COVARIANCE.S":
            return sxy / (n - 1)
        sxx = math.fsum((x - mx) ** 2 for x, _ in ps)
        if sxx == 0:
            return DIV0
        if kind == "SLOPE":
            return sxy / sxx
        if kind == "INTERCEPT":
            return my - sxy / sxx * mx
        syy = math.fsum((y - my) ** 2 for _, y in ps)
        if syy == 0:
            return DIV0
        r = sxy / math.sqrt(sxx * syy)
        return r * r if kind == "RSQ" else r
    return impl


# logical -------------------------------------------------------------------------------------------------------
def _if(env, nodes):
    if not 1 <= len(nodes) <= 3:
        raise Unsupported("argument count")
    c = env.scalar(env.ev(nodes[0]))
    b = to_bool(c)
    if isinstance(b, XLErr):
        return b
    if b:
        return env.ev(nodes[1]) if len(nodes) > 1 and nodes[1].kind != "missing" else (0.0 if len(nodes) > 1 else True)
    if len(nodes) < 3:
        return False
    return env.ev(nodes[2]) if nodes[2].kind != "missing" else 0.0


def _iferror(only_na):
    def impl(env, nodes):
        if len(nodes) != 2:
            raise Unsupported("argument count")
        v = env.ev(nodes[0])
        sv = env.scalar(v) if isinstance(v, (Rng, Arr)) and not env.array else v
        if isinstance(sv, XLErr) and (not only_na or sv == NA):
            return env.ev(nodes[1]) if nodes[1].kind != "missing" else 0.0
        return v
    return impl


def _ifs(env, nodes):
    if len(nodes) % 2:
        raise Unsupported("argument count")
    for i in range(0, len(nodes), 2):
        b = to_bool(env.scalar(env.ev(nodes[i])))
        if isinstance(b, XLErr):
            return b
        if b:
            return env.ev(nodes[i + 1])
    return NA


def _switch(env, nodes):
    if len(nodes) < 3:
        raise Unsupported("argument count")
    v = env.scalar(env.ev(nodes[0]))
    if isinstance(v, XLErr):
        return v
    pairs = nodes[1:]
    default = pairs.pop() if len(pairs) % 2 else None
    for i in range(0, len(pairs), 2):
        c = compare(v, env.scalar(env.ev(pairs[i])))
        if c == 0:
            return env.ev(pairs[i + 1])
    return env.ev(default) if default is not None else NA


def _choose(env, nodes):
    if len(nodes) < 2:
        raise Unsupported("argument count")
    i = to_number(env.scalar(env.ev(nodes[0])))
    if isinstance(i, XLErr):
        return i
    i = int(i)
    if i < 1 or i >= len(nodes):
        return VALUE
    return env.ev(nodes[i])


def _logic(kind):
    def impl(env, args):
        vals = []
        for a in args:
            for v, from_ref in env.flat(a):
                if isinstance(v, XLErr):
                    return v
                if from_ref:
                    if isinstance(v, bool) or is_num(v):
                        vals.append(bool(v))
                else:
                    if v is BLANK:
                        continue
                    b = to_bool(v)
                    if isinstance(b, XLErr):
                        return b
                    vals.append(b)
        if not vals:
            return VALUE
        if kind == "AND":
            return all(vals)
        if kind == "OR":
            return any(vals)
        return sum(vals) % 2 == 1
    return impl


def _not(env, args):
    b = to_bool(_scalars(env, args, 1, 1)[0])
    return b if isinstance(b, XLErr) else not b


def _let(env, nodes):
    if len(nodes) < 3 or len(nodes) % 2 == 0:
        raise Unsupported("argument count")
    scope: dict[str, Any] = {}
    env.names.append(scope)
    try:
        for i in range(0, len(nodes) - 1, 2):
            if nodes[i].kind != "name":
                raise Unsupported("LET name")
            scope[nodes[i].value.upper()] = env.ev(nodes[i + 1])
        return env.ev(nodes[-1])
    finally:
        env.names.pop()


# information ---------------------------------------------------------------------------------------------------
def _is(pred):
    def impl(env, args):
        if len(args) != 1:
            raise Unsupported("argument count")
        return pred(env.scalar(args[0]))
    return impl


def _isref(env, nodes):
    if len(nodes) != 1:
        raise Unsupported("argument count")
    return isinstance(env.ev(nodes[0]), Rng)


def _iseven(odd):
    def impl(env, args):
        x = to_number(_scalars(env, args, 1, 1)[0])
        if isinstance(x, XLErr):
            return x
        return (int(math.floor(abs(x))) % 2 == 1) == odd
    return impl


def _n(env, args):
    v = env.scalar(args[0])
    if isinstance(v, XLErr):
        return v
    return float(v) if is_num(v) else (1.0 if v is True else 0.0)


def _t(env, args):
    a = args[0]
    # T takes a reference: a multi-cell range yields its first cell, not an implicit intersection.
    v = env.E.cell(a.sheet, a.r1, a.c1) if isinstance(a, Rng) else env.scalar(a)
    return v if isinstance(v, (str, XLErr)) else ""


# text ----------------------------------------------------------------------------------------------------------
def _texts(env, args, n_min, n_max=None):
    out = []
    for v in _scalars(env, args, n_min, n_max):
        t = to_text(v)
        if isinstance(t, XLErr):
            return t
        out.append(t)
    return out


def _len(env, args):
    t = _texts(env, args, 1, 1)
    return t if isinstance(t, XLErr) else float(len(t[0]))


def _leftright(right):
    def impl(env, args):
        t = _texts(env, args[:1], 1, 1)
        if isinstance(t, XLErr):
            return t
        n = 1.0
        if len(args) > 1:
            n = to_number(env.scalar(args[1]))
            if isinstance(n, XLErr):
                return n
        if n < 0:
            return VALUE
        n = int(n)
        s = t[0]
        return (s[-n:] if n else "") if right else s[:n]
    return impl


def _mid(env, args):
    t = _texts(env, args[:1], 1, 1)
    if isinstance(t, XLErr):
        return t
    xs = _num_args(env, args[1:], 2, 2)
    if isinstance(xs, XLErr):
        return xs
    start, n = int(xs[0]), int(xs[1])
    if start < 1 or n < 0:
        return VALUE
    return t[0][start - 1:start - 1 + n]


def _case(fn):
    def impl(env, args):
        t = _texts(env, args, 1, 1)
        return t if isinstance(t, XLErr) else fn(t[0])
    return impl


def _proper(s: str) -> str:
    return re.sub(r"[A-Za-z]+", lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), s)


def _trim(env, args):
    t = _texts(env, args, 1, 1)
    return t if isinstance(t, XLErr) else " ".join(x for x in t[0].split(" ") if x)


def _concatenate(env, args):
    t = _texts(env, args, 1)
    return t if isinstance(t, XLErr) else "".join(t)


def _concat(env, args):
    out = []
    for a in args:
        for v, _ in env.flat(a):
            t = to_text(v)
            if isinstance(t, XLErr):
                return t
            out.append(t)
    return "".join(out)


def _textjoin(env, args):
    if len(args) < 3:
        raise Unsupported("argument count")
    d = to_text(env.scalar(args[0]))
    ign = to_bool(env.scalar(args[1]))
    for x in (d, ign):
        if isinstance(x, XLErr):
            return x
    parts = []
    for a in args[2:]:
        for v, _ in env.flat(a):
            t = to_text(v)
            if isinstance(t, XLErr):
                return t
            if ign and t == "":
                continue
            parts.append(t)
    return d.join(parts)


def _substitute(env, args):
    t = _texts(env, args, 3, 4)
    if isinstance(t, XLErr):
        return t
    s, old, new = t[0], t[1], t[2]
    if old == "":
        return s
    if len(t) == 4:
        k = to_number(t[3])
        if isinstance(k, XLErr):
            return k
        k = int(k)
        if k < 1:
            return VALUE
        idx = -1
        for _ in range(k):
            idx = s.find(old, idx + 1)
            if idx < 0:
                return s
        return s[:idx] + new + s[idx + len(old):]
    return s.replace(old, new)


def _replace(env, args):
    t = _texts(env, [args[0], args[3]] if len(args) == 4 else args, 2)
    xs = _num_args(env, args[1:3], 2, 2)
    if isinstance(t, XLErr):
        return t
    if isinstance(xs, XLErr):
        return xs
    s, new = t[0], t[1]
    start, n = int(xs[0]), int(xs[1])
    if start < 1 or n < 0:
        return VALUE
    return s[:start - 1] + new + s[start - 1 + n:]


def _find(case_sensitive):
    def impl(env, args):
        t = _texts(env, args[:2], 2, 2)
        if isinstance(t, XLErr):
            return t
        start = 1
        if len(args) > 2:
            start = to_number(env.scalar(args[2]))
            if isinstance(start, XLErr):
                return start
            start = int(start)
        needle, hay = t
        if start < 1 or start > len(hay) + 1:
            return VALUE
        if case_sensitive:
            i = hay.find(needle, start - 1)
        else:
            if _has_wild(needle):
                rx = re.compile(_wild(needle).pattern[1:-1], re.I | re.S)
                m = rx.search(hay, start - 1)
                i = m.start() if m else -1
            else:
                i = hay.lower().find(needle.lower(), start - 1)
        return VALUE if i < 0 else float(i + 1)
    return impl


def _exact(env, args):
    t = _texts(env, args, 2, 2)
    return t if isinstance(t, XLErr) else t[0] == t[1]


def _rept(env, args):
    t = _texts(env, args[:1], 1, 1)
    n = to_number(env.scalar(args[1]))
    if isinstance(t, XLErr):
        return t
    if isinstance(n, XLErr):
        return n
    return VALUE if n < 0 else t[0] * int(n)


def _value(env, args):
    v = _scalars(env, args, 1, 1)[0]
    if isinstance(v, XLErr) or is_num(v):
        return v
    if isinstance(v, bool):
        return VALUE
    return text_to_number(v if v is not BLANK else "0")


_FMT = re.compile(r"^(#,##)?0(\.0+)?(%?)$")


def _text(env, args):
    v, fmt = _scalars(env, args, 2, 2)
    if isinstance(v, XLErr):
        return v
    f = to_text(fmt)
    if isinstance(f, XLErr):
        return f
    m = _FMT.match(f)
    x = to_number(v) if not isinstance(v, str) or _NUM_TEXT.match(v) else None
    if m is None or x is None or isinstance(x, XLErr):
        raise Unsupported(f"TEXT format {f!r}")
    dec = len(m.group(2)) - 1 if m.group(2) else 0
    if m.group(3):
        x *= 100
    r = _excel_round(x, dec, ROUND_HALF_UP)
    s = f"{r:,.{dec}f}" if m.group(1) else f"{r:.{dec}f}"
    if s.startswith("-") and float(r) == 0:
        s = s[1:]
    return s + ("%" if m.group(3) else "")


# dates -----------------------------------------------------------------------------------------------------------
def _date(env, args):
    xs = _num_args(env, args, 3, 3)
    if isinstance(xs, XLErr):
        return xs
    y, mth, d = (int(math.floor(x)) for x in xs)
    if 0 <= y < 1900:
        y += 1900
    if y < 0 or y > 9999:
        return NUM
    y += (mth - 1) // 12
    mth = (mth - 1) % 12 + 1
    try:
        base = dt.date(y, mth, 1)
    except ValueError:
        return NUM
    return date_to_serial(base, env.E.m.date1904) + (d - 1)


def _datepart(part):
    def impl(env, args):
        xs = _num_args(env, args, 1, 1)
        if isinstance(xs, XLErr):
            return xs
        if xs[0] < 0 or xs[0] >= 2958466:
            return NUM
        n, d1904 = int(math.floor(xs[0])), env.E.m.date1904
        if not d1904 and n in (0, 60):
            # Excel's 1900 system shows serial 0 as 1900-01-00 and serial 60 as the non-existent 1900-02-29.
            return float({"year": 1900, "month": 1 if n == 0 else 2, "day": 0 if n == 0 else 29}[part])
        d = serial_to_date(n, d1904)
        return float(getattr(d, part))
    return impl


def _add_months(d: dt.date, months: int) -> dt.date:
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    last = calendar.monthrange(y, m + 1)[1]
    return dt.date(y, m + 1, min(d.day, last))


def _edate(end):
    def impl(env, args):
        xs = _num_args(env, args, 2, 2)
        if isinstance(xs, XLErr):
            return xs
        d = serial_to_date(xs[0], env.E.m.date1904)
        nd = _add_months(d, int(xs[1]))
        if end:
            nd = nd.replace(day=calendar.monthrange(nd.year, nd.month)[1])
        return date_to_serial(nd, env.E.m.date1904)
    return impl


def _weekday(env, args):
    xs = _num_args(env, args, 1, 2)
    if isinstance(xs, XLErr):
        return xs
    kind = int(xs[1]) if len(xs) > 1 else 1
    d = serial_to_date(xs[0], env.E.m.date1904)
    wd = d.isoweekday()          # Monday=1..Sunday=7
    if kind == 1:
        return float(wd % 7 + 1)
    if kind == 2:
        return float(wd)
    if kind == 3:
        return float(wd - 1)
    raise Unsupported("WEEKDAY return type")


def _days(env, args):
    xs = _num_args(env, args, 2, 2)
    return xs if isinstance(xs, XLErr) else float(math.floor(xs[0]) - math.floor(xs[1]))


def _last_of_feb(d: dt.date) -> bool:
    return d.month == 2 and d.day == calendar.monthrange(d.year, 2)[1]


def _yearfrac_days(a: dt.date, b: dt.date, basis: int, sa: float, sb: float) -> float:
    """YEARFRAC for a <= b, following Excel's day-count conventions (incl. its actual/actual averaging)."""
    if basis == 0:                      # US (NASD) 30/360, as Excel applies it
        d1, d2 = a.day, b.day
        if d1 == 31 and d2 == 31:
            d1 = d2 = 30
        elif d1 == 31:
            d1 = 30
        elif d1 == 30 and d2 == 31:
            d2 = 30
        elif _last_of_feb(a) and _last_of_feb(b):
            d1 = d2 = 30
        elif _last_of_feb(a):
            d1 = 30
        return ((b.year - a.year) * 360 + (b.month - a.month) * 30 + (d2 - d1)) / 360.0
    if basis == 4:                      # European 30/360
        d1, d2 = min(a.day, 30), min(b.day, 30)
        return ((b.year - a.year) * 360 + (b.month - a.month) * 30 + (d2 - d1)) / 360.0
    days = sb - sa
    if basis == 2:
        return days / 360.0
    if basis == 3:
        return days / 365.0
    # basis 1: actual/actual
    if days == 0:
        return 0.0
    within = a.year == b.year or (b.year == a.year + 1 and (a.month, a.day) >= (b.month, b.day))
    if within:
        if a.year == b.year and calendar.isleap(a.year):
            length = 366.0
        elif any(calendar.isleap(y) and a <= dt.date(y, 2, 29) <= b for y in (a.year, b.year)):
            length = 366.0
        else:
            length = 365.0
        return days / length
    years = range(a.year, b.year + 1)
    avg = sum(366 if calendar.isleap(y) else 365 for y in years) / len(years)
    return days / avg


def _yearfrac(env, args):
    xs = _num_args(env, args, 2, 3)
    if isinstance(xs, XLErr):
        return xs
    sa, sb = math.floor(xs[0]), math.floor(xs[1])
    basis = int(math.floor(xs[2])) if len(xs) > 2 else 0
    if basis not in (0, 1, 2, 3, 4) or sa < 0 or sb < 0:
        return NUM
    if sa > sb:
        sa, sb = sb, sa
    d1904 = env.E.m.date1904
    return _yearfrac_days(serial_to_date(sa, d1904), serial_to_date(sb, d1904), basis, sa, sb)


# finance -----------------------------------------------------------------------------------------------------------
def _pmt(env, args):
    xs = _num_args(env, args, 3, 5)
    if isinstance(xs, XLErr):
        return xs
    rate, nper, pv = xs[:3]
    fv = xs[3] if len(xs) > 3 else 0.0
    typ = 1.0 if len(xs) > 4 and xs[4] else 0.0
    if nper == 0:
        return NUM
    if rate == 0:
        return -(pv + fv) / nper
    f = (1 + rate) ** nper
    return -(rate * (pv * f + fv)) / ((1 + rate * typ) * (f - 1))


def _fv(env, args):
    xs = _num_args(env, args, 3, 5)
    if isinstance(xs, XLErr):
        return xs
    rate, nper, pmt = xs[:3]
    pv = xs[3] if len(xs) > 3 else 0.0
    typ = 1.0 if len(xs) > 4 and xs[4] else 0.0
    if rate == 0:
        return -(pv + pmt * nper)
    f = (1 + rate) ** nper
    return -(pv * f + pmt * (1 + rate * typ) * (f - 1) / rate)


def _pv(env, args):
    xs = _num_args(env, args, 3, 5)
    if isinstance(xs, XLErr):
        return xs
    rate, nper, pmt = xs[:3]
    fv = xs[3] if len(xs) > 3 else 0.0
    typ = 1.0 if len(xs) > 4 and xs[4] else 0.0
    if rate == 0:
        return -(fv + pmt * nper)
    f = (1 + rate) ** nper
    return -(fv + pmt * (1 + rate * typ) * (f - 1) / rate) / f


def _npv(env, args):
    if len(args) < 2:
        raise Unsupported("argument count")
    rate = to_number(env.scalar(args[0]))
    if isinstance(rate, XLErr):
        return rate
    xs = _nums(env, args[1:])
    if isinstance(xs, XLErr):
        return xs
    if rate == -1:
        return DIV0
    return _sum([x / (1 + rate) ** (i + 1) for i, x in enumerate(xs)])


def _irr(env, args):
    """IRR by Newton's method from the guess (default 10 %), as Excel describes it: at most 20 iterations, stopping
    when the step is below 0.00001 %. A series that does not converge within 20 steps is not verified (Excel's exact
    iteration is not documented), rather than reported as #NUM!."""
    if not 1 <= len(args) <= 2:
        raise Unsupported("argument count")
    xs = _nums(env, args[:1])
    if isinstance(xs, XLErr):
        return xs
    guess = 0.1
    if len(args) == 2 and not (isinstance(args[1], Rng) and env.scalar(args[1]) is BLANK):
        g = to_number(env.scalar(args[1]))
        if isinstance(g, XLErr):
            return g
        guess = g
    if not (any(x > 0 for x in xs) and any(x < 0 for x in xs)):
        return NUM
    r = guess
    for _ in range(20):
        if r <= -1:
            raise Unsupported("IRR iteration left the domain (rate <= -100 %)")
        f = d = 0.0
        for i, x in enumerate(xs):
            f += x / (1 + r) ** i
            d -= i * x / (1 + r) ** (i + 1)
        if d == 0:
            raise Unsupported("IRR derivative is zero")
        step = f / d
        r -= step
        if abs(step) < 1e-7 * max(1.0, abs(r)):
            # one more Newton step: the stored value is the converged root to double precision
            f = sum(x / (1 + r) ** i for i, x in enumerate(xs))
            d = -sum(i * x / (1 + r) ** (i + 1) for i, x in enumerate(xs))
            return r - f / d if d else r
    raise Unsupported("IRR did not converge in 20 iterations")


def _filter(env, args):
    """FILTER(array, include, [if_empty]): the rows (or columns) of array where include is true."""
    if not 2 <= len(args) <= 3:
        raise Unsupported("argument count")
    data = env.values2d(args[0])
    inc = env.values2d(args[1])
    rows, cols = len(data), (len(data[0]) if data else 0)
    ir, ic = len(inc), (len(inc[0]) if inc else 0)
    if ic == 1 and ir == rows:
        flags, by_row = [r[0] for r in inc], True
    elif ir == 1 and ic == cols:
        flags, by_row = list(inc[0]), False
    else:
        return VALUE
    keep = []
    for f in flags:
        if isinstance(f, XLErr):
            return f
        if isinstance(f, str):
            return VALUE
        keep.append(bool(f) if f is not BLANK else False)
    if by_row:
        out = [row for row, k in zip(data, keep) if k]
    else:
        out = [[v for v, k in zip(row, keep) if k] for row in data]
        out = out if out and out[0] else []
    if not out:
        if len(args) == 3:
            return args[2] if not isinstance(args[2], Rng) else env.scalar(args[2])
        return XLErr("#CALC!")
    return Arr([[0.0 if v is BLANK else v for v in row] for row in out])


# lookup and reference ---------------------------------------------------------------------------------------------
def _row_col(which, many=False):
    def impl(env, nodes):
        if not nodes or nodes[0].kind == "missing":
            if many:
                raise Unsupported("argument count")
            return float(env.row if which == "row" else env.col)
        v = env.ev(nodes[0])
        if isinstance(v, XLErr):
            return v
        if many:
            if isinstance(v, Rng):
                return float(v.shape[0] if which == "row" else v.shape[1])
            if isinstance(v, Arr):
                return float(v.shape[0] if which == "row" else v.shape[1])
            return 1.0
        if not isinstance(v, Rng):
            return VALUE
        if (v.r1 != v.r2 if which == "row" else v.c1 != v.c2):
            raise Unsupported(f"{which.upper()}() of a multi-cell range returns an array")
        return float(v.r1 if which == "row" else v.c1)
    return impl


def _index(env, args):
    if not 2 <= len(args) <= 3:
        raise Unsupported("INDEX argument form")
    src = args[0]
    r = to_number(env.scalar(args[1])) if args[1] is not BLANK else 0.0
    c = to_number(env.scalar(args[2])) if len(args) > 2 and args[2] is not BLANK else None
    for x in (r, c):
        if isinstance(x, XLErr):
            return x
    if isinstance(src, XLErr):
        return src
    rows, cols = src.shape if isinstance(src, (Rng, Arr)) else (1, 1)
    r = int(r)
    if c is None:
        if rows == 1 and cols > 1:
            r, c = 1, r
        else:
            c = 1 if cols == 1 else None
            if c is None:
                return REF if r != 0 else VALUE
    c = int(c)
    if r < 0 or c < 0 or r > rows or c > cols:
        return REF
    if r == 0 or c == 0:
        if not isinstance(src, Rng):
            raise Unsupported("INDEX row/column 0 on an array")
        if r == 0 and c == 0:
            return src
        if r == 0:
            return Rng(src.sheet, src.r1, src.c1 + c - 1, src.r2, src.c1 + c - 1)
        return Rng(src.sheet, src.r1 + r - 1, src.c1, src.r1 + r - 1, src.c2)
    if isinstance(src, Rng):
        return Rng(src.sheet, src.r1 + r - 1, src.c1 + c - 1, src.r1 + r - 1, src.c1 + c - 1)
    if isinstance(src, Arr):
        return src.rows[r - 1][c - 1]
    return src


def _vector(env, v) -> list[Any] | XLErr:
    if isinstance(v, XLErr):
        return v
    if isinstance(v, Rng):      # blanks past the used area never match, so lookups may drop them
        if v.c1 == v.c2:
            return [row[0] for row in env.values2d(v, clip_rows=True)]
        if v.r1 == v.r2:
            return list(env.values2d(v, clip_cols=True)[0])
        return NA
    m = env.values2d(v)
    if len(m) == 1:
        return list(m[0])
    if all(len(row) == 1 for row in m):
        return [row[0] for row in m]
    return NA


def _is_sorted(vals, desc=False) -> bool:
    keyed = [v for v in vals if v is not BLANK]
    for a, b in zip(keyed, keyed[1:]):
        c = compare(a, b)
        if isinstance(c, XLErr) or (c > 0 if not desc else c < 0):
            return False
    return True


def _match_pos(look, vals, mode) -> int | XLErr:
    if isinstance(look, XLErr):
        return look
    if mode == 0:
        if isinstance(look, str) and _has_wild(look):
            rx = _wild(look)
            for i, v in enumerate(vals):
                if isinstance(v, str) and rx.match(v):
                    return i
            return NA
        for i, v in enumerate(vals):
            if v is not BLANK and _type_rank(v) == _type_rank(look) and compare(v, look) == 0:
                return i
        return NA
    if not _is_sorted(vals, desc=mode < 0):
        raise Unsupported("approximate match over unsorted data (Excel's binary search result is not modelled)")
    best = None
    for i, v in enumerate(vals):
        if v is BLANK or _type_rank(v) != _type_rank(look):
            continue
        c = compare(v, look)
        if (mode > 0 and c <= 0) or (mode < 0 and c >= 0):
            best = i
        else:
            break
    return NA if best is None else best


def _match(env, args):
    if not 2 <= len(args) <= 3:
        raise Unsupported("argument count")
    look = env.scalar(args[0])
    vals = _vector(env, args[1])
    if isinstance(vals, XLErr):
        return vals
    mode = 1.0
    if len(args) > 2:
        mode = to_number(env.scalar(args[2]))
        if isinstance(mode, XLErr):
            return mode
    mode = 0 if mode == 0 else (1 if mode > 0 else -1)
    p = _match_pos(look, vals, mode)
    return p if isinstance(p, XLErr) else float(p + 1)


def _vhlookup(horizontal):
    def impl(env, args):
        if not 3 <= len(args) <= 4:
            raise Unsupported("argument count")
        look = env.scalar(args[0])
        table = args[1]
        if isinstance(table, XLErr):
            return table
        m = env.values2d(table, clip_rows=not horizontal, clip_cols=horizontal)
        idx = to_number(env.scalar(args[2]))
        if isinstance(idx, XLErr):
            return idx
        approx = True
        if len(args) > 3:
            a = to_bool(env.scalar(args[3])) if args[3] is not BLANK else False
            if isinstance(a, XLErr):
                return a
            approx = a
        idx = int(idx)
        if horizontal:
            m = [list(col) for col in zip(*m)]
        width = len(m[0]) if m else 0
        if idx < 1:
            return VALUE
        if idx > width:
            return REF
        keys = [row[0] for row in m]
        p = _match_pos(look, keys, 1 if approx else 0)
        return p if isinstance(p, XLErr) else m[p][idx - 1]
    return impl


def _xlookup(env, args):
    if not 3 <= len(args) <= 6:
        raise Unsupported("argument count")
    look = env.scalar(args[0])
    keys = _vector(env, args[1])
    if isinstance(keys, XLErr):
        return keys
    ret = args[2]
    not_found = args[3] if len(args) > 3 and args[3] is not BLANK else NA
    mode = int(to_number(env.scalar(args[4]))) if len(args) > 4 and args[4] is not BLANK else 0
    search = int(to_number(env.scalar(args[5]))) if len(args) > 5 and args[5] is not BLANK else 1
    if search not in (1, -1) or mode not in (0, -1, 1, 2):
        raise Unsupported("XLOOKUP binary search / match mode")
    order = list(range(len(keys))) if search == 1 else list(range(len(keys) - 1, -1, -1))
    hit = None
    if isinstance(look, XLErr):
        return look
    if mode in (0, 2):
        rx = _wild(look) if mode == 2 and isinstance(look, str) else None
        for i in order:
            v = keys[i]
            if rx is not None:
                if isinstance(v, str) and rx.match(v):
                    hit = i
                    break
            elif v is not BLANK and _type_rank(v) == _type_rank(look) and compare(v, look) == 0:
                hit = i
                break
    else:
        best = None
        for i in order:
            v = keys[i]
            if v is BLANK or _type_rank(v) != _type_rank(look):
                continue
            c = compare(v, look)
            if c == 0:
                best = i
                break
            if (mode == -1 and c < 0 and (best is None or compare(v, keys[best]) > 0)) or \
                    (mode == 1 and c > 0 and (best is None or compare(v, keys[best]) < 0)):
                best = i
        hit = best
    if hit is None:
        return not_found
    if isinstance(ret, Rng):
        rows, cols = ret.shape
        if rows == len(keys) and cols == 1 or (rows == len(keys) and len(keys) > 1):
            return Rng(ret.sheet, ret.r1 + hit, ret.c1, ret.r1 + hit, ret.c2) if cols == 1 else \
                (_raise_unsupported("XLOOKUP returning a row of several cells"))
        if cols == len(keys) and rows == 1:
            return Rng(ret.sheet, ret.r1, ret.c1 + hit, ret.r1, ret.c1 + hit)
        return VALUE
    vals = _vector(env, ret)
    if isinstance(vals, XLErr) or len(vals) != len(keys):
        return VALUE
    return vals[hit]


def _raise_unsupported(why):
    raise Unsupported(why)


def _ifs_family(kind):
    def impl(env, args):
        if kind in ("SUMIF", "AVERAGEIF"):
            if not 2 <= len(args) <= 3:
                raise Unsupported("argument count")
            pairs = [(args[0], args[1])]
            target = args[2] if len(args) == 3 else args[0]
        elif kind == "COUNTIF":
            pairs, target = [(args[0], args[1])], None
        elif kind == "COUNTIFS":
            pairs, target = [(args[i], args[i + 1]) for i in range(0, len(args), 2)], None
        else:
            target = args[0]
            pairs = [(args[i], args[i + 1]) for i in range(1, len(args), 2)]
        shape = None
        ranges = []
        for rg, crit in pairs:
            if not isinstance(rg, Rng):
                raise Unsupported(f"{kind} criteria range is not a reference")
            if shape is None:
                shape = rg.shape
            elif rg.shape != shape:
                return VALUE
            ranges.append((rg, criterion(env.scalar(crit))))
        if target is not None:
            if not isinstance(target, Rng):
                raise Unsupported(f"{kind} sum range is not a reference")
            if kind in ("SUMIF", "AVERAGEIF"):
                target = Rng(target.sheet, target.r1, target.c1, target.r1 + shape[0] - 1, target.c1 + shape[1] - 1)
            elif target.shape != shape:
                return VALUE
        # Only the part of the ranges inside some sheet's used area is read; beyond it every range is blank, so
        # those cells either all match (counted, contributing nothing to sums) or none does.
        used_r, used_c = 0, 0
        for rg in [r for r, _ in ranges] + ([target] if target is not None else []):
            maxr, maxc = env.E.bounds[rg.sheet]
            used_r = max(used_r, min(rg.r2, maxr) - rg.r1 + 1)
            used_c = max(used_c, min(rg.c2, maxc) - rg.c1 + 1)
        used_r, used_c = max(0, min(used_r, shape[0])), max(0, min(used_c, shape[1]))
        if used_r * used_c > MAX_RANGE_CELLS:
            raise Unsupported("range too large to evaluate")

        def part(rg):
            return env.E.range_values(Rng(rg.sheet, rg.r1, rg.c1, rg.r1 + used_r - 1, rg.c1 + used_c - 1)) \
                if used_r and used_c else []
        mats = [(part(rg), pred) for rg, pred in ranges]
        tm = part(target) if target is not None else None
        hits = []
        for i in range(used_r):
            for j in range(used_c):
                if all(pred(m[i][j]) for m, pred in mats):
                    hits.append((i, j))
        tail = shape[0] * shape[1] - used_r * used_c
        if kind in ("COUNTIF", "COUNTIFS") and tail and all(pred(BLANK) for _, pred in mats):
            return float(len(hits) + tail)
        if kind in ("COUNTIF", "COUNTIFS"):
            return float(len(hits))
        vals = []
        for i, j in hits:
            v = tm[i][j]
            if isinstance(v, XLErr):
                return v
            if is_num(v):
                vals.append(v)
        if kind in ("SUMIF", "SUMIFS"):
            return _sum(vals)
        if kind in ("AVERAGEIF", "AVERAGEIFS"):
            return DIV0 if not vals else _sum(vals) / len(vals)
        if kind == "MAXIFS":
            return max(vals) if vals else 0.0
        if kind == "MINIFS":
            return min(vals) if vals else 0.0
        raise Unsupported(kind)
    return impl


def _offset(env, nodes):
    if not 3 <= len(nodes) <= 5:
        raise Unsupported("argument count")
    base = env.ev(nodes[0])
    if isinstance(base, XLErr):
        return base
    if not isinstance(base, Rng):
        return VALUE
    nums = []
    for i in range(1, 5):
        if i < len(nodes) and nodes[i].kind != "missing":
            x = to_number(env.scalar(env.ev(nodes[i])))
            if isinstance(x, XLErr):
                return x
            nums.append(int(x))
        else:
            nums.append(None)
    dr, dc, h, w = nums
    h = h if h is not None else base.shape[0]
    w = w if w is not None else base.shape[1]
    r1, c1 = base.r1 + (dr or 0), base.c1 + (dc or 0)
    if h < 1 or w < 1 or r1 < 1 or c1 < 1 or r1 + h - 1 > F.MAX_ROW or c1 + w - 1 > F.MAX_COL:
        return REF
    return Rng(base.sheet, r1, c1, r1 + h - 1, c1 + w - 1)


def _indirect(env, nodes):
    if not 1 <= len(nodes) <= 2:
        raise Unsupported("argument count")
    if len(nodes) == 2:
        a1 = to_bool(env.scalar(env.ev(nodes[1])))
        if a1 is not True:
            raise Unsupported("INDIRECT with R1C1 text")
    t = to_text(env.scalar(env.ev(nodes[0])))
    if isinstance(t, XLErr):
        return t
    try:
        toks = [x for x in F.tokenize(t) if x.kind != "ws"]
    except F.FormulaSyntaxError:
        return REF
    if len(toks) == 1 and toks[0].kind == "ref" and toks[0].ref.area is not None:
        sub = _Env(env.E, env.sheet, env.row, env.col, 0, 0, env.array)
        return sub.ref(toks[0].ref)
    if len(toks) == 1 and toks[0].kind == "name":
        raise Unsupported("INDIRECT of a defined name")
    return REF


def _na(env, args):
    return NA


def _abs(x):
    return abs(x)


def _exp(x):
    return math.exp(x)


FUNCS: dict[str, Callable] = {
    "SUM": _agg(_sum), "AVERAGE": _average, "MIN": _minmax(min), "MAX": _minmax(max), "COUNT": _count,
    "COUNTA": _counta, "COUNTBLANK": _countblank, "PRODUCT": _product, "SUMPRODUCT": _sumproduct, "SUMSQ": _sumsq,
    "CORREL": _paired("CORREL"), "PEARSON": _paired("CORREL"), "COVAR": _paired("COVAR"),
    "COVARIANCE.P": _paired("COVARIANCE.P"), "COVARIANCE.S": _paired("COVARIANCE.S"), "SLOPE": _paired("SLOPE"),
    "INTERCEPT": _paired("INTERCEPT"), "RSQ": _paired("RSQ"),
    "MEDIAN": _median, "LARGE": _kth(True), "SMALL": _kth(False), "STDEV": _stdev(True), "STDEV.S": _stdev(True),
    "STDEV.P": _stdev(False), "STDEVP": _stdev(False), "VAR": _stdev(True, True), "VAR.S": _stdev(True, True),
    "VAR.P": _stdev(False, True), "VARP": _stdev(False, True),
    "ABS": _f1(_abs), "SQRT": _f1(_sqrt), "LN": _f1(_ln), "EXP": _f1(_exp), "LOG": _log, "LOG10": _f1(
        lambda x: _log10(x)), "SIGN": _f1(_sign), "INT": _int, "TRUNC": _trunc, "MOD": _mod, "POWER": _power,
    "PI": lambda env, args: math.pi,
    "ROUND": _round_fn(ROUND_HALF_UP), "ROUNDUP": _round_fn(ROUND_UP), "ROUNDDOWN": _round_fn(ROUND_DOWN),
    "AND": _logic("AND"), "OR": _logic("OR"), "XOR": _logic("XOR"), "NOT": _not,
    "TRUE": lambda env, args: True, "FALSE": lambda env, args: False,
    "ISBLANK": _is(lambda v: v is BLANK), "ISNUMBER": _is(is_num), "ISTEXT": _is(lambda v: isinstance(v, str)),
    "ISNONTEXT": _is(lambda v: not isinstance(v, str)), "ISLOGICAL": _is(lambda v: isinstance(v, bool)),
    "ISERROR": _is(lambda v: isinstance(v, XLErr)), "ISNA": _is(lambda v: v == NA),
    "ISERR": _is(lambda v: isinstance(v, XLErr) and v != NA), "ISEVEN": _iseven(False), "ISODD": _iseven(True),
    "N": _n, "T": _t, "NA": _na,
    "LEN": _len, "LEFT": _leftright(False), "RIGHT": _leftright(True), "MID": _mid, "UPPER": _case(str.upper),
    "LOWER": _case(str.lower), "PROPER": _case(_proper), "TRIM": _trim, "CONCATENATE": _concatenate,
    "CONCAT": _concat, "TEXTJOIN": _textjoin, "SUBSTITUTE": _substitute, "REPLACE": _replace,
    "FIND": _find(True), "SEARCH": _find(False), "EXACT": _exact, "REPT": _rept, "VALUE": _value, "TEXT": _text,
    "DATE": _date, "YEAR": _datepart("year"), "MONTH": _datepart("month"), "DAY": _datepart("day"),
    "EDATE": _edate(False), "EOMONTH": _edate(True), "WEEKDAY": _weekday, "DAYS": _days,
    "PMT": _pmt, "FV": _fv, "PV": _pv, "NPV": _npv, "IRR": _irr, "FILTER": _filter,
    "INDEX": _index, "MATCH": _match, "VLOOKUP": _vhlookup(False), "HLOOKUP": _vhlookup(True), "XLOOKUP": _xlookup,
    "SUMIF": _ifs_family("SUMIF"), "SUMIFS": _ifs_family("SUMIFS"), "COUNTIF": _ifs_family("COUNTIF"),
    "COUNTIFS": _ifs_family("COUNTIFS"), "AVERAGEIF": _ifs_family("AVERAGEIF"),
    "AVERAGEIFS": _ifs_family("AVERAGEIFS"), "MAXIFS": _ifs_family("MAXIFS"), "MINIFS": _ifs_family("MINIFS"),
}

LAZY: dict[str, Callable] = {
    "IF": _if, "IFERROR": _iferror(False), "IFNA": _iferror(True), "IFS": _ifs, "SWITCH": _switch,
    "CHOOSE": _choose, "LET": _let, "ISREF": _isref, "ROW": _row_col("row"), "COLUMN": _row_col("col"),
    "ROWS": _row_col("row", True), "COLUMNS": _row_col("col", True), "OFFSET": _offset, "INDIRECT": _indirect,
}


def _log10(x):
    if x <= 0:
        raise ValueError
    return math.log10(x)


# more math / statistics -------------------------------------------------------------------------------------
def _q15(x: float) -> float:
    """A quotient rounded to 15 significant digits, so 0.3/0.1 is 3 (Excel works at 15 digits)."""
    return float(f"{x:.15g}")


def _atan2(env, args):
    xs = _num_args(env, args, 2, 2)
    if isinstance(xs, XLErr):
        return xs
    x, y = xs
    return DIV0 if x == 0 and y == 0 else math.atan2(y, x)


def _fact(x):
    if x < 0:
        raise ValueError
    n = int(math.floor(x))
    if n > 170:
        raise OverflowError
    return float(math.factorial(n))


def _even_odd(odd: bool):
    def fn(x):
        sign = -1.0 if x < 0 else 1.0
        a = math.ceil(_q15(abs(x)))
        if odd:
            return sign * (a if a % 2 == 1 else a + 1)
        return sign * (a if a % 2 == 0 else a + 1)
    return fn


def _ceiling_floor(up: bool):
    def impl(env, args):
        xs = _num_args(env, args, 2, 2)
        if isinstance(xs, XLErr):
            return xs
        x, sig = xs
        if x == 0:
            return 0.0
        if sig == 0:
            return 0.0 if up else DIV0
        if x > 0 and sig < 0:
            return NUM
        q = _q15(x / sig)
        return (math.ceil(q) if up else math.floor(q)) * sig
    return impl


def _combin(env, args):
    xs = _num_args(env, args, 2, 2)
    if isinstance(xs, XLErr):
        return xs
    n, k = int(math.floor(xs[0])), int(math.floor(xs[1]))
    if n < 0 or k < 0 or k > n:
        return NUM
    return float(math.comb(n, k))


def _minmax_a(fn):
    def impl(env, args):
        out = []
        for a in args:
            for v, from_ref in env.flat(a):
                if isinstance(v, XLErr):
                    return v
                if v is BLANK:
                    continue
                if isinstance(v, bool):
                    out.append(1.0 if v else 0.0)
                elif is_num(v):
                    out.append(v)
                elif from_ref:
                    out.append(0.0)          # text in a reference counts as 0 for MINA/MAXA
                else:
                    x = to_number(v)
                    if isinstance(x, XLErr):
                        return x
                    out.append(x)
        return fn(out) if out else 0.0
    return impl


def _sumx(kind):
    def impl(env, args):
        if len(args) != 2:
            raise Unsupported("argument count")
        # Arrays are paired in row-major order and need only the same number of cells, not the same shape;
        # with no numeric pair the result is #DIV/0! (Excel's cached results, EverythingTests!E1336:J1344).
        a = [x for row in env.values2d(args[0]) for x in row]
        b = [x for row in env.values2d(args[1]) for x in row]
        if len(a) != len(b):
            return NA
        t, n = 0.0, 0
        for x, y in zip(a, b):
            if isinstance(x, XLErr):
                return x
            if isinstance(y, XLErr):
                return y
            if not (is_num(x) and is_num(y)):
                continue
            n += 1
            t += {"x2my2": x * x - y * y, "x2py2": x * x + y * y, "xmy2": (x - y) ** 2}[kind]
        return t if n else DIV0
    return impl


def _devsq(env, args):
    xs = _nums(env, args)
    if isinstance(xs, XLErr):
        return xs
    if not xs:
        return NUM
    m = _sum(xs) / len(xs)
    return _sum([(x - m) ** 2 for x in xs])


def _avedev(env, args):
    xs = _nums(env, args)
    if isinstance(xs, XLErr):
        return xs
    if not xs:
        return NUM
    m = _sum(xs) / len(xs)
    return _sum([abs(x - m) for x in xs]) / len(xs)


def _mode(env, args):
    # Multi-cell ranges contribute their numbers only; any other argument (a literal or a single-cell
    # reference) must be a number, otherwise #VALUE! -- including a blank cell (Excel's cached results in
    # FormulaEvalTestData_Copy.xlsx EverythingTests!G936:M936).
    xs = []
    for a in args:
        if (isinstance(a, Rng) and not a.single) or isinstance(a, Arr):
            for v, _ in env.flat(a):
                if isinstance(v, XLErr):
                    return v
                if is_num(v):
                    xs.append(v)
            continue
        v = env.scalar(a)
        if isinstance(v, XLErr):
            return v
        if not is_num(v):
            return VALUE
        xs.append(v)
    counts: dict[float, int] = {}
    for x in xs:
        counts[x] = counts.get(x, 0) + 1
    best, n = None, 1
    for x in xs:                        # ties go to the value that occurs first
        if counts[x] > n:
            best, n = x, counts[x]
    return NA if best is None else best


def _error_type(env, args):
    v = _scalars(env, args, 1, 1)[0]
    codes = {"#NULL!": 1, "#DIV/0!": 2, "#VALUE!": 3, "#REF!": 4, "#NAME?": 5, "#NUM!": 6, "#N/A": 7}
    return float(codes[v.code]) if isinstance(v, XLErr) and v.code in codes else NA


def _trig(fn):
    return _f1(fn)


FUNCS.update({
    "SIN": _trig(math.sin), "COS": _trig(math.cos), "TAN": _trig(math.tan), "ASIN": _trig(math.asin),
    "ACOS": _trig(math.acos), "ATAN": _trig(math.atan), "SINH": _trig(math.sinh), "COSH": _trig(math.cosh),
    "TANH": _trig(math.tanh), "ASINH": _trig(math.asinh), "ACOSH": _trig(math.acosh), "ATANH": _trig(math.atanh),
    "DEGREES": _f1(math.degrees), "RADIANS": _f1(math.radians), "ATAN2": _atan2, "FACT": _f1(_fact),
    "EVEN": _f1(_even_odd(False)), "ODD": _f1(_even_odd(True)), "CEILING": _ceiling_floor(True),
    "FLOOR": _ceiling_floor(False), "COMBIN": _combin, "MAXA": _minmax_a(max), "MINA": _minmax_a(min),
    "SUMX2MY2": _sumx("x2my2"), "SUMX2PY2": _sumx("x2py2"), "SUMXMY2": _sumx("xmy2"), "DEVSQ": _devsq,
    "AVEDEV": _avedev, "MODE": _mode, "MODE.SNGL": _mode, "ERROR.TYPE": _error_type,
    "YEARFRAC": _yearfrac, "PERCENTILE": _percentile(False), "PERCENTILE.INC": _percentile(False),
    "PERCENTILE.EXC": _percentile(True), "QUARTILE": _percentile(False, True),
    "QUARTILE.INC": _percentile(False, True), "QUARTILE.EXC": _percentile(True, True),
})

_SUBTOTAL = {1: "AVERAGE", 2: "COUNT", 3: "COUNTA", 4: "MAX", 5: "MIN", 6: "PRODUCT", 7: "STDEV", 8: "STDEVP",
             9: "SUM", 10: "VAR", 11: "VARP"}


def _subtotal(env, args):
    if len(args) < 2:
        raise Unsupported("argument count")
    code = to_number(env.scalar(args[0]))
    if isinstance(code, XLErr):
        return code
    fn = _SUBTOTAL.get(int(code) % 100 if int(code) > 100 else int(code))
    if fn is None or int(code) not in (*range(1, 12), *range(101, 112)):
        return VALUE
    E_, m = env.E, env.E.m
    cols = []
    for a in args[1:]:
        if not isinstance(a, Rng):
            raise Unsupported("SUBTOTAL of a non-reference argument")
        sc = m.sheets[a.sheet]
        maxr, maxc = E_.bounds[a.sheet]
        r2, c2 = min(a.r2, maxr), min(a.c2, maxc)
        if any(a.r1 <= r <= r2 for r in sc.hidden_rows):
            # Which hidden rows count depends on the function number and on whether a filter or the user hid
            # them; not modelled.
            raise Unsupported("SUBTOTAL over hidden rows")
        vals = []
        for r in range(a.r1, r2 + 1):
            for c in range(a.c1, c2 + 1):
                nid = m.pos_index[a.sheet].get((r, c))
                if nid is not None:
                    p = m.parsed.get(m.cells[nid].text or "")
                    if p is None or not p.ok:
                        raise Unsupported("SUBTOTAL range holds an unparsed formula")
                    if "SUBTOTAL" in p.funcs or "AGGREGATE" in p.funcs:
                        continue        # nested subtotals are ignored, so totals are not double counted
                vals.append(E_.cell(a.sheet, r, c))
        cols.append(Arr([vals]) if vals else Arr([[BLANK]]))
    return FUNCS[fn](env, cols)


FUNCS["SUBTOTAL"] = _subtotal

SUPPORTED = frozenset(FUNCS) | frozenset(LAZY)


# ------------------------------------------------------------------------------------------------ comparison
def cached_value(fc: FM.FCell, sst: list[str] | None):
    """The value Excel stored for a formula cell, or raises Unsupported if it cannot be read."""
    raw, t = fc.cached, fc.cached_type
    if (raw is None or raw == "") and t not in ("str", "inlineStr"):
        return None
    if t in ("n", "", None):
        try:
            return float(raw)
        except ValueError:
            raise Unsupported(f"unreadable cached number {raw!r}") from None
    if t == "str" and raw and raw.strip() in TEXT_ERRORS:
        # Excel stores a formula's error result as t="e"; some other writers store the same result as text. Read it
        # as the error the cell shows. (A formula that really returns the text is still matched: see same_stored.)
        if raw.strip() == "#ERROR!":
            raise Unsupported("stored result '#ERROR!' is not an Excel value (written by another application)")
        return XLErr(raw.strip())
    if t in ("str", "inlineStr"):
        return raw or ""
    if t == "s":
        if sst is None or not raw.isdigit() or int(raw) >= len(sst):
            raise Unsupported("cached shared string cannot be resolved")
        return sst[int(raw)]
    if t == "b":
        return raw.strip() in ("1", "true")
    if t == "e":
        return XLErr(raw.strip())
    raise Unsupported(f"cached value type {t!r}")


def same_stored(fc: FM.FCell, cached, computed) -> bool:
    """same(), also accepting a text result that spells the error code the file stored as text."""
    if isinstance(cached, XLErr) and fc.cached_type == "str" and isinstance(computed, str):
        return computed == cached.code
    return same(cached, computed)


def same(cached, computed) -> bool:
    if is_num(cached) and is_num(computed):
        if cached == computed:
            return True
        diff = abs(cached - computed)
        return diff <= 1e-9 * max(abs(cached), abs(computed)) or diff < 1e-12
    if isinstance(cached, str) and computed is BLANK:
        return cached == ""
    return type(cached) is type(computed) and cached == computed


def show(v) -> str:
    if isinstance(v, XLErr):
        return v.code
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if is_num(v):
        return repr(float(v))
    if v is BLANK:
        return "(blank)"
    return repr(v)
