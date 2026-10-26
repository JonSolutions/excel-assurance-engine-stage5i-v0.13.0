# Fix plan and `eae fix`

Every report.json carries a `fix_plan`, also printed after the audit summary and shown in report.html. `eae fix`
writes a corrected **copy** for the safe classes below and proves each change. Neither ever edits the original file,
and neither ever says a workbook has no errors: only a PASS verdict from an audit says that, and under the
`general` profile the audit cannot PASS while capabilities such as native-Excel recalculation are not implemented.

## The plan

For every FAIL, WARN and REVIEW_REQUIRED result: what to do (`action`), one step per located item (`steps`: the
exact cell, part or name and what to change), for judgment items the `likely_causes` and how to `diagnose`, an
effort estimate in minutes, and a `kind`:

* **auto**: `eae fix` removes it; no human minutes.
* **mechanical**: a human change with no diagnosis needed.
* **judgment**: someone has to find out why (a check that fails, a statement that does not reconcile).
* **reject**: the package is built in a way that attacks software (zip-slip, symlinks, bombs, XXE, executables,
  polyglots): no estimate, obtain a clean copy.

`human_minutes_estimate` sums the non-auto items; `within_budget` is whether that is 30 minutes or less (null when
something must be rejected). `budget_plan` picks findings in rank order (severity x status weight x items, per
estimated minute) until 30 minutes are used, and lists what it left out; when a whole finding type does not fit,
`budget_plan.partial` takes as many of its root causes as the remaining minutes allow. `open_checks` lists rules that could not
run or reach a conclusion: these are not errors, but while any remain nobody can say there are none.
`drivers` lists the human findings by estimated minutes, largest first, with each one's share of the total. The full
criteria (what counts, what a root cause is, how one cause is charged once) are in docs/time-budget.md.

**Range, untested work and calibration (v0.12.0).** `human_minutes_range` is [low, high]: judgement items
(REVIEW_REQUIRED, INCONCLUSIVE, checks that could not be tested in time) are charged in the total and widen the
range; they are never dropped. `not_covered` lists the rules this build does not implement, with no minutes. With a
model category (see [categories.md](categories.md)) `calibrated` adds the reviewer findings the engine is expected
to miss for that category, at the reviewer's minutes per finding, and the high end of the range is at least that
calibrated total.

**Estimates.** Estimate, not a measurement: the author's per-finding-type judgement of the minutes an analyst who knows the workbook needs in desktop Excel (base minutes per rule plus minutes per located item; table in eae.remediation.FIXES and docs/fix-plan.md). Expect +/-50%. Judgment items (diagnosing why a check fails) vary most. Several findings often share one root cause (a typed share-capital figure
breaks the balance check, the statement identity and the cash reconciliation at once), so totals tend to be high
for models with a few deep errors.

**Root causes, not cells (v0.8.0).** `items` counts root causes and `cells` the located items they cover. Learned
from a gold-standard model whose thousands of flagged cells came from a handful of causes:

* one formula copied to many cells is one fix (same sheet and R1C1 form, including shared-formula children);
* a run of adjacent cells showing the same typed value is one fix (a pasted row of zeros, a row of `#DIV/0!`);
* a statement identity off by the same amount in every period is one fix (one plug or one missing line); F-FIN-001
  reports `N identity failure(s) with K distinct difference(s)` and the plan counts K;
* hard-coded numbers: D-HC-001 reports one pattern per formula written by hand on every row, and the plan joins
  patterns that type the same numbers or one distinctive number (a start year 2027 typed on three sheets is one
  input cell to create);
* F-CHK-001 as WARN (only business-test outcomes such as a covenant BREACH in a stress case) is 2 minutes to
  confirm, not a repair.

When the report cut evidence for size, root causes among the cut items are estimated at the ratio seen in the
listed ones.

