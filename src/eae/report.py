"""Deterministic JSON report, separate run metadata, and a plain-text summary.

``report.json`` contains no timestamps, host names or durations, so identical input + rule catalogue + profile give
byte-identical reports. Anything environment-dependent goes to ``run.json``.
"""
from __future__ import annotations

import json
import platform
import sys
from collections import Counter
from typing import Any

from . import REPORT_SCHEMA_VERSION, __version__
from .models import Axis, Status, Verdict
from .orchestrator import AuditOutcome
from .registry import LAYERS, RULE_CATALOG_VERSION

LIMITATIONS = [
    "ZIP and XML validity are not equivalent to opening, recalculating and saving in Microsoft Excel; that is "
    "reported as E-NAT-001 (NOT_TESTED unless a native Excel run was actually performed).",
    "Stored formula results are checked by an independent evaluator that implements a measured subset of Excel's "
    "semantics, and optionally cross-checked with LibreOffice (which is not Excel). Cells neither engine can "
    "reproduce are counted and named in E-REC-001, never assumed correct.",
    "Financial checks (F) find check formulas and statement lines by their labels and layout (periods across "
    "columns); unrecognised checks and statements are not tested, and the rules say so. Valuation plugins "
    "(F-VAL-001) are not implemented.",
    "Macros, data connections, external links and embedded objects are detected, never executed, refreshed or "
    "followed; their contents are not analysed.",
    "Encrypted or rights-managed workbooks are reported as LOCKED_OR_ENCRYPTED; no decryption is attempted.",
    "A PASS is scoped to the named profile version, rule catalogue version and recorded coverage. It is not a "
    "guarantee of acceptance by any external reviewer.",
    "Nothing in this report is evidence of human or AI authorship.",
]


def _layer_status() -> dict[str, str]:
    from .registry import REGISTRY
    impl: dict[str, list[bool]] = {k: [] for k in LAYERS}
    for meta, fn in REGISTRY.all():
        impl[meta.layer].append(fn is not None)
    out = {}
    for k, flags in impl.items():
        if not flags or not any(flags):
            out[k] = "not implemented"
        elif all(flags):
            out[k] = "implemented"
        else:
            out[k] = "partially implemented"
    return out


def _inventory(o: AuditOutcome) -> dict[str, Any]:
    inv: dict[str, Any] = {}
    f = o.ctx.facts
    zp = f.get("zip")
    if zp and zp.state == "ok":
        m = zp.value
        inv["zip"] = {"entries": len(m.entries), "zip64": m.zip64, "comment_bytes": len(m.comment),
                      "total_inflated_bytes": m.total_actual if m.total_actual else None,
                      "create_systems": dict(sorted(Counter(str(e.create_system) for e in m.entries).items()))}
    op = f.get("opc")
    if op and op.state == "ok":
        model = op.value
        ct = model.content_types
        inv["parts"] = [{"name": p, "content_type": ct.of(p) if ct else None,
                         "reachable": p in model.reachable} for p in model.parts]
        inv["relationships"] = {"total": len(model.relationships),
                                "external": sum(1 for r in model.relationships if r.external),
                                "by_type": dict(sorted(Counter(r.short_type for r in model.relationships).items()))}
        inv["workbook_part"] = model.workbook_part
        inv["calc_chain_present"] = any(r.short_type == "calcChain" for r in model.relationships)
    wb = f.get("workbook")
    if wb and wb.state == "ok" and wb.value is not None:
        w = wb.value
        inv["sheets"] = [{"position": s.position, "name": s.name, "sheet_id": s.sheet_id, "state": s.state}
                         for s in w.sheets]
        inv["defined_names"] = len(w.defined_names)
        inv["calc_properties"] = dict(sorted(w.calc_pr.items()))
        inv["date1904"] = w.date1904
    iv = f.get("inventory")
    if iv and iv.state == "ok":
        i = iv.value
        inv["worksheets"] = [s.summary() for s in i.sheets]
        inv["worksheets_not_scanned"] = dict(sorted(i.sheet_failures.items()))
        inv["features"] = i.features.to_dict()
        inv["shared_strings"] = len(i.shared_strings)
        inv["document_properties_present"] = sorted([f"core:{k}" for k in i.core] + [f"app:{k}" for k in i.app]
                                                    + list(i.custom))
    fm = f.get("formulas")
    if fm and fm.state == "ok":
        from .rules.formula_rules import sheet_roles
        inv["formula_analysis"] = fm.value.summary()
        inv["sheet_roles"] = sheet_roles(fm.value, o.profile.sheet_roles)
    return inv


