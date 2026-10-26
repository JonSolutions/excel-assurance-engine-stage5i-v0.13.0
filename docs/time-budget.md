# Time-budget criteria: when a workbook is "fixable in 30 minutes"

Every audit report carries a fix plan (`fix_plan` in report.json, `FIX PLAN` in the text output). This page
sets out the criteria behind its minute estimate and its 30-minute verdict, and how they were calibrated.

**All minutes are estimates, not measurements.** They are the engine's per-finding-type judgement of how long
an analyst who knows the workbook needs in desktop Excel. Expect roughly ±50%. Judgment items (finding out
*why* a check fails) vary the most.

## 1. What is counted

| Criterion | Rule |
|---|---|
| Only open findings | FAIL, WARN and REVIEW_REQUIRED results count. A PASS costs nothing. NOT_TESTED or INCONCLUSIVE results are listed under `open_checks`: they are never counted as zero-minute "fixed", and they stop the plan from saying "no errors". |
| Automatic fixes cost 0 minutes | A finding `eae fix` removes and then verifies (re-audit plus an independent diff) costs nothing. If verification drops the fix class, its findings return to the human total. |
| A file that must be rejected has no estimate | A hostile or broken package (zip-slip, encrypted, not a workbook) gets `within_budget: null` and a "get a clean copy" instruction, not a minute figure. |
| Minutes per finding type | `base + per × root causes`, rounded up. The table is `eae.remediation.FIXES` (listed in fix-plan.md). |
| Verdict | `within_budget` is true when the human total is 30 minutes or less. It covers every open finding, warnings included. |

## 2. What a root cause is (the main driver)

The plan counts **things to fix**, not cells. These all count as one root cause:

- one formula copied to many cells (the same R1C1 formula in a run of cells);
- one run of adjacent cells with the same finding (a row of typed zeros);
- one statement identity off by the same amount in every period (the balance sheet off by 1.0 in each of 25 years);
- one hard-coded number typed in many formulas (the start year 2027 in 2,700 cells is one input cell to add);
- **one error origin**: the first cell in a chain whose inputs are not errors. Every cell downstream of it clears
  on recalculation once the origin is fixed (new in v0.8.0, see D-ERR-001).

## 3. One cause is charged once (new in v0.8.0)

A defect often shows up under several rules. The plan charges it under the rule whose fix removes it, and the
other rules show `estimate_note` saying where the item is charged:

