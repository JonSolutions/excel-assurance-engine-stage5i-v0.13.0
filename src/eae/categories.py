"""v0.12.0: model categories, as a submission reviewer files them, with a calibration case per category.

The reviewer files every model under one of eight categories. The category decides three things here:

* which category-specific rules apply (a rule listed under ``rules`` runs only for the categories that list it, and
  reports NOT_APPLICABLE elsewhere);
* the reviewer's checklist for that category that this engine cannot see (economics, sourcing, wording), printed
  in the fix plan so the gap is explicit;
* the calibration of the fix-plan estimate: from reviewed files of the category, how many of the reviewer's
  findings the engine reports, and how many minutes the reviewer prices per finding. The estimate then adds the
  findings the engine is expected to miss, priced at the reviewer's rate. That widens the estimate; it never
  narrows it, and it is labelled as an inference from very few files.

Adding a category or a calibration case is adding an entry to ``CATEGORIES`` (see docs/categories.md).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

OTHER = "other"


@dataclass(frozen=True)
class Case:
    """One reviewed file: what the reviewer priced and how many of the reviewer's findings the engine reports."""
    file: str
    reviewer_minutes: float
    reviewer_findings: int          # findings the reviewer listed (a 'further items' crop counts as one)
    engine_detects: float           # of those, reported by the engine version named (a partial catch counts 0.5)
    engine_version: str
    note: str = ""


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    signals: tuple[str, ...]                 # regexes over sheet names and text labels
    checklist: tuple[str, ...]               # what the reviewer checks that the engine cannot see
    rules: tuple[str, ...] = ()              # category-specific rules (run only for this category)
    cases: tuple[Case, ...] = ()
    severity: dict[str, str] = field(default_factory=dict)   # rule id -> severity for this category


WALMART = Case("Walmart_2026_SEC_DCF_Excel_Safe_Rebuilt.xlsx", 245, 13, 6.5, "0.9.0",
               "docs/reviewer-findings.md: 13 findings; caught 3, 5, 8, 9, 10, 13; partly 11")
WALMART_FIXED = Case("Walmart.fixed.xlsx (eae fix v0.11 copy of the Walmart DCF)", 348, 12, 6.5, "0.13.0",
                     "docs/reviewer-findings.md round 2: 12 findings; v0.12.1 caught 2 (C66 R14, the dead shock "
                     "inputs); v0.13.0 also catches the D&A/EBIT mismatch, the label-only checks, the pasted draws "
                     "the last-author property and partly the typed ratios (7 of 8 cells). In-sample: the v0.13.0 rules were written from "
                     "this review")
TANALINK = Case("TanaLink comps", 283, 25, 7.0, "0.9.0",
                "docs/reviewer-findings.md: 25 findings (0 critical, 16 warnings, 9 minor); caught 8, 11, 13, 24, 25; "
                "partly 4, 6, 20")
MUSIC = Case("music-royalty-catalog-securitisation-model_VALIDATED.xlsx", 192, 8, 6.5, "0.12.0",
             "docs/reviewer-findings.md: 7 findings shown plus a cropped list (counted as 1); caught 1, 2, 3, 4, 6, 7; "
             "partly 5 (8 of the 9 cells); not detected: the cropped items. In-sample: the v0.12.0 rules were "
             "written from this review (v0.11.0 caught 1.5 of 8), so expect a lower rate on the next file")

CATEGORIES: dict[str, Category] = {c.id: c for c in (
    Category("dcf", "DCF", (r"\bdcf\b", r"\bwacc\b", r"terminal (value|growth)", r"discount factor",
                            r"unlevered (free )?cash flow", r"\bufcf\b", r"\bfcff\b", r"enterprise value",
                            r"present value", r"mid-?year"),
             ("free cash flow build: D&A, capex and working capital tied to their own schedules",
              "terminal value: growth below the discount rate, exit multiple consistent with the peers",
              "WACC built from components (risk-free, beta, premium, cost of debt, weights)",
              "assumption values against history (margins, persistence factors)",
              "stub periods and mid-year discounting"),
             rules=("F-DA-001",), cases=(WALMART, WALMART_FIXED)),
    Category("operating", "Operating Model", (r"revenue build", r"\bopex\b", r"headcount", r"\bkpi", r"budget",
                                              r"operating model", r"unit economics", r"cohort", r"price x volume"),
             ("revenue drivers tied to volumes and prices", "costs scale with their drivers",
              "working capital days consistent with history", "three statements balance and cash reconciles")),
    Category("lbo", "LBO", (r"\blbo\b", r"sponsor", r"exit multiple", r"\bmoic\b", r"revolver", r"\bpik\b",
                            r"senior (term|debt)", r"cash sweep", r"leverage"),
             ("sources equal uses at close", "debt sized on the base case, covenants tested",
              "cash sweep and revolver logic, interest on average balances", "exit value and returns",
              "management rollover and fees"),
             rules=("F-WF-001",)),
    Category("comps", "Comps", (r"\bcomps?\b", r"comparable", r"\bpeers?\b", r"ev\s*/\s*ebitda", r"\bp\s*/\s*e\b",
                                r"trading multiple", r"precedent", r"multiples?"),
             ("peer statistics honour the inclusion flags", "prices and dates sourced and labelled",
              "calendarisation to a common year end", "net debt and share count built from components",
              "screens consistent with the stated thresholds"),
             cases=(TANALINK,)),
    Category("project_finance", "Project Finance", (r"\bcfads\b", r"\bdscr\b", r"\bllcr\b", r"construction",
                                                    r"\bcod\b", r"sculpt", r"reserve account", r"\bdsra\b",
                                                    r"availability"),
             ("debt sculpted to the target DSCR", "reserve accounts funded and released",
              "lock-up and default ratios tested every period", "construction draws and IDC",
              "tax and depreciation timing"),
             rules=("F-WF-001",)),
    Category("multi_tranche", "Multi-Tranche Returns", (r"tranche", r"class [abc]\b", r"waterfall", r"securiti",
                                                        r"\bnotes?\b", r"senior", r"mezz", r"junior", r"subordinat",
                                                        r"turbo", r"cover trigger"),
             ("deal sized on a fixed case, not on the selected scenario (F-SCN-001 checks this)",
              "lock-up / cash-trap triggers before cash leaks to equity (F-WF-001 asks the question)",
              "each class's balance rolled forward from its own flows, not linked to the waterfall",
              "independent checks (against the case grids), not restated plugs",
              "loss allocation and tranche returns per scenario"),
             rules=("F-WF-001",), cases=(MUSIC,), severity={"F-SCN-001": "CRITICAL"}),
    Category("dataroom", "Dataroom Summary", (r"data ?room", r"\bindex\b", r"document list", r"\bvdr\b",
                                              r"q&a", r"checklist"),
             ("every figure traced to a named document", "dates and versions stated", "no orphan references")),
    Category(OTHER, "Other", (), ("the reviewer's general criteria: inputs, links, checks, presentation",)),
)}
ALIASES = {"dcf": "dcf", "operating": "operating", "operating model": "operating", "operating_model": "operating",
           "lbo": "lbo", "comps": "comps", "comparables": "comps", "project finance": "project_finance",
           "project_finance": "project_finance", "pf": "project_finance", "multi-tranche returns": "multi_tranche",
           "multi_tranche": "multi_tranche", "multi-tranche": "multi_tranche", "tranche": "multi_tranche",
           "dataroom summary": "dataroom", "dataroom": "dataroom", "data room": "dataroom", "other": OTHER,
           "auto": "auto"}
