"""Layer C: streaming workbook inventory (worksheets, shared strings, comments, document properties, features).

Worksheets are scanned with expat in streaming mode; no element tree is built, so memory is proportional to the
statistics kept, not to the sheet size. Nothing is evaluated: cached values are recorded exactly as stored.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .opc import OpcModel
from .workbook import WorkbookInfo
from .xmlsafe import XmlResult, stream

ERROR_TOKENS = ("#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#GETTING_DATA", "#SPILL!",
                "#CALC!", "#FIELD!", "#BLOCKED!", "#CONNECT!", "#BUSY!", "#UNKNOWN!", "#EXTERNAL!", "#PYTHON!")
_CELL_RE = re.compile(r"^\$?([A-Z]{1,3})\$?(\d{1,7})$")


def col_to_n(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def n_to_col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


@dataclass
class ErrorCell:
    cell: str
    value: str
    formula: str | None      # formula text when stored on this cell (shared children have none)
    is_formula: bool
    as_text: bool = False    # a formula result stored as text (t="str") that spells an error code


# Excel's error codes, plus '#ERROR!' (not an Excel code; written by some other spreadsheet applications for a
# formula they could not parse).
TEXT_ERROR_CODES = frozenset({"#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#GETTING_DATA",
                              "#SPILL!", "#CALC!", "#FIELD!", "#BLOCKED!", "#CONNECT!", "#BUSY!", "#UNKNOWN!",
                              "#PYTHON!", "#ERROR!"})


@dataclass
class SheetStats:
    part: str
    name: str
    dimension: str | None = None
    cells: int = 0
    formulas: int = 0
    shared_formula_children: int = 0
    array_formulas: int = 0
    data_table_formulas: int = 0
    formulas_without_cache: int = 0
    no_cache_examples: list[str] = field(default_factory=list)
    types: Counter = field(default_factory=Counter)
    errors: list[ErrorCell] = field(default_factory=list)
    error_counts: Counter = field(default_factory=Counter)
    iferror_formulas: int = 0
    min_row: int | None = None
    max_row: int | None = None
    min_col: int | None = None
    max_col: int | None = None
    merged_cells: int = 0
    data_validations: int = 0
    conditional_formats: int = 0
    hyperlinks: int = 0
    protected: bool = False
    has_formula_text: list[tuple[str, str]] = field(default_factory=list)   # (cell, formula) sample for later stages
    inline_strings: list[tuple[str, str]] = field(default_factory=list)     # (cell, text), capped

    def used_range(self) -> str | None:
        if self.min_row is None:
            return None
        return f"{n_to_col(self.min_col)}{self.min_row}:{n_to_col(self.max_col)}{self.max_row}"

    def summary(self) -> dict:
        return {"part": self.part, "name": self.name, "dimension": self.dimension, "used_range": self.used_range(),
                "cells": self.cells, "formulas": self.formulas, "shared_formula_children": self.shared_formula_children,
                "array_formulas": self.array_formulas, "formulas_without_cached_value": self.formulas_without_cache,
                "cell_types": dict(sorted(self.types.items())), "error_values": dict(sorted(self.error_counts.items())),
                "iferror_formulas": self.iferror_formulas, "merged_ranges": self.merged_cells,
                "data_validations": self.data_validations, "conditional_formats": self.conditional_formats,
                "hyperlinks": self.hyperlinks, "protected": self.protected}


def scan_sheet(part: str, name: str, data: "bytes | XmlResult", max_examples: int = 200) -> SheetStats:
    st = SheetStats(part, name)
    cur = {"row": 0, "col": 0, "cell": None, "t": "n", "f": None, "f_t": None, "has_f": False, "v": None,
           "in": None, "buf": []}

    def start(tag: str, a: dict) -> None:
        if tag == "row":
            r = a.get("r")
            cur["row"] = int(r) if r and r.isdigit() else cur["row"] + 1
            cur["col"] = 0
        elif tag == "c":
            ref = a.get("r")
            m = _CELL_RE.match(ref or "")
            if m:
                cur["col"] = col_to_n(m.group(1))
                cur["row"] = int(m.group(2))
            else:
                cur["col"] += 1
            cur.update(cell=f"{n_to_col(cur['col'])}{cur['row']}", t=a.get("t", "n"), f=None, f_t=None, has_f=False,
                       v=None)
        elif tag in ("f", "v", "t") and cur["cell"] is not None:
            cur["in"] = tag
            cur["buf"] = []
            if tag == "f":
                cur["has_f"] = True
                cur["f_t"] = a.get("t")
        elif tag == "dimension":
            st.dimension = a.get("ref")
        elif tag == "mergeCell":
            st.merged_cells += 1
        elif tag == "dataValidation":
            st.data_validations += 1
        elif tag == "conditionalFormatting":
            st.conditional_formats += 1
        elif tag == "hyperlink":
            st.hyperlinks += 1
        elif tag == "sheetProtection" and a.get("sheet") in ("1", "true"):
            st.protected = True

    def text(s: str) -> None:
        if cur["in"]:
            cur["buf"].append(s)

    def end(tag: str) -> None:
        if tag in ("f", "v", "t") and cur["in"] == tag:
            val = "".join(cur["buf"])
            if tag == "f":
                cur["f"] = val
            elif tag == "v":
                cur["v"] = val
            elif cur["t"] == "inlineStr" and len(st.inline_strings) < 5000:
                st.inline_strings.append((cur["cell"], val))
            cur["in"] = None
        elif tag == "c" and cur["cell"] is not None:
            _finish_cell(st, cur, max_examples)
            cur["cell"] = None

    stream(data, start, end, text)
    return st


def _finish_cell(st: SheetStats, cur: dict, max_examples: int) -> None:
    has_value = cur["v"] is not None and cur["v"] != ""
    if not (has_value or cur["has_f"] or cur["t"] == "inlineStr"):
        return   # style-only cell
    st.cells += 1
    st.types[cur["t"]] += 1
    r, c = cur["row"], cur["col"]
    st.min_row = r if st.min_row is None else min(st.min_row, r)
    st.max_row = r if st.max_row is None else max(st.max_row, r)
    st.min_col = c if st.min_col is None else min(st.min_col, c)
    st.max_col = c if st.max_col is None else max(st.max_col, c)
    if cur["has_f"]:
        st.formulas += 1
        if cur["f_t"] == "shared" and not cur["f"]:
            st.shared_formula_children += 1
        elif cur["f_t"] == "array":
            st.array_formulas += 1
        elif cur["f_t"] == "dataTable":
            st.data_table_formulas += 1
        if cur["f"] and "IFERROR(" in cur["f"].upper():
            st.iferror_formulas += 1
        if not has_value:
            st.formulas_without_cache += 1
            if len(st.no_cache_examples) < 20:
                st.no_cache_examples.append(cur["cell"])
        if cur["f"] and len(st.has_formula_text) < 50:
            st.has_formula_text.append((cur["cell"], cur["f"]))
    if cur["t"] == "e" and has_value:
        v = cur["v"].strip()
        st.error_counts[v] += 1
        if len(st.errors) < max_examples:
            st.errors.append(ErrorCell(cur["cell"], v, cur["f"], cur["has_f"]))
    elif cur["t"] == "str" and cur["has_f"] and has_value and cur["v"].strip() in TEXT_ERROR_CODES:
        # Excel writes a formula's error result as t="e". Some other writers store it as text; the cell still shows
        # the error, so it is counted (and labelled as stored text).
        v = cur["v"].strip()
        st.error_counts[v] += 1
        if len(st.errors) < max_examples:
            st.errors.append(ErrorCell(cur["cell"], v, cur["f"], True, True))


def scan_text(data: "bytes | XmlResult", element: str = "t") -> list[str]:
    """All text inside <element> elements (shared strings, comments), grouped per parent si/comment."""
    out: list[str] = []
    state = {"in": False, "buf": []}

    def start(tag: str, a: dict) -> None:
        if tag == element:
            state["in"], state["buf"] = True, []

    def text(s: str) -> None:
        if state["in"]:
            state["buf"].append(s)

    def end(tag: str) -> None:
        if tag == element and state["in"]:
            out.append("".join(state["buf"]))
            state["in"] = False

    stream(data, start, end, text)
    return out


def scan_attrs(data: "bytes | XmlResult", element: str, attr: str) -> list[str]:
    out: list[str] = []

    def start(tag: str, a: dict) -> None:
        if tag == element and attr in a:
            out.append(a[attr])
    stream(data, start)
    return out


def props(res: XmlResult | None) -> dict[str, str]:
    """Flatten a docProps part: local element name -> text (custom properties: name -> value)."""
    out: dict[str, str] = {}
    if res is None or res.root is None:
        return out
    for el in res.root:
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "property":
            val = "".join(el.itertext()).strip()
            out[f"custom:{el.get('name')}"] = val
        elif len(el) == 0 and (el.text or "").strip():
            out[tag] = el.text.strip()
    return out


@dataclass
class Features:
    tables: int = 0
    pivot_tables: int = 0
    pivot_caches: int = 0
    charts: int = 0
    drawings: int = 0
    images: int = 0
    legacy_comments: int = 0
    threaded_comments: int = 0
    external_links: int = 0
    slicers: int = 0
    timelines: int = 0
    custom_xml: int = 0
    power_query: bool = False
    data_model: bool = False
    query_tables: int = 0
    connections: bool = False

    def to_dict(self) -> dict:
        return dict(sorted(self.__dict__.items()))


def features(opc: OpcModel, xml: dict[str, XmlResult]) -> Features:
    f = Features()
    ct = opc.content_types
    for p in opc.parts:
        low = p.lower()
        ctype = ((ct.of(p) if ct else None) or "").lower()
        if ctype.endswith("table+xml") and "pivot" not in ctype and "query" not in ctype:
            f.tables += 1
        elif "pivottable+xml" in ctype:
            f.pivot_tables += 1
        elif "pivotcachedefinition+xml" in ctype:
            f.pivot_caches += 1
        elif "drawingml.chart+xml" in ctype:
            f.charts += 1
        elif ctype.endswith("drawing+xml"):
            f.drawings += 1
        elif ctype.startswith("image/"):
            f.images += 1
        elif "comments+xml" in ctype and "threaded" not in low:
            f.legacy_comments += 1
        elif "threadedcomments" in ctype or low.startswith("xl/threadedcomments/"):
            f.threaded_comments += 1
        elif "externallink+xml" in ctype:
            f.external_links += 1
        elif "slicer" in ctype and "cache" not in ctype:
            f.slicers += 1
        elif "timeline" in ctype and "cache" not in ctype:
            f.timelines += 1
        elif "querytable+xml" in ctype:
            f.query_tables += 1
        elif "connections+xml" in ctype:
            f.connections = True
        if low.startswith("customxml/item") and low.endswith(".xml") and "props" not in low:
            f.custom_xml += 1
            res = xml.get(p)
            if res is not None and res.parsed and res.root_tag.rsplit("}", 1)[-1] == "DataMashup":
                f.power_query = True
        if low.startswith("xl/model/"):
            f.data_model = True
    return f


@dataclass
class Inventory:
    sheets: list[SheetStats]
    sheet_failures: dict[str, str]          # part -> reason not scanned
    shared_strings: list[str]
    comment_texts: list[tuple[str, str]]    # (part, text)
    comment_authors: list[tuple[str, str]]  # (part, author)
    core: dict[str, str]
    app: dict[str, str]
    custom: dict[str, str]
    features: Features
    workbook: WorkbookInfo | None


def build(opc: OpcModel, xml: dict[str, XmlResult], wb: WorkbookInfo | None, skipped: dict[str, str],
          deadline_ok) -> Inventory:  # noqa: ANN001
    sheets, failures = [], {}
    if wb is not None:
        rels = {r.id: r for r in opc.rels_from(wb.part)}
        for s in wb.sheets:
            r = rels.get(s.rid)
            if r is None or r.short_type != "worksheet" or not r.resolved:
                continue
            res = xml.get(r.resolved)
            if not deadline_ok():
                failures[r.resolved] = "time budget exhausted"
            elif res is None:
                failures[r.resolved] = skipped.get(r.resolved, "part missing or not decompressed")
            elif not res.parsed:
                failures[r.resolved] = "part failed XML safety/well-formedness checks (see A-XML rules)"
            else:
                sheets.append(scan_sheet(r.resolved, s.name or "", res))
    sst: list[str] = []
    comments: list[tuple[str, str]] = []
    authors: list[tuple[str, str]] = []
    for p in opc.parts:
        res = xml.get(p)
        if res is None or not res.parsed:
            continue
        local = res.root_tag.rsplit("}", 1)[-1]
        if local == "sst":
            sst.extend(scan_text(res, "t"))
        elif local == "comments":
            comments.extend((p, t) for t in _comment_texts(res))
            authors.extend((p, a) for a in scan_text(res, "author"))
        elif local == "ThreadedComments":
            comments.extend((p, t) for t in scan_text(res, "text"))
        elif local == "personList":
            authors.extend((p, a) for a in scan_attrs(res, "person", "displayName"))
    core = props(xml.get("docProps/core.xml"))
    app = props(xml.get("docProps/app.xml"))
    custom = props(xml.get("docProps/custom.xml"))
    return Inventory(sheets, failures, sst, comments, authors, core, app, custom, features(opc, xml), wb)


def _comment_texts(data: "bytes | XmlResult") -> list[str]:
    out: list[str] = []
    state = {"in": False, "buf": [], "t": False}

    def start(tag: str, a: dict) -> None:
        if tag == "comment":
            state["in"], state["buf"] = True, []
        elif tag == "t":
            state["t"] = True

    def text(s: str) -> None:
        if state["in"] and state["t"]:
            state["buf"].append(s)

    def end(tag: str) -> None:
        if tag == "t":
            state["t"] = False
        elif tag == "comment" and state["in"]:
            out.append("".join(state["buf"]))
            state["in"] = False

    stream(data, start, end, text)
    return out
