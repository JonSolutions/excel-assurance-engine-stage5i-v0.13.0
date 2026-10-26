# Recalculation (E-REC-001): how the evaluator was validated

The built-in evaluator (`src/eae/evaluator.py`) implements 145 functions and every operator, but only where it can
reproduce Excel exactly. Anything else raises `Unsupported` and is counted, named and reported; it is never guessed.

## Ground truth: values Excel computed

The 104-file real corpus (Apache POI test data, mostly saved by Excel) stores 13,353 formula results that Excel
calculated. Every formula cell was evaluated and compared with Excel's stored value (numbers within 1e-9 relative).

| Mode | Reproduced exactly | Refused (unsupported) | Wrong |
|---|---|---|---|
| Full recalculation (precedents recalculated too) | 12,773 | 580 | **0** |
| Stored-input mode used by E-REC-001 (other formulas read at their stored values) | 12,791 | 562 | **0** |

`FormulaEvalTestData_Copy.xlsx` alone exercises ~200 functions and operators in 1,295 formulas, including Excel quirks
the evaluator had to learn from Excel's own results (and now has tests for): the 1900 leap-year bug (`DAY(0)` is 0,
`MONTH(0)` is 1), implicit intersection across sheets, unary plus not coercing (`=+""` is `""`), `MODE` rejecting a
blank single-cell reference, `SUMPRODUCT` of single cells returning `#VALUE!` for text, `SUMX2PY2` pairing arrays by
cell count rather than shape, totals-row structured references, and `T()` of a range reading its first cell.

The largest refusal groups: multi-cell array formulas (40), `TODAY()` (20, excluded on purpose: any stored date is
legitimate), 3-D references (16), unimplemented functions such as `DOLLAR`, `NPER`, `MDETERM`, and exotic `TEXT`
format codes (fractions, conditional sections).

Risk of overfitting: the quirks above were fixed against this corpus, so the corpus agreement alone could flatter
the evaluator. Two further checks address that.

## Held-out check: differential fuzzing against LibreOffice

`tools/differential_fuzz_libreoffice.py SEED N [numeric]` builds a workbook of N random formulas (50 functions,
nested, mixed types) over random inputs, recalculates it in LibreOffice, and compares. Six runs of 400 formulas
(seeds 1-3 mixed, 11-13 `numeric`): 2,186 of 2,400 agree (91 %), 34 refused, 180 disagree. About 100 of the 180 were
reviewed by hand; every one reviewed is a documented LibreOffice difference, not an evaluator bug. The rest were not
individually reviewed, so this is supporting evidence, not proof:

* LibreOffice has no boolean type (`ISNUMBER(TRUE)` is TRUE there, `"a"&TRUE` is `a1`, `FALSE<10` is TRUE). Excel
  orders number < text < boolean.
* Different error codes for the same failure (`CEILING(2,-1)`: Excel `#NUM!`, LibreOffice `#VALUE!`; `LOG(-1)` the
  same), and `0^0` (Excel `#NUM!`, LibreOffice 1).
* `MONTH(0)` (Excel 1, LibreOffice 12); text numbers typed as arguments (`SUM(1,"1.5")` counts in Excel).
* Excel's exact `MATCH` does not equate the text "1" with the number 1; LibreOffice does.

## How E-REC-001 combines the two engines

| Built-in evaluator | LibreOffice | Result |
|---|---|---|
| differs from stored value | also differs (or not run) | **FAIL**, with formula, stored inputs, both values |
| differs from stored value | reproduces the stored value | INCONCLUSIVE (the engines disagree; not reported as a defect) |
| cannot evaluate | reproduces the stored value | verified ("confirmed by LibreOffice") |
| cannot evaluate | differs, and its inputs agree | **REVIEW_REQUIRED** (LibreOffice is not Excel) |
| cannot evaluate | differs only downstream of another difference | not verified |
| cannot evaluate | not run / known LibreOffice divergence (TEXT, DOLLAR, ADDRESS, SUBTOTAL, AGGREGATE, AVERAGEA, CELL, INFO; external links; add-ins) | not verified |

Any unverified cell makes the rule INCONCLUSIVE. Cells using TODAY/NOW/RAND-type functions are excluded and counted
in the message, because any stored value is legitimate.

Each formula is checked against the values the file stores for its inputs, so a stale input is reported once at its
root, with the number of formula cells that read it, instead of once per dependent cell.

