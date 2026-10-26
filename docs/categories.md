# Model categories (`--category`, v0.12.0)

The submission reviewer files every model under one of eight categories. `eae audit` and `eae fix` take the same
list:

```
eae audit model.xlsx --output out/ --category multi_tranche
eae fix   model.xlsx --output out/ --category "Multi-Tranche Returns"
```

| Category | `--category` | Category-specific rules | Calibration cases |
|---|---|---|---|
| DCF | `dcf` | F-DA-001 (v0.13.0) | Walmart DCF (245 min, 13 findings); its `eae fix` copy (348 min, 12 findings) |
| Operating Model | `operating` | none yet | none: pooled from all cases |
| LBO | `lbo` | F-WF-001 | none: pooled |
| Comps | `comps` | none yet | TanaLink comps (283 min, 25 findings) |
| Project Finance | `project_finance` (`pf`) | F-WF-001 | none: pooled |
| Multi-Tranche Returns | `multi_tranche` | F-WF-001; F-SCN-001 is CRITICAL | music royalty securitisation (192 min, 8 findings) |
| Dataroom Summary | `dataroom` | none yet | none: pooled |
| Other | `other` | none | pooled |

The default, `auto`, scores each category by the distinct signal words found in sheet names (counted three times)
and text labels. It picks a category only when its score is at least 6 and at least 1.5 times the runner-up's;
otherwise the file is filed as Other. The report's `category.detection` shows the scores and the words found, so a
wrong guess is visible; pass `--category` to override it.

## What the category changes

1. **Rules.** A rule listed under a category runs only for that category and reports NOT_APPLICABLE elsewhere
   (with the reason). Every other rule runs for every category.
2. **Severity.** A category may raise a rule's severity (Multi-Tranche: a deal sized on the selected scenario is
   CRITICAL, as the reviewer rated it). A profile's own severity override still wins.
3. **Checklist.** The reviewer's checklist items for the category that no rule checks (economics, sourcing,
   wording) are printed in the report under `category.checklist_not_checked` so the gap is explicit.
4. **Calibration of the estimate.** From the category's reviewed files: how many of the reviewer's findings the
   engine reported, and how many minutes the reviewer priced per finding. The fix plan then adds the findings the
   engine is expected to miss, at the reviewer's rate (`fix_plan.calibrated`). This only ever widens the estimate.
   A category with no reviewed file uses all cases pooled, and says so. With one to three files per category this is
   an inference, not a measurement.

## Honesty rules (all categories)

* A check that was not tested (time limit, unsupported function) is charged as review work, never dropped.
* A rule that ends INCONCLUSIVE or REVIEW_REQUIRED is charged as judgement work; judgement widens the range
  (`human_minutes_range`), it never narrows it.
* Rules not implemented for the file are listed in `not_covered`, with no minutes: a reviewer may find work there.
* Numbers are never tuned to land under 30 minutes; every figure is an estimate.

## Adding a category or a case

Add a `Category` (or a `Case` to an existing one) in `src/eae/categories.py`:

```python
NEW = Case("model.xlsx", reviewer_minutes=150, reviewer_findings=9, engine_detects=4.5, engine_version="0.12.0",
           note="docs/reviewer-findings.md: caught 1, 3, 4, 7; partly 9")
Category("lbo", "LBO", signals=(...), checklist=(...), rules=("F-WF-001",), cases=(NEW,))
```

`engine_detects` counts a partial catch as 0.5. Record the mapping in [reviewer-findings.md](reviewer-findings.md)
so the number can be checked. A new category-specific rule is a normal rule (see `src/eae/rules/`) whose id is
listed in the category's `rules`.
