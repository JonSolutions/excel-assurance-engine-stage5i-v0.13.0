# The submission reviewer's findings, mapped to EAE rules

Two models were rejected by an external submission reviewer: a Walmart DCF (estimated 245 minutes of fixes) and a
TanaLink comparable-companies model (283 minutes; "0 critical, 16 warnings, 9 minor"). The reviewer's text was
pasted into the project chat on 2026-10-14; both workbooks were uploaded afterwards and audited with v0.9.0.

* **Caught + fixed**: an EAE rule reports the same cells and `eae fix` makes the change in its copy.
* **Caught**: an EAE rule reports it; a human makes the change (steps in the fix plan).
* **Not detected**: no EAE rule reports it. Most are judgments about economics, wording or sourcing; each is
  listed so the gap is visible. Nothing here is reported as a PASS.

The uploaded Walmart file is not byte-identical to the reviewed one: its Author and Last Modified By properties are
empty, while the review quotes two names.

## Walmart DCF (reviewer: 245 minutes)

| # | Reviewer finding | EAE | Status |
|---|---|---|---|
| 1 | Unlevered Cash Flow E6:I6: EBIT carries FY26 D&A only, E9:I9 adds back modelled D&A rising to 2.89% | none | Not detected: needs the economic link between two schedules |
| 2 | Capital Investment B16 persistence 0.985 drives the D&A creep | none | Not detected: judgment on an assumption's value |
| 3 | B15, B37 dead inputs; D15/D37 typed duplicates; set D15=$B$15, D37=$B$37 | D-INP-001 (B15, B37), D-INP-002 (D15 `=$B$15`, D37 `=$B$37`) | Caught + fixed (link-typed-copies) |
| 4 | Downside Cases rows 28, 35, 42, 49, 56: same D&A/EBIT mismatch | none | Not detected (as 1) |
| 5 | Downside Cases B7:J7 base row typed; link B7:G7 to B6:B11, I7 to B15, J7 to B20 | D-INP-002: B7:G7, I7, J7 with exactly those links | Caught + fixed (link-typed-copies) |
| 6 | Risk Simulation AH6:AL12005: same mismatch | none | Not detected (as 1) |
| 7 | Risk Simulation B6:M12005: 12,000 scenario inputs pasted as constants | none | Not detected: typed data blocks are skipped on purpose (a match inside one is a coincidence) |
| 8 | Forecast Assumptions B22:B27, B29, B30 referenced by no formula | D-INP-001: exactly these 8 cells | Caught (wire in or delete: a modelling choice) |
| 9 | Value Sensitivities C6:I6 typed; set F6=B20, step ±0.5% | D-SENS-001: F6, expected `='Forecast Assumptions'!$B$20` | Caught + centre fixed (tie-sensitivity-centre); the other six values stay human |
| 10 | Model Controls: H09-H10, H13-H16, V02-V05, F1A-F5E, R05-R09, R12, R14 cannot fail | F-CTL-001: 76 checks found, 49 cannot fail, 7 could not be evaluated (V03 uses YEARFRAC, which the evaluator does not implement) | Caught, except the checks the evaluator cannot compute, which are listed as not tested |
| 11 | Capital Investment E38:I39 cannot fail | F-CTL-001: E38:I38 (since the rounding-noise fix); row 39 ("PP&E cash movement test") is not recognised as a check | Partly caught |
| 12 | Investment Dashboard C22 "Zero means all checks pass" overstates coverage | none | Not detected: wording |
| 13 | Document properties Author / Last Author | I-PII-002 (submission profile) + clear-personal-properties | Not applicable to the uploaded copy (fields empty); shown on a TEST FILE |

F-CTL-001 also fails R01-R04 (`=COUNT(range)-12000`) and R13 (`SUMPRODUCT(--(range<threshold))`), which the
reviewer did not list. A +50% fault on one input cannot move a count, and need not cross a threshold, so these are
reported with every fault in the evidence: a reader can judge them in a minute.

## Walmart DCF, the `eae fix` copy (reviewer: 348 minutes, round 2)

francis sent the copy `eae fix` (v0.11) wrote of the Walmart DCF to the reviewer on 2026-10-16; it came back at
348 minutes, worse than the original's 245. The fixer had turned checks into labels and moved period exponents
and check tolerances into an input block. v0.13.0 makes remove-ineffective-checks opt-in, leaves exponents and
check literals in place, and adds four rules. A rebuild of the model by hand from the original
(/mnt/project-files/walmart-corrected/) audits with 0 findings under v0.13.0.

