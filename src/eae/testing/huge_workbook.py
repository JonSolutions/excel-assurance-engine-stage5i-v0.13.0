"""A very large TEST FILE workbook, written to disk as a stream (never held in memory), for resource tests.

``write_huge(path, rows=..., cols=..., formula_rows=...)`` writes:

* ``Data``: ``rows`` x ``cols`` numeric constants (the bulk of the uncompressed size, about 30 bytes of XML per cell);
* ``Calc``: ``formula_rows`` rows, each ``=SUM(Data!A{r}:{last}{r})`` with its stored result and a running total
  ``=B{r-1}+A{r}``, computed here in plain Python in the formula's order;
* a ``TEST FILE`` title in Calc!D1.

Size is linear in ``rows * cols``: 10,000,000 cells are about 330 MB of sheet XML (about 45 MB compressed).
"""
from __future__ import annotations

import io
import zipfile

from ..formula import n_to_col
from .fixtures import formula_workbook


def _value(r: int, c: int) -> float:
    return float((r * 31 + c * 17) % 1000) / 4


def write_huge(path: str, rows: int = 1_000_000, cols: int = 10, formula_rows: int = 20_000,
               level: int = 6) -> dict[str, int]:
    """Write the workbook; return {"cells": ..., "formulas": ..., "xml_bytes": ...}."""
    last = n_to_col(cols)
    small = formula_workbook({"Data": {"A1": 0.0}, "Calc": {"D1": "TEST FILE - synthetic huge workbook"}})
    with zipfile.ZipFile(io.BytesIO(small)) as src, \
            zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=level,
                            allowZip64=True) as out:
        for info in src.infolist():
            name = info.filename
            if name == "xl/worksheets/sheet1.xml":
                head, tail = _shell(src.read(name))
                with out.open(name, "w", force_zip64=True) as fh:
                    fh.write(head)
                    for r in range(1, rows + 1):
                        fh.write((f'<row r="{r}">' + "".join(
                            f'<c r="{n_to_col(c)}{r}"><v>{_value(r, c)}</v></c>' for c in range(1, cols + 1))
                            + "</row>").encode())
                    fh.write(tail)
            elif name == "xl/worksheets/sheet2.xml":
                head, tail = _shell(src.read(name))
                with out.open(name, "w", force_zip64=True) as fh:
                    fh.write(head)
                    running = 0.0
                    for r in range(1, formula_rows + 1):
                        s = 0.0
                        for c in range(1, cols + 1):
                            s += _value(r, c)
                        running = (running + s) if r > 1 else s
                        b = f'<c r="B{r}"><f>B{r - 1}+A{r}</f><v>{running}</v></c>' if r > 1 else \
                            f'<c r="B{r}"><f>A{r}</f><v>{running}</v></c>'
                        title = '<c r="D1" t="inlineStr"><is><t>TEST FILE - synthetic huge workbook</t></is></c>' \
                            if r == 1 else ""
                        fh.write(f'<row r="{r}"><c r="A{r}"><f>SUM(Data!A{r}:{last}{r})</f><v>{s}</v></c>{b}'
                                 f"{title}</row>".encode())
                    fh.write(tail)
            else:
                out.writestr(info, src.read(name))
    with zipfile.ZipFile(path) as z:
        xml_bytes = sum(i.file_size for i in z.infolist())
    return {"cells": rows * cols + 2 * formula_rows + 1, "formulas": 2 * formula_rows, "xml_bytes": xml_bytes}


def _shell(xml: bytes) -> tuple[bytes, bytes]:
    """Split a fixture sheet into what precedes and follows its <sheetData> rows."""
    start = xml.index(b"<sheetData")
    open_end = xml.index(b">", start) + 1
    if xml[open_end - 2: open_end] == b"/>":
        return xml[:start] + b"<sheetData>", b"</sheetData>" + xml[open_end:]
    close = xml.index(b"</sheetData>")
    return xml[:open_end], xml[close:]
