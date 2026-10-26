# Excel Assurance Engine (EAE)

An evidence-first auditor for untrusted Excel workbooks. It reports what it checked, what it found (with byte-, part-
and line-level evidence a reviewer can reproduce), and **what it could not check**. It never produces a reassuring
PASS because it lacked the ability to detect an error.

**Current build: stage 5a of 8.** Stage 1: secure intake, ZIP forensics, safe XML, OPC/OOXML package validation,
package-level security, verdict model, rule registry, JSON reporting, CLI. Stage 2: streaming workbook inventory,
stored error values, missing formula caches, calculation settings, hidden content, privacy and secrets scans,
submission constraints, HTML and CSV reports. Stage 3: formula parser, sparse dependency graph (circular and broken
references), function checks, copied-formula pattern breaks, hard-coded numbers, sheet roles, SARIF output, `eae
trace`, and a 104-file real-world corpus. Stage 4: an independent formula evaluator that checks every stored result
against its formula and stored inputs (E-REC-001), LibreOffice as an offline second engine, an Excel version and
platform compatibility check (J-CMP-001) and `eae diff` for save round-trips. Stage 5a: control effectiveness by
fault injection (F-CTL-001), the model's own checks (F-CHK-001) and statement integrity (F-FIN-001). Valuation
plugins, sources and provenance are **not implemented yet** and appear in every report as `NOT_TESTED`.

## Install