| # | Reviewer finding | v0.12.1 | v0.13.0 |
|---|---|---|---|
| 1 | UCF E9:I9 D&A add-back rises to ~2.9% of revenue while EBIT uses fixed margins (~2.0%): EV overstated ~$78bn | none | F-DA-001: UCF E12 and Downside Cases B29, B36, B43, B50 (REVIEW_REQUIRED, DCF only) |
| 2 | Capital Investment B15:B16 legacy depreciation persists at 98.5%/yr | none | none: judgment on an assumption's value |
| 3 | Model Controls ~38 label-only checks; Dashboard B22 shows 0 | none (the engine wrote them) | F-CTL-002: each row with an ID and description but no formula |
| 4 | C66 R14 rebuilds FY27 FCF from the same precedents | F-CTL-001 (D66 cannot fail) | F-CTL-001 |
| 5 | H07/H08 "BS equality" subtracts typed ledger inputs: relabel as a transcription check | none | none: wording |
| 6 | Risk Simulation B6:M12005 pasted constants | none | D-SIM-001: B6:M12005 |
| 7 | FA shock inputs and floors B22, B23, B25:B27, B29, B30, B63 read by nothing | D-INP-001 (exactly these) | D-INP-001 |
| 8 | Downside Cases B8:G9, I8:J9 typed | none | none: typed scenario values are not copies of one input |
| 9 | WACC shocks inconsistent (B58 +1.5% vs B24 -1.2%): use one shock set | none | none: judgment |
| 10 | FA B59:B61, B67:B69 period exponents stored twice; ^1/^2 typed | none (the engine moved them) | not reported; the fixer no longer moves exponents |
| 11 | FA B9:B11, B14, B16:B18, B28 typed ratios | none | D-INP-004: 7 of the 8 cells, each with its formula (B28 is a composite) |
| 12 | Document properties: clear author, last author, comments | not run (time budget spent by F-CTL-001) | I-PII-002: last author "Finance" in the uploaded copy |

v0.12.1 caught 2 of 12; v0.13.0 catches 6.5 (in-sample: its rules were written from this review). v0.13.0 runs F-CTL-001 last, so the security and privacy rules are no longer skipped for time on this 18 MB file. The DCF
calibration now has two cases.

## TanaLink comps (reviewer: 283 minutes)

| # | Reviewer finding | EAE | Status |
|---|---|---|---|
| 1 | Peer Quotations L24:M28 stats ignore the Include flag O9:O20 | none | Not detected |
| 2 | H9:H20 prices are modelled but A3 claims market prices | none | Not detected: labelling vs provenance (G-SRC, stage 8) |
| 3 | N9:N20 (minor) P/E unused | none | Not detected: D-INP-001 covers labelled single inputs, not computed columns |
| 4 | Integrity Tests B8, B11, B14, B19, B24, B26-B39 cannot fail | F-CTL-001 | Partly caught: B12 cannot fail; B8, B10, B11, B13, B14, B15 could not be tested in their time share; the other 30 checks (first B16) were not reached in the time limit (a 105,000-row register) and are listed as not tested, so the verdict is INCONCLUSIVE, never PASS |
| 5 | A9, A20, A28 ... (minor) labels do not match tests | none | Not detected: wording |
| 6 | Service History B18:D18 cannot fail | F-CTL-001 | Not confirmed: B18:D18 found as checks but could not be tested in their time share; listed as untested |
| 7 | B15, B17 (minor) constant rates in all 3 years | none | Not detected: judgment |
| 8 | Subscriber Forecast E19:I19 and E33:I33 repeat rows 17 and 32 | F-CTL-001 | Caught for F19:I19 and F33:I33 (cannot fail); E19 and E33 could not be tested. The fix (the reviewer's formulas) stays human |
| 9 | E26:I26 depreciation grows 9.5%; maintenance capex never depreciated | none | Not detected (as Walmart 1) |
| 10 | D13 (minor) opening AR 0 instead of 12.08 | none | Not detected |
| 11 | D18 (minor) hard-coded; D18=D17-D13 | D-INP-003: D18, expected `=D17-D13` | Caught + fixed (restore-row-formula) |
| 12 | D24 (minor) omits row 23 | none | Not detected |
| 13 | D8, D22, D26 (minor) typed copies of Model Inputs B13/B20/B23 | D-INP-002: D8, D26 | Caught + fixed for 2 of 3; D22 = 31 is not flagged because 31 is a calendar constant (days in a month), which the rule treats as too common to call a copy |
| 14 | Model Inputs B30 typed 17.4% rate: build WACC from components | none | Not detected: judgment |
| 15 | B31 typed net debt 32: split into components | none | Not detected: judgment |
| 16 | B16 94.5% vs 93.5% history | none | Not detected: judgment |
| 17 | B34 asking EV 3.1x EBITDA vs a 4x screen | none | Not detected: judgment |
| 18 | D10 ... D37 cited to a regulator sector report: re-source | none | Not tested: source verification is G-SRC-001 (stage 8, NOT_TESTED in every report) |
| 19 | Relative Valuation B36:B41 whole-year exponents, no stub period | none | Not detected |
| 20 | Capital Discipline D8:H8 depreciation not tied to capex | F-CTL-001 (D14:H14) | Partly caught: the depreciation reconciliation D14:H14 cannot fail; the missing link itself is an economic judgment |
| 21 | A19 (minor) label | none | Not detected: wording |
| 22 | Billing Register D8:E105007: 132 region/zone combinations | none | Not detected: data mapping |
| 23 | AD (minor) Included flag unused | none | Not detected: typed data columns are skipped |
| 24 | Document properties Author / Last Author | I-PII-002 (submission profile) + clear-personal-properties | Caught + fixed |
| 25 | _xlfn.SUMIFS (minor) hidden name, #NAME?: delete | C-NAME-001 + remove-broken-names | Not present in the uploaded copy (its only name is _FilterDatabase); shown on a TEST FILE |

## Music royalty securitisation, Multi-Tranche Returns (reviewer: 192 minutes, 1 critical)

Uploaded 2026-10-15 as music-royalty-catalog-securitisation-model_VALIDATED.xlsx (sha256 f91ff50e9eab...). v0.11.0
estimated 55 minutes; the reviewer priced 192. The gap had two causes: the checks on the Checks sheet return 1/0
and were not recognised as checks, and the reviewer's structural findings (scenario sizing, typed year headers,
headline status, lock-up) had no rule. v0.12.0 adds them.

