"""A large, realistically shaped TEST FILE workbook for resource regression tests (generated, not committed).

Shape of a typical corporate DCF/operating model scaled up: an inputs sheet, a data sheet of 2,000 rows that
other sheets look up with whole-column SUMIF / INDEX-MATCH, and many segment sheets of copied (shared) formulas
running across 20 period columns. Every stored value is computed here in plain Python in the formula's order.
"""
from __future__ import annotations

from ..formula import n_to_col
from .fixtures import formula_workbook

GROWTH = 0.05


def large_model(segments: int = 22, rows: int = 250, periods: int = 20) -> bytes:
    inputs = {"A1": "TEST FILE - synthetic large model", "A2": "Growth", "B2": GROWTH}
    data: dict[str, object] = {"A1": "Key", "B1": "Amount"}
    for r in range(2, 2002):
        data[f"A{r}"] = r
        data[f"B{r}"] = float(r % 97)
    sheets: dict[str, dict[str, object]] = {"Inputs": inputs, "Data": data}
    last = n_to_col(periods + 2)
    for s in range(segments):
        d: dict[str, object] = {"A1": f"Segment {s} (USD 000)", "A2": "Line item"}
        for c in range(periods):
            d[f"{n_to_col(c + 3)}2"] = 2020 + c
        for r in range(3, rows + 3):
            key = 2 + (r * 7 + s) % 2000
            base = float(key % 97)
            d[f"A{r}"] = f"Line {r - 2}"
            # B: whole-column lookups of the data sheet, as models fed from a data dump do
            if r % 2:
                d[f"B{r}"] = (f"=SUMIF(Data!$A:$A,{key},Data!$B:$B)", base)
            else:
                d[f"B{r}"] = (f"=INDEX(Data!$B:$B,MATCH({key},Data!$A:$A,0))", base)
            # C..: one shared formula per row, as Excel stores a formula copied across
            v = base
            for c in range(periods):
                col, prev = n_to_col(c + 3), n_to_col(c + 2)
                v = v * (1 + GROWTH)
                if c == 0:
                    f = f'<f t="shared" ref="{col}{r}:{last}{r}" si="{r}">{prev}{r}*(1+Inputs!$B$2)</f>'
                else:
                    f = f'<f t="shared" si="{r}"/>'
                d[f"{col}{r}"] = ("raw", f"{f}<v>{v!r}</v>")
        sheets[f"Seg{s}"] = d
    return formula_workbook(sheets)
