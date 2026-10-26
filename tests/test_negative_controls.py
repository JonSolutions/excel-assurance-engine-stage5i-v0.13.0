"""Known-negative and innocuous-but-similar samples must NOT be flagged (false-positive guards)."""
import io
import zipfile

import pytest
from conftest import custom_profile, statuses

from eae.models import Status, Verdict
from eae.testing.fixtures import (CT, R, minimal_parts, package, replace, with_calcchain, with_hyperlink,
                                  with_vba, as_macro_enabled)

PROBLEMS = {"FAIL", "WARN", "REVIEW_REQUIRED", "INCONCLUSIVE", "ERROR_DURING_TEST"}


def assert_clean(o):
    bad = {m.id: (r.status.value, r.message) for m, r in o.results if r.status.value in PROBLEMS}
    assert not bad, bad


def test_missing_calcchain_is_not_a_defect(audit):
    """NEGATIVE CONTROL from the specification: absence of calcChain.xml is legal."""
    o = audit(package(minimal_parts()))
    assert_clean(o)
    st = statuses(o)
    assert st["B-CALC-001"] == "NOT_APPLICABLE"
    assert o.overall is Verdict.PASS
    calc = dict((m.id, r) for m, r in o.results)["B-CALC-001"]
    assert "not evidence of authorship" in calc.message.lower() or "not a defect" in calc.message.lower()


def test_valid_calcchain_passes(audit):
    o = audit(package(with_calcchain(minimal_parts(extra_sheet=True), sheet_id=2)))
    assert_clean(o)
    assert statuses(o)["B-CALC-001"] == "PASS"


def test_scoped_pass_is_never_full_verification(audit):
    from eae.report import build_report
    o = audit(package(minimal_parts()))
    rep = build_report(o)
    assert rep["verdict"]["overall"] == "PASS"
    assert rep["verdict"]["full_verification"] is False
    assert "Not a full verification" in rep["verdict"]["statement"]
    assert any(x["rule_id"] == "E-NAT-001" for x in rep["coverage"]["not_tested"])


def _zip_with_zipfile(parts, **kw):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            with z.open(name, "w", force_zip64=kw.get("zip64", False)) as fh:
                fh.write(data)
    return buf.getvalue()


class _Unseekable(io.RawIOBase):
    def __init__(self):
        self.buf = bytearray()

    def writable(self):
        return True

    def write(self, b):
        self.buf += b
        return len(b)


def test_zip64_package_is_accepted(audit):
    o = audit(_zip_with_zipfile(minimal_parts(), zip64=True))
    assert_clean(o)


def test_data_descriptors_are_accepted(audit):
    """Streaming writers put CRC/sizes in data descriptors; that must not look like header disagreement."""
    out = _Unseekable()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in minimal_parts().items():
            z.writestr(name, data)
    data = bytes(out.buf)
    assert any(i.flag_bits & 0x08 for i in zipfile.ZipFile(io.BytesIO(data)).infolist())
    assert_clean(audit(data))


def test_stored_entries_are_accepted(audit):
    from eae.testing.fixtures import ORDER, Spec, build_zip
    p = minimal_parts()
    names = [n for n in ORDER if n in p] + sorted(n for n in p if n not in ORDER)
    assert_clean(audit(build_zip([Spec(n, p[n], method=0) for n in names])))


