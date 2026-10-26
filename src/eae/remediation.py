"""Fix plan: for every finding, what to change, an effort ESTIMATE, and whether the rest fits in 30 minutes.

Built from report.json alone (so it is deterministic and can be re-derived from any saved report). It never claims
the workbook is error-free: that is only ever said by the audit verdict, and checks that could not run are counted
here as open, not as clean.

Minutes are estimates, not measurements: the author's judgement of the time an analyst who knows the workbook
needs in desktop Excel, per finding type (``FIXES``), as base minutes per rule plus minutes per located item.
They are labelled ``estimate`` everywhere they appear.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from . import formula as F

BUDGET_MINUTES = 30
OPEN_STATUSES = ("FAIL", "WARN", "REVIEW_REQUIRED")
ESTIMATE_BASIS = ("Estimate, not a measurement: the author's per-finding-type judgement of the minutes an analyst "
                  "who knows the workbook needs in desktop Excel (base minutes per rule plus minutes per root cause; "
                  "table in eae.remediation.FIXES; criteria in docs/time-budget.md). A root cause is one formula copied "
                  "to many cells, one run of adjacent cells with the same finding, one statement identity off by "
                  "the same amount in every period, or one cell where an error chain starts: fixing it once and "
                  "copying the fix is one item. A cause that shows under several rules is charged once. "
                  "Expect +/-50%. "
                  "Judgment items (diagnosing why a check fails) vary most.")
WEIGHT = {"BLOCKER": 10.0, "CRITICAL": 6.0, "MAJOR": 3.0, "MINOR": 1.0, "INFO": 0.5}
STATUS_FACTOR = {"FAIL": 1.0, "REVIEW_REQUIRED": 0.7, "WARN": 0.5}


@dataclass(frozen=True)
class Fix:
    kind: str                  # auto | mechanical | judgment | reject
    base: float                # minutes per rule
    per: float                 # minutes per located item
    action: str                # what to do (human); for auto, what `eae fix` does
    auto_class: str = ""       # eae fix class that removes it (auto kind)
    causes: str = ""           # judgment: likely causes
    diagnose: str = ""         # judgment: how to find the cause


REPAIR = Fix("mechanical", 10, 0, "Open the file in Excel with File > Open > Open and Repair, check the content, and "
             "save it as a new file; or ask the sender for a cleanly saved copy.")
REJECT = Fix("reject", 0, 0, "Do not open or edit this file: the package is built in a way that attacks software. "
             "Obtain a clean copy from the source.")

FIXES: dict[str, Fix] = {
    # package structure
    **{rid: REPAIR for rid in ("A-ZIP-001", "A-ZIP-002", "A-ZIP-003", "A-ZIP-004", "A-ZIP-007", "A-ZIP-008",
                               "A-ZIP-009", "A-ZIP-010", "A-ZIP-013", "A-XML-001", "A-XML-003", "A-XML-004",
                               "B-OPC-001", "B-OPC-002", "B-OPC-003", "B-OPC-004", "B-PKG-002", "B-PKG-003",
                               "B-PKG-004", "B-REL-001", "B-REL-002", "B-REL-003", "B-REL-004", "B-REL-005",
                               "B-REL-006", "B-WB-001", "B-WB-002", "B-WB-003", "A-INT-003")},
    **{rid: REJECT for rid in ("A-ZIP-005", "A-ZIP-006", "A-ZIP-011", "A-ZIP-012", "A-XML-002", "A-XML-005",
                               "I-SNF-001")},
    "A-INT-001": Fix("reject", 0, 0, "The file is empty: obtain the real file."),
    "A-INT-002": Fix("reject", 0, 0, "This is not a workbook package (or it is encrypted): obtain the real .xlsx, or "
                     "remove the password in Excel and save a copy."),
    "B-PKG-001": Fix("auto", 1, 0, "Remove parts nothing refers to.", "remove-orphaned-parts"),
    "B-CALC-001": Fix("auto", 1, 0, "Remove the stale calculation chain; Excel rebuilds it silently.",
                      "remove-stale-calcchain"),
    "B-WB-004": Fix("mechanical", 1, 0, "Unhide one sheet (right-click a sheet tab > Unhide)."),
    # workbook settings
    "C-CALC-001": Fix("mechanical", 2, 0, "Formulas > Calculation Options > Automatic; File > Options > Advanced: "
                      "untick 'Set precision as displayed' (check first that no result relies on it); recalculate "
                      "(Ctrl+Alt+F9) and save."),
    "C-HID-001": Fix("mechanical", 1, 1, "Unhide the sheet or name (VBA editor for 'very hidden' sheets), or delete it "
                     "if nothing uses it."),
    # formulas
    "D-CACHE-001": Fix("auto", 1, 0, "Store the missing results: recalculate in Excel (Ctrl+Alt+F9) and save. `eae "
                       "fix` fills those it can recalculate exactly.", "store-results"),
    "E-REC-001": Fix("auto", 1, 0.5, "Recalculate in Excel (Ctrl+Alt+F9) and save. `eae fix` replaces stored results "
                     "it recalculated exactly (formulas are not changed).", "store-results"),
    "D-FN-002": Fix("auto", 1, 1, "Re-enter the formula in Excel, or let `eae fix` store the function as _xlfn.NAME "
                    "(what users see does not change).", "add-xlfn-prefix"),
    "D-PAT-002": Fix("mechanical", 0, 1, "Replace the typed number with the formula its neighbours use, unless it is "
                     "a deliberate, documented override (then move it to a labelled input cell)."),
    "D-PAT-001": Fix("mechanical", 0, 3, "Compare the formula with its neighbour's; if the difference is not "
                     "intended, copy the neighbour's formula into this cell."),
    "D-HC-001": Fix("mechanical", 0, 3, "Put the number in a labelled input cell and refer to that cell instead. "
                    "`eae fix` does this (extract-typed-numbers): it links to the input that already holds the number, "
                    "or adds a labelled input, and writes typed sensitivity offsets as position x step; results do not "
                    "change. Rename the labels it writes."),
    "D-VOL-001": Fix("mechanical", 0, 3, "Replace the volatile function (e.g. INDIRECT/OFFSET with INDEX, TODAY() with "
                     "a dated input cell) where the result does not need to change on every recalculation."),
    "D-ERR-001": Fix("judgment", 0, 4, "Find the first cell in the chain that produces the error and fix that cell.",
                     causes="a deleted row/column/sheet (#REF!), division by zero or blank (#DIV/0!), a lookup "
                            "that finds nothing (#N/A), text in arithmetic (#VALUE!), or an error typed as a value",
                     diagnose="Select the cell, Formulas > Error Checking > Trace Error; or run "
                              "eae trace FILE 'Sheet!Cell'. Many cells usually share one root cause."),
    "D-REF-001": Fix("judgment", 0, 5, "Point the reference at the intended cell, sheet or name again.",
                     causes="rows, columns or a sheet were deleted, or a sheet was renamed outside Excel",
                     diagnose="Compare with an earlier version of the file or with neighbouring formulas."),
    "D-CYC-001": Fix("judgment", 0, 15, "Break the loop: move the feedback into an explicit input or a "
                     "copy-paste-values step, or enable iterative calculation deliberately and document it.",
                     causes="a total that includes itself, or interest computed on a balance that includes the "
                            "interest", diagnose="Formulas > Error Checking > Circular References lists the cells."),
    "D-FN-001": Fix("judgment", 0, 5, "Replace the unknown function or install the add-in that provides it.",
                    causes="a misspelt name, an add-in function, or a name from another spreadsheet application"),
    "D-FRM-001": Fix("judgment", 0, 5, "Re-enter the formula in Excel so it is stored in a readable form.",
                     causes="a formula written by a tool in a syntax Excel does not use"),
    "J-CMP-001": Fix("mechanical", 0, 5, "Replace newer functions with ones the target Excel version has (e.g. "
                     "XLOOKUP with INDEX/MATCH), or raise the declared target version."),
    # financial model
    "F-CHK-001": Fix("judgment", 0, 15, "Find why the model's own check shows an error and correct the source.",
                     causes="a balance sheet that does not balance, cash that does not reconcile, a schedule whose "
                            "opening balance is typed instead of linked, or a sign error",
                     diagnose="Compare the two sides the check reads period by period; the first period that "
                              "differs points at the line that broke. eae trace shows both sides' inputs."),
    "F-CTL-001": Fix("judgment", 0, 5, "Rewrite the check so it compares two independent sources (e.g. total assets "
                     "against total liabilities and equity), or delete the row and its ID. `eae fix` does not do this by "
                     "default: a reviewer reads a check turned into a note as a label-only check (F-CTL-002).",
                     causes="a check that compares a value with itself or with the cell it copies, a tolerance "
                            "larger than the amounts, or a status typed by hand",
                     diagnose="The evidence lists the inputs each side reads; if they are the same cells, the "
                              "check cannot fail."),
    "F-FIN-001": Fix("judgment", 10, 5, "Correct the statement line that breaks the identity.",
                     causes="a typed number where a link belongs, a missing line in a total, a sign error, or an "
                            "opening balance not linked to the prior closing balance",
                     diagnose="Start with the first period where the difference appears; compare each line of "
                              "both sides with the prior period."),
    # security and privacy
    "I-MAC-001": Fix("judgment", 0, 15, "Remove the macros in Excel and save as .xlsx, or get the code reviewed and "
                     "approved.", "remove-macros-from-xlsx"),
    "I-MAC-002": Fix("judgment", 0, 5, "Remove the auto-run name and the macro it starts."),
    "I-EXT-001": Fix("judgment", 0, 5, "Data > Edit Links: update or break each link (breaking replaces the linked "
                     "values with their current values; check that is intended)."),
    "I-EXT-002": Fix("judgment", 0, 5, "Data > Queries & Connections: remove connections the recipient does not "
                     "need, or document them."),
    "I-HYP-001": Fix("mechanical", 0, 1, "Remove or correct the hyperlink (right-click > Remove Hyperlink)."),
    "I-PII-001": Fix("mechanical", 1, 2, "File > Info > Check for Issues > Inspect Document on a copy; check external "
                     "link and connection paths. `eae fix` removes the saved-folder path Excel keeps in workbook.xml.",
                     "remove-saved-path"),
    "I-PII-002": Fix("auto", 3, 0, "File > Info > Check for Issues > Inspect Document: remove personal "
                     "information, or keep what is intended. `eae fix` empties the Author and Last Author "
                     "properties.", "clear-personal-properties"),
    "C-NAME-001": Fix("auto", 1, 1, "Formulas > Name Manager: delete names that refer to #REF! or #NAME? and that "
                      "nothing uses; repair the ones formulas use. `eae fix` deletes the unused ones.",
                      "remove-broken-names"),
    "D-INP-001": Fix("mechanical", 0, 2, "Link the model to the input, or delete the input and its label. When a "
                     "typed copy is used instead, `eae fix` links the copy to it (D-INP-002); otherwise it turns the "
                     "unused value into a visible note (retire-unused-inputs). If the model should use it, link it."),
    "D-INP-002": Fix("auto", 0, 1, "Replace the typed copy with a link to the input.", "link-typed-copies"),
    "D-INP-003": Fix("auto", 0, 1, "Replace the typed number with the row's formula; the value stays the same.",
                     "restore-row-formula"),
    "D-SENS-001": Fix("mechanical", 0, 3, "Link the axis centre to the base input and write the other axis values "
                      "as the centre plus or minus the step. `eae fix` links the centre when its value equals one "
                      "input."),
    # v0.12.0: structure findings from the securitisation review
    "D-YEAR-001": Fix("mechanical", 5, 2, "Write the first header row as a formula of the start-year input and the "
                      "period counter, and link every other sheet's headers to it; decide whether period 1 is the "
                      "closing year or the first year after it. `eae fix` writes the links when they reproduce today's "
                      "labels (link-period-labels).", "link-period-labels"),
    "D-HDR-001": Fix("auto", 0, 1, "Delete the copied row (pointing its readers at the original) or relabel it. "
                     "`eae fix` relabels it as a copy (relabel-duplicate-rows).", "relabel-duplicate-rows"),
    "F-STAT-001": Fix("auto", 2, 3, "Point the headline status at an overall cell that combines every top-level "
                      "check summary. `eae fix` rewrites the headline when today's result does not change "
                      "(wire-headline-status).", "wire-headline-status"),
    "F-SCN-001": Fix("judgment", 10, 10, "Decide whether the deal should be re-sized in every case. If not, size it on "
                     "a fixed case (for example the base case's own projection) so that switching case changes "
                     "performance, not the amounts raised; if so, say so on the inputs sheet.",
                     causes="the purchase price (or a tranche amount) is a multiple of a figure computed from the "
                            "selected scenario",
                     diagnose="The evidence lists the path from the sizing cell to the selector and the amount under "
                              "each case."),
    "F-WF-001": Fix("judgment", 5, 10, "Decide whether one trigger is enough before equity is paid while senior debt "
                    "is outstanding; add a second lock-up or cash-trap test, or state the intent on the inputs sheet.",
                    causes="a single cover trigger gates the release of spare cash to equity",
                    diagnose="The evidence lists the periods that pay equity while the senior class is outstanding "
                             "and the gates the distribution depends on."),
    # v0.13.0: the reviewer's second Walmart rejection
    "F-CTL-002": Fix("judgment", 5, 3, "Write each listed check against an independent source (a filed figure, a "
                     "separately typed total) with its tolerance beside it, or delete the row and its ID.",
                     causes="a check removed or never written, with its ID and description left in the table",
                     diagnose="The evidence lists each row; the description says what it was meant to compare."),
    "D-INP-004": Fix("mechanical", 2, 1, "Replace each typed ratio with the formula the evidence names."),
    "D-SIM-001": Fix("judgment", 15, 0, "Generate the draws by formula from the base inputs and the shock sizes "
                     "(a Halton sequence built with MOD and INT reproduces a quasi-random table), or document the "
                     "table's source and seed and link its shocks to the inputs.",
                     causes="draws pasted from another tool or a one-off RAND() run",
                     diagnose="Compare a few pasted rows with base +/- shock: the shock sizes the table used are the "
                              "ones the inputs should hold."),
    "F-DA-001": Fix("judgment", 20, 10, "Build EBIT as EBITDA minus the modelled D&A (EBITDA = margin EBIT plus the "
                    "D&A the margin embeds) so the add-back and the deduction are one number; check the valuation "
                    "change it causes.",
                    causes="EBIT from fixed margins while D&A comes from a capex schedule that grows faster",
                    diagnose="Compare D&A / revenue in the cash flow with the D&A the EBIT margin implies, year by "
                             "year; the gap times (1 - tax) is the overstatement of each year's cash flow."),
    "I-SEC-002": Fix("judgment", 0, 10, "Delete the credential from the workbook and revoke/rotate it with its "
                     "issuer: assume it is compromised."),
    "I-FRM-001": Fix("judgment", 0, 10, "Remove formulas that run code or reach outside the workbook (DDE, CALL, "
                     "WEBSERVICE), or document why they are needed."),
    "I-OLE-001": Fix("judgment", 0, 5, "Remove embedded objects/controls you did not put there; confirm the rest."),
    "K-SUB-001": Fix("judgment", 0, 5, "Change the workbook to meet the listed submission constraint."),
}
COVERS = {"E-REC-001": "stored results the built-in evaluator recalculated exactly (LibreOffice did not dispute)",
          "D-CACHE-001": "missing results the built-in evaluator can recalculate exactly; the re-audit lists any left"}
# finding types `eae fix` removes only when every item is of the kind it handles
AUTO_IF = {
    "C-NAME-001": lambda r: all(str(e.get("note", "")).endswith("delete it") for e in r.get("evidence", [])),
    "I-PII-002": lambda r: all(str(e.get("observed", "")).startswith(("creator:", "lastModifiedBy:"))
                               for e in r.get("evidence", [])),
}
GENERIC = Fix("judgment", 5, 5, "See the rule's remedy (eae explain RULE-ID).")
# F-CHK-001 as WARN: every integrity check is OK and only business tests report an outcome (BREACH in a stress
# case). Nothing to repair; a reviewer confirms the outcomes are the expected results of those cases.
OUTCOMES = Fix("judgment", 2, 0, "Confirm the listed business-test outcomes (covenant BREACH, CASH SHORTFALL ...) are "
               "the expected results of the cases modelled; no change is needed if they are.",
               diagnose="Each outcome is computed by the model's own formula (shown in the step); compare it with "
                        "the case's assumptions.")


# What the engine could not settle is charged, not dropped: a check left untested for time is a check a person
# must test, and a rule that could not finish is ground a person must cover.
UNTESTED_CHECKS = Fix("judgment", 0, 3, "Test each listed check by hand: on a copy, change one input it reads by a "
                      "clearly wrong amount and see whether it reports an error. If it cannot, rewrite it to compare "
                      "independent sources (or remove it).",
                      diagnose="eae trace FILE 'Sheet!Cell' lists the inputs the check reads.")
UNDECIDED = Fix("judgment", 5, 3, "Verify the listed items by hand in Excel: the engine could not decide them.",
                diagnose="The rule's message says why each item is undecided (eae explain RULE-ID).")
UNFINISHED = Fix("judgment", 10, 0, "Cover by hand what this rule checks (eae explain RULE-ID), or re-audit with "
                 "more time (a profile with a larger time_budget_seconds): the engine did not finish it.")
JUDGMENT_SPREAD = 1.0       # judgment minutes may double (diagnosis, a reviewer's answer); mechanical ones are firmer


def _where(e: dict[str, Any]) -> str:
    loc = e.get("location") or {}
    if "cell" in loc:
        s = loc.get("sheet", "")
        q = f"'{s}'" if s and not s.replace("_", "").isalnum() else s
        return f"{q}!{loc['cell']}" if s else loc["cell"]
    if "name" in loc:
        return f"name {loc['name']}"
    if "part" in loc:
        return loc["part"] + (f" (relationship {loc['relationship_id']})" if "relationship_id" in loc else "")
    return ""


_CELL = re.compile(r"^\$?([A-Z]{1,3})\$?(\d+)$")
_ANCHOR = re.compile(r"\[shared formula anchored at ([A-Z]{1,3}\d+)")
_LITS = re.compile(r"literal\(s\) ([^;(]*)")
_DIFF = re.compile(r"^(.*?), [^:]*: left .* \(difference ([^)]*)\)")


def _rc(cell: str) -> tuple[int, int] | None:
    m = _CELL.match(cell or "")
    return (int(m.group(2)), F.col_to_n(m.group(1))) if m else None


def _distinctive(x: str) -> bool:
    """A number unlikely to be typed in two places by coincidence (2027, 0.0425), unlike 2 or 10."""
    try:
        v = abs(float(x))
    except ValueError:
        return False
    return v >= 100 or (v != int(v) and len(x.strip("-0.").replace(".", "")) >= 2)


def _signature(e: dict[str, Any]) -> str | None:
    """R1C1 form of the formula an evidence item shows (copies of one formula share it), or None."""
    obs = e.get("observed")
    if not isinstance(obs, str) or not obs.startswith("="):
        note = (e.get("note") or "").removeprefix("formula: ")
        if not note.startswith("="):
            return None
        obs = note.split("; ", 1)[0]         # F-CHK and D-ERR show the formula in the note
    loc = e.get("location") or {}
    at = _rc(loc.get("cell", ""))
    m = _ANCHOR.search(obs)
    if m:
        at = _rc(m.group(1))                 # shared children show the master's text
    text = obs.split("  [", 1)[0][1:]
    if at is None:
        return None
    try:
        return F.signature(F.tokenize(text), *at)
    except Exception:          # noqa: BLE001  an unreadable formula is simply not grouped
        return None


def _root_causes(rid: str, located: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Evidence items grouped by root cause, in report order: one formula copied to many cells is one fix (same
    sheet and R1C1 form), a run of adjacent cells in one row or column with the same finding is one fix (a pasted
    row of typed numbers, a row of #DIV/0!), and a statement identity that is off by the same amount in every
    period is one fix (one plug or one missing line), and hard-coded numbers typed in several formulas are one
    input cell to create (same numbers, or one distinctive number such as a start year)."""
    parent = list(range(len(located)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    first: dict[tuple, int] = {}
    pos: dict[tuple, int] = {}          # typed (non-formula) items by cell
    for i, e in enumerate(located):
        loc = e["location"]
        sheet = loc.get("sheet")
        if rid == "F-FIN-001":
            m = _DIFF.match(e.get("note") or "")
            if m:
                try:
                    diff = f"{float(m.group(2)):.6g}"
                except ValueError:
                    diff = m.group(2)
                union(i, first.setdefault(("identity", m.group(1), diff), i))
            continue
        if rid == "D-HC-001":
            # one typed assumption is one input cell: patterns that type the same numbers (or share a distinctive
            # one, such as a start year 2027) are fixed together
            m = _LITS.search(e.get("note") or "")
            if m:
                lits = [x.strip() for x in m.group(1).split(",") if x.strip() and x.strip() != "..."]
                union(i, first.setdefault(("lits", tuple(lits)), i))
                for x in lits:
                    if _distinctive(x):
                        union(i, first.setdefault(("lit", x), i))
            continue
        sig = _signature(e)
        if sig is not None:
            union(i, first.setdefault((sheet, "sig", sig), i))
            continue
        rc = _rc(loc.get("cell", ""))
        if rc is not None:                   # typed values: adjacent cells showing the same thing
            pos[(sheet, rc[0], rc[1])] = i
            for nb in ((sheet, rc[0] - 1, rc[1]), (sheet, rc[0], rc[1] - 1)):
                j = pos.get(nb)
                if j is not None and located[j].get("observed") == e.get("observed"):
                    union(i, j)
    groups: dict[int, list[dict[str, Any]]] = {}
    for i, e in enumerate(located):
        groups.setdefault(find(i), []).append(e)
    return list(groups.values())


_ERR_CODES = ("#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#SPILL!", "#CALC!", "#ERROR!")
_ORIGINS = re.compile(r"Origins: \d+ cell\(s\).*?\((\d+) distinct formula\(s\); by error (\{[^}]*\})")
_REFS = re.compile(r"(?:'((?:[^']|'')+)'|([A-Za-z0-9_.]+))?!?\$?[A-Z]{1,3}\$?(\d+)")


def _context(results: list[dict[str, Any]]) -> dict[str, Any]:
    """What other open findings already charge for, so one cause is charged once (see docs/time-budget.md)."""
    open_ids = {r["rule_id"] for r in results if r["status"] in OPEN_STATUSES}
    fin_rows = set()
    for r in results:
        if r["rule_id"] == "F-FIN-001" and r["status"] in OPEN_STATUSES:
            for e in r.get("evidence", []):
                loc = e.get("location") or {}
                if e.get("kind") == "cell" and loc.get("cell"):
                    m = re.match(r"[A-Z]+(\d+)$", loc["cell"])
                    if m:
                        fin_rows.add((loc.get("sheet"), int(m.group(1))))
    passed = {r["rule_id"] for r in results if r["status"] == "PASS"}
    return {"open": open_ids, "fin_rows": fin_rows, "passed": passed}


def _check_rows(e: dict[str, Any]) -> set[tuple[str, int]]:
    """(sheet, row) of every cell a check's formula (in its note) reads."""
    sheet = (e.get("location") or {}).get("sheet")
    formula = (e.get("note") or "").split(";")[0]
    out = set()
    for m in _REFS.finditer(formula.split("  [")[0]):
        sh = (m.group(1) or "").replace("''", "'") or m.group(2) if "!" in m.group(0) else sheet
        out.add((sh or sheet, int(m.group(3))))
    return out


def _covered(r: dict[str, Any], located: list[dict[str, Any]], ctx: dict[str, Any]) -> tuple[list, int, str]:
    """Items of `r` whose cause another open finding already charges: (remaining items, count removed, note)."""
    rid, open_ids = r["rule_id"], ctx["open"]
    if rid == "F-CHK-001" and r["status"] == "FAIL":
        keep, by = [], {}
        for e in located:
            obs = str(e.get("observed", "")).strip()
            if obs in _ERR_CODES and "D-ERR-001" in open_ids:
                by["D-ERR-001"] = by.get("D-ERR-001", 0) + 1
            elif ctx["fin_rows"] & _check_rows(e):
                by["F-FIN-001"] = by.get("F-FIN-001", 0) + 1
            else:
                keep.append(e)
        if by:
            return keep, len(located) - len(keep), ("checks that show an error value or compare a statement "
                                                     "identity F-FIN-001 already reports are charged there: "
                                                     + ", ".join(f"{v} under {k}" for k, v in sorted(by.items())))
    return located, 0, ""


def _items(r: dict[str, Any], ctx: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], int, int]:
    """One evidence item per root cause to fix, how many root causes there are, and how many located items (cells)
    they cover, including items cut from the report for size (their root causes are estimated at the same ratio).
    Summaries without a location are context, not items; a broken statement identity's supporting cells are
    context."""
    located = [e for e in r.get("evidence", []) if e.get("location") and not _untested(e)]
    rid = r["rule_id"]
    if rid == "F-FIN-001":
        located = [e for e in located if e.get("kind") == "identity"] or located[:1]
    cut = int(r.get("evidence_truncated") or 0)
    full = r.get("root_causes_full")
    if full and rid not in ("F-FIN-001", "D-ERR-001"):
        # the report keeps one item per kind of finding first; the counts over every item are exact
        cut = max(0, full["located"] - full["not_tested_located"] - len(located))
    if not located:
        return [], cut, cut
    if rid == "D-ERR-001" and ctx is not None:
        m0 = _ORIGINS.search(r.get("message", ""))
        if m0:                               # the rule finds where each error chain starts: one item per formula
            by = json.loads(m0.group(2).replace("'", '"'))
            # #NAME? with every function known and stored correctly is a stale result: recalculation (E-REC-001)
            stale = {"D-FN-001", "D-FN-002"} <= ctx.get("passed", set()) and "E-REC-001" in ctx["open"]
            n = sum(v for k, v in by.items() if not (
                (k == "#NAME?" and ("D-FN-002" in ctx["open"] or "D-REF-001" in ctx["open"] or stale)) or
                (k in ("#REF!", "#ERROR!") and "D-REF-001" in ctx["open"])))
            origins = [e for e in located if "(error origin)" in str(e.get("observed"))]
            return origins or located[:1], n, len(located) + cut
    groups = _root_causes(rid, located)
    if full and rid not in ("F-FIN-001", "D-ERR-001"):
        return [g[0] for g in groups], max(full["root_causes"], len(groups)), len(located) + cut
    if rid == "F-FIN-001":
        m1 = re.search(r"(\d+) identity failure\(s\) with (\d+) distinct difference", r.get("message", ""))
        if m1:                               # the rule counts identities and distinct differences itself
            return [g[0] for g in groups], int(m1.group(2)), int(m1.group(1))
    extra = math.ceil(cut * len(groups) / len(located)) if cut else 0
    cells = len(located) + cut
    m2 = re.search(r"(\d+) cells\)", r.get("message", ""))
    if rid == "D-HC-001" and m2:
        cells = int(m2.group(1))             # one item per pattern; the message counts the cells
    return [g[0] for g in groups], len(groups) + extra, cells


def _untested(e: dict[str, Any]) -> bool:
    """An evidence item for something the rule could not test (a check left for the time limit)."""
    return ": not tested" in (e.get("note") or "")


def _untested_items(r: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    """(one item per root cause, root causes, cells) of what the rule could not test."""
    items = [e for e in r.get("evidence", []) if e.get("location") and _untested(e)]
    full = r.get("root_causes_full")
    groups = _root_causes(r["rule_id"], items) if items else []
    if full:
        return [g[0] for g in groups], max(full["not_tested_root_causes"], len(groups)), full["not_tested_located"]
    return [g[0] for g in groups], len(groups), len(items)


def _step(rule_id: str, e: dict[str, Any]) -> str:
    w, obs, exp = _where(e), e.get("observed"), e.get("expected")
    if rule_id == "D-PAT-002" and isinstance(exp, str):
        return f"{w}: replace {obs} with the {exp.replace('formula like ', 'formula used in ')} (adjusted to this cell)"
    if rule_id == "D-PAT-001" and isinstance(exp, str):
        return f"{w}: {obs} differs from its neighbours ({exp}); copy the neighbour's formula if unintended"
    if rule_id == "D-FN-002":
        return f"{w}: store {exp} instead of the bare name"
    if rule_id in ("E-REC-001", "F-FIN-001", "F-CHK-001") and exp is not None:
        return f"{w}: stored {obs}, recalculated {exp}" if rule_id == "E-REC-001" else f"{w}: {e.get('note') or obs}"
    text = f"{w}: {obs}" if w else f"{obs}"
    return text + (f" (expected: {exp})" if exp is not None else "")


def _undecided(r: dict[str, Any], auto_ok: bool) -> dict[str, Any] | None:
    """A plan item for what a rule could not settle: checks left untested (any status), a rule that reached no
    conclusion on listed items (INCONCLUSIVE), or an implemented rule that did not finish (time, error)."""
    rid, st = r["rule_id"], r["status"]
    msg = r.get("message", "")
    if st == "NOT_TESTED" and (msg.startswith("Not implemented") or msg.startswith("Not selected") or
                               "light mode" in msg):
        return None
    if st == "ERROR_DURING_TEST" and msg.startswith("Not implemented"):
        return None
    located, n, cells = _untested_items(r)
    if n:
        fx, title = UNTESTED_CHECKS, r["title"] + " (checks not tested)"
    elif st == "INCONCLUSIVE":
        items = [e for e in r.get("evidence", []) if e.get("location")]
        groups = _root_causes(rid, items) if items else []
        located, n, cells = [g[0] for g in groups], len(groups), len(items) + int(r.get("evidence_truncated") or 0)
        fx, title = UNDECIDED, r["title"] + " (undecided)"
    elif st in ("NOT_TESTED", "ERROR_DURING_TEST"):
        located, n, cells, fx, title = [], 0, 0, UNFINISHED, r["title"] + " (not finished)"
    else:
        return None
    minutes = math.ceil(fx.base + fx.per * max(n, 1 if fx.per else 0))
    w = WEIGHT.get(r["severity"], 1.0) * 0.5
    return {"rule_id": rid, "key": f"{rid} (not tested)" if fx is UNTESTED_CHECKS else f"{rid} ({st.lower()})",
            "title": title, "status": st, "severity": r["severity"], "kind": "judgment", "items": n,
            "cells": cells, "minutes_estimate": minutes, "action": fx.action,
            "steps": [_step(rid, e) for e in located[:15]] + ([f"... {n - 15} more located in report.json"]
                                                              if n > 15 else []),
            "diagnose": fx.diagnose,
            "estimate_note": ("charged so that what the engine could not test is not counted as clean: "
                              + (msg[:300] if msg else st)),
            "_value": w * max(n, 1), "_fx": fx}


def plan(report: dict[str, Any], auto_available: bool = True, invisible: int | None = None) -> dict[str, Any]:
    """The fix plan for one report. ``auto_available``: whether `eae fix` may handle the auto classes (False when
    the package itself must be repaired or rejected first). ``invisible``: the number of findings a reviewer is
    expected to raise that the engine cannot see, when already estimated on the original file (a fixed copy keeps
    them: `eae fix` cannot remove what the engine does not see)."""
    results = report.get("results", [])
    # A package that must be repaired or rejected first is not edited by `eae fix`.
    blocked = any(r["status"] == "FAIL" and (FIXES.get(r["rule_id"]) is REPAIR or
                                             FIXES.get(r["rule_id"], GENERIC).kind == "reject") for r in results)
    auto_ok = auto_available and not blocked
    ext = report.get("input", {}).get("extension", "")
    ctx = _context(results)
    findings = []
    gaps = []
    for r in results:
        rid = r["rule_id"]
        extra = _undecided(r, auto_ok)
        if extra is not None:
            findings.append(extra)
        if r["status"] in ("NOT_TESTED", "ERROR_DURING_TEST") and r.get("message", "").startswith("Not implemented"):
            gaps.append({"rule_id": rid, "title": r["title"]})
        if r["status"] not in OPEN_STATUSES:
            continue
        fx = OUTCOMES if rid == "F-CHK-001" and r["status"] == "WARN" else FIXES.get(rid, GENERIC)
        located, n, cells = _items(r, ctx)
        covered_note = ""
        if ctx["open"] and rid == "F-CHK-001":
            kept, gone, covered_note = _covered(r, [e for e in r.get("evidence", []) if e.get("location")], ctx)
            if gone:
                cut = int(r.get("evidence_truncated") or 0)
                total_loc = gone + len(kept)
                groups = _root_causes(rid, kept) if kept else []
                located = [g[0] for g in groups]
                n = len(groups) + (math.ceil(cut * len(kept) / total_loc * len(groups) / max(len(kept), 1))
                                   if cut and kept else 0)
        auto = bool(fx.auto_class) and auto_ok and fx.kind == "auto" and \
            not (rid == "E-REC-001" and r["status"] != "FAIL") and \
            AUTO_IF.get(rid, lambda _r: True)(r)                     # LibreOffice-only differences need Excel
        if rid == "I-MAC-001" and ext in (".xlsx", ".xltx") and r["status"] == "FAIL" and auto_ok:
            auto = True               # macro parts in a macro-free package cannot run: removing them changes nothing
        partial = rid == "I-PII-001" and auto_ok and any(
            (e.get("location") or {}).get("part") == "xl/workbook.xml" for e in located)
        all_covered = bool(covered_note) and n == 0
        minutes = 0.0 if auto or all_covered else math.ceil(
            fx.base + fx.per * max(n, 1 if fx.per and not located else n))
        kind = "auto" if auto else ("mechanical" if fx.kind == "auto" else fx.kind)
        item: dict[str, Any] = {
            "rule_id": rid, "key": rid, "title": r["title"], "status": r["status"], "severity": r["severity"],
            "kind": kind, "_fx": fx,
            "items": n, "cells": cells, "minutes_estimate": None if kind == "reject" else minutes,
            "action": fx.action if fx is not GENERIC else (r.get("remedy") or fx.action),
            "steps": [_step(rid, e) for e in located[:15]] + ([f"... {n - 15} more located in report.json"]
                                                               if n > 15 else []),
        }
        if auto or partial:
            item["auto_fix"] = {"command": "eae fix", "class": fx.auto_class or "remove-macros-from-xlsx",
                                "covers": COVERS.get(rid, "all items") if auto else
                                "the saved-folder path in xl/workbook.xml only"}
        if fx.causes:
            item["likely_causes"] = fx.causes
        if fx.diagnose:
            item["diagnose"] = fx.diagnose
        if covered_note or (rid == "D-ERR-001" and _ORIGINS.search(r.get("message", ""))):
            item["estimate_note"] = covered_note or (
                "one item per formula where an error starts; cells that inherit an error are not counted, and "
                "origins caused by a missing _xlfn. prefix (D-FN-002) or a deleted reference (D-REF-001) are "
                "charged under those rules; a #NAME? left after every function is known is a stale result, "
                "cleared by the recalculation E-REC-001 asks for")
        if fx is GENERIC:
            item["estimate_note"] = "generic estimate: no specific estimate for this rule"
        w = WEIGHT.get(r["severity"], 1.0) * STATUS_FACTOR.get(r["status"], 0.5)
        item["_value"] = w * max(n, 1)
        findings.append(item)

    def per_minute(f: dict[str, Any]) -> float:
        return f["_value"] / max(f["minutes_estimate"] or 0, 0.25)
    findings.sort(key=lambda f: (f["kind"] == "reject", -per_minute(f), f["key"]))
    for i, f in enumerate(findings, 1):
        f["rank"] = i
    rejects = [f for f in findings if f["kind"] == "reject"]
    human = [f for f in findings if f["kind"] not in ("auto", "reject")]
    total = sum(f["minutes_estimate"] for f in human)
    chosen, used, partial = [], 0.0, {}
    for f in human:
        if used + f["minutes_estimate"] <= BUDGET_MINUTES:
            chosen.append(f["key"])
            used += f["minutes_estimate"]
            continue
        fx = f["_fx"]
        if fx.per and f["items"] > 1:
            # part of a finding type: as many of its root causes as the time left allows, in listed order
            k = int((BUDGET_MINUTES - used - fx.base) // fx.per)
            if 0 < k < f["items"]:
                mins = math.ceil(fx.base + fx.per * k)
                partial[f["key"]] = {"root_causes": k, "of": f["items"], "minutes_estimate": mins}
                used += mins
    left = [f["key"] for f in human if f["key"] not in chosen]
    judged = sum(f["minutes_estimate"] for f in human if f["kind"] == "judgment")
    low = math.floor(total - judged / 2)
    high = math.ceil(total + JUDGMENT_SPREAD * judged)
    for f in findings:
        del f["_value"], f["_fx"]
    cal = _calibrated(report, results, findings, total, invisible)
    if cal and cal["total_minutes_estimate"] > high:
        high = cal["total_minutes_estimate"]
    open_checks = sorted(r["rule_id"] for r in results
                         if r["status"] in ("NOT_TESTED", "INCONCLUSIVE", "ERROR_DURING_TEST"))
    overall = report.get("verdict", {}).get("overall", "")
    within = None if rejects else total <= BUDGET_MINUTES
    # what the total is made of, largest first: the findings to remove (or automate) to get under the budget
    drivers = [{"rule_id": f["key"], "minutes_estimate": f["minutes_estimate"], "items": f["items"],
                "kind": f["kind"], "share": round(f["minutes_estimate"] / total, 3)}
               for f in sorted(human, key=lambda f: (-f["minutes_estimate"], f["key"]))] if total else []
    return {
        "estimate_basis": ESTIMATE_BASIS,
        "budget_minutes": BUDGET_MINUTES,
        "findings": findings,
        "auto_fixable": [f["rule_id"] for f in findings if f["kind"] == "auto"],
        "human_minutes_estimate": total,
        "human_minutes_range": [low, high] if total else [0, 0],
        "judgment_minutes_estimate": judged,
        "within_budget": within,
        "not_covered": gaps,
        "budget_plan": {"rule_ids": chosen, "minutes_estimate": used, "left_out": left, "partial": partial},
        "open_checks": open_checks,
        "drivers": drivers,
        "reviewer_style": _reviewer_style(results, findings),
        "calibrated": cal,
        "statement": _statement(findings, rejects, total, within, chosen, left, open_checks, overall, partial,
                                (low, high), gaps, cal),
    }


# Inferred from one submission review: 16 warnings + 9 minor findings were priced at 283 minutes, which
# 15 and 5 minutes per finding reproduce to within 2 minutes. One data point: an inference, not the reviewer's rule.
REVIEWER_MINUTES = {"warning": 15, "minor": 5}
# one issue for a reviewer however many sheets it spans (one timeline, one deal-sizing choice)
REVIEWER_ONCE = {"D-YEAR-001", "F-SCN-001", "F-STAT-001", "F-WF-001"}
REVIEWER_BASIS = ("Inferred, not published: one submission review priced 16 warnings and 9 minor findings at 283 "
                  "minutes; 15 minutes per warning and 5 per minor finding give 285. Critical findings had no "
                  "price in that review and are counted here at the warning rate, so this is a lower bound when "
                  "any exist. A reviewer finding is counted per rule and sheet: one issue in one place, however "
                  "many cells. Use it to compare with the reviewer, not as this engine's estimate.")


def _calibrated(report, results, findings, total, invisible=None) -> dict[str, Any] | None:
    """Add what a reviewer of this category raises that the engine does not see, priced at the reviewer's rate
    (eae.categories): it only ever adds minutes."""
    from . import categories as K
    cat = report.get("category") or K.summary(K.OTHER, None, "auto")
    c = cat["calibration"]
    rate, per = c.get("detection_rate"), c.get("reviewer_minutes_per_finding")
    if not rate or not per:
        return None
    seen = _reviewer_style(results, [f for f in findings if f["kind"] != "reject"], include_auto=True)
    visible = seen["critical"] + seen["warning"] + seen["minor"]
    if invisible is None:
        invisible = math.ceil(visible / rate - visible) if visible else 0
    extra = math.ceil(invisible * per)
    return {"category": cat["name"], "category_id": cat["id"], "visible_reviewer_findings": visible,
            "detection_rate": rate, "reviewer_minutes_per_finding": per,
            "invisible_findings_estimate": invisible, "minutes_for_invisible": extra,
            "total_minutes_estimate": total + extra, "basis": c["basis"],
            "basis_short": (f"{len(c['cases'])} reviewed file(s)" + (" of other categories" if c["pooled"] else "")
                            + f", the engine sees {rate:.0%} of reviewer findings"),
            "checklist_not_checked": cat.get("checklist_not_checked", [])}


def _reviewer_class(status: str, severity: str) -> str:
    if status == "FAIL" and severity in ("CRITICAL", "BLOCKER"):
        return "critical"
    if status == "FAIL" or severity in ("CRITICAL", "BLOCKER", "MAJOR"):
        return "warning"
    return "minor"


def _reviewer_style(results: list[dict[str, Any]], findings: list[dict[str, Any]], include_auto: bool = False
                    ) -> dict[str, Any]:
    """The same open findings counted the way a submission reviewer appears to count them (see REVIEWER_BASIS).
    Findings `eae fix` removes are left out: they are gone before a reviewer sees the file."""
    by_rid = {r["rule_id"]: r for r in results}
    counts = {"critical": 0, "warning": 0, "minor": 0}
    for f in findings:
        if (f["kind"] == "auto" and not include_auto) or f["kind"] == "reject" or \
                (f["minutes_estimate"] == 0 and f["kind"] != "auto") or f.get("key", f["rule_id"]) != f["rule_id"]:
            continue                      # what the engine could not test is not a reviewer finding
        r = by_rid.get(f["rule_id"], {})
        sheets = {(e.get("location") or {}).get("sheet") or (e.get("location") or {}).get("part")
                  for e in r.get("evidence", []) if e.get("location")}
        n = 1 if f["rule_id"] in REVIEWER_ONCE else max(1, min(len(sheets) or 1, f["items"] or 1))
        counts[_reviewer_class(f["status"], f["severity"])] += n
    mins = counts["critical"] * REVIEWER_MINUTES["warning"] + counts["warning"] * REVIEWER_MINUTES["warning"] + \
        counts["minor"] * REVIEWER_MINUTES["minor"]
    return {**counts, "minutes_estimate": mins, "within_budget": mins <= BUDGET_MINUTES,
            "basis": REVIEWER_BASIS}


def _statement(findings, rejects, total, within, chosen, left, open_checks, overall, partial=None, rng=None,
               gaps=None, cal=None) -> str:
    auto = [f for f in findings if f["kind"] == "auto"]
    if rejects:
        s = (f"Not fixable by editing: {', '.join(f['rule_id'] for f in rejects)} require a clean copy of the file "
             "from its source.")
    elif not findings:
        s = "No findings to fix."
    else:
        s = (f"About {total:g} minutes of human work (estimate"
             + (f"; {rng[0]:g} to {rng[1]:g} given how judgment items vary" if rng and rng[1] > rng[0] else "")
             + ")"
             + (f" after `eae fix` handles {len(auto)} finding type(s) automatically" if auto else "")
             + (": within 30 minutes." if within else
                f": more than 30 minutes. The 30-minute plan covers {len(chosen)} of {len(chosen) + len(left)} "
                "remaining finding types" + "".join(f" and {p['root_causes']} of the {p['of']} {rid} root causes"
                                                    for rid, p in (partial or {}).items())
                + ", highest risk removed per minute first."))
        undecided = [f for f in findings if f["key"] != f["rule_id"]]
        if undecided:
            s += (" It includes " + ", ".join(f"~{f['minutes_estimate']:g} min for {f['key']}" for f in undecided)
                  + ": what the engine could not test is charged as work, not counted as clean.")
    if cal and cal["invisible_findings_estimate"]:
        s += (f" Calibrated for {cal['category']} models ({cal['basis_short']}): a reviewer typically raises about "
              f"{cal['invisible_findings_estimate']} more finding(s) this engine cannot see (economics, sourcing, "
              f"wording), about {cal['minutes_for_invisible']:g} more minutes, so expect about "
              f"{cal['total_minutes_estimate']:g} minutes in all.")
    if gaps:
        s += (f" Not in the estimate: {len(gaps)} kind(s) of review this build does not perform "
              f"({', '.join(g['rule_id'] for g in gaps)}); a reviewer may find work there that no minutes here cover.")
    if overall != "PASS" or open_checks:
        s += (f" Even with every fix done this cannot show the workbook has no errors: the audit is {overall}"
              + (f" and {len(open_checks)} check(s) could not run or reach a conclusion" if open_checks else "")
              + ". Only a PASS verdict from a fresh audit says that.")
    return s


def render_text(fp: dict[str, Any], limit: int = 12) -> str:
    lines = ["", "FIX PLAN (minutes are estimates; see fix_plan.estimate_basis in report.json)", "  " + fp["statement"]]
    if fp.get("drivers") and not fp.get("within_budget"):
        lines.append("  Where the minutes go: " + ", ".join(
            f"{d['rule_id']} ~{d['minutes_estimate']:g} min ({d['share']:.0%})" for d in fp["drivers"][:5]))
    rv = fp.get("reviewer_style")
    if rv and fp["findings"]:
        lines.append(f"  Reviewer-style count (inferred pricing, see fix_plan.reviewer_style.basis): {rv['critical']} "
                     f"critical, {rv['warning']} warning(s), {rv['minor']} minor: ~{rv['minutes_estimate']:g} min")
    for f in fp["findings"][:limit]:
        mins = "reject" if f["kind"] == "reject" else (
            "auto" if f["kind"] == "auto" else f"~{f['minutes_estimate']:g} min")
        cells = f" in {f['cells']} cell(s)" if f.get("cells", 0) > f["items"] else ""
        lines.append(f"  {f['rank']:>2}. [{mins:>9}] {f['rule_id']} {f['title'][:70]} ({f['items']} root cause(s)"
                     f"{cells}, {f['kind']})")
        lines.append(f"      {f['action']}")
        for st in f["steps"][:3]:
            lines.append(f"      - {st[:150]}")
        if f.get("diagnose"):
            lines.append(f"      diagnose: {f['diagnose']}")
    if len(fp["findings"]) > limit:
        lines.append(f"  ... {len(fp['findings']) - limit} more in report.json (fix_plan)")
    if fp["auto_fixable"]:
        lines.append(f"  Automatic: `eae fix FILE --output DIR` writes a corrected copy for {', '.join(fp['auto_fixable'])} "
                     "and re-audits it; the original is never changed.")
    return "\n".join(lines) + "\n"


def dumps(fp: dict[str, Any]) -> str:
    return json.dumps(fp, indent=2, sort_keys=True)