| Shows up as | Charged under | Why |
|---|---|---|
| A model check (F-CHK-001) that shows an error value (#NAME?, #DIV/0! ...) | D-ERR-001 | Fixing the error origin fixes the check. |
| A model check that compares the same rows as a failing statement identity (F-FIN-001) | F-FIN-001 | Example: a balance-sheet check that reads Total assets and Total L+E. |
| An error origin that is #NAME? while D-FN-002 (missing `_xlfn.` prefix) is open | D-FN-002, usually automatic | The prefix fix makes Excel recognise the function. |
| An error origin that is #REF! or #ERROR! while D-REF-001 is open | D-REF-001 | It is the same deleted reference. |
| An error origin that is #NAME? when D-FN-001 and D-FN-002 pass (every function known and stored correctly) | E-REC-001 (recalculate in Excel) | The stored result is stale; the formula is fine. This is what is left after `eae fix` adds the prefixes. |

The finding stays in the plan with its cells listed. Only its minutes move.

## 4. False positives removed (verified against the gold model)

Each change below was checked cell by cell against the gold-standard workbook you sent before the rule was
changed:

| Rule | What was wrong | Now |
|---|---|---|
| F-FIN-001 | The model's balance-sheet cash ($MM) was compared with the cash-flow statement of a peer company on another sheet (in dollars). This made 102 failures out of nothing. | Lines are paired within the same block, then the same sheet, and across sheets only when the workbook has a single closing-cash line. Otherwise the pairing is reported as not identified, not as a pass. |
| F-FIN-001 | Retained earnings that moved by more than net income were failed when no dividends line had been found. Buybacks or unnamed distributions explain such gaps. | Reported as untested ("no dividends line identified"), not as a defect. When a dividends line exists, the test runs as before. |
| D-PAT-001 | A row that is the same formula across all periods was flagged because it differs from the rows above and below it. Those rows are separate line items. | It is counted in the message, not flagged. A single cell that breaks its own row is still flagged. |
| D-ERR-001 | 2,852 error cells were costed as 29 root causes, though most inherit an upstream error. | The rule finds the origins: 11 formulas. Four of these are #DIV/0! formulas the plan charges under D-ERR-001. |

## 5. Calibration against the gold model and Ormat (v0.8.0)

The gold model was described as fixable in 30 minutes or less. Ormat is the project-finance model. Both runs
are the same engine version on the same files; minutes are what remains after `eae fix`.

| | Gold (v0.7.0) | Gold (v0.8.0, after fix) | Ormat (v0.7.0) | Ormat (v0.8.0, after fix) |
|---|---|---|---|---|
| Human minutes (estimate) | 3,185 | ~142 | 10,692 | ~22 |

The remaining gap between the engine's gold figure and "30 minutes" is the warnings: hard-coded numbers
(D-HC-001), volatile functions (D-VOL-001) and pattern breaks. Each was checked and is real. They are
best-practice findings, though, and a reviewer may not count them. The engine keeps them in the total (the
conservative choice) and lists them in `drivers`, so a reader sees what the minutes are made of.

## 6. The submission reviewer's criteria (v0.9.0)

The 245- and 283-minute rejections came from an external submission reviewer whose feedback is now in hand. Its
criteria, as far as two reviews show them:

| Criterion | What the reviewer does | What the engine does |
|---|---|---|
| Unit of work | One finding per issue per place ("B22:B27, B29, B30", "Model Controls C6:C67"), however many cells | Root causes (section 2); the reviewer-style count groups by rule and sheet |
| Price | Not published. "0 critical, 16 warnings, 9 minor" = 283 minutes fits 15 min per warning and 5 per minor (285); inferred from one review, labelled as such | `fix_plan.reviewer_style`: that count at those prices, beside the engine's own estimate, never replacing it |
| Budget | 30 minutes; above it the model is denied | Same 30 minutes (`within_budget`) |
| What it reads | Economics (EBIT vs D&A across schedules), sourcing, labels and wording, dead and duplicated inputs, typed sensitivity axes, checks that cannot fail, document properties, broken names | The last five are rules now (D-INP-001/002/003, D-SENS-001, F-CTL-001, I-PII-002, C-NAME-001); the rest are listed as not detected in [reviewer-findings.md](reviewer-findings.md) |

Results on the two uploaded files (v0.9.0, submission profile, minutes are estimates):

| File | Reviewer | Engine before fix | Engine after `eae fix` | Reviewer-style count before -> after |
|---|---|---|---|---|
| Walmart DCF | 245 min | ~83 min | ~76 min (11 changes: 10 typed copies linked, 1 sensitivity centre tied) | ~115 (6 warnings, 5 minor) -> ~95 (5 warnings, 4 minor) |
| TanaLink comps | 283 min | ~94 min | ~76 min (10 changes: 2 author fields, 2 typed copies, 1 saved path, 1 row formula, 4 stored results) | ~100 (5 warnings, 5 minor) -> ~95 (5 warnings, 4 minor) |

Neither file gets under 30 minutes after the fix, and the engine does not claim it does. The largest remaining driver
in both is F-CTL-001 (checks that cannot fail: Walmart ~30 min, TanaLink ~55 min), which needs a person to write an
independent test for each. On TanaLink, F-CTL-001 could test 28 of its 58 checks inside its time share (the
Billing Register has about 105,000 rows); the other 30 are listed as not tested, so its result is INCONCLUSIVE,
not PASS.

**The gap, honestly.** The engine's totals are lower than the reviewer's mainly because it does not detect the
reviewer's largest items: economic mismatches between schedules, re-sourcing, valuation mechanics (stub
periods, WACC build) and wording. Those are judgment findings worth 15 minutes or more each in the review. They
stay out of the engine's total because the engine cannot see them, not because they are cheap; every report says
so through its NOT_TESTED lines (G-SRC-001, F-VAL-001). No price was tuned to bring a total under 30 minutes.

### v0.10.0: what `eae fix` now does on its own

v0.10.0 adds three fix classes for the findings that dominated the v0.9.0 totals (D-HC-001, D-INP-001, F-CTL-001;
see [fix-plan.md](fix-plan.md)). The criteria and prices above are unchanged; totals fall only because the copy has
fewer findings, each proved by the re-audit and `eae diff`.

