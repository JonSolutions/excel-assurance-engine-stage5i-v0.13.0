"""Accounting identities over the line-item model, on the values a reader sees.

Tested where the lines are identified (and only there):
* Total assets = Total liabilities + Total equity (or Total liabilities and equity), per period;
* closing cash = opening cash + net change in cash, per period;
* every opening balance = the previous period's closing balance ("Opening X" vs "Closing X", or vs the line "X"
  elsewhere in the model for the same period, or the closing line its own formulas link to when the labels differ:
  "Opening unrestricted cash" =C15 where row 15 is "Closing unrestricted project cash");
* balance-sheet cash = cash-flow closing cash, per period;
* retained earnings roll forward by net income less dividends (either sign convention for dividends).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import formulas as FM
from .lineitems import Block, LineItem, LineItemModel, _norm, roll_key


@dataclass
class Side:
    block: Block
    item: LineItem
    col: int
    value: float
    sign: int = 1


@dataclass
class Finding:
    identity: str
    period: str
    lhs: list[Side]
    rhs: list[Side]
    lhs_value: float
    rhs_value: float
    hint: str = ""


@dataclass
class Result:
    findings: list[Finding] = field(default_factory=list)
    tested: dict[str, int] = field(default_factory=dict)          # identity -> periods tested
    not_identified: list[str] = field(default_factory=list)


def _eq(a: float, b: float) -> bool:
    return abs(a - b) <= max(1e-6 * max(abs(a), abs(b)), 1e-9)


def _total(sides: list[Side]) -> float:
    """Sum in base units: a block captioned "USD 000" is scaled by 1,000 before comparing across blocks."""
    return sum(s.sign * s.value * s.block.scale for s in sides)


def _hint(a: float, b: float, sides: list[Side] = ()) -> str:
    if b != 0 and _eq(a, -b):
        return "the identity holds with the sign flipped (sign inversion?)"
    for f in (1e3, 1e6, 1e-3, 1e-6):
        if b != 0 and _eq(a, b * f):
            units = sorted({f"'{s.block.unit}'" if s.block.unit else "no unit caption" for s in sides})
            return (f"one side is {f:g} times the other (unit mismatch? units stated: {', '.join(units)})")
    return ""


class _Check:
    def __init__(self, lim: LineItemModel):
        self.lim = lim
        self.res = Result()

    def compare(self, identity: str, period: str, lhs: list[Side], rhs: list[Side]) -> None:
        a, b = _total(lhs), _total(rhs)
        self.res.tested[identity] = self.res.tested.get(identity, 0) + 1
        if not _eq(a, b):
            self.res.findings.append(Finding(identity, period, lhs, rhs, a, b, _hint(a, b, lhs + rhs)))


def _same_block(blk: Block, kind: str) -> list[LineItem]:
    return [it for it in blk.items if it.kind == kind]


def _period_text(blk: Block, col: int) -> str:
    for p in blk.periods:
        if p.col == col:
            return p.text
    return f"column {col}"


_PREV_COL = re.compile(r"R\[(-?\d+)\]C\[-1\]")
_CLOSING = re.compile(r"^(closing|ending|end of (the )?(period|year)|balance c/?f|carried forward)\b", re.I)


def _linked_closing(lim: LineItemModel, blk: Block, op: LineItem) -> LineItem | None:
    """The closing line an opening line's own formulas point to: most periods read one row of the previous
    period's column on the same sheet (=C15 in D7), and that row is labelled as a closing balance."""
    m = lim.m
    sigs = FM.signatures(m)
    votes: dict[int, int] = {}
    for col in op.values:
        nid = m.pos_index[blk.sheet].get((op.row, col))
        if nid is None:
            continue
        mt = _PREV_COL.fullmatch(sigs[nid])
        if mt:
            r = op.row + int(mt.group(1))
            votes[r] = votes.get(r, 0) + 1
    if not votes:
        return None
    row, n = max(votes.items(), key=lambda kv: kv[1])
    if n * 2 < len(op.values) - 1:           # at least half the periods after the first must link to it
        return None
    target = next((it for it in blk.items if it.row == row), None)
    return target if target is not None and _CLOSING.match(target.label.strip()) else None


