# Financial checks (stage 5, first increment)

Three rules, all working on the formulas and values in the file. Labels only decide *where to look*; every finding
rests on a computation the evidence lets a reviewer repeat.

## F-CTL-001: can the model's checks actually fail?

A check is a formula that compares two quantities (`=A=B`, `=ABS(A-B)<tol`, `=IF(ROUND(A-B,2)=0,"OK","Error")`,
a bare difference) and is either labelled as a check (row label or column header: check, control, reconciliation,
balanced, out of balance, balance check, difference, error, ...) or returns an OK/Error-type string from an `IF`.
Since v0.9.0 "balance" on its own does not make a check: "New receivable balance" is an account balance, and a
register column headed "Receivable balance" is data (14 false failing checks on a reviewed comps model). A string compared as data
(`="TRUE"<>B16`, found in the real corpus) is not a check.

Since v0.12.0 a 1/0 flag (`=IF(ROUND(A-B,6)=0,1,0)`, `=IF(cond,0,1)`) on a sheet named Checks, Controls, Tests,
Integrity, Reconciliation or Errors is a check, with its polarity read from the sheet's legend ("1 = pass") or, without
one, 1 = pass when the 1 branch is taken on an equality or bound (`IF(...=0,1,0)`) and 1 = error for `<>` or the reversed form. A check that reads a whole simulation is no longer evaluated in the algebra pass
(evaluating it alone could use the time of dozens of small checks); it is tested last, and listed as not tested if
the time runs out, which the fix plan charges as review work.

For each check, in this order:

1. **Self-comparison**: the two sides are the same cell. Verdict *equivalent*.
2. **Copy**: both sides are bare references that resolve, through chains of `=Sheet!B9` copies, to the same cell.
   Verdict *copy*: it can only fail if someone overwrites a copy formula.
3. **Currently failing**: the check already reports an error, so it has shown it can fail (F-CHK-001 reports it).
   A business-test outcome the formula returns (BREACH, CASH SHORTFALL) also shows the test can change.
   **Not applicable here**: the check returns its own `N/A` outcome (`IF(debt=0,"N/A",...)`), so it is counted, not
   fault-tested, in that period (verdict *inactive*, v0.8.0).
4. **Algebra (v0.11.0)**: every linear formula the sides read (references, `+ - * /` by constants, `SUM` over at
   most 64 cells) is written out. When both sides come to the same sum of the same cells, differing at most by a
   constant such as a tolerance, the check gives the same answer for every input value. Verdict *equivalent*,
   proved without fault injection. This pass runs on every check before any fault is injected (a check passing
   today only), so the checks that need faults get the time. Examples from the TanaLink comps model: a receivables
   roll-forward check `E13+E16-E14-E15-E17` where `E17 = E13+E16-E14-E15`, an FCFF bridge, and every
   `IF(ABS(that)<0.000001,"PASS","REVIEW")` status on them.
5. **Fault injection**: each side is evaluated separately with the built-in evaluator, recording every cell it
   reads. Faults go into *inputs* only (constants and blanks, never formula results): one at a time, raised by 50 %
   (at least +1), and lowered by the same amount when raising changed nothing (v0.8.0: a minimum-balance or covenant
   test only reacts in one direction), on an in-memory override; the check is recomputed. Inputs read by only one side are tried first
   (up to 8 per side), then inputs read by both sides (up to 8).
   * Some fault changed the result: *effective*.
   * None did, and both sides read exactly the same inputs: *equivalent* (two computations of the same quantity,
     e.g. `Total assets - (Cash + Receivables)` where Total assets is `=Cash + Receivables`).
   * None did otherwise: *ineffective* (typically a tolerance wider than the amounts compared).

   A change smaller than floating-point noise on the compared amounts (1e-9 of the largest side, e.g. 1e-12 on
   13,500) is not a detection (v0.9.0). Before this, `E7-E36-E37` with `E7 = SUM(E36:E37)` passed as effective.

   Which faults (v0.11.0): inputs are taken spread across a register (not its first rows, which in a register
   sorted by year are all one year), one per distinct value of a column, and a fault counts toward the 8 only if
   it changed some formula the check reads or is read directly by one. Before this, a count of 2024 rows checked
   against a planned total was called ineffective because all 16 faults landed on 2023 rows.

   Speed (v0.9.0): all checks share one evaluator, which records what each formula reads; a side's inputs come from
   those records, and a fault recalculates only the formulas that read the faulted input. Since v0.11.0 a cached register column the fault
   reaches in a few cells is copied with just those cells recalculated, instead of being read again in full. Tests compare every
   fault's result with a fresh full evaluation. Each check gets a fair share of the rule's time (90 s, or a third of
   the audit's remaining budget when larger); a check whose share runs out before every planned fault ran is
   *untestable* with that reason, never effective.
Equal input sets alone never decide *equivalent*: `B1*B2 = B1+B2` reads the same inputs but a fault separates the
sides, so it is effective (there is a test for this).

FAIL: equivalent, copy or ineffective checks, and OK-type text typed as a constant next to check formulas. WARN: an
effective check whose tolerance exceeds 1 % of the compared amounts, or typed status text in a row or column labelled
as a check. INCONCLUSIVE: a check that could not be evaluated or ran out of time. Checks never reached in the rule's time are
counted in the message with the first one's location, whatever the status (v0.9.0; before, only the first 60 were
analysed and a FAIL did not say so).
NOT_APPLICABLE: no check formulas found (an unlabelled check is not recognised; the message says so).

