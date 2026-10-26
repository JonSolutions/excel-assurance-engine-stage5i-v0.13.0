"""A typed line-item model: period columns, labelled rows, the values a reader sees, and a type per line.

Only the common layout is recognised: periods across columns (a header row of years, fiscal-year labels or
period-end dates) and one line item per row, labelled in the leftmost text cell. Anything else is simply not part of
the model, and rules that need a line say so ("not identified") instead of passing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import evaluator as E
from .. import formulas as FM
from ..formula import n_to_col
from .labels import Labels

_YEAR_TEXT = re.compile(r"^(?:FY|CY|F|Y)?\s*'?((?:19|20)\d{2})\s*(?:A|E|F|B|P|PF|LTM|NTM|ACT|EST|ACTUAL|FORECAST|"
                        r"BUDGET|PLAN)?$", re.I)
_FY_SHORT = re.compile(r"^(?:FY|CY)\s*'?(\d{2})\s*[AEFBP]?$", re.I)
_DATE_MIN, _DATE_MAX = 32874, 73051          # 1990-01-01 .. 2100-01-01 as serials
_UNIT = re.compile(r"(?<![a-z0-9])(?:in\s+)?(?:[$£€¥]\s*|(?:usd|gbp|eur|jpy|chf|cad|aud)\s*)?"
                   r"(?P<u>'?000s?|thousands?|k|mm|mn|m|millions?|bn|billions?)(?![a-z0-9])", re.I)


def unit_factor(text: str) -> float:
    """1e3 / 1e6 / 1e9 for a unit caption such as "USD 000", "$m", "(in millions)"; 1 when none is stated."""
    m = _UNIT.search(text)
    if not m:
        return 1.0
    u = m.group("u").lower().lstrip("'")
    if u.startswith(("000", "thousand", "k")):
        return 1e3
    if u.startswith(("bn", "billion")):
        return 1e9
    return 1e6


@dataclass
class Period:
    col: int
    key: float              # sortable: year, or date serial
    text: str


@dataclass
class LineItem:
    sheet: int
    row: int
    label: str
    kind: str | None
    values: dict[int, object] = field(default_factory=dict)       # period col -> value as stored (what a reader sees)
    formulas: dict[int, bool] = field(default_factory=dict)       # period col -> is a formula cell

    def where(self, m: FM.FormulaModel, col: int) -> dict:
        return {"part": m.sheets[self.sheet].part, "sheet": m.sheets[self.sheet].name, "cell": f"{n_to_col(col)}{self.row}"}


@dataclass
class Block:
    sheet: int
    header_row: int
    periods: list[Period]
    items: list[LineItem] = field(default_factory=list)
    unit: str = ""          # the unit caption found above the header ("USD 000"), if any
    scale: float = 1.0      # multiplier from displayed values to base units


def _norm(label: str) -> str:
    s = label.lower().replace("&", " and ")
    s = re.sub(r"\(.*?\)", " ", s)                       # "(in $000)", "(decrease)"
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


KINDS = [
    ("total_le", r"^total liabilities and (shareholders'? |stockholders'? |owners'? |members'? )?(equity|capital)\b"),
    ("total_assets", r"^total assets$"),
    ("total_liabilities", r"^total liabilities$"),
    ("total_equity", r"^total (shareholders'? |stockholders'? |owners'? |members'? )?(equity|capital)$|^total net "
                     r"assets$"),
    ("opening_cash", r"^(opening|beginning|bop|start) (cash|cash balance|cash and cash equivalents)\b|^cash (and cash "
                     r"equivalents )?at (the )?(beginning|start) of (the )?(year|period)"),
    ("closing_cash", r"^(closing|ending|eop|end) (cash|cash balance|cash and cash equivalents)\b|^cash (and cash "
                     r"equivalents )?at (the )?end of (the )?(year|period)"),
    ("net_change_cash", r"^(net )?(increase|decrease|change|movement)( decrease| in| of)*( net)? (in )?cash\b|^net cash "
                        r"(flow|movement)$"),
    ("cash", r"^cash( and cash equivalents| and equivalents| at bank| balance)?$"),
    ("net_income", r"^net (income|profit|earnings)( after tax)?( attributable.*)?$|^profit (for the (year|period)|after "
                   r"tax)$"),
    ("retained_earnings", r"^retained (earnings|profits?)$"),
    ("dividends", r"^dividends?( paid| declared)?$"),
]
_KIND_RE = [(k, re.compile(p)) for k, p in KINDS]
_ROLL = re.compile(r"^(opening|beginning|bop|start|starting|brought forward|b f) (balance )?(of )?(?P<x>.+)$")
_ROLL_END = re.compile(r"^(closing|ending|eop|end|carried forward|c f) (balance )?(of )?(?P<x>.+)$")


def classify(label: str) -> str | None:
    n = _norm(label)
    for k, rx in _KIND_RE:
        if rx.search(n):
            return k
    return None


def roll_key(label: str) -> tuple[str, str] | None:
    """('open'|'close', item) for 'Opening AR' / 'Closing AR' style lines."""
    n = _norm(label)
    m = _ROLL.match(n)
    if m:
        return "open", m.group("x").strip()
    m = _ROLL_END.match(n)
    if m:
        return "close", m.group("x").strip()
    return None


class LineItemModel:
    def __init__(self, model: FM.FormulaModel, labels: Labels):
        self.m = model
        self.labels = labels
        self.blocks: list[Block] = []
        self._build()

    def value(self, s: int, r: int, c: int):
        """What a reader sees: the constant, or a formula's stored result (None if neither is available)."""
        nid = self.m.pos_index[s].get((r, c))
        if nid is not None:
            try:
                return E.cached_value(self.m.cells[nid], self.m.shared_strings)
            except E.Unsupported:
                return None
        try:
            return self.labels.ev.constant(s, r, c)
        except E.Unsupported:
            return None

    def _period(self, s: int, r: int, c: int) -> Period | None:
        v = self.value(s, r, c)
        if isinstance(v, bool) or v is None:
            return None
        if E.is_num(v):
            if float(v).is_integer() and 1990 <= v <= 2100:
                return Period(c, float(v), str(int(v)))
            if _DATE_MIN <= v <= _DATE_MAX:
                return Period(c, float(v), f"serial {v:g}")
            return None
        if isinstance(v, str):
            t = v.strip()
            m = _YEAR_TEXT.match(t)
            if m:
                return Period(c, float(m.group(1)), t)
            m = _FY_SHORT.match(t)
            if m:
                return Period(c, 2000.0 + float(m.group(1)), t)
        return None

    def _period_candidates(self, s: int) -> dict[int, list[int]]:
        """row -> columns whose value could be a period, found without materialising every cell of the sheet."""
        sc = self.m.sheets[s]
        out: dict[int, list[int]] = {}
        for (r, c), raw in sc.constants.items():
            try:
                v = float(raw)
            except ValueError:
                continue
            if (v.is_integer() and 1990 <= v <= 2100) or _DATE_MIN <= v <= _DATE_MAX:
                out.setdefault(r, []).append(c)
        for (r, c), (t, _raw) in sc.other.items():
            if t in ("s", "str", "inlineStr"):
                out.setdefault(r, []).append(c)
        for fc in sc.formulas:
            out.setdefault(fc.row, []).append(fc.col)
        return {r: cs for r, cs in out.items() if len(cs) >= 3}

    def _build(self) -> None:
        m = self.m
        for s, sc in enumerate(m.sheets):
            headers = []
            for r, cs in sorted(self._period_candidates(s).items()):
                ps = [p for c in sorted(set(cs)) if (p := self._period(s, r, c)) is not None]
                if len(ps) >= 3 and all(a.key < b.key for a, b in zip(ps, ps[1:])):
                    headers.append((r, ps))
            if not headers:
                continue
            unit = ""
            for (r, c), t in sorted(self.labels.text[s].items()):
                if r <= headers[0][0] and _UNIT.search(t):
                    unit = t
                    break
            label_rows = self.labels._rows[s]
            last_row = max(label_rows, default=0)
            for i, (hr, ps) in enumerate(headers):
                end = headers[i + 1][0] if i + 1 < len(headers) else last_row + 1
                blk = Block(s, hr, ps, unit=unit, scale=unit_factor(unit) if unit else 1.0)
                first_col = ps[0].col
                for r in range(hr + 1, end):
                    row = label_rows.get(r)          # a line item needs a text label left of the periods
                    if not row or row[0][0] >= first_col:
                        continue
                    label = row[0][1]
                    item = LineItem(s, r, label, classify(label))
                    for p in ps:
                        v = self.value(s, r, p.col)
                        if v is not None and E.is_num(v) and not isinstance(v, bool):
                            item.values[p.col] = float(v)
                            item.formulas[p.col] = m.pos_index[s].get((r, p.col)) is not None
                    if item.values:
                        blk.items.append(item)
                if blk.items:
                    self.blocks.append(blk)

    def find(self, kind: str) -> list[tuple[Block, LineItem]]:
        return [(b, it) for b in self.blocks for it in b.items if it.kind == kind]