def _linked_sheets(lim: LineItemModel, blk: Block, item: LineItem) -> set[int]:
    """Sheets the line's own formulas read from (directly or through names and ranges)."""
    m = lim.m
    pos = m.pos_index[blk.sheet]
    out: set[int] = set()
    for col in item.values:
        nid = pos.get((item.row, col))
        if nid is not None:
            out.update(m.cells[p].sheet for p in FM.precedents(m, nid))
    return out


def _partner(lim: LineItemModel, blk: Block, item: LineItem,
             found: list[tuple[Block, LineItem]]) -> tuple[Block, LineItem] | None:
    """The line to pair with `item`: the same block, else the same sheet, else one on a sheet the item's formulas
    read, else the workbook's only one. Workbooks that hold several entities (a model plus peer companies'
    statements, one per sheet) must not have one entity's line compared with another's."""
    same = [bt for bt in found if bt[0] is blk] or [bt for bt in found if bt[0].sheet == blk.sheet]
    if same:
        return same[0]
    if len({b.sheet for b, _ in found}) == 1:
        return found[0]
    linked = _linked_sheets(lim, blk, item)
    return next((bt for bt in found if bt[0].sheet in linked), None)


def check(lim: LineItemModel) -> Result:
    ck = _Check(lim)
    res = ck.res
    m = lim.m
    # balance sheet --------------------------------------------------------------------------------------------
    for blk, ta in lim.find("total_assets"):
        tle = _same_block(blk, "total_le")
        tl, te = _same_block(blk, "total_liabilities"), _same_block(blk, "total_equity")
        if tle:
            rhs_items = [tle[0]]
            name = "Total assets = Total liabilities and equity"
        elif tl and te:
            rhs_items = [tl[0], te[0]]
            name = "Total assets = Total liabilities + Total equity"
        else:
            res.not_identified.append(f"balance sheet at {m.sheets[blk.sheet].name}!A{ta.row}: no 'Total liabilities "
                                      "and equity' (or both 'Total liabilities' and 'Total equity') in the same block")
            continue
        for col, v in ta.values.items():
            if all(col in it.values for it in rhs_items):
                ck.compare(name, _period_text(blk, col), [Side(blk, ta, col, v)],
                           [Side(blk, it, col, it.values[col]) for it in rhs_items])
    # cash flow --------------------------------------------------------------------------------------------------
    for blk, close in lim.find("closing_cash"):
        opn, chg = _same_block(blk, "opening_cash"), _same_block(blk, "net_change_cash")
        if opn and chg:
            for col, v in close.values.items():
                if col in opn[0].values and col in chg[0].values:
                    ck.compare("Closing cash = Opening cash + Net change in cash", _period_text(blk, col),
                               [Side(blk, close, col, v)],
                               [Side(blk, opn[0], col, opn[0].values[col]), Side(blk, chg[0], col, chg[0].values[col])])
        elif opn or chg:
            res.not_identified.append(f"cash roll-forward at {m.sheets[blk.sheet].name}!A{close.row}: missing "
                                      f"{'net change in cash' if opn else 'opening cash'} line in the same block")
    # opening = prior closing ------------------------------------------------------------------------------------
    by_label: dict[str, list[tuple[Block, LineItem]]] = {}
    for b in lim.blocks:
        for it in b.items:
            by_label.setdefault(_norm(it.label), []).append((b, it))
    for blk in lim.blocks:
        opens = {}
        closes = {}
        for it in blk.items:
            rk = roll_key(it.label)
            if it.kind == "opening_cash":
                rk = ("open", "cash")
            elif it.kind == "closing_cash":
                rk = ("close", "cash")
            if rk:
                (opens if rk[0] == "open" else closes).setdefault(rk[1], it)
        for x, op in opens.items():
            target = closes.get(x)
            tblk = blk
            if target is None:
                cands = [bt for bt in by_label.get(x, []) if bt[1] is not op]
                linked = _linked_closing(lim, blk, op) if not cands else None
                if linked is not None:
                    cands = [(blk, linked)]
                if not cands:
                    res.not_identified.append(f"opening '{op.label}' at {m.sheets[blk.sheet].name}!A{op.row}: no "
                                              f"matching closing line or '{x}' line found")
                    continue
                tblk, target = cands[0]
            name = f"Opening {x} = previous period's closing {x}"
            if tblk is blk and target is not closes.get(x) and _CLOSING.match(target.label.strip()):
                name = f"Opening {x} = previous period's '{target.label.strip()}' (the line its formulas link to)"
            by_key = {p.key: p.col for p in tblk.periods}
            ps = blk.periods
            for prev, cur in zip(ps, ps[1:]):
                pc = by_key.get(prev.key)
                if pc is None or cur.col not in op.values or pc not in target.values:
                    continue
                ck.compare(name, cur.text, [Side(blk, op, cur.col, op.values[cur.col])],
                           [Side(tblk, target, pc, target.values[pc])])
    # balance-sheet cash = cash-flow closing cash --------------------------------------------------------------
    closes = lim.find("closing_cash")
    for blk, cash in lim.find("cash"):
        if not closes:
            break
        pair = _partner(lim, blk, cash, [bt for bt in closes if bt[1] is not cash])
        if pair is None:
            res.not_identified.append(f"cash at {m.sheets[blk.sheet].name}!A{cash.row}: closing-cash lines are on "
                                      "several other sheets, none on this one or linked from it; not paired across "
                                      "entities")
            continue
        cblk, close = pair
        ckey = {p.key: p.col for p in cblk.periods}
        for p in blk.periods:
            cc = ckey.get(p.key)
            if cc is None or p.col not in cash.values or cc not in close.values:
                continue
            ck.compare("Balance-sheet cash = cash-flow closing cash", p.text, [Side(blk, cash, p.col,
                       cash.values[p.col])], [Side(cblk, close, cc, close.values[cc])])
    # retained earnings ------------------------------------------------------------------------------------------
    re_items, ni_items, dv_items = lim.find("retained_earnings"), lim.find("net_income"), lim.find("dividends")
    for rblk, rei in re_items:
        npair = _partner(lim, rblk, rei, ni_items)
        if npair is None:
            if ni_items:
                res.not_identified.append(f"retained earnings at {m.sheets[rblk.sheet].name}!A{rei.row}: net income "
                                          "lines are on several other sheets, none on this one or linked from it")
            continue
        nblk, ni = npair
        dblk, dv = _partner(lim, rblk, rei, dv_items) or (None, None)
        untestable = 0
        nkey = {p.key: p.col for p in nblk.periods}
        dkey = {p.key: p.col for p in dblk.periods} if dblk else {}
        for prev, cur in zip(rblk.periods, rblk.periods[1:]):
            nc = nkey.get(cur.key)
            if nc is None or cur.col not in rei.values or prev.col not in rei.values or nc not in ni.values:
                continue
            d = dv.values.get(dkey.get(cur.key, -1), 0.0) if dv else 0.0
            rs, ns, ds = rblk.scale, nblk.scale, (dblk.scale if dblk else 1.0)
            a = rei.values[cur.col] * rs
            b1 = rei.values[prev.col] * rs + ni.values[nc] * ns - abs(d) * ds
            b2 = rei.values[prev.col] * rs + ni.values[nc] * ns + d * ds
            name = "Retained earnings = previous + net income - dividends"
            rhs = [Side(rblk, rei, prev.col, rei.values[prev.col]), Side(nblk, ni, nc, ni.values[nc])]
            if dv and dkey.get(cur.key) is not None:
                rhs.append(Side(dblk, dv, dkey[cur.key], d, -1 if d > 0 else 1))
            if not (_eq(a, b1) or _eq(a, b2)) and not dv:
                # without a distributions line the gap may be dividends or buybacks: not testable, not a defect
                untestable += 1
                continue
            res.tested[name] = res.tested.get(name, 0) + 1
            if not (_eq(a, b1) or _eq(a, b2)):
                lhs = [Side(rblk, rei, cur.col, rei.values[cur.col])]
                res.findings.append(Finding(name, cur.text, lhs, rhs, a, b1, _hint(a, b1, lhs + rhs)))
        if untestable:
            res.not_identified.append(f"retained earnings at {m.sheets[rblk.sheet].name}!A{rei.row}: {untestable} "
                                      "period(s) differ from previous + net income and no dividends line was "
                                      "identified, so they were not tested")
    return res