def test_strict_conformance_namespace_is_accepted(audit):
    strict = "http://purl.oclc.org/ooxml/spreadsheetml/main"
    p = replace(minimal_parts(), "xl/workbook.xml", "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                strict)
    p = replace(p, "xl/workbook.xml", R, "http://purl.oclc.org/ooxml/officeDocument/relationships")
    p = replace(p, "xl/worksheets/sheet1.xml", "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                strict)
    o = audit(package(p))
    assert statuses(o)["B-PKG-003"] == "PASS"
    assert statuses(o)["B-WB-001"] == "PASS"


def test_safe_hyperlinks_are_not_flagged(audit):
    for t in ("https://www.sec.gov/edgar", "mailto:ir@example.com", "https://example.com/javascript:x"):
        o = audit(package(with_hyperlink(minimal_parts(), t)))
        assert statuses(o)["I-HYP-001"] == "PASS", t


def test_sheet_named_macros_is_not_macro_content(audit):
    p = replace(minimal_parts(), "xl/workbook.xml", 'name="Inputs"', 'name="Macros"')
    assert statuses(audit(package(p)))["I-MAC-001"] == "PASS"


def test_mc_ignorable_with_declared_prefix_is_accepted(audit):
    p = replace(minimal_parts(), "xl/workbook.xml", f'xmlns:r="{R}"',
                f'xmlns:r="{R}" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
                'xmlns:x15="http://schemas.microsoft.com/office/spreadsheetml/2010/11/main" mc:Ignorable="x15"')
    assert statuses(audit(package(p)))["B-PKG-004"] == "PASS"


def test_mc_ignorable_with_undeclared_prefix_fails(audit):
    p = replace(minimal_parts(), "xl/workbook.xml", f'xmlns:r="{R}"',
                f'xmlns:r="{R}" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
                'mc:Ignorable="x15"')
    assert statuses(audit(package(p)))["B-PKG-004"] == "FAIL"


def test_macro_enabled_workbook_under_review_profile(audit):
    data = package(as_macro_enabled(with_vba(minimal_parts())))
    o = audit(data, name="model.xlsm", profile=custom_profile(macros="review",
                                                              supported_extensions=[".xlsx", ".xlsm"]))
    st = statuses(o)
    assert st["I-MAC-001"] == "REVIEW_REQUIRED"
    assert st["B-PKG-002"] == "PASS"
    assert o.overall is Verdict.REVIEW_REQUIRED


def test_macro_enabled_content_type_renamed_to_xlsx_fails(audit):
    o = audit(package(as_macro_enabled(minimal_parts())), name="renamed.xlsx")
    assert statuses(o)["B-PKG-002"] == "FAIL"


def test_hidden_sheet_alongside_visible_is_fine(audit):
    p = replace(minimal_parts(extra_sheet=True), "xl/workbook.xml", 'name="Calc" sheetId="2"',
                'name="Calc" sheetId="2" state="hidden"')
    o = audit(package(p))
    assert statuses(o)["B-WB-004"] == "PASS"


def test_openpyxl_generated_workbook_is_package_clean(audit, tmp_path):
    """A real third-party writer (openpyxl writes no calcChain.xml and no cached values)."""
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inputs"
    ws["A1"], ws["B1"], ws["C1"] = 100, "=A1*C1", 1.05
    wb.create_sheet("Calc")["A1"] = "=Inputs!B1+Inputs!A1"
    path = tmp_path / "openpyxl.xlsx"
    wb.save(path)
    o = audit(path.read_bytes())
    st = statuses(o)
    assert st["B-CALC-001"] == "NOT_APPLICABLE"
    # openpyxl stores no cached results: a true, neutral observation (WARN), never an authorship claim.
    assert st["D-CACHE-001"] == "WARN"
    cache = dict((m.id, r) for m, r in o.results)["D-CACHE-001"]
    assert "fullCalcOnLoad" in str([e.observed for e in cache.evidence])
    assert not any(w in cache.message.lower() for w in ("ai", "generated", "machine", "human"))
    bad = {m.id: r.status.value for m, r in o.results if r.status.value in PROBLEMS and m.id != "D-CACHE-001"}
    assert not bad, bad


def test_custom_parts_with_unknown_relationship_types_are_not_failed(audit):
    p = replace(minimal_parts(), "xl/_rels/workbook.xml.rels", "</Relationships>",
                '<Relationship Id="rId5" Type="http://example.com/relationships/custom" Target="custom.xml"/>'
                "</Relationships>")
    p["xl/custom.xml"] = b"<custom/>"
    o = audit(package(p))
    rel4 = dict((m.id, r) for m, r in o.results)["B-REL-004"]
    assert rel4.status is Status.PASS and "custom" in str(rel4.evidence[0].observed)
    assert CT  # imported for fixture parity


def test_fragment_only_internal_hyperlink_is_valid(audit):
    """Regression: Microsoft Macintosh Excel writes shape hyperlinks as an internal relationship with
    Target="#Sheet1!A1" (observed in Apache POI test-data 47504.xlsx). That is a same-document reference."""
    p = dict(minimal_parts())
    p["xl/worksheets/_rels/sheet1.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{R}/hyperlink" Target="#Inputs!A1"/></Relationships>').encode()
    o = audit(package(p))
    assert_clean(o)


def test_empty_internal_target_still_fails(audit):
    p = dict(minimal_parts())
    p["xl/worksheets/_rels/sheet1.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{R}/hyperlink" Target=""/></Relationships>').encode()
    assert statuses(audit(package(p)))["B-REL-003"] == "FAIL"


def test_na_only_is_warn_not_fail(audit):
    p = replace(minimal_parts(), "xl/worksheets/sheet1.xml", '<c r="B1"><f>A1*C1</f><v>11</v>',
                '<c r="B1" t="e"><f>NA()</f><v>#N/A</v>')
    assert statuses(audit(package(p)))["D-ERR-001"] == "WARN"


def test_builtin_hidden_names_are_not_flagged(audit):
    p = replace(minimal_parts(), "xl/workbook.xml", "</sheets>",
                '</sheets><definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
                "Inputs!$A$1:$B$1</definedName></definedNames>")
    assert statuses(audit(package(p)))["C-HID-001"] == "PASS"


def test_user_folder_inside_https_url_is_not_a_local_path(audit):
    p = with_hyperlink(minimal_parts(), "https://example.com/Users/someone/profile")
    p = replace(p, "xl/worksheets/sheet1.xml", "<sheetData>", "<sheetData>")
    assert statuses(audit(package(p)))["I-PII-001"] == "PASS"


def test_empty_connection_password_is_not_a_secret(audit):
    p = dict(minimal_parts())
    p["xl/connections.xml"] = ('<connections xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                               '<connection id="1"><dbPr connection="Provider=SQLOLEDB;Password=;'
                               'Integrated Security=SSPI"/></connection></connections>').encode()
    assert statuses(audit(package(p)))["I-SEC-002"] == "PASS"


def test_personal_identifiers_are_informational_under_standard_privacy(audit):
    p = replace(minimal_parts(), "docProps/core.xml", "<dc:title>", "<dc:creator>Jane Analyst</dc:creator><dc:title>")
    o = audit(package(p))
    r = dict((m.id, x) for m, x in o.results)["I-PII-002"]
    assert r.status is Status.PASS and "J**********t" in str(r.evidence[0].observed)
    assert "Jane Analyst" not in str(r.evidence)          # masked in the report


def test_shared_formula_children_and_inline_strings_are_counted(audit):
    p = replace(minimal_parts(), "xl/worksheets/sheet1.xml", "</row>",
                '</row><row r="2"><c r="B2"><f t="shared" ref="B2:B3" si="0">A2*2</f><v>0</v></c>'
                '<c r="C2" t="inlineStr"><is><t>note</t></is></c></row>'
                '<row r="3"><c r="B3"><f t="shared" si="0"/><v>0</v></c></row>')
    o = audit(package(p))
    inv = o.ctx.facts["inventory"].value
    s = inv.sheets[0]
    assert (s.formulas, s.shared_formula_children, s.formulas_without_cache) == (3, 1, 0)
    assert s.inline_strings == [("C2", "note")] and s.used_range() == "A1:C3"