| Rule | Kind | Minutes (base + per item) |
|---|---|---|
| A-INT-001 | reject | n/a (reject) |
| A-INT-002 | reject | n/a (reject) |
| A-INT-003 | mechanical | 10 + 0 per item |
| A-XML-001 | mechanical | 10 + 0 per item |
| A-XML-002 | reject | n/a (reject) |
| A-XML-003 | mechanical | 10 + 0 per item |
| A-XML-004 | mechanical | 10 + 0 per item |
| A-XML-005 | reject | n/a (reject) |
| A-ZIP-001 | mechanical | 10 + 0 per item |
| A-ZIP-002 | mechanical | 10 + 0 per item |
| A-ZIP-003 | mechanical | 10 + 0 per item |
| A-ZIP-004 | mechanical | 10 + 0 per item |
| A-ZIP-005 | reject | n/a (reject) |
| A-ZIP-006 | reject | n/a (reject) |
| A-ZIP-007 | mechanical | 10 + 0 per item |
| A-ZIP-008 | mechanical | 10 + 0 per item |
| A-ZIP-009 | mechanical | 10 + 0 per item |
| A-ZIP-010 | mechanical | 10 + 0 per item |
| A-ZIP-011 | reject | n/a (reject) |
| A-ZIP-012 | reject | n/a (reject) |
| A-ZIP-013 | mechanical | 10 + 0 per item |
| B-CALC-001 | auto (`eae fix`) | 1 + 0 per item |
| B-OPC-001 | mechanical | 10 + 0 per item |
| B-OPC-002 | mechanical | 10 + 0 per item |
| B-OPC-003 | mechanical | 10 + 0 per item |
| B-OPC-004 | mechanical | 10 + 0 per item |
| B-PKG-001 | auto (`eae fix`) | 1 + 0 per item |
| B-PKG-002 | mechanical | 10 + 0 per item |
| B-PKG-003 | mechanical | 10 + 0 per item |
| B-PKG-004 | mechanical | 10 + 0 per item |
| B-REL-001 | mechanical | 10 + 0 per item |
| B-REL-002 | mechanical | 10 + 0 per item |
| B-REL-003 | mechanical | 10 + 0 per item |
| B-REL-004 | mechanical | 10 + 0 per item |
| B-REL-005 | mechanical | 10 + 0 per item |
| B-REL-006 | mechanical | 10 + 0 per item |
| B-WB-001 | mechanical | 10 + 0 per item |
| B-WB-002 | mechanical | 10 + 0 per item |
| B-WB-003 | mechanical | 10 + 0 per item |
| B-WB-004 | mechanical | 1 + 0 per item |
| C-CALC-001 | mechanical | 2 + 0 per item |
| C-NAME-001 | auto when every broken name is unused; otherwise mechanical | 1 + 1 per item |
| C-HID-001 | mechanical | 1 + 1 per item |
| D-CACHE-001 | auto (`eae fix`) | 1 + 0 per item |
| D-CYC-001 | judgment | 0 + 15 per item |
| D-ERR-001 | judgment | 0 + 4 per item |
| D-FN-001 | judgment | 0 + 5 per item |
| D-FN-002 | auto (`eae fix`) | 1 + 1 per item |
| D-FRM-001 | judgment | 0 + 5 per item |
| D-HC-001 | mechanical | 0 + 3 per item |
| D-INP-001 | mechanical (the typed copy is linked by `eae fix`) | 0 + 2 per item |
| D-INP-002 | auto (`eae fix`) | 0 + 1 per item |
| D-INP-003 | auto (`eae fix`) | 0 + 1 per item |
| D-PAT-001 | mechanical | 0 + 3 per item |
| D-PAT-002 | mechanical | 0 + 1 per item |
| D-REF-001 | judgment | 0 + 5 per item |
| D-SENS-001 | mechanical (the centre is tied by `eae fix`) | 0 + 3 per item |
| D-VOL-001 | mechanical | 0 + 3 per item |
| E-REC-001 | auto (`eae fix`) | 1 + 0.5 per item |
| F-CHK-001 | judgment | 0 + 15 per item |
| F-CTL-001 | judgment | 0 + 5 per item |
| F-FIN-001 | judgment | 10 + 5 per item |
| I-EXT-001 | judgment | 0 + 5 per item |
| I-EXT-002 | judgment | 0 + 5 per item |
| I-FRM-001 | judgment | 0 + 10 per item |
| I-HYP-001 | mechanical | 0 + 1 per item |
| I-MAC-001 | judgment; auto in .xlsx/.xltx | 0 + 15 per item |
| I-MAC-002 | judgment | 0 + 5 per item |
| I-OLE-001 | judgment | 0 + 5 per item |
| I-PII-001 | mechanical; workbook.xml path auto | 1 + 2 per item |
| I-PII-002 | auto when only Author / Last Modified By are listed; otherwise mechanical | 3 + 0 per item |
| I-SEC-002 | judgment | 0 + 10 per item |
| I-SNF-001 | reject | n/a (reject) |
| J-CMP-001 | mechanical | 0 + 5 per item |
| K-SUB-001 | judgment | 0 + 5 per item |
| any other rule | judgment (generic estimate, flagged) | 5 + 5 per item |

