# Mapping from `xlsx_pipeline_gate.py` v3.4.0 to EAE rules

The user's existing gate (uploaded as `xlsx_pipeline_gate (3).py`, 5,229 lines) is the reference for which checks the
real pipeline runs. This table records where each check lives in EAE, so nothing is silently dropped.

| Gate check(s) | EAE rule(s) | Stage | Notes |
|---|---|---|---|
| `check_file_level`: empty, OLE2/CFB, bad magic | A-INT-001, A-INT-002, A-INT-003 | 1 (done) | Encrypted OOXML is reported `INCONCLUSIVE` / LOCKED_OR_ENCRYPTED instead of a parse error. |
| `Package` caps: entry count, total size, ratio | A-ZIP-001, A-ZIP-012 | 1 (done) | EAE caps the *actual* inflated bytes, not declared sizes (a lying header cannot bypass it). |
| ZIP_DUPLICATES | A-ZIP-003 (+ A-ZIP-004 case/Unicode collisions) | 1 (done) | |
| ZIP_SLIP | A-ZIP-005 (+ A-ZIP-006 symlinks) | 1 (done) | |
| ZIP_CRC | A-ZIP-013 | 1 (done) | Plus A-ZIP-009 local/central header disagreement and A-ZIP-010 overlapping entries (new). |
| ZIP_COMMENT | inventory `zip.comment_bytes` | 1 (done) | Informational only. |
| — | A-ZIP-011 prepended/trailing/gap data (polyglot) | 1 (done) | New. |
| XML DTD/ENTITY guard, XML_MALFORMED, XML_BAD_* | A-XML-001..005 | 1 (done) | Adds depth limit, encoding and XInclude checks; line/column/byte evidence. |
| PKG_NO_CT, PKG_UNTYPED | B-OPC-001, B-OPC-002, B-OPC-003 | 1 (done) | |
| PKG_BROKEN_RELS | B-REL-003 | 1 (done) | Plus B-REL-001/002/004/005/006 (new). |
| PKG_ORPHANS | B-PKG-001 | 1 (done) | EAE uses true reachability from `_rels/.rels`, not "referenced anywhere". |
| EXT_MISMATCH | B-PKG-002 | 1 (done) | |
| PKG_SHEET_MISSING_* | B-WB-001 | 1 (done) | Plus B-WB-002 sheet names, B-WB-003 sheetIds, B-WB-004 visibility. |
| SEC_EXTERNAL_RELS | I-EXT-001 | 1 (done) | Profile decides FAIL / WARN / REVIEW. |
| SEC_ACTIVE_CONTENT (VBA, macrosheets, ActiveX, OLE) | I-MAC-001, I-OLE-001, I-SNF-001 | 1 (done) | Code is detected, never analysed (I-VBA-001 is NOT_TESTED until stage 6). |
| SEC_HIDDEN_SHEETS, SEC_HIDDEN_NAMES | B-WB-004, C-HID-001 | 1-2 (done) | Built-in `_xlnm.`/`_xlfn.` hidden names are not flagged. |
| SEC_DANGEROUS_FUNCS | I-FRM-001 | 3 (done) | Adds DDE references and non-web HYPERLINK targets. CALL/REGISTER.ID and DDE FAIL; WEBSERVICE/RTD/IMAGE/CUBE/STOCKHISTORY REVIEW. FILTERXML is not flagged (it parses text, it does not fetch); EXEC and SHELL are not worksheet functions. |
| SEC_FORMULA_INJECT (text cells starting with = + - @) | — | not yet | Not covered by this build (a CSV-export risk rather than a workbook defect); listed here so the gap is visible. |
| — | D-FRM-001 parse coverage, D-CYC-001 circular references, D-REF-001 broken references, D-FN-001/002 function checks, D-VOL-001 volatile functions | 3 (done) | New: sparse dependency graph with shared-formula expansion. |
| CELL_ERRORS | D-ERR-001 | 2 (done) | Cached values only; #N/A alone is WARN. |
| F_INCONSISTENT, F_HARDCODED_CONSTANTS, F_CONSTANT_FORMULA | D-PAT-001, D-PAT-002, D-HC-001 | 3 (done) | R1C1 comparison with both neighbours; total rows recognised. Typed numbers inside formula runs. Literals in arithmetic and value-only formulas (heuristic, WARN). |
| F_NO_CACHE, F_MOSTLY_NO_CACHE, F_ALL_ZERO_CACHE | D-CACHE-001, K-SUB-001 (`require_formula_caches`) | 2 (done) | Treated as "needs recalculation", never as authorship evidence. All-zero caches are now caught by E-REC-001 whenever a formula's stored result differs from its recalculated value. |
| **F_NO_CALCCHAIN** | **B-CALC-001 (negative control)** | 1 (done) | **Disagreement:** the gate scores a missing calcChain.xml as evidence of a non-Excel / generated file. Microsoft documents the chain as optional and rebuilt on load; EAE reports absence as NOT_APPLICABLE and has tests that fail if it is ever flagged. |
| V01 precision-as-displayed / iterative calc | C-CALC-001 | 2 (done) | `precision_as_displayed: fail` in the submission profile. |
| PRIV_ABSPATH, PRIV_FILTERPRIVACY, metadata authors | I-PII-001, I-PII-002 | 2 (done) | Values masked in reports. |
| — | I-SEC-002 credentials in connection strings / keys | 2 (done) | New. |
| V02 citations, V03 display ties, V04 duplicate peers, V05 red flags | F-VAL-001, G-SRC-001 | 5b / 8 | |
| TOTALS_*, balance/roll-forward audits | F-FIN-001, F-CTL-001, F-CHK-001 | 5a (done) | Fault injection into inputs catches tautological, copy and loose-tolerance checks; statement identities per period with unit scaling. See docs/finance-checks.md. |
| PROVENANCE axis (GEN_TOOL, AI_ATTRIB_*, HUMAN_*, ZIP timestamps/order, weighted score) | G-PRV-001 | 6 | **Disagreement:** the master prompt forbids treating producer strings, timestamps, ZIP layout or styling as conclusive proof of AI use. EAE will only compare metadata against a *declared* provenance record and will never emit an authorship score. |
| Waivers (`--policy`) | `--waivers` (SHA-256-bound, expiring, approver required) | 1 (done) | Waived results keep their original status and evidence. |
| `--recalc` via LibreOffice | E-REC-001 | 4 (done) | Built-in evaluator first; LibreOffice (offline, private copy, macros off, links never updated) covers the rest and corroborates findings. LibreOffice alone disagreeing is REVIEW_REQUIRED, never FAIL. |