A test (`test_engines_disagreeing_downgrades_a_builtin_finding_to_inconclusive`) injects a deliberate evaluator bug
and checks that LibreOffice's agreement with Excel's stored value prevents a false FAIL.

## LibreOffice isolation

A private copy in a fresh temporary directory; a throw-away profile that forces recalculation on load, disables
macro execution and never updates links; an empty network namespace (`unshare -rn`) when the kernel allows it, and
otherwise the engine is skipped for any workbook with external links, data connections, web functions, DDE or
external relationships; its own address-space limit; the process group is killed at the time limit. The original
file is never opened by LibreOffice. Disable with `"second_engine": "off"` in a profile.

## Corrections after release

* **v0.5.2: SUMPRODUCT arguments.** Excel evaluates SUMPRODUCT's arguments as arrays in every formula. Earlier
  builds applied implicit intersection to comparisons inside it, so `=SUMPRODUCT((A1:A10=5)*B1:B10)` gave 0 instead of
  the sum. No corpus file uses that pattern, which is why the corpus agreement did not catch it; a real model would
  have received a false E-REC-001 FAIL. Fixed, with tests for the pattern on bounded and whole-column ranges.
* **v0.5.2: whole-column ranges.** SUMIF/COUNTIF-family functions now read only the used area of whole-column
  ranges and count the blank remainder arithmetically; element-wise array results share their blank rows; the range
  cache is bounded by cells held, not by entries (a model with a few hundred distinct whole-column ranges could hold
  gigabytes before). Array operations over more than 2,000,000 cells are refused (Unsupported), not built.
* **v0.5.3: memory at 16 MB scale.** A 22 MB workbook (2.4 million cells, 99 MB of XML) peaked at 1,120 MiB:
  cells were held under tuple keys (~189 bytes each, now ~137), line-item discovery indexed every cell, and the
  LibreOffice cross-check kept a second complete formula model when only its recalculated results are compared.
  The same audit now peaks at 810 MiB.
* **v0.6.0: any file size.** Sheet parts above 8 MiB are streamed from the compressed input instead of held; the
  worker's memory limit is 85% of available memory instead of a fixed 4 GiB; the formula model is sized to that
  budget. Found while doing this: a workbook with more formula cells than `max_formula_cells` used to come back with
  an empty formula model, and several D-rules then said "The workbook contains no formula cells" (NOT_APPLICABLE).
  Over the limit (or over the budget) the formula model is now not built and
  every rule that needs it is NOT_TESTED with the count and the limit.
* **v0.8.0: two real models.** Found by auditing a project-finance model and a gold-standard valuation model:
  * **IRR** is implemented (Newton's method from the guess, at most 20 steps as Microsoft documents; a series that
    does not converge is not verified rather than called #NUM!). It matches Microsoft's documented examples, and all
    161 IRR-dependent results in the project-finance model are now recalculated in-house.
  * **FILTER** is implemented, with its arguments evaluated as arrays, and scalar functions such as LN and EXP apply
    element by element inside array contexts (`SUMPRODUCT(LN(1+FILTER(...)))`).
  * **Errors stored as text.** Excel stores a formula's error result as `t="e"`; some applications store it as text
    (`t="str"` with `#NAME?`). Those values are now read as the error the cell shows, so a chain of `#NAME?` is
    compared as errors, not as text in arithmetic (which gave `#VALUE!` and 514 false mismatches). A formula that
    really returns the text `#N/A` still matches. `#ERROR!` is not an Excel value and is not verified.
  * **`_xlws.FILTER` without `_xlfn.`** (Excel stores `_xlfn._xlws.FILTER`) and any other post-2007 function
    without its prefix are no longer evaluated: Excel shows `#NAME?` until the formula is re-entered, other
    applications compute it, so the cell is not verified and D-FN-002 reports the cause (which `eae fix` corrects).
  * **LibreOffice `#NAME?` confirms nothing.** LibreOffice 24.2 does not know FILTER and returned `#NAME?`, which
    matched the stored `#NAME?` and counted as corroboration. A LibreOffice `#NAME?` is now never a confirmation.
  * **Stored precision.** One model's results were saved with 10 significant digits (Excel writes up to 17). When
    80 % of a file's non-integer results have at most N digits (8 <= N <= 12) and a fifth have exactly N, results
    with at most N digits are compared within 10^-(N-4) relative, and the message counts them. Full-precision files
    keep the 1e-9 comparison.