Every fault is listed in the evidence (cell, original value, injected value, the check's result, detected or not),
so the experiment can be repeated by hand in Excel on a copy. The file is never written.

## F-CHK-001: do the model's own checks report errors?

The stored result of each check found above (recomputed for confirmation) is read as OK, failing or unknown: OK/Error
text, TRUE/FALSE with the comparison's direction (`=` TRUE is OK, `<>` TRUE is an error), zero differences. Unknown
results make the rule INCONCLUSIVE, never PASS.

v0.8.0, from a real project-finance model and a gold-standard model:

* `IF(x<tol,"True",x)`: a result other than the OK text came from the other branch, so it is failing (a balance
  sheet off by 1.0 showed `1.0` and used to be "unknown").
* `IF(ABS(d)<1e-6,0,a-b)`: every outcome is zero or a difference, so 0 is OK.
* `N/A` (and NA, n.a., -) counts as *not applicable* only when the formula itself returns that text; it is
  counted in the message. If every check is N/A the rule is NOT_APPLICABLE.
* A business-test outcome the formula returns (BREACH, CASH SHORTFALL, LOCK-UP, DEFAULT ...) is a result of the case
  modelled, not an integrity error: listed for confirmation as WARN.

## F-FIN-001: are the statements internally consistent?

Line items are found where a header row has three or more increasing periods (years 1990-2100, FY labels,
period-end date serials) and a text label sits to the left of the period columns. The values used are what a reader
sees: constants and stored formula results. A unit caption above the header ("USD 000", "$m", "in millions") scales a
block to base units before it is compared with another block.

| Identity | Lines it needs |
|---|---|
| Total assets = Total liabilities and equity (or Total liabilities + Total equity) | in the same block |
| Closing cash = Opening cash + Net change in cash | in the same block |
| Opening X = previous period's closing X | "Opening X" with "Closing X" in its block, or a line labelled "X" elsewhere (matched by period), or (v0.8.0) the closing line its own formulas link to: most periods read one row of the previous column (`=C15`) and that row is labelled Closing/Ending |
| Balance-sheet cash = cash-flow closing cash | matched by period; the closing-cash line in the same block, else on the same sheet, else the workbook's only one (v0.8.0: a workbook with peer companies' statements on other sheets is never paired across entities; that is reported as not identified) |
| Retained earnings = previous + net income - dividends | net income and dividends from the same block or sheet; either sign convention for dividends. A gap with no dividends line identified is reported as untested, not as a failure (buybacks or unnamed distributions explain it) |

Tolerance: 1e-6 relative. A failure lists the identity, period, both totals, the difference, every cell on both sides
(formula or typed constant, with the block's unit) and a hint when the sides differ by a sign flip or a factor of
1,000 / 1,000,000. Failures are grouped by identity and difference (v0.8.0): a balance sheet off by exactly -1.0 in
every period is one root cause, listed first with its cells and then its other periods. A statement that is only
partly identified (e.g. total assets without total liabilities and
equity) is listed and keeps the rule INCONCLUSIVE; no recognised statement line at all is NOT_APPLICABLE with the list
of recognised labels.

## Validation

* `fixtures/synthetic/valid_three_statement.xlsx` (TEST FILE): a balanced income statement, balance sheet, cash flow,
  receivables schedule and a summary in USD 000, with one effective balance check. All three rules PASS; every stored
  value was computed in plain Python independently of the evaluator, and E-REC-001 reproduces all 75.
* `fixtures/synthetic/finance_defects.xlsx` (TEST FILE): the same model with the planted defects in
  `fixtures/synthetic/README.md`; each is reported at the planted cells and nowhere else (`tests/test_finance.py`).
* Real corpus (104 public workbooks, none a financial model): two false positives found and fixed (a string compared
  as data taken for a status check; period rows without statement lines reported INCONCLUSIVE instead of
  NOT_APPLICABLE). All three rules are now NOT_APPLICABLE on every corpus file.

## Limits

* Discovery is by label and layout. Checks without a check-like label or OK/Error output, statements with unusual
  labels, and periods running down rows are not tested.
* Faults are +50 % on single inputs. A check guarded by caps or MIN/MAX logic may absorb them; the evidence lists
  every fault so this can be judged.
* Dependencies are traced along the paths evaluated with the file's values; a branch of an `IF` not taken is not
  traced.
* No real financial model with known defects has been audited yet; detection rates on real models are unmeasured.