| File | Before fix | After v0.9.0 fix | After v0.10.0 fix | What is left |
|---|---|---|---|---|
| Walmart DCF (uploaded, v0.9.0-fixed copy) | ~83 min | ~76 min | ~3 min (36,168 changes) | D-PAT-001: 'Investment Dashboard'!B37 differs from its neighbours (a person decides whether that is intended). F-CTL-001 INCONCLUSIVE: 4 checks reading the 12,000-row simulation could not be fault-tested in time |
| TanaLink comps | ~94 min (v0.9.0), ~109 min (v0.10.0: more checks testable now YEARFRAC and PERCENTILE compute) | ~76 min | ~68 min (63 changes) | F-CTL-001 ~65 min: 13 checks that cannot fail and that another result depends on (the Integrity Tests sheet reads them) or that are the only reader of an input, so a person must rewrite them; 23 more not tested in the time limit. D-PAT-001: 'Relative Valuation'!B19 |

TanaLink stays above 30 minutes: its checks feed a summary sheet, so removing them would change other results, and the fixer refuses that.

Under 30 minutes does not mean error-free. The verdict of the fixed Walmart copy is INCONCLUSIVE, not PASS, and the
reviewer's judgment findings (economics, sourcing, valuation mechanics, wording) are still not detected. Two of the
three classes are choices the owner may reverse: the new inputs block carries auto-written labels to rename, and
removed checks could instead be rewritten against an independent source (`eae fix --skip remove-ineffective-checks`).

### v0.11.0: checks proved by algebra

F-CTL-001 now proves a check unable to fail by writing out the linear formulas both sides read (see
[finance-checks.md](finance-checks.md)), spreads faults across registers, and counts a fault only if it reached a
formula the check reads. On TanaLink all 58 checks are now assessed (v0.10.0: 23 not tested in time), which raised
the honest before-fix total and let `eae fix` remove 41 checks that cannot fail, with their PASS/REVIEW statuses.

| File | Before fix | After v0.11.0 fix | What is left |
|---|---|---|---|
| Walmart DCF (original upload) | ~88 min | ~3 min (36,166 changes) | D-PAT-001 'Investment Dashboard'!B37. Verdict INCONCLUSIVE: 14 checks reading the 12,000-scenario simulation could not be fault-tested in time; F-FIN-001 could not assemble a statement |
| TanaLink comps | ~164 min | ~8 min (99 changes) | F-CTL-001 'Integrity Tests'!B17 (a 4x-25x plausibility screen no +/-50 % fault moves; keep or tighten); D-PAT-001 'Relative Valuation'!B19 (price per share, intended). Verdict FAIL because of B17 |

### v0.12.0: what the engine could not see is charged, not dropped

On the music royalty securitisation model v0.11.0 estimated 55 minutes and the reviewer priced 192. Two causes:
the 1/0 checks on its Checks sheet were not recognised (so the checks that cannot fail there were invisible), and
two checks that read the 2,100-trial simulation used up F-CTL-001's time before the small checks were tested, and
the untested ones cost nothing in the plan. v0.12.0:

* tests checks cheapest first and charges every check not tested (3 minutes per root cause, judgement);
* charges INCONCLUSIVE and REVIEW_REQUIRED results as judgement work (5 + 3 per item, 10 for a rule that ran out
  of time) and reports `human_minutes_range` = [total - judgement/2, total + judgement], raised to the category's
  calibrated total;
* adds the reviewer's structural findings as rules (D-YEAR-001, D-HDR-001, F-STAT-001, F-SCN-001, F-WF-001);
* calibrates by model category (see [categories.md](categories.md)): the findings the engine is expected to miss
  in that category are added at the reviewer's minutes per finding.

No number was tuned to land near the reviewer's figure or under 30: the minutes per finding type are the same table
as before plus the new types. Result on the music model (estimates): ~193 minutes, range 121 to 337, calibrated total about 289.

## 7. Reading a plan

- `human_minutes_estimate`: the total, in estimated minutes.
- `within_budget`: true, false, or null for a rejected file.
- `drivers`: human findings by estimated minutes, largest first, with each one's share of the total. Fixing
  or automating these first is the fastest way under 30 minutes.
- `budget_plan`: which findings, or which part of a finding type, fit inside 30 minutes, ranked by risk
  removed per minute.
- `statement`: one paragraph in plain words. It never says "no errors" unless a fresh audit says PASS.