def _root_cause_counts(rule_id: str, evidence) -> dict[str, int]:
    """Root causes among every evidence item, including those cut from the report for size (the fix plan charges
    per root cause, so it must not guess them from the first 50 items)."""
    from .remediation import _root_causes
    located = [e.to_dict() for e in evidence if e.location]
    untested = [d for d in located if ": not tested" in (d.get("note") or "")]
    rest = [d for d in located if ": not tested" not in (d.get("note") or "")]
    return {"located": len(located), "root_causes": len(_root_causes(rule_id, rest)) if rest else 0,
            "not_tested_located": len(untested),
            "not_tested_root_causes": len(_root_causes(rule_id, untested)) if untested else 0}


def build_report(o: AuditOutcome) -> dict[str, Any]:
    results = []
    for meta, r in o.results:
        item: dict[str, Any] = {
            "rule_id": meta.id, "rule_version": meta.version, "title": meta.title, "layer": meta.layer,
            "axis": meta.axis.value, "category": meta.category, "status": r.status.value,
            "severity": r.severity.value if r.severity else meta.severity.value,
            "confidence": (r.confidence or meta.confidence).value, "message": r.message,
        }
        if r.reason:
            item["reason"] = r.reason
        if r.evidence:
            item["evidence"] = [e.to_dict() for e in r.evidence]
        if r.evidence_truncated:
            item["evidence_truncated"] = r.evidence_truncated
            if r.evidence_full:
                item["root_causes_full"] = _root_cause_counts(meta.id, r.evidence_full)
        if r.status in (Status.FAIL, Status.WARN, Status.REVIEW_REQUIRED, Status.ACCEPTED_EXCEPTION):
            item["remedy"] = meta.remedy
            if meta.remedy_risk:
                item["remedy_risk"] = meta.remedy_risk
            if meta.false_positives:
                item["false_positive_patterns"] = meta.false_positives
        item["reproduce"] = {
            "engine": f"eae audit {o.intake.file_name} --only {meta.id} --profile {o.profile.id}",
            "independent": meta.reproduce.format(file=o.intake.file_name, rule_id=meta.id),
        }
        if r.original_status:
            item["original_status"] = r.original_status.value
            item["waiver"] = r.waiver.to_dict() if r.waiver else None
        results.append(item)
    counts = Counter(r.status.value for _, r in o.results)
    not_tested = [{"rule_id": m.id, "title": m.title, "axis": m.axis.value, "reason": r.reason}
                  for m, r in o.results if r.status is Status.NOT_TESTED]
    full = not any(r.status in (Status.NOT_TESTED, Status.INCONCLUSIVE, Status.ERROR_DURING_TEST)
                   for _, r in o.results)
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "engine": {"name": "Excel Assurance Engine", "version": __version__,
                   "rule_catalog_version": RULE_CATALOG_VERSION},
        "profile": o.profile.summary(),
        "input": o.intake.summary(),
        "verdict": {
            "overall": o.overall.value,
            "axes": {a.value: o.axis_verdicts[a].value for a in Axis},
            "full_verification": full,
            "statement": _statement(o, full),
        },
        "counts": dict(sorted(counts.items())),
        "results": results,
        "coverage": {
            "layers": {k: {"name": LAYERS[k], "status": v} for k, v in _layer_status().items()},
            "not_tested": not_tested,
        },
        "inventory": _inventory(o),
        "limitations": LIMITATIONS,
    }
    if o.evaluation_date or o.waivers_ignored:
        report["waivers"] = {"evaluation_date": o.evaluation_date, "ignored": o.waivers_ignored}
    from .remediation import plan
    cat = o.ctx.facts.get("category") if o.ctx is not None else None
    if cat is not None and cat.state == "ok":
        report["category"] = cat.value
    report["fix_plan"] = plan(report)
    return report


