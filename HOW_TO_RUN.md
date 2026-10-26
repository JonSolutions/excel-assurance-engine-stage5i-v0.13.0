# How to run

Needs Python 3.12 or newer. LibreOffice is optional (second recalculation engine; skipped when absent).

## 1. Set up (once)

Linux / macOS:

    python3 -m venv .venv && . .venv/bin/activate
    python -m pip install --upgrade pip
    pip install -e ".[test]"

Windows PowerShell:

    py -3.12 -m venv .venv; .\.venv\Scripts\Activate.ps1
    pip install -e ".[test]"

`.[test]` adds pytest, hypothesis, jsonschema and openpyxl for the test suite; to only run audits, `pip install -e .`
is enough. If pip reports "No matching distribution found" for a package, check that pip can reach PyPI
(`pip download hypothesis -d /tmp/x`) and that no `pip.conf` points at a mirror without it.

## 2. Check the install

    eae doctor            # versions, LibreOffice found or not, isolation available
    eae self-test         # audits the built-in synthetic TEST FILES and compares with expected verdicts
    python -m pytest      # the full test suite (about 2 minutes)

## 3. Audit a workbook

    eae audit model.xlsx --output reports/

Open `reports/<name>-<sha12>/report.html`. Every FAIL lists its evidence; every check that could not be performed
is listed as NOT_TESTED or INCONCLUSIVE. The workbook is opened read-only and never modified.

Large workbooks need nothing special: the memory limit is taken from the memory your machine has free (85% of it),
large sheets are streamed rather than loaded, and the time allowed grows with the file size. `--verbose` prints the
limit it chose, why, and the memory used by each stage. On WSL, Linux sees only the memory WSL is given (by default
half of Windows' RAM); raise it in `%UserProfile%\.wslconfig` if needed.

If a check could not run within the budget, the report says so on that check (NOT_TESTED or INCONCLUSIVE with the
reason). To give it more room, or if the worker still runs out of memory, run with an explicit limit and send the
`--verbose` output if it still fails:

    eae audit model.xlsx --memory-mb 8192 --verbose

The package and security checks are still reported when the full audit cannot finish (light mode); the result is
never a pass.

## 4. Fix what can be fixed safely

The end of every audit lists a fix plan: what to change in which cell, an estimate of the minutes it takes, and
whether the rest fits in 30 minutes. To let the engine do the safe, mechanical part:

    eae fix model.xlsx --output fixed/

It writes `fixed/model.fixed.xlsx` (your original is never touched), `fixed/model.fix-log.json` (every change,
before and after), and `fixed/after/` (the audit of the copy). Each fix is kept only if the re-audit shows its
finding gone and nothing else worse. What is left is listed with steps for you. Read docs/fix-plan.md for exactly
which changes are made automatically.

More: `eae audit --help`, `eae fix --help`, `eae trace`, `eae diff`, `eae rule-list`, `eae explain <RULE-ID>`, and README.md.
Without installing, run `python main.py <command>` from this folder (needs `pip install defusedxml`).
