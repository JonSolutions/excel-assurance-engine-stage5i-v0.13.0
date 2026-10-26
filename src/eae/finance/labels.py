"""Text labels around cells: the row label to the left and the column header above.

Labels are only a hint for *where* to look. Every finding still rests on formulas and values (dependency analysis,
fault injection, recomputation), never on a label alone.
"""
from __future__ import annotations

from functools import cached_property

from .. import evaluator as E
from .. import formulas as FM


class Labels:
    def __init__(self, model: FM.FormulaModel):
        self.m = model
        self.ev = E.Evaluator(model)

    @cached_property
    def text(self) -> list[FM.CellMap]:
        """Per sheet: (row, col) -> text of constant text cells (formula results are not labels)."""
        out = []
        for s, sc in enumerate(self.m.sheets):
            d = FM.CellMap()
            for (r, c), (t, _raw) in sc.other.items():
                if t in ("s", "str", "inlineStr"):
                    try:
                        v = self.ev.constant(s, r, c)
                    except E.Unsupported:
                        continue
                    if isinstance(v, str) and v.strip():
                        d[(r, c)] = v.strip()
            out.append(d)
        return out

    @cached_property
    def _rows(self) -> list[dict[int, list[tuple[int, str]]]]:
        out = []
        for d in self.text:
            rows: dict[int, list[tuple[int, str]]] = {}
            for (r, c), v in d.items():
                rows.setdefault(r, []).append((c, v))
            for v in rows.values():
                v.sort()
            out.append(rows)
        return out

    def row_label(self, s: int, r: int, c: int) -> str:
        """Nearest text to the left of (r, c) in the same row; '' if none."""
        best = ""
        for cc, v in self._rows[s].get(r, ()):
            if cc < c:
                best = v
            else:
                break
        return best

    def first_label(self, s: int, r: int) -> str:
        """Leftmost text in a row (the line-item name in most layouts)."""
        row = self._rows[s].get(r)
        return row[0][1] if row else ""

    def col_header(self, s: int, r: int, c: int, depth: int = 12) -> str:
        d = self.text[s]
        for rr in range(r - 1, max(0, r - depth), -1):
            v = d.get((rr, c))
            if v:
                return v
        return ""