| # | Reviewer finding | EAE v0.12.0 | Status |
|---|---|---|---|
| 1 | CRITICAL Annual B37/B39: purchase price uses the selected case (downside 422.9 -> 397.4, every tranche 6% smaller); fix `='Case Royalty Base'!C909*(1-i_Svc)-i_Trust` | F-SCN-001: Annual B39 recomputed per selector value: 422.88 / 422.88 / 397.35 (-6.0%), path through Inputs!E8 to Inputs!B4 | Caught (REVIEW_REQUIRED, CRITICAL for Multi-Tranche); the fix is the modeller's choice |
| 2 | C3:Q3 typed year labels; Inputs!B39 (2026) unread; `=(Inputs!$B$39+C4)&"E"` and link DS, FS, FA and Case headers | D-YEAR-001: 7 rows on 7 sheets, expected `=(Inputs!$B$39+C$4-1)&"E"` (today's labels); 4 rows ask whether period 1 is 2026 or 2027 (the reviewer's formula gives 2027E) | Caught + linked (link-period-labels keeps today's labels); the year of period 1 is a question |
| 3 | C15/C24 a single lock-up trigger sends 35% to equity | F-WF-001 (Multi-Tranche, LBO, Project Finance): Annual C29 and Debt Schedule C35 pay equity in 10-11 of 15 periods while Class A is outstanding, gated only by 'Cover trigger passed (1/0)' | Caught as a question (REVIEW_REQUIRED) |
| 4 | A4:A5 duplicate "Year" rows | D-HDR-001: Annual A5 | Caught + relabelled (relabel-duplicate-rows) |
| 5 | Checks B4, B5, B6, B8-B12, B15 cannot fail | F-CTL-001: B4, B5, B6, B8-B12 proved by algebra; B15 not reported | Partly caught (8 of 9) |
| 6 | Checks B28 overall ignores Forecast Audit; Cover!B30 should read a new overall | F-STAT-001: Cover!B30 reads Checks!B28 but not 'Forecast Audit'!B18, 'Financial Statements'!C46:Q46, 'Debt Schedule'!C37:Q37 | Caught; wire-headline-status rewrites it only when today's result is unchanged |
| 7 | FA C7:Q9 and DS C36:Q37 cannot fail; rebuild balances as roll-forwards | F-CTL-001: proved by algebra (68 checks cannot fail in all) | Caught (the rebuild is human work) |
| 8 | Further items below the screenshot (Royalty/Inputs) | unknown | Not visible: the text was cropped |

The detection rate recorded for this file (6.5 of 8) is in-sample: the rules were written from this review. v0.11.0
caught about 1.5 of 8. Expect a lower rate on the next Multi-Tranche file.

## What the minutes say

| File | Reviewer | Engine before | Engine after `eae fix` | Reviewer-style count before -> after |
|---|---|---|---|---|
| Walmart DCF | 245 | ~83 | ~76 | ~115 -> ~95 |
| TanaLink comps | 283 | ~94 | ~76 | ~100 -> ~95 |
| Music royalty securitisation (v0.12.1) | 192 | ~193 | ~158 | ~145 -> ~105 |

All engine minutes are estimates. The engine sees well under half of what the reviewer priced: the rows marked
"Not detected" are mostly economics, sourcing, valuation mechanics and wording, which a person must judge. No
estimate was tuned to land under 30 minutes, and neither file is under 30 after the fix. See
[time-budget.md](time-budget.md#6-the-submission-reviewers-criteria-v090).

Limits seen on these files: `eae fix` on the Walmart workbook peaks at about 11.4 GB of memory (planning on the
original); on TanaLink, F-CTL-001 tests 28 of 58 checks within its time limit and lists the rest.
