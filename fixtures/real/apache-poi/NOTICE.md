# Real-world spreadsheets from Apache POI test data

Source: https://github.com/apache/poi/tree/trunk/test-data/spreadsheet (downloaded 2026-10-13 via raw.githubusercontent.com).
37 formula-heavy files (FormulaEvalTestData_Copy, StructuredRefs-lots-with-lookups, 57181.xlsm ...) were added
for stage 3 on the same date from the same source, bringing the corpus to 104 workbooks.
Licence: Apache License 2.0 (Apache POI project). Files are unmodified; SHA-256 values are in `expectations.json`.

Most were saved by Microsoft Excel (Windows or Mac); a few by LibreOffice, POI itself or other converters. Several are
deliberate bug-reproduction files. `expectations.json` records the reviewed verdict for each file under the `package`
profile, with a note for every file that is flagged, so a change in behaviour on real files fails a test.
