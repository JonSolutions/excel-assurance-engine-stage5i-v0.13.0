from __future__ import annotations

from ..models import Evidence
from ..zipscan import Entry

OPC_REF = "ECMA-376 Part 2: Open Packaging Conventions (ISO/IEC 29500-2)"
SML_REF = "ECMA-376 Part 1: SpreadsheetML (ISO/IEC 29500-1)"
MCE_REF = "ECMA-376 Part 3: Markup Compatibility and Extensibility (ISO/IEC 29500-3)"
ZIP_REF = "PKWARE APPNOTE.TXT (.ZIP File Format Specification)"
OWASP_UPLOAD = "OWASP File Upload Cheat Sheet"
CALCCHAIN_REF = ("https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/working-with-the-calculation-chain")

ZIP_LIST_CMD = ("python3 -c \"import zipfile,sys;[print(i.header_offset,i.compress_size,i.file_size,hex(i.CRC),"
                "repr(i.filename)) for i in zipfile.ZipFile(sys.argv[1]).infolist()]\" {file}")


def ev_entry(e: Entry, observed, expected=None, note: str = "") -> Evidence:
    loc = {"part": e.name, "entry_index": e.index, "central_directory_offset": e.cd_offset}
    if e.lh_abs is not None:
        loc["local_header_offset"] = e.lh_abs
    return Evidence("zip-entry", loc, observed, expected, note)


def ev_part(part: str, observed, expected=None, note: str = "", **loc) -> Evidence:
    return Evidence("package-part", {"part": part, **loc}, observed, expected, note)


def ev_file(observed, expected=None, note: str = "", **loc) -> Evidence:
    return Evidence("file", dict(loc), observed, expected, note)
