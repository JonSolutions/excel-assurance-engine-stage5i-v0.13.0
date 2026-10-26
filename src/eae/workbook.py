"""Minimal reading of the workbook part needed by package-level rules (sheets, defined names, calc settings)."""
from __future__ import annotations

from dataclasses import dataclass, field

from .opc import R_STRICT, R_TRANSITIONAL, OpcModel
from .xmlsafe import XmlResult, lname


@dataclass
class SheetRef:
    name: str | None
    sheet_id: str | None
    rid: str | None
    state: str                 # visible | hidden | veryHidden | other value as written
    position: int


@dataclass
class WorkbookInfo:
    part: str
    root_tag: str
    sheets: list[SheetRef] = field(default_factory=list)
    defined_names: list[tuple[str, str, str | None]] = field(default_factory=list)  # (name, text, localSheetId)
    calc_pr: dict[str, str] = field(default_factory=dict)
    date1904: bool = False


def read_workbook(opc: OpcModel, xml: dict[str, XmlResult]) -> WorkbookInfo | None:
    if not opc.workbook_part:
        return None
    res = xml.get(opc.workbook_part)
    if res is None or res.root is None:
        return None
    root = res.root
    info = WorkbookInfo(part=opc.workbook_part, root_tag=root.tag)
    for el in root.iter():
        ln = lname(el.tag)
        if ln == "sheet":
            rid = el.get(f"{{{R_TRANSITIONAL}}}id") or el.get(f"{{{R_STRICT}}}id")
            info.sheets.append(SheetRef(el.get("name"), el.get("sheetId"), rid, el.get("state", "visible"),
                                        len(info.sheets) + 1))
        elif ln == "definedName":
            info.defined_names.append((el.get("name") or "", el.text or "", el.get("localSheetId")))
        elif ln == "calcPr":
            info.calc_pr = dict(el.attrib)
        elif ln == "workbookPr":
            info.date1904 = el.get("date1904") in ("1", "true")
    return info