def _statement(o: AuditOutcome, full: bool) -> str:
    v = o.overall
    scope = f"profile '{o.profile.id}' v{o.profile.version}, rule catalogue {RULE_CATALOG_VERSION}"
    if v is Verdict.PASS:
        s = f"PASS under {scope} and the recorded coverage."
        if not full:
            s += (" Not a full verification: some capabilities were not tested and were explicitly accepted by this "
                  "profile (see coverage.not_tested).")
        if o.profile.scope_statement:
            s += " " + o.profile.scope_statement
        return s
    return {
        Verdict.FAIL: f"FAIL under {scope}: at least one rule failed with evidence.",
        Verdict.ERROR_DURING_TEST: "The engine could not complete one or more tests. This is NOT a pass.",
        Verdict.REVIEW_REQUIRED: "Human review is required before any acceptance decision.",
        Verdict.INCONCLUSIVE: "One or more checks could not reach a conclusion. This is NOT a pass.",
        Verdict.INCOMPLETE: "No failure was found among the tests that ran, but required coverage is missing. "
                            "This is NOT a pass.",
        Verdict.NOT_TESTED: "Nothing required was tested. This is NOT a pass.",
        Verdict.PASS_WITH_WARNINGS: f"Passed under {scope} with warnings that should be reviewed.",
    }[v]


def run_metadata(o: AuditOutcome | None, duration_s: float, isolation: str, started_utc: str) -> dict[str, Any]:
    return {"started_utc": started_utc, "duration_seconds": round(duration_s, 3), "python": sys.version.split()[0],
            "platform": platform.platform(), "isolation": isolation, "network": "blocked (socket guard)",
            "engine_version": __version__, "input_sha256": o.intake.sha256 if o else None,
            "limits": o.profile.limits.to_dict() if o else None}


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def render_text(report: dict[str, Any], verbose: bool = False) -> str:
    v = report["verdict"]
    lines = [f"{report['input']['file_name']}  sha256={report['input']['sha256'][:16]}...  "
             f"profile={report['profile']['id']}",
             f"OVERALL: {v['overall']}   full_verification={v['full_verification']}",
             "  " + v["statement"], "", "Axes:"]
    for a, av in v["axes"].items():
        lines.append(f"  {a:<16} {av}")
    lines.append("")
    lines.append("Counts: " + ", ".join(f"{k}={n}" for k, n in report["counts"].items()))
    shown = {"FAIL", "WARN", "REVIEW_REQUIRED", "INCONCLUSIVE", "ERROR_DURING_TEST", "ACCEPTED_EXCEPTION"}
    for r in report["results"]:
        if r["status"] in shown or (verbose and r["status"] != "PASS"):
            lines.append(f"\n[{r['status']}] {r['rule_id']} ({r['severity']}) {r['title']}")
            lines.append(f"  {r['message']}")
            if r.get("reason"):
                lines.append(f"  reason: {r['reason']}")
            for e in r.get("evidence", [])[:5]:
                lines.append(f"  - {json.dumps(e['location'], sort_keys=True)}: {e['observed']}"
                             + (f" (expected: {e['expected']})" if "expected" in e else ""))
                if e.get("note"):
                    lines.append(f"      {e['note']}")
            if len(r.get("evidence", [])) > 5:
                lines.append(f"  ... {len(r['evidence']) - 5} more in report.json")
            lines.append(f"  reproduce: {r['reproduce']['engine']}")
    nt = report["coverage"]["not_tested"]
    if nt:
        lines.append(f"\nNOT TESTED ({len(nt)}):")
        for x in nt:
            lines.append(f"  {x['rule_id']:<11} {x['title'][:70]}  [{x['reason'][:60]}]")
    out = "\n".join(lines) + "\n"
    if report.get("fix_plan"):
        from .remediation import render_text as plan_text
        out += plan_text(report["fix_plan"])
    return out
