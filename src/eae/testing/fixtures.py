"""Synthetic test fixtures. Every fixture here is a deliberately constructed TEST FILE, labelled as such.

``build_zip`` is a raw ZIP writer that can produce structures normal libraries refuse to write (overlapping entries,
mismatched local headers, prepended data, symlinks, unsupported methods), so each container rule has a real
known-positive sample. ``minimal_parts`` is a small but complete SpreadsheetML package used as the known-negative
baseline; it intentionally has no calcChain.xml (negative control: absence is legal).
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Callable

CT = "application/vnd.openxmlformats-officedocument.spreadsheetml."
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"
FIXED_DOSTIME = (0, (1 << 5) | 1)  # 1980-01-01 00:00:00, as written by Excel


@dataclass
class Spec:
    name: str
    data: bytes
    method: int = 8
    flags: int = 0x0800                 # UTF-8 names
    create_system: int = 0
    external_attr: int = 0
    lh_name: str | None = None          # write a different name into the local header
    cd_crc: int | None = None
    cd_usize: int | None = None
    share_offset_with: int | None = None  # central directory points at an earlier entry's local header
    raw_compressed: bytes | None = None   # use these bytes as the compressed payload verbatim


def _deflate(data: bytes) -> bytes:
    c = zlib.compressobj(6, zlib.DEFLATED, -15)
    return c.compress(data) + c.flush()


def build_zip(specs: list[Spec], prepend: bytes = b"", append: bytes = b"", comment: bytes = b"",
              gap_after: dict[int, bytes] | None = None) -> bytes:
    out = bytearray()
    offsets: list[int] = []
    meta: list[tuple[Spec, bytes, int, int]] = []
    gap_after = gap_after or {}
    for i, s in enumerate(specs):
        if s.raw_compressed is not None:
            comp = s.raw_compressed
        elif s.method == 8:
            comp = _deflate(s.data)
        else:
            comp = s.data
        crc = zlib.crc32(s.data) & 0xFFFFFFFF
        lh_name = (s.lh_name if s.lh_name is not None else s.name).encode("utf-8")
        offsets.append(len(out))
        out += struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, s.flags, s.method, *FIXED_DOSTIME, crc, len(comp),
                           len(s.data), len(lh_name), 0)
        out += lh_name + comp
        meta.append((s, comp, crc, offsets[-1]))
        if i in gap_after:
            out += gap_after[i]
    cd_start = len(out)
    for i, (s, comp, crc, off) in enumerate(meta):
        name = s.name.encode("utf-8")
        if s.share_offset_with is not None:
            off = offsets[s.share_offset_with]
        out += struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, (s.create_system << 8) | 20, 20, s.flags, s.method,
                           *FIXED_DOSTIME, s.cd_crc if s.cd_crc is not None else crc, len(comp),
                           s.cd_usize if s.cd_usize is not None else len(s.data), len(name), 0, 0, 0, 0,
                           s.external_attr, off)
        out += name
    cd_size = len(out) - cd_start
    out += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(specs), len(specs), cd_size, cd_start, len(comment))
    out += comment
    return prepend + bytes(out) + append


# --------------------------------------------------------------------------------------------------------------
# A minimal, complete SpreadsheetML package (known-negative baseline)
# --------------------------------------------------------------------------------------------------------------
def minimal_parts(extra_sheet: bool = False) -> dict[str, bytes]:
    sheets = '<sheet name="Inputs" sheetId="1" r:id="rId1"/>'
    wb_rels = (f'<Relationship Id="rId1" Type="{R}/worksheet" Target="worksheets/sheet1.xml"/>'
               f'<Relationship Id="rId9" Type="{R}/styles" Target="styles.xml"/>')
    overrides = (f'<Override PartName="/xl/workbook.xml" ContentType="{CT}sheet.main+xml"/>'
                 f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{CT}worksheet+xml"/>'
                 f'<Override PartName="/xl/styles.xml" ContentType="{CT}styles+xml"/>'
                 '<Override PartName="/docProps/core.xml" '
                 'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
                 '<Override PartName="/docProps/app.xml" '
                 'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>')
    parts: dict[str, bytes] = {}
    if extra_sheet:
        sheets += '<sheet name="Calc" sheetId="2" r:id="rId2"/>'
        wb_rels += f'<Relationship Id="rId2" Type="{R}/worksheet" Target="worksheets/sheet2.xml"/>'
        overrides += f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{CT}worksheet+xml"/>'
        parts["xl/worksheets/sheet2.xml"] = _sheet('<row r="1"><c r="A1"><f>Inputs!A1+Inputs!C1</f><v>11.1</v></c></row>')
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>' + overrides + '</Types>').encode(),
        "_rels/.rels": _rels(
            f'<Relationship Id="rId1" Type="{R}/officeDocument" Target="xl/workbook.xml"/>'
            f'<Relationship Id="rId2" Type="{PR}/metadata/core-properties" Target="docProps/core.xml"/>'
            f'<Relationship Id="rId3" Type="{R}/extended-properties" Target="docProps/app.xml"/>'),
        "docProps/app.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
            '<Application>EAE synthetic test fixture</Application></Properties>').encode(),
        "docProps/core.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>EAE synthetic test fixture</dc:title>'
            '</cp:coreProperties>').encode(),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'xmlns:r="{R}"><sheets>{sheets}</sheets><calcPr calcId="191029"/></workbook>').encode(),
        "xl/_rels/workbook.xml.rels": _rels(wb_rels),
        "xl/worksheets/sheet1.xml": _sheet(
            '<row r="1"><c r="A1"><v>10</v></c><c r="B1"><f>A1*C1</f><v>11</v></c><c r="C1"><v>1.1</v></c></row>'),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="1"><font/></fonts><fills count="1"><fill/></fills><borders count="1"><border/></borders>'
            '<cellXfs count="1"><xf/></cellXfs></styleSheet>').encode(),
        **parts,
    }
    return parts


def _rels(body: str) -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{PR}">{body}</Relationships>').encode()


def _sheet(rows: str) -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{rows}</sheetData></worksheet>').encode()


ORDER = ["[Content_Types].xml", "_rels/.rels", "docProps/app.xml", "docProps/core.xml", "xl/workbook.xml",
         "xl/_rels/workbook.xml.rels"]


def package(parts: dict[str, bytes], **kw) -> bytes:
    names = [n for n in ORDER if n in parts] + sorted(n for n in parts if n not in ORDER)
    return build_zip([Spec(n, parts[n]) for n in names], **kw)


def replace(parts: dict[str, bytes], name: str, old: str, new: str) -> dict[str, bytes]:
    out = dict(parts)
    text = out[name].decode()
    if old not in text:
        raise ValueError(f"fixture edit: {old!r} not found in {name}")
    out[name] = text.replace(old, new).encode()
    return out


def with_calcchain(parts: dict[str, bytes], sheet_id: int = 1) -> dict[str, bytes]:
    p = replace(parts, "xl/_rels/workbook.xml.rels", "</Relationships>",
                f'<Relationship Id="rId8" Type="{R}/calcChain" Target="calcChain.xml"/></Relationships>')
    p = replace(p, "[Content_Types].xml", "</Types>",
                f'<Override PartName="/xl/calcChain.xml" ContentType="{CT}calcChain+xml"/></Types>')
    p["xl/calcChain.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                             '<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                             f'<c r="B1" i="{sheet_id}"/></calcChain>').encode()
    return p


def with_vba(parts: dict[str, bytes]) -> dict[str, bytes]:
    p = replace(parts, "xl/_rels/workbook.xml.rels", "</Relationships>",
                '<Relationship Id="rId7" Type="http://schemas.microsoft.com/office/2006/relationships/vbaProject" '
                'Target="vbaProject.bin"/></Relationships>')
    p = replace(p, "[Content_Types].xml", "</Types>",
                '<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/></Types>')
    p["xl/vbaProject.bin"] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504   # CFB header stub, not real VBA
    return p


def as_macro_enabled(parts: dict[str, bytes]) -> dict[str, bytes]:
    return replace(parts, "[Content_Types].xml", f"{CT}sheet.main+xml",
                   "application/vnd.ms-excel.sheet.macroEnabled.main+xml")


def with_external_link(parts: dict[str, bytes]) -> dict[str, bytes]:
    p = replace(parts, "xl/_rels/workbook.xml.rels", "</Relationships>",
                f'<Relationship Id="rId6" Type="{R}/externalLink" Target="externalLinks/externalLink1.xml"/>'
                '</Relationships>')
    p = replace(p, "[Content_Types].xml", "</Types>",
                f'<Override PartName="/xl/externalLinks/externalLink1.xml" ContentType="{CT}externalLink+xml"/>'
                '</Types>')
    p["xl/externalLinks/externalLink1.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<externalLink xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'xmlns:r="{R}"><externalBook r:id="rId1"/></externalLink>').encode()
    p["xl/externalLinks/_rels/externalLink1.xml.rels"] = _rels(
        f'<Relationship Id="rId1" Type="{R}/externalLinkPath" Target="file:///C:/Models/Other.xlsx" '
        'TargetMode="External"/>')
    return p


def with_hyperlink(parts: dict[str, bytes], target: str) -> dict[str, bytes]:
    p = dict(parts)
    p["xl/worksheets/_rels/sheet1.xml.rels"] = _rels(
        f'<Relationship Id="rId1" Type="{R}/hyperlink" Target="{target}" TargetMode="External"/>')
    return p


def _xml_text(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def formula_workbook(sheets: dict[str, dict[str, object]], names: tuple = (), calc_pr: str = "",
                     tables: tuple = ()) -> bytes:
    """Workbook built from cell maps, for formula-layer tests.

    ``sheets``: sheet name -> {cell: value}. A str starting with "=" is a formula (no cached value unless given as
    ("=F", cached)); a number is a constant; other str is an inline string; ("raw", xml) is written verbatim as the
    cell's inner XML with the attributes in a third element (e.g. ("raw", '<f t="shared" si="0"/>', '')).
    ``names``: (name, definition) or (name, definition, localSheetId).
    ``tables``: (sheet name, table name, ref, [column names][, totals row count]).
    """
    import re as _re
    parts = minimal_parts()
    sheet_xml, rels, overrides, wb_rels = [], {}, [], []
    for i, (sname, cells) in enumerate(sheets.items(), 1):
        rows: dict[int, list[str]] = {}
        for ref, val in cells.items():
            m = _re.match(r"([A-Z]+)(\d+)$", ref)
            row = int(m.group(2))
            if isinstance(val, tuple) and val[0] == "raw":
                xml = f'<c r="{ref}"{val[2] if len(val) > 2 else ""}>{val[1]}</c>'
            elif isinstance(val, tuple):
                f, cached = val
                if isinstance(cached, bool):
                    t, cached = ' t="b"', int(cached)
                elif isinstance(cached, str):
                    t = ' t="e"' if cached.startswith("#") else ' t="str"'
                else:
                    t = ""
                xml = f'<c r="{ref}"{t}><f>{_xml_text(f[1:])}</f><v>{_xml_text(str(cached))}</v></c>'
            elif isinstance(val, str) and val.startswith("="):
                xml = f'<c r="{ref}"><f>{_xml_text(val[1:])}</f></c>'
            elif isinstance(val, (int, float)):
                xml = f'<c r="{ref}"><v>{val}</v></c>'
            else:
                xml = f'<c r="{ref}" t="inlineStr"><is><t>{_xml_text(str(val))}</t></is></c>'
            rows.setdefault(row, []).append((_col_n(m.group(1)), xml))
        body = "".join(f'<row r="{r}">' + "".join(x for _, x in sorted(cs)) + "</row>" for r, cs in sorted(rows.items()))
        parts[f"xl/worksheets/sheet{i}.xml"] = _sheet(body)
        sheet_xml.append(f'<sheet name="{_xml_text(sname)}" sheetId="{i}" r:id="rId{i}"/>')
        wb_rels.append(f'<Relationship Id="rId{i}" Type="{R}/worksheet" Target="worksheets/sheet{i}.xml"/>')
        if i > 1:
            overrides.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{CT}worksheet+xml"/>')
    for k, (sname, tname, ref, cols, *rest) in enumerate(tables, 1):
        totals = f' totalsRowCount="{rest[0]}"' if rest else ""
        i = list(sheets).index(sname) + 1
        tcols = "".join(f'<tableColumn id="{j}" name="{_xml_text(c)}"/>' for j, c in enumerate(cols, 1))
        parts[f"xl/tables/table{k}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<table xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" id="{k}" name="{tname}" '
            f'displayName="{tname}" ref="{ref}"{totals}><tableColumns count="{len(cols)}">{tcols}</tableColumns></table>'
        ).encode()
        rels.setdefault(i, []).append(f'<Relationship Id="rIdT{k}" Type="{R}/table" Target="../tables/table{k}.xml"/>')
        overrides.append(f'<Override PartName="/xl/tables/table{k}.xml" ContentType="{CT}table+xml"/>')
    for i, rs in rels.items():
        parts[f"xl/worksheets/_rels/sheet{i}.xml.rels"] = _rels("".join(rs))
    wb_rels.append(f'<Relationship Id="rId99" Type="{R}/styles" Target="styles.xml"/>')
    dn = "".join(f'<definedName name="{n[0]}"' + (f' localSheetId="{n[2]}"' if len(n) > 2 else "") +
                 f">{_xml_text(n[1])}</definedName>" for n in names)
    parts["xl/workbook.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'xmlns:r="{R}"><sheets>{"".join(sheet_xml)}</sheets>' + (f"<definedNames>{dn}</definedNames>" if dn else "")
        + f'<calcPr calcId="191029"{calc_pr}/></workbook>').encode()
    parts["xl/_rels/workbook.xml.rels"] = _rels("".join(wb_rels))
    parts = replace(parts, "[Content_Types].xml", "</Types>", "".join(overrides) + "</Types>")
    return package(parts)


def _col_n(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


BILLION_LAUGHS = (b'<?xml version="1.0"?>\n<!DOCTYPE lolz [<!ENTITY lol "lol">'
                  b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
                  b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>\n'
                  b'<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">&lol3;</styleSheet>')

XXE = (b'<?xml version="1.0"?>\n<!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
       b'<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">&xxe;</styleSheet>')


def deep_xml(depth: int) -> bytes:
    return (b'<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + b"<a>" * depth + b"</a>" * depth + b"</styleSheet>")


# --------------------------------------------------------------------------------------------------------------
# Named fixture catalogue: (description, builder, {rule_id: expected status}). Used by tests and `eae self-test`.
# --------------------------------------------------------------------------------------------------------------
def _sym() -> bytes:
    p = minimal_parts()
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    specs = [Spec(n, p[n]) for n in names]
    specs.append(Spec("xl/link", b"/etc/passwd", method=0, create_system=3, external_attr=(0o120777 << 16)))
    return build_zip(specs)


def _dupe() -> bytes:
    p = minimal_parts()
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    specs = [Spec(n, p[n]) for n in names]
    specs.append(Spec("xl/workbook.xml", p["xl/workbook.xml"].replace(b"Inputs", b"Hidden")))
    return build_zip(specs)


def _overlap() -> bytes:
    p = minimal_parts()
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    specs = [Spec(n, p[n]) for n in names]
    specs.append(Spec("xl/media/image1.xml", p["xl/styles.xml"], share_offset_with=len(specs) - 1,
                      lh_name="xl/styles.xml"))
    return build_zip(specs)


def _bad_crc() -> bytes:
    p = minimal_parts()
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    return build_zip([Spec(n, p[n], cd_crc=(0xDEADBEEF if n == "xl/styles.xml" else None)) for n in names])


def _bomb() -> bytes:
    p = minimal_parts()
    p["xl/media/blob.xml"] = b"<a>" + b" " * (40 * 1024 * 1024) + b"</a>"   # ~40 MiB of spaces deflates to ~40 KiB
    return package(p)


def _traversal() -> bytes:
    p = minimal_parts()
    p["../../evil.xml"] = b"<x/>"
    return package(p)


FIXTURES: dict[str, tuple[str, Callable[[], bytes], dict[str, str]]] = {
    "valid_minimal": ("Minimal valid workbook, no calcChain.xml (negative control)",
                      lambda: package(minimal_parts()),
                      {"A-ZIP-001": "PASS", "B-OPC-001": "PASS", "B-REL-003": "PASS",
                       "B-CALC-001": "NOT_APPLICABLE", "I-MAC-001": "PASS"}),
    "valid_with_calcchain": ("Valid workbook with a consistent calcChain.xml",
                             lambda: package(with_calcchain(minimal_parts())),
                             {"B-CALC-001": "PASS", "B-REL-004": "PASS"}),
    "stale_calcchain": ("calcChain.xml references a sheet id that does not exist",
                        lambda: package(with_calcchain(minimal_parts(), sheet_id=7)), {"B-CALC-001": "WARN"}),
    "not_zip": ("Text file renamed to .xlsx", lambda: b"this is not a workbook\n", {"A-INT-002": "FAIL"}),
    "empty": ("Zero-byte file", lambda: b"", {"A-INT-001": "FAIL"}),
    "truncated": ("Valid workbook truncated to 60% of its length",
                  lambda: (lambda d: d[: int(len(d) * 0.6)])(package(minimal_parts())), {"A-ZIP-001": "FAIL"}),
    "duplicate_entry": ("Two ZIP entries named xl/workbook.xml", _dupe, {"A-ZIP-003": "FAIL"}),
    "case_collision": ("xl/Styles.xml and xl/styles.xml", lambda: package({**minimal_parts(),
                                                                          "xl/Styles.xml": b"<x/>"}),
                       {"A-ZIP-004": "FAIL"}),
    "zip_slip": ("Entry name with ../ traversal", _traversal, {"A-ZIP-005": "FAIL"}),
    "symlink": ("Unix symlink entry", _sym, {"A-ZIP-006": "FAIL"}),
    "overlap": ("Two central-directory entries share one local header", _overlap, {"A-ZIP-010": "FAIL"}),
    "prepended": ("Arbitrary bytes prepended to a valid package (polyglot)",
                  lambda: package(minimal_parts(), prepend=b"GIF89a" + b"\x00" * 64), {"A-ZIP-011": "FAIL"}),
    "bad_crc": ("Central directory CRC does not match content", _bad_crc, {"A-ZIP-013": "FAIL"}),
    "billion_laughs": ("Entity-expansion bomb in styles.xml",
                       lambda: package({**minimal_parts(), "xl/styles.xml": BILLION_LAUGHS}), {"A-XML-002": "FAIL"}),
    "xxe": ("External entity in styles.xml", lambda: package({**minimal_parts(), "xl/styles.xml": XXE}),
            {"A-XML-002": "FAIL"}),
    "malformed_xml": ("Unclosed element in sheet1.xml",
                      lambda: package({**minimal_parts(), "xl/worksheets/sheet1.xml": b"<worksheet><sheetData>"}),
                      {"A-XML-001": "FAIL"}),
    "missing_content_types": ("[Content_Types].xml removed",
                              lambda: package({k: v for k, v in minimal_parts().items()
                                               if k != "[Content_Types].xml"}), {"B-OPC-001": "FAIL"}),
    "dangling_rel": ("Workbook relationship points to a missing sheet",
                     lambda: package({k: v for k, v in minimal_parts().items() if k != "xl/worksheets/sheet1.xml"}),
                     {"B-REL-003": "FAIL"}),
    "wrong_namespace": ("Workbook root element in a wrong namespace",
                        lambda: package(replace(minimal_parts(), "xl/workbook.xml",
                                                "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                                                "http://example.com/not-spreadsheetml")), {"B-PKG-003": "FAIL"}),
    "vba_in_xlsx": ("vbaProject.bin inside a package declared as .xlsx", lambda: package(with_vba(minimal_parts())),
                    {"I-MAC-001": "FAIL"}),
    "external_link": ("External workbook link", lambda: package(with_external_link(minimal_parts())),
                      {"I-EXT-001": "WARN"}),
    "js_hyperlink": ("javascript: hyperlink", lambda: package(with_hyperlink(minimal_parts(), "javascript:alert(1)")),
                     {"I-HYP-001": "FAIL"}),
    "zip_bomb": ("~40 MiB part with extreme compression ratio", _bomb, {"A-ZIP-012": "FAIL"}),
    "formula_defects": ("Small model with planted formula defects (TEST FILE)", lambda: _formula_defects(),
                        {"D-CYC-001": "FAIL", "D-REF-001": "FAIL", "D-FN-002": "FAIL", "D-PAT-001": "WARN",
                         "D-PAT-002": "WARN", "D-HC-001": "WARN", "D-FRM-001": "PASS"}),
    "stale_values": ("Model whose stored results were not recalculated after an input changed (TEST FILE)",
                     lambda: _stale_values(), {"E-REC-001": "FAIL", "D-CYC-001": "PASS"}),
    "valid_three_statement": ("Balanced three-statement model with one effective check (TEST FILE)",
                              lambda: _three_statement(False),
                              {"F-CTL-001": "PASS", "F-CHK-001": "PASS", "F-FIN-001": "PASS", "E-REC-001": "PASS"}),
    "finance_defects": ("Three-statement model with planted control and statement defects (TEST FILE)",
                        lambda: _three_statement(True),
                        {"F-CTL-001": "FAIL", "F-CHK-001": "FAIL", "F-FIN-001": "FAIL", "E-REC-001": "PASS"}),
}


def _three_statement(defects: bool) -> bytes:
    from .finance_fixtures import three_statement
    return three_statement(defects)


def _stale_values() -> bytes:
    """TEST FILE: Inputs!B1 was changed from 1000 to 1200 by a tool that does not recalculate. The stored results
    of the formulas that read it still reflect 1000; everything downstream is consistent with those stored values,
    so exactly Calc!B2:B4 should be reported."""
    inputs = {"A1": "Base revenue", "B1": 1200, "A2": "Growth", "B2": 0.05, "A3": "Cost ratio", "B3": 0.6}
    calc: dict[str, object] = {"A1": "Year", "B1": "Revenue", "C1": "Costs", "D1": "Profit"}
    for r in range(2, 5):
        rev = 1000 * 1.05 ** (r - 2)
        calc[f"A{r}"] = 2020 + r
        calc[f"B{r}"] = (f"=Inputs!$B$1*(1+Inputs!$B$2)^(A{r}-2022)", rev)
        calc[f"C{r}"] = (f"=B{r}*Inputs!$B$3", rev * 0.6)
        calc[f"D{r}"] = (f"=B{r}-C{r}", rev - rev * 0.6)
    total = sum(1000 * 1.05 ** k * 0.4 for k in range(3))
    calc["D5"] = ("=SUM(D2:D4)", total)
    calc["A6"] = ("=IF(D5>1000,\"above plan\",\"below plan\")", "above plan")
    calc["A7"] = ('=VLOOKUP(2023,A2:D4,4,FALSE)', 1050 - 1050 * 0.6)
    return formula_workbook({"Inputs": inputs, "Calc": calc})


def _formula_defects() -> bytes:
    """TEST FILE: a three-sheet model with one planted defect of each kind (see fixtures/synthetic/README.md)."""
    calc: dict[str, object] = {"A1": "Year", "B1": "Revenue", "C1": "Costs", "D1": "Profit"}
    for r in range(2, 9):
        calc[f"A{r}"] = 2020 + r
        calc[f"B{r}"] = f"=Inputs!$B$1*(1+Inputs!$B$2)^(A{r}-2022)"
        calc[f"C{r}"] = f"=B{r}*Inputs!$B$3"
        calc[f"D{r}"] = f"=B{r}-C{r}"
    calc["D5"] = "=B5-C6"                    # pattern break: same structure, wrong row
    calc["C6"] = 412.5                       # typed number inside a run of copied formulas
    calc["B9"] = "=SUM(B2:B8)*1.1"           # hard-coded uplift
    calc["D9"] = "=SUM(D2:D9)"               # total that includes itself: circular reference
    out = {"A1": "Total profit", "B1": "=Calc!D9", "A2": "Best year", "B2": '=XLOOKUP(MAX(Calc!D2:D8),Calc!D2:D8,Calc!A2:A8)',
           "A3": "Tax", "B3": "=Calc!D9*Assumptions!B4"}   # newer function without _xlfn.; sheet that does not exist
    inputs = {"A1": "Base revenue", "B1": 1000, "A2": "Growth", "B2": 0.05, "A3": "Cost ratio", "B3": 0.6}
    return formula_workbook({"Inputs": inputs, "Calc": calc, "Summary": out})