Linux / macOS:

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[test]"
eae doctor
```

Windows PowerShell:

```powershell
py -3.12 -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[test]"
eae doctor
```

Without installing: `python main.py <command>` from this folder (needs `defusedxml`). Short version: HOW_TO_RUN.md.

Release bundle: `tools/make_bundle.sh STAGE OUT_DIR` zips the committed tree, then installs it from a clean unzip into
fresh virtual environments (newest and oldest allowed dependencies, from the package index) and runs the test suite
in each before reporting success.

## Use

```bash
eae audit model.xlsx                         # default profile 'general' (all axes required)
eae audit model.xlsx --profile package --output reports/
eae audit incoming/*.xlsx --profile submission --json > all.json
eae audit model.xlsx --only A-ZIP-013        # re-run one rule to reproduce a finding (never a PASS)
eae audit model.xlsx --waivers waivers.json  # SHA-256-bound, expiring, approver required
eae trace model.xlsx "'Cash Flow'!D14"        # how one formula is read: references, precedents, cycle path,
                                             # and its value recalculated from the stored inputs
eae diff model.xlsx model-resaved.xlsx       # what a save in Excel (or anything else) changed; exit 1 if anything
eae fix model.xlsx --output fixed/           # corrected COPY for safe, mechanical findings, re-audited and diffed;
                                             # the original is never changed (docs/fix-plan.md)
eae rule-list [--json]
eae explain B-CALC-001
eae validate-config my-profile.json
eae self-test                                # builds 27 synthetic fixtures and checks the expected verdicts
```

**Fix plan.** Every report ends with a fix plan: for each finding, the exact cells and what to change, likely causes
and how to diagnose for judgment items, an effort estimate in minutes (labelled as an estimate; basis and table in
docs/fix-plan.md, criteria in docs/time-budget.md), the total, whether it fits in 30 minutes, and a 30-minute plan ranked by risk removed per minute.
`eae fix` applies only changes that keep every formula's meaning and every input value (stale calculation chain,
orphaned parts, VBA inside .xlsx, saved-folder path, missing _xlfn. prefixes, stale or missing stored results),
re-audits the copy, compares it with the original using `eae diff`, and drops any class that does not remove its
findings or makes anything else worse. Neither ever says "no errors": only a PASS verdict does.

The input is opened read-only and never modified. Each audit runs in a separate worker process with a timeout and
(on POSIX) a memory limit; network access is blocked during audits.

**Large files.** There is no fixed size ceiling below 2 GiB of input. XML parts above 8 MiB are never held in memory:
they are re-inflated from the compressed file each time a stage reads them, and every stage that reads them streams.
The worker's memory limit defaults to 85% of the memory available when the audit starts (the smaller of the kernel's
MemAvailable and any container/cgroup limit, at least 1 GiB); `--memory-mb N` or the profile limit
`worker_memory_mb` fixes it instead. The formula model is sized to that budget: if a workbook has more formula cells
than the budget holds, the formula rules are NOT_TESTED with the count and the budget; if it has more stored
constants than fit, the recalculation reports the sheets concerned as INCONCLUSIVE. The time budget is 300 s plus
20 s per MiB of input (at most 2 h) unless the profile sets `time_budget_seconds`; `--timeout` defaults to that plus
120 s. Measured at v0.6.0: a 45 MB workbook with 334 MB of sheet XML (10 million cells) was audited in full in
193 s with a peak of 1.8 GiB; the 100 MB-of-XML regression test peaks near 600 MiB. If the full audit still runs
out of memory or time, the worker is run again in light mode: package, security and inventory rules still report,
every rule that needs the formula model is NOT_TESTED, and K-ENG-001 names the limit, the peak use and the stage
that hit it.

The ZIP-bomb guard is kept and applies to bytes actually produced: 4 GiB per entry, 16 GiB in total, and a 500:1
ratio above 10 MiB (honest sheet XML stays far below it; deflate itself tops out near 1032:1). For a trusted,
explained workbook, raise `max_entry_uncompressed`, `max_total_uncompressed`, `max_ratio`, `max_file_bytes` or
`max_formula_cells` in a custom profile's `limits` object. `--verbose` adds
the file size and the memory after each stage, for bug reports. `--output DIR` writes
`DIR/<name>-<sha12>/report.json` (deterministic: identical input, rules and profile give identical bytes),
`report.html` (self-contained, sortable, works on a phone), `issues.csv`, `report.sarif` (SARIF 2.1.0, validated
against the OASIS schema in the tests), and `run.json` (timestamps, host, isolation details). HTML, CSV and SARIF are
rendered from report.json only, so they cannot disagree with it. SARIF carries every rule result using its `kind`
(`pass`, `fail`, `review`, `open`, `notApplicable`) and lists NOT_TESTED / INCONCLUSIVE rules again as tool
notifications, so a viewer that shows only failures still sees the coverage gaps.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | PASS (scoped to the profile; see `verdict.full_verification`) |
| 1 | FAIL |
| 2 | Usage or configuration error |
| 3 | ERROR_DURING_TEST (engine could not complete; never a pass) |
| 4 | REVIEW_REQUIRED |
| 5 | INCOMPLETE / INCONCLUSIVE / NOT_TESTED (not a pass) |
| 6 | PASS_WITH_WARNINGS |

## Verdict semantics

* Rule statuses: `PASS FAIL WARN REVIEW_REQUIRED INCONCLUSIVE NOT_APPLICABLE NOT_TESTED ERROR_DURING_TEST
  ACCEPTED_EXCEPTION`.
* The model refuses FAIL/WARN/REVIEW without evidence and NOT_TESTED/INCONCLUSIVE/ERROR without a reason. A rule that
  crashes becomes `ERROR_DURING_TEST`; a rule whose prerequisite is unavailable (e.g. encrypted file) is `NOT_TESTED`.
* Separate verdicts per axis: security, technical, numerical, financial, sourcing, submission, provenance,
  user_experience. There is no combined score and no authorship score.
* Overall `PASS` requires every axis the profile marks as required to have run every applicable rule. Under the
  default `general` profile, stage 1 therefore returns **INCOMPLETE** at best. The `package` profile scopes the verdict
  to package integrity, explicitly accepts the listed untested capabilities, and says so in the report
  (`full_verification: false`).
* Every result carries `reproduce.engine` (an `eae` command) and `reproduce.independent` (a stdlib/unzip command).

## Profiles

Built-in: `general`, `package`, `submission` (in `src/eae/profile_data/`). Unknown keys and unknown rule IDs are
rejected. Keys: `required_axes`, `macros` (fail|review), `external_links` (fail|warn|review), `supported_extensions`,
`disabled_rules` (reported as NOT_TESTED, never dropped), `severity_overrides`, `accepted_not_tested`, `limits`,
`scope_statement`, `privacy` (standard|strict), `precision_as_displayed` (warn|fail), `submission` (constraints:
`max_file_bytes`, `min_worksheets`, `min_formula_cells`, `require_formula_caches`, `forbid_hidden_sheets`,
`forbid_very_hidden_sheets`), `sheet_roles` (sheet name → input | calculation | output | data | documentation |
mixed | empty; overrides discovery), `second_engine` (libreoffice | off; default libreoffice, used only if
installed), `compat_target` (2007 | 2010 | 2013 | 2016 | 2019 | 2021 | 2024 | 365; the oldest Excel the workbook must
work in; none is set in the built-in profiles, so J-CMP-001 reports the minimum version as NOT_APPLICABLE until you
declare one). The `submission` profile reads "50 MB" as 50,000,000 bytes: confirm your platform's
definition and edit it.

## What is checked (80 implemented rules)

* **A-INT** intake: empty file, container sniffing (ZIP, encrypted OOXML → LOCKED_OR_ENCRYPTED, legacy .xls),
  extension policy.
* **A-ZIP** own bounds-checked ZIP parser: end record / central directory, name length, duplicates, case/Unicode
  collisions, zip-slip, symlinks, ZIP encryption, non-OPC compression, local-vs-central header disagreement,
  overlapping entries, prepended/trailing/gap data (polyglots), decompression caps on actual output, CRC/size,
  nested containers.
* **A-XML** DTD/ENTITY (XXE, billion laughs), well-formedness with line/column, depth, encoding, XInclude.
* **B** OPC: content types (presence, uniqueness, coverage), part-name grammar, root relationships, relationship
  well-formedness, dangling targets, relationship-type vs content-type, orphaned parts (true reachability), workbook
  content type vs extension, SpreadsheetML namespaces (Strict/Transitional), mc:Ignorable prefixes, sheet linkage,
  sheet names, sheetIds, visible sheet, **calcChain (negative control: absence is legal and never flagged)**.
* **I** security: VBA/macro sheets, auto-run names, OLE/ActiveX, external links, data connections, hyperlink schemes,
  executable payloads, digital signatures (detected; verification NOT_TESTED).
* **K-ENG-001** worker completion.
* **Stage 2:** C-INV-001 streaming inventory of every worksheet (cells, formulas, shared/array formulas, cached values,
  types, merges, validations, conditional formats, features such as tables, pivots, charts, Power Query, Data Model),
  C-CALC-001 precision-as-displayed / manual / iterative calculation, C-HID-001 very hidden sheets and hidden names,
  D-ERR-001 stored error values (as cached; #N/A alone is a WARN), D-CACHE-001 formulas without cached results
  (explicitly not an authorship signal), I-PII-001 local paths and user names (masked), I-PII-002 personal
  identifiers (masked; WARN only under `privacy: strict`), I-SEC-002 credentials and keys (masked), K-SUB-001
  submission constraints.
* **Stage 3 (formula layer, nothing evaluated):**
  * Every formula is tokenized and parsed with the stored-formula grammar (A1 and 3-D references, external `[n]`
    references, whole rows/columns, structured references, array constants, union/intersection, spill `#`,
    `_xlfn.`/`_xlws.`/`_xlpm.`). Shared formulas are expanded per cell by shifting relative references. The test
    suite checks reference and function extraction against openpyxl's independent tokenizer on all 6,085 distinct
    formulas in the real corpus (0 disagreements).
  * A sparse dependency graph over formula cells, defined names (with sheet scope), tables and distinct ranges
    (ranges point only at the formula cells inside them). Static `OFFSET(ref, 1, 0)` and `INDIRECT("B9")` are
    resolved.
  * **D-CYC-001** circular references with a concrete path (`A1 -> B1 -> A1`); REVIEW when iterative calculation
    is on or the loop runs only through address arguments like `ROW(A1)`; **INCONCLUSIVE when a cell with
    computed references (INDIRECT, OFFSET with cell arguments, data tables, unparsed formulas) feeds other
    formulas**, because a hidden loop cannot be excluded. Computed references that nothing depends on cannot close
    a loop and do not block a PASS.
  * **D-REF-001** `#REF!` fragments, references to missing sheets, undefined names, structured references to
    missing tables or columns, and broken names a formula uses (FAIL); broken names nobody uses are C-NAME-001.
  * **D-FRM-001** parse coverage (INCONCLUSIVE, never FAIL, for anything not parsed). **D-FN-001** unknown, add-in
    and external functions (REVIEW). **D-FN-002** post-2007 functions stored without `_xlfn.` (Excel shows
    #NAME?; including `_xlws.FILTER` without `_xlfn.`). **D-VOL-001** volatile functions. **I-FRM-001** DDE, CALL/REGISTER.ID (FAIL), WEBSERVICE, RTD,
    IMAGE, CUBE functions, non-web HYPERLINK targets (REVIEW).
  * **D-PAT-001** a formula that differs from identical neighbours on both sides (R1C1 comparison; total rows and
    the first row of repeated case blocks are recognised and counted), **D-PAT-002** typed numbers inside runs of
    copied formulas, **D-HC-001** numbers typed into arithmetic, one finding per pattern (unit conversions such as
    8760, 365, 12, 1000000 are counted, not flagged; heuristic, LOW confidence, WARN only).
  * **C-ROLE-001** sheet roles from structure and cross-sheet references, compared with the sheet name, with a
    confidence and profile overrides.

* **Stage 4 (recalculation and compatibility):**
  * **E-REC-001** evaluates every formula cell that has a stored result, reading every other formula cell at the
    value the file stores for it, and compares. A mismatch is a FAIL with the formula, the stored value, the
    recalculated value, the stored inputs and how many cells read it, so a changed-but-not-recalculated input is
    reported once, at its root. The evaluator covers 145 functions and refuses anything it cannot reproduce exactly
    (multi-cell arrays, 3-D references, unimplemented functions, exotic TEXT formats, unsorted approximate lookups):
    on 13,353 values Excel stored in the real corpus it reproduces 12,791 and gets **none wrong**
    ([docs/recalc-validation.md](docs/recalc-validation.md)).
  * **LibreOffice second engine** (optional): recalculates a private copy offline (empty network namespace, macros
    off, links never updated). It verifies cells the built-in evaluator cannot, corroborates FAILs, and downgrades a
    built-in finding to INCONCLUSIVE when it reproduces Excel's value. LibreOffice alone disagreeing is
    REVIEW_REQUIRED, never FAIL. Anything neither engine verifies keeps the rule INCONCLUSIVE.
  * **J-CMP-001** first Excel version providing each function used (formulas and names), Windows-only functions,
    WARN against the profile's `compat_target`.
  * **`eae diff`** compares sheets, names, per-cell formulas (by R1C1 signature, so shared and expanded formulas are
    equal), constants, stored results, the date system and calculation settings between two files, and lists what
    it does not compare (styles, charts, comments, validation, pivots, macros). Use it after saving a copy in Excel:
    E-RTR-001 stays NOT_TESTED until that save is automated (stage 7).

* **Stage 5a (financial checks, [docs/finance-checks.md](docs/finance-checks.md)):**
  * **F-CTL-001** finds check formulas and decides whether each can fail: a cell compared with itself or with a copy
    of itself cannot; otherwise faults are injected into the inputs each side reads (in memory, one at a time) and
    the check is recomputed. A check no fault can move is FAIL, with every fault in the evidence; typed "OK"
    statuses next to checks are FAIL; tolerances above 1 % of the amounts compared are WARN.
  * **F-CHK-001** reports checks whose stored result is an error; results it cannot interpret are INCONCLUSIVE.
  * **F-FIN-001** builds a line-item model (periods across columns, labelled rows, unit captions) and tests the
    balance sheet, cash roll-forward, opening = previous closing, balance-sheet cash = cash-flow cash and retained
    earnings, listing both sides' cells for every failure and anything only partly identified.

* **v0.9.0 (finding types a submission reviewer reported, [docs/time-budget.md](docs/time-budget.md) section 6):**
  * **D-INP-001** inputs nothing reads (a labelled number on an input sheet, or on a live sheet, that no formula,
    name or range uses), with the typed copy the model uses instead when there is one.
  * **D-INP-002** typed copies of an input: a number typed outside the input sheet that equals a distinctive input
    exactly, in a calculation row or read by formulas. Coincidences are filtered (scenario rows must match the
    base row in the majority of their values; data blocks and documentation sheets are skipped).
  * **D-INP-003** a number typed into a calculation row that the row's own formula reproduces exactly at that cell
    (typed actuals and numbers the formula is itself derived from are not flagged).
  * **D-SENS-001** a sensitivity axis typed by hand whose centre equals the live base input, so the table does not
    move when the input changes.
  * **C-NAME-001** defined names that refer to #REF! or #NAME?, marked used (repair it) or unused (delete it).

* **v0.13.0 (the reviewer's second Walmart rejection, [docs/reviewer-findings.md](docs/reviewer-findings.md)):** the
  copy `eae fix` v0.11 wrote came back at 348 minutes (the original: 245), because checks had become labels and
  exponents and tolerances had moved into an input block.
  * `remove-ineffective-checks` runs only with `--class remove-ineffective-checks`; extract-typed-numbers leaves
    typed exponents and numbers inside check formulas in place.
  * New rules: **F-CTL-002** check rows that compute nothing; **D-INP-004** typed ratios equal to a ratio of two
    source figures (with the formula); **D-SIM-001** pasted simulation draws; **F-DA-001** (DCF) free cash flow
    adds back a D&A the EBIT never deducted.
  * F-CTL-001 (fault injection) runs last, so it no longer starves the cheaper rules of time on large models.
  * Walmart, estimates: original ~199 min (the reviewer said 245), the v0.11 fixed copy ~288 min (the reviewer said 348); the model corrected
    by hand from the original (walmart-corrected/) has 0 findings and a 0-minute plan.

* **v0.12.1 (`eae fix` on the music securitisation model):** retire-unused-inputs no longer turns a start-year
  input into a note when link-period-labels makes the headers read it (every class was dropped before); copies are
  audited under the original's category; inputs above the block of constants `eae fix` writes are still found;
  E-REC-001 no longer asks for review of cells it skipped for time or that read RAND; the fixer names the failing
  rule's message when it drops a class. Music:
  ~193 min before, ~158 min after the fix (range 85 to 303). Estimates.

* **v0.12.0 (model categories and the reviewer's structural findings, [docs/categories.md](docs/categories.md)):**
  * `--category` on `eae audit` and `eae fix`: DCF, Operating Model, LBO, Comps, Project Finance, Multi-Tranche
    Returns, Dataroom Summary or Other; `auto` (default) detects it from sheet names and labels and falls back to
    Other when unsure. The category selects category-specific rules, raises severities the reviewer rates higher,
    lists the reviewer's checklist items no rule checks, and calibrates the estimate from that category's reviewed
    files (Walmart for DCF, TanaLink for Comps, the music royalty securitisation for Multi-Tranche).
  * New rules: **D-YEAR-001** typed year headers next to a start-year input (with the formula that reproduces them);
    **D-HDR-001** duplicate header rows; **F-STAT-001** a cover/overall status that leaves out a check summary;
    **F-SCN-001** a purchase price or tranche size that moves with the scenario selector (recomputed per case;
    REVIEW_REQUIRED); **F-WF-001** (Multi-Tranche, LBO, Project Finance) equity paid while senior debt is
    outstanding behind at most one lock-up test (REVIEW_REQUIRED).
  * F-CTL-001 finds 1/0 flag checks on Checks/Controls sheets and tests the cheapest checks first; checks that read
    a whole simulation are no longer evaluated in the algebra pass. CORREL, PEARSON, COVAR, SLOPE, INTERCEPT and RSQ
    in the evaluator.
  * The plan charges untested checks, INCONCLUSIVE and REVIEW_REQUIRED results as judgement work and reports a
    range (`human_minutes_range`); rules not implemented are listed in `not_covered`. New `eae fix` classes:
    link-period-labels, relabel-duplicate-rows, wire-headline-status.
  * Music royalty securitisation (reviewer 192 min): v0.11.0 said ~55 min; v0.12.0 says ~193 min (range 121 to
    337; about 289 with the reviewer findings the category calibration expects it to miss). Estimates.

* **v0.11.0 (checks proved by algebra, [docs/finance-checks.md](docs/finance-checks.md)):**
  * F-CTL-001 writes out the linear formulas a check's sides read; when both are the same sum of the same cells
    (up to a constant) the check is proved unable to fail, before any fault injection, so large registers no
    longer leave checks untested. Faults are spread across registers, one per distinct value of a column, and
    count only when they reach a formula the check reads (a count of 2024 rows is no longer called ineffective
    because every fault landed on 2023 rows). A fault on a register row patches the cached column instead of
    re-reading it.
  * `eae fix`: the removal note no longer reads as a check header for the rows below it; a check row is kept when
    another formula reads it as a number or it is an input's only reader; the original is audited with twice the
    usual time so copies are compared fairly; a rule that ran out of time is not held against a fix by count alone.
  * TanaLink ~164 -> ~8 min after `eae fix`; Walmart (original upload) ~88 -> ~3 min (estimates).

* **v0.10.0 (`eae fix` does more of the remaining work, [docs/fix-plan.md](docs/fix-plan.md)):**
  * **extract-typed-numbers** moves numbers typed inside formulas out of them (D-HC-001): typed sensitivity and
    scenario axes become centre + position x step, typed 1, 2, 3... become column offsets, numbers equal to a
    matching labelled input become links, and anything else becomes a new labelled input with a note. Every value
    is checked to stay the same. The auto-written labels must be renamed by a person.
  * **retire-unused-inputs** turns inputs nothing reads (D-INP-001) into notes; **remove-ineffective-checks**
    removes passing checks F-CTL-001 proved can never fail, unless another formula depends on them.
    `eae fix --skip CLASS` leaves any class out.
  * The evaluator now computes YEARFRAC (all five bases), PERCENTILE(.INC/.EXC) and QUARTILE(.INC/.EXC), so models
    using them are no longer partly unverified.
  * `eae audit` on a missing file now prints the usage error (exit 2) instead of "2 is not in list".

The 9 declared-but-unimplemented capabilities are listed by `eae rule-list` and in every report's
`coverage.not_tested`.

## Tests

```bash
python -m pytest            # 624 tests: unit, fixtures, negative controls, adversarial, property-based, CLI,
                            # formula oracle, SARIF schema, and 104 real workbooks with reviewed verdicts
```

Test files: `test_fixtures_catalogue.py` (known positives with evidence), `test_rule_positives.py` (one known positive
per remaining rule; a meta-test fails if any implemented rule lacks one), `test_negative_controls.py` (missing
calcChain, ZIP64, data descriptors, stored entries, Strict namespace, openpyxl output, safe hyperlinks…),
`test_security_and_resources.py` (bombs, caps, network guard, read-only, worker timeout/memory),
`test_large_files.py` (memory budget from available RAM, formula model sized to it, streamed parts, peak memory),
`test_fix.py` (fix plan estimates and 30-minute verdict, `eae fix` classes, re-audit and diff proof, dropped bad fixes),
`test_triage_rules.py` (v0.8.0 corrections: IRR, FILTER, errors stored as text, N/A and outcome statuses, one-sided
checks, repeated blocks, unit constants, link-matched openings, stored precision, root-cause counting, entity-scoped
statement pairing, error origins, line-item rows, one cause charged once), `test_reviewer_rules.py` (v0.9.0: dead
inputs, typed copies, typed sensitivity centres, typed calculations, broken names, their `eae fix` classes and the
reviewer-style count, each with the near-miss that must not be flagged), `test_restructure_fix.py` (v0.10.0: typed
axes and shocks moved to labelled inputs, unused inputs retired, checks that cannot fail removed only when nothing
else depends on them, `--skip`, YEARFRAC and PERCENTILE),
`test_property_fuzz.py` (truncation, byte corruption, random bytes), `test_report_cli_waivers.py` (JSON schema,
determinism, exit codes, waivers, catalogue completeness, HTML/CSV escaping), `test_formulas.py` (parser, openpyxl oracle, fuzzing, every
formula rule's positives and negative controls, SARIF schema validation, `eae trace`), `test_recalc.py` (evaluator
semantics, agreement with every Excel-computed value in the corpus, E-REC-001 outcomes, LibreOffice corroboration,
isolation and determinism; LibreOffice tests are skipped where it is not installed), `test_compat_diff.py` (J-CMP-001,
`eae diff`), `test_finance.py` (control analysis verdicts, line items, identities, the planted defects end to
end), `test_real_corpus.py` (104 real
files,
mostly saved by Microsoft Excel for Windows and Mac, from Apache POI's test data under Apache-2.0; every flagged
file carries a reviewed note explaining the finding). After a reviewed behaviour change, re-record with
`python tools/update_corpus_expectations.py`.

## Known limitations

* ZIP/XML/OPC validity is not openability in Microsoft Excel (`E-NAT-001` stays NOT_TESTED until a real Excel run).
* No schema (XSD/OpenXmlValidator) validation yet (`B-SCH-001`).
* Recalculation covers a measured subset of Excel. Unverified cells are named and keep E-REC-001 INCONCLUSIVE;
  LibreOffice raises coverage but is not Excel. Precision-as-displayed workbooks are not compared.
* J-CMP-001's version table is maintained by hand from Microsoft's function reference (MEDIUM confidence).
* Loops that Excel would only see through `ROW(A1)`-style address arguments are reported for review because Excel's
  own treatment of them has not been verified against Excel in this build.
* D-PAT-001 and D-HC-001 are heuristics: they find candidates for review, not proven errors.
* The real corpus is public test data, not financial models. The financial rules are validated on synthetic
  three-statement models (TEST FILES); real models with known defects are still needed to measure detection rates.
* Financial checks and statement lines are found by label and layout; unrecognised ones are not tested and the
  rules say so. Fault injection traces the paths evaluated with the file's values, not untaken IF branches.
* Standards editions in `docs/standards-register.md` have not been re-verified online.

## Stage plan

| Stage | Scope | Key outputs |
|---|---|---|
| 1 (done) | Secure intake, ZIP/XML safety, OPC package validation, package-level security, verdict model, registry, JSON report, CLI | 50 rules, 146 tests |
| 2 (done) | Workbook inventory, stored errors, caches, calc settings, hidden content, privacy and secrets, submission constraints, HTML/CSV reports, real-file corpus | 59 rules, 233 tests |
| 3 (done) | Formula parser, sparse dependency graph, SCC cycles, broken references, function checks, pattern breaks, hard-codes, formula security, sheet roles, SARIF output, `eae trace` | 70 rules, 344 tests |
| 4 (done) | Independent evaluator (145 functions, 0 wrong on 12,791 Excel-computed values), stored-vs-recalculated comparison, LibreOffice second engine, compatibility check, `eae diff` | 72 rules, 477 tests |
| **5a (done)** | Fault injection for control effectiveness, the model's own checks, line-item model, statement identities, section-13 regression fixtures | 75 rules, 522 tests |
| **5c (done)** | Fix plan with estimates and a 30-minute verdict; `eae fix` for safe classes, verified by re-audit and independent diff | 75 rules, 560 tests |
| **5d (done)** | Corrections from two real models (a project-finance model and a gold-standard valuation): IRR and FILTER in the evaluator, errors stored as text, `_xlws.` prefix fix, model-declared N/A and business-test outcomes, two-way fault injection, repeated case blocks, unit constants, link-matched opening balances, stored-precision detection, fix plan counted by root cause | 75 rules, 590 tests |
| **5e (done)** | Finding types from a submission reviewer's two rejections: dead inputs, typed copies of inputs, typed sensitivity centres, calculated values typed by hand, broken names; every check fault-tested (not just the first 60) with rounding noise no longer read as a detection; F-CHK-001 shares one evaluator across checks; `eae fix` links copies, ties centres, restores row formulas, deletes unused broken names and clears Author / Last Modified By; reviewer-style count beside the engine's own estimate | 80 rules, 601 tests |
| **5f (done)** | `eae fix` moves typed numbers out of formulas (axes, shocks, constants into a labelled block), retires unused inputs and removes passing checks proven unable to fail when nothing else depends on them; YEARFRAC, PERCENTILE and QUARTILE in the evaluator; fixer audits copies with room to finish and plans with its own time | 80 rules, 618 tests |
| **5g (done)** | F-CTL-001 proves checks unable to fail by algebra, spreads faults across registers and counts only faults that reach the check; `eae fix` removes proved checks with their statuses, compares copies under equal time | 80 rules, 624 tests |
| **5h (done)** | Model categories (`--category`) with per-category rules, checklists and calibration; typed year headers, duplicate headers, incomplete headline status, scenario-driven deal sizing, single lock-up gate; 1/0 flag checks; untested and judgement work widen the estimate | 85 rules, 635 tests |
| 5b | Valuation plugins (DCF, LBO, comps, project finance) with Decimal recomputation | F-VAL |
| 6 | .NET OpenXmlValidator bridge, VBA/XLM analysis, embedded-object recursion, provenance vs declared record, presentation/accessibility | B-SCH, I-VBA, I-NEST, G-PRV, H-UX |
| 7 | Optional Windows Excel Desktop agent (COM, isolated VM, macros disabled), native open/recalc/save evidence | E-NAT, E-RTR native |
| 8 | Network-consent source verification (SEC EDGAR/XBRL, filings), lineage matrix | G-SRC |