## `eae fix FILE --output DIR`

v0.13.0 defaults, from the reviewer's second Walmart rejection (348 minutes on the v0.11 copy): checks are never
turned into notes unless `--class remove-ineffective-checks` is given; extract-typed-numbers leaves a typed exponent
(a period count, which belongs to the model's year-index row) and a number inside a check formula (its tolerance or
limit, which belongs beside the check) where they are, and says so in the change log.

Classes applied automatically (only changes that keep every formula's meaning and every input value):

| Class | Removes | What changes in the copy |
|---|---|---|
| remove-stale-calcchain | B-CALC-001 | calcChain.xml, its relationship and content-type entry are deleted; Excel rebuilds the chain without a prompt |
| remove-orphaned-parts | B-PKG-001 | parts no relationship reaches are deleted (Excel never reads them) |
| remove-macros-from-xlsx | I-MAC-001 (.xlsx/.xltx only) | the VBA project is deleted; in a macro-free format it can never run. Not applied when macro sheets exist |
| remove-saved-path | I-PII-001 (workbook.xml only) | the x15ac:absPath element (folder the file was last saved in) is deleted |
| add-xlfn-prefix | D-FN-002 | post-2007 functions are stored as _xlfn.NAME, as Excel itself writes them; users see the same formula |
| clear-personal-properties | I-PII-002 (Author and Last Modified By) | the creator and lastModifiedBy values in docProps/core.xml are emptied; no cell changes |
| remove-broken-names | C-NAME-001 (unused names only) | defined names that refer to #REF! or #NAME? and that no formula or name uses are deleted; a broken name a formula uses is left for a human |
| link-typed-copies | D-INP-002 (and D-INP-001 through it) | a number typed as a copy of an input becomes a link to that input (`=Inputs!$B$6`); applied only when the input holds exactly the same value, so every number stays the same |
| tie-sensitivity-centre | D-SENS-001 | the typed centre of a sensitivity axis becomes a link to the base input it equals; the other axis values are left for a human, because writing them as offsets is a modelling choice |
| restore-row-formula | D-INP-003 | a number typed into a calculation row becomes the row's own formula, applied only when that formula, evaluated at the cell, gives exactly the typed value |
| extract-typed-numbers (v0.10.0) | D-HC-001 (and D-INP-001 through it) | a number typed inside a formula moves out of it: a typed sensitivity or scenario axis becomes `=<centre>+(ROW()-ROW(<anchor>))*<step>` (or COLUMN) when every cell of the run gives the same value that way; a typed 1, 2, 3... becomes `(COLUMN()-COLUMN(<anchor>))`; a number equal to a labelled input whose label shares a word with the formula's row becomes a link; anything else becomes a new labelled input in a block "CONSTANTS MOVED OUT OF FORMULAS BY eae fix" on the input sheet, with a note saying where it came from. Every cell's value stays the same. **Rename the auto-written labels.** |
| retire-unused-inputs (v0.10.0) | D-INP-001 | an input nothing reads (and that is not a typed copy) is turned into text with the note "not read by any formula; kept as a note by eae fix: link it into the model or delete it". Nothing that was read changes |
| remove-ineffective-checks (v0.10.0) | F-CTL-001 (passing checks only) | a check that F-CTL-001 proved can never fail, and that currently passes, is removed with its private helper cells in the same row; the first cell says why. Checks that fail are never removed; a check another formula's result depends on (verified by recalculating with the note and blanks exactly as written) is kept, and so is a check that is the only reader of a labelled input. Since v0.13.0 it runs only when named (`--class remove-ineffective-checks`): a reviewer rejected a copy whose checks had become notes, reading them as label-only checks (F-CTL-002). By default the plan lists each check for a person to rewrite against an independent source |
| link-period-labels (v0.12.0) | D-YEAR-001 (and D-INP-001 through it) | typed year headers ('2026E' ...) become formulas of the start-year input and the period counter (`=(Inputs!$B$39+C$4-1)&"E"`) on the sheet that has a counter; the other sheets' header rows link to that row. Applied only where every formula gives exactly today's label, so no label changes; whether period 1 is the closing year stays a question in the plan |
| relabel-duplicate-rows (v0.12.0) | D-HDR-001 | the label of a row that repeats the row above becomes "Year (copy of row 4)" (", kept because formulas read it" when they do); no number changes |
| wire-headline-status (v0.12.0) | F-STAT-001 | the cover's status formula is rewritten to read every top-level check summary in its own words (`=IF(AND(Checks!$B$28="OK",'Forecast Audit'!$B$18="PASS"),"OK","CHECK")`), only when today's result is unchanged |
| store-results | E-REC-001 (FAIL), D-CACHE-001 | stored results the built-in evaluator recalculates exactly replace stale or missing ones, for the stale cells and every cell downstream of them; formulas are not changed. Never for cells in circular references, time/random functions, cells LibreOffice reproduces as stored, or with 'precision as displayed' on |

Not applied automatically, because they change numbers or business logic and need a person: typed numbers inside
formula runs (D-PAT-002), formulas that differ from their neighbours (D-PAT-001), hard-coded numbers that none of the
three forms above can express (D-HC-001), failing checks,
error values, broken references, circular references, model checks and statement identities (F-*), external links,
connections, personal data other than Author / Last Modified By, credentials, broken names a formula uses, and the
non-centre values of a typed sensitivity axis. They stay in the plan with exact steps.

**Proof for every run.**

1. The original is audited with twice the profile's usual time budget, and the copy again with at least as much
   (v0.11.0), so a rule cut short on one side and not the other is not read as a change the fix made. A class is kept only if no rule got worse: no status rose, no
   rule lists more findings, and no rule reports a cell or part the fix changed. (When the original audit ran a rule out of time, a copy audited with more room may list more for
   that rule; a higher count alone is then not held against the fix, a higher status or a finding at an edited
   cell still is, v0.11.0.) A class that fails this on its
   own is dropped and the copy rebuilt without it (`classes_dropped_after_verification` says why). Stale results
   are recalculated downstream in the same pass; up to 5 rounds handle the rest.
2. The original and the copy are compared with `eae diff` (sheets, names, formulas, constants, stored results,
   calculation settings). Only `stored-result-changed` (store-results, at the edited cells) and `formula-changed`
   (add-xlfn-prefix, extract-typed-numbers), `formula-added` (link-typed-copies, tie-sensitivity-centre and
   restore-row-formula, only at the cells they list), `formula-rewritten-equivalent` and `value-changed`
   (extract-typed-numbers, retire-unused-inputs: new labelled inputs and notes), `formula-removed`
   (remove-ineffective-checks); the new kinds only at cells the log lists and `defined-name` (remove-broken-names) may appear; anything else and no copy is written.
Any class can be left out with `--skip CLASS` (repeatable).

3. The input file is opened read-only and its hash is recorded in the log; the copy is `NAME.fixed.xlsx`.

Output in DIR: `NAME.fixed.xlsx` (only when something was changed), `NAME.fix-log.json` (every change with
before/after, what was verified, what was not applied and why, the independent diff counts, and the remaining
plan for a human), and `after/` (the full report of the copy). Exit code: the copy's verdict as in `eae audit`;
1 when the package must be repaired or replaced first; 2 for usage errors.

Files whose package fails structural or security checks (anything planned as repair or reject) are not edited.
