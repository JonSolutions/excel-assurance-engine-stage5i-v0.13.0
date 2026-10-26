"""One known-positive sample per implemented rule not already covered by the fixture catalogue."""
import pytest
from conftest import custom_profile, statuses

from eae.testing.fixtures import (ORDER, R, Spec, as_macro_enabled, build_zip, deep_xml, minimal_parts, package,
                                  replace)
from eae.testing.fixtures import formula_workbook as FW


def specs(p, **per_name):
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    return [Spec(n, p[n], **per_name.get(n, {})) for n in names]


def add_part(p, name, data, ctype=None):
    p = dict(p)
    p[name] = data
    if ctype:
        p = replace(p, "[Content_Types].xml", "</Types>", f'<Override PartName="/{name}" ContentType="{ctype}"/>'
                    "</Types>")
    return p


def add_wb_rel(p, xml):
    return replace(p, "xl/_rels/workbook.xml.rels", "</Relationships>", xml + "</Relationships>")


M = minimal_parts
NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'

POSITIVES = {
    "A-INT-003": (lambda: package(M()), "model.xls", None, "FAIL"),
    "A-ZIP-002": (lambda: package(add_part(M(), "xl/media/" + "n" * 40 + ".xml", b"<x/>")), "model.xlsx",
                  {"limits": {"max_name_bytes": 30}}, "FAIL"),
    "A-ZIP-007": (lambda: build_zip(specs(M(), **{"xl/styles.xml": {"flags": 0x0801}})), "model.xlsx", None,
                  "FAIL"),
    "A-ZIP-008": (lambda: build_zip(specs(M(), **{"xl/styles.xml": {"method": 12,
                                                                     "raw_compressed": b"BZh9junk"}})),
                  "model.xlsx", None, "FAIL"),
    "A-ZIP-009": (lambda: build_zip(specs(M(), **{"xl/styles.xml": {"lh_name": "xl/other.xml"}})), "model.xlsx",
                  None, "FAIL"),
    "A-ZIP-014": (lambda: package(add_part(M(), "xl/embeddings/oleObject1.bin", package(M()))), "model.xlsx",
                  None, "NOT_TESTED"),
    "A-XML-003": (lambda: package({**M(), "xl/styles.xml": deep_xml(400)}), "model.xlsx", None, "FAIL"),
    "A-XML-004": (lambda: package({**M(), "xl/styles.xml": b'<?xml version="1.0" encoding="windows-1252"?>'
                                   b"<styleSheet/>"}), "model.xlsx", None, "FAIL"),
    "A-XML-005": (lambda: package({**M(), "xl/styles.xml": f'<styleSheet {NS} xmlns:xi="http://www.w3.org/2001/'
                                   'XInclude"><xi:include href="file:///etc/passwd"/></styleSheet>'.encode()}),
                  "model.xlsx", None, "FAIL"),
    "B-OPC-002": (lambda: package(replace(M(), "[Content_Types].xml", "</Types>",
                                          '<Default Extension="XML" ContentType="text/xml"/></Types>')),
                  "model.xlsx", None, "FAIL"),
    "B-OPC-003": (lambda: package(add_part(M(), "xl/media/image1.png", b"\x89PNG\r\n")), "model.xlsx", None,
                  "FAIL"),
    "B-OPC-004": (lambda: package(add_part(M(), "xl/media/bad.", b"x", "image/png")), "model.xlsx", None, "FAIL"),
    "B-REL-001": (lambda: package(replace(M(), "_rels/.rels", "/officeDocument", "/somethingElse")),
                  "model.xlsx", None, "FAIL"),
    "B-REL-002": (lambda: package(add_wb_rel(M(), f'<Relationship Id="rId1" Type="{R}/theme" '
                                                  'Target="theme/theme1.xml"/>')), "model.xlsx", None, "FAIL"),
    "B-REL-004": (lambda: package(replace(M(), "xl/_rels/workbook.xml.rels", 'Target="worksheets/sheet1.xml"',
                                          'Target="styles.xml"')), "model.xlsx", None, "FAIL"),
    "B-REL-005": (lambda: package(add_part(M(), "xl/_rels/ghost.xml.rels",
                                           M()["xl/_rels/workbook.xml.rels"])), "model.xlsx", None, "WARN"),
    "B-REL-006": (lambda: package(add_wb_rel(M(), f'<Relationship Id="rId4" Type="{R}/custom" '
                                                  'Target="../[Content_Types].xml"/>')), "model.xlsx", None, "FAIL"),
    "B-PKG-001": (lambda: package(add_part(M(), "xl/leftover.xml", b"<x/>")), "model.xlsx", None, "WARN"),
    "B-PKG-002": (lambda: package(as_macro_enabled(M())), "model.xlsx", None, "FAIL"),
    "B-PKG-004": (lambda: package(replace(M(), "xl/workbook.xml", f'xmlns:r="{R}"', f'xmlns:r="{R}" xmlns:mc='
                                          '"http://schemas.openxmlformats.org/markup-compatibility/2006" '
                                          'mc:Ignorable="x14ac"')), "model.xlsx", None, "FAIL"),
    "B-WB-001": (lambda: package(replace(M(), "xl/workbook.xml", 'r:id="rId1"', 'r:id="rId77"')), "model.xlsx",
                 None, "FAIL"),
    "B-WB-002": (lambda: package(replace(M(), "xl/workbook.xml", 'name="Inputs"', 'name="In/puts"')),
                 "model.xlsx", None, "FAIL"),
    "B-WB-003": (lambda: package(replace(M(extra_sheet=True), "xl/workbook.xml", 'sheetId="2"', 'sheetId="1"')),
                 "model.xlsx", None, "FAIL"),
    "B-WB-004": (lambda: package(replace(M(), "xl/workbook.xml", 'sheetId="1"', 'sheetId="1" state="veryHidden"')),
                 "model.xlsx", None, "WARN"),
    "I-MAC-002": (lambda: package(replace(M(), "xl/workbook.xml", "</sheets>", "</sheets><definedNames>"
                                          '<definedName name="Auto_Open">Macro1!$A$1</definedName></definedNames>')),
                  "model.xlsx", None, "REVIEW_REQUIRED"),
    "I-OLE-001": (lambda: package(add_part(M(), "xl/embeddings/oleObject1.bin",
                                           b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64,
                                           "application/vnd.openxmlformats-officedocument.oleObject")),
                  "model.xlsx", None, "REVIEW_REQUIRED"),
    "I-EXT-002": (lambda: package(add_part(M(), "xl/connections.xml", f"<connections {NS}/>".encode(),
                                           "application/vnd.openxmlformats-officedocument.spreadsheetml."
                                           "connections+xml")), "model.xlsx", None, "REVIEW_REQUIRED"),
    "I-SNF-001": (lambda: package(add_part(M(), "xl/media/image1.png", b"MZ\x90\x00" + b"\0" * 60, "image/png")),
                  "model.xlsx", None, "FAIL"),
    "I-SIG-001": (lambda: package(add_part(M(), "_xmlsignatures/sig1.xml", b"<Signature/>")), "model.xlsx", None,
                  "NOT_TESTED"),
    "C-INV-001": (lambda: package({**M(), "xl/worksheets/sheet1.xml": b"<worksheet><sheetData>"}), "model.xlsx",
                  None, "INCONCLUSIVE"),
    "C-CALC-001": (lambda: package(replace(M(), "xl/workbook.xml", '<calcPr calcId="191029"/>',
                                           '<calcPr calcId="191029" fullPrecision="0"/>')), "model.xlsx",
                   {"precision_as_displayed": "fail"}, "FAIL"),
    "C-HID-001": (lambda: package(replace(M(extra_sheet=True), "xl/workbook.xml", 'sheetId="2"',
                                          'sheetId="2" state="veryHidden"')), "model.xlsx", None, "WARN"),
    "D-ERR-001": (lambda: package(replace(M(), "xl/worksheets/sheet1.xml", "<c r=\"B1\"><f>A1*C1</f><v>11</v>",
                                          "<c r=\"B1\" t=\"e\"><f>A1/0</f><v>#DIV/0!</v>")), "model.xlsx", None,
                  "FAIL"),
    "D-CACHE-001": (lambda: package(replace(M(), "xl/worksheets/sheet1.xml", "<f>A1*C1</f><v>11</v>",
                                            "<f>A1*C1</f>")), "model.xlsx", None, "WARN"),
    "I-PII-001": (lambda: package(replace(M(), "xl/workbook.xml", "<sheets>",
                                          '<fileVersion appName="xl"/><absPath url="C:\\Users\\jdoe\\Desktop\\"/>'
                                          "<sheets>")), "model.xlsx", None, "WARN"),
    "I-PII-002": (lambda: package(replace(M(), "docProps/core.xml", "<dc:title>",
                                          "<dc:creator>Jane Analyst</dc:creator><dc:title>")), "model.xlsx",
                  {"privacy": "strict"}, "WARN"),
    "I-SEC-002": (lambda: package(add_part(M(), "xl/connections.xml",
                                           f'<connections {NS}><connection id="1" name="db"><dbPr connection='
                                           '"Provider=SQLOLEDB;Data Source=srv;User ID=sa;Password=Hunter2!;"/>'
                                           "</connection></connections>".encode(),
                                           "application/vnd.openxmlformats-officedocument.spreadsheetml."
                                           "connections+xml")), "model.xlsx", None, "FAIL"),
    "K-SUB-001": (lambda: package(M()), "model.xlsx", {"submission": {"min_worksheets": 3}}, "FAIL"),
    # stage 3: formula layer (more cases, and negative controls, in test_formulas.py)
    "D-FRM-001": (lambda: FW({"S": {"A1": "=SUM(B1"}}), "model.xlsx", None, "INCONCLUSIVE"),
    "D-CYC-001": (lambda: FW({"S": {"A1": "=B1", "B1": "=A1"}}), "model.xlsx", None, "FAIL"),
    "D-REF-001": (lambda: FW({"S": {"A1": "=Missing!B2"}}), "model.xlsx", None, "FAIL"),
    "D-FN-001": (lambda: FW({"S": {"A1": "=FROBNICATE(1)"}}), "model.xlsx", None, "REVIEW_REQUIRED"),
    "D-FN-002": (lambda: FW({"S": {"A1": "=TEXTJOIN(\",\",TRUE,B1:B2)"}}), "model.xlsx", None, "FAIL"),
    "D-VOL-001": (lambda: FW({"S": {"A1": "=NOW()"}}), "model.xlsx", None, "WARN"),
    "I-FRM-001": (lambda: FW({"S": {"A1": "=cmd|'/C calc'!A0"}}), "model.xlsx", None, "FAIL"),
    "D-PAT-001": (lambda: FW({"S": {"B1": "=A1", "B2": "=A3", "B3": "=A3"}}), "model.xlsx", None, "WARN"),
    "D-PAT-002": (lambda: FW({"S": {"B1": "=A1", "B2": 7, "B3": "=A3"}}), "model.xlsx", None, "WARN"),
    "D-HC-001": (lambda: FW({"S": {"A1": 3, "B1": "=A1*1.2"}}), "model.xlsx", None, "WARN"),
    "J-CMP-001": (lambda: FW({"S": {"A1": 1, "B1": "=_xlfn.XLOOKUP(1,A1:A1,A1:A1)"}}), "model.xlsx",
                  {"compat_target": "2016"}, "WARN"),
}
EXEMPT = {"K-ENG-001": "exercised by test_worker_timeout_is_error_not_pass",
          "C-ROLE-001": "a classification that never reports a problem; exercised by "
                        "test_sheet_roles_discovery_and_declared_override",
          **{rid: "exercised with its near-misses in test_reviewer_rules.py"
             for rid in ("D-INP-001", "D-INP-002", "D-INP-003", "D-SENS-001", "C-NAME-001")},
          **{rid: "exercised with its near-misses in test_review_v012.py"
             for rid in ("D-YEAR-001", "D-HDR-001", "F-STAT-001", "F-SCN-001", "F-WF-001")},
          **{rid: "exercised with its near-misses in test_review_v013.py"
             for rid in ("F-CTL-002", "D-INP-004", "D-SIM-001", "F-DA-001")}}


@pytest.mark.parametrize("rule_id", sorted(POSITIVES))
def test_known_positive(audit, rule_id):
    build, name, prof, want = POSITIVES[rule_id]
    o = audit(build(), name=name, profile=custom_profile(**prof) if prof else "package")
    r = dict((m.id, x) for m, x in o.results)[rule_id]
    assert r.status.value == want, f"{rule_id}: {r.status.value} {r.message} {r.reason}"
    if want in ("FAIL", "WARN", "REVIEW_REQUIRED"):
        assert r.evidence
    assert not any(x.status.value == "ERROR_DURING_TEST" for _, x in o.results), statuses(o)