MIN_SCORE = 6           # distinct signal hits needed to call a category
MIN_LEAD = 1.5          # and the winner must lead the runner-up by this ratio; otherwise Other
CATEGORY_RULES = {r for c in CATEGORIES.values() for r in c.rules}


def resolve(name: str | None) -> str:
    key = (name or "auto").strip().lower()
    if key not in ALIASES:
        raise ValueError(f"unknown category {name!r}; choose one of: auto, "
                         + ", ".join(c.name for c in CATEGORIES.values()))
    return ALIASES[key]


def detect(sheet_names: list[str], texts: list[str]) -> dict[str, Any]:
    """Score every category by the distinct signals found in sheet names (counted three times) and text labels."""
    scores: dict[str, float] = {}
    hits: dict[str, list[str]] = {}
    blob_sheets = "\n".join(sheet_names).lower()
    sample = [t.lower() for t in texts[:200_000]]
    for c in CATEGORIES.values():
        sc = 0.0
        for sig in c.signals:
            rx = re.compile(sig, re.I)
            if rx.search(blob_sheets):
                sc += 3
                hits.setdefault(c.id, []).append(sig + " (sheet)")
            n = sum(1 for t in sample if rx.search(t))
            if n:
                sc += min(3.0, 1 + math.log10(n))
                hits.setdefault(c.id, []).append(f"{sig} ({n} label(s))")
        scores[c.id] = round(sc, 2)
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    best, second = ranked[0], ranked[1] if len(ranked) > 1 else ("", 0.0)
    reliable = best[1] >= MIN_SCORE and best[1] >= MIN_LEAD * max(second[1], 0.01)
    return {"id": best[0] if reliable else OTHER, "scores": dict(ranked), "signals": hits.get(best[0], [])[:12],
            "reliable": reliable,
            "why": (f"{CATEGORIES[best[0]].name} scored {best[1]:g} (runner-up {CATEGORIES[second[0]].name if second[0] else '-'} "
                    f"{second[1]:g})" + ("" if reliable else f"; below the bar (score >= {MIN_SCORE}, lead >= "
                                         f"{MIN_LEAD}x), so Other"))}


def calibration(cat_id: str) -> dict[str, Any]:
    """Detection rate and reviewer minutes per finding for a category, from its own cases if it has any, else
    pooled from every category's cases (labelled as such)."""
    cat = CATEGORIES[cat_id]
    cases = list(cat.cases)
    pooled = not cases
    if pooled:
        cases = [k for c in CATEGORIES.values() for k in c.cases]
    findings = sum(k.reviewer_findings for k in cases)
    minutes = sum(k.reviewer_minutes for k in cases)
    detects = sum(k.engine_detects for k in cases)
    return {"category": cat.name, "cases": [k.file for k in cases], "pooled": pooled,
            "detection_rate": round(detects / findings, 3) if findings else None,
            "reviewer_minutes_per_finding": round(minutes / findings, 1) if findings else None,
            "basis": (f"{len(cases)} reviewed file(s) "
                      + ("of other categories (none of this category yet)" if pooled else f"of this category")
                      + f": the reviewer listed {findings} finding(s) priced at {minutes:g} minutes; the engine "
                      f"reports {detects:g} of them. An inference from very few files, not a measurement.")}


def summary(cat_id: str, detected: dict[str, Any] | None, requested: str) -> dict[str, Any]:
    cat = CATEGORIES[cat_id]
    return {"id": cat.id, "name": cat.name, "requested": requested, "detection": detected,
            "rules": list(cat.rules), "checklist_not_checked": list(cat.checklist), "calibration": calibration(cat_id)}
