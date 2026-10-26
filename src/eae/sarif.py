"""SARIF 2.1.0 rendering of a report, derived only from report.json (so it cannot disagree with it).

Every rule result is emitted, not only failures, using SARIF's result ``kind``: pass, fail, review, open
(INCONCLUSIVE / NOT_TESTED / ERROR_DURING_TEST) and notApplicable. Checks that did not run are also listed as tool
execution notifications, so a SARIF consumer that shows only failures still sees that coverage was incomplete.
"""
from __future__ import annotations

from typing import Any

SARIF_SCHEMA = "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json"
KIND = {"PASS": "pass", "FAIL": "fail", "WARN": "fail", "REVIEW_REQUIRED": "review", "INCONCLUSIVE": "open",
        "NOT_TESTED": "open", "ERROR_DURING_TEST": "open", "NOT_APPLICABLE": "notApplicable",
        "ACCEPTED_EXCEPTION": "fail"}
LEVEL_OF_SEVERITY = {"BLOCKER": "error", "CRITICAL": "error", "MAJOR": "warning", "MINOR": "note", "INFO": "note"}


def _level(r: dict) -> str:
    if r["status"] == "FAIL" or (r["status"] == "ACCEPTED_EXCEPTION" and r.get("original_status") == "FAIL"):
        return "error"
    if r["status"] in ("WARN", "ACCEPTED_EXCEPTION"):
        return "warning"
    return "none"   # SARIF: level must be "none" when kind is not "fail"


def _logical(ev: dict) -> list[dict]:
    loc = ev.get("location", {})
    out = []
    if "cell" in loc and "sheet" in loc:
        out.append({"fullyQualifiedName": f"{loc['sheet']}!{loc['cell']}", "kind": "element"})
    elif "sheet" in loc:
        out.append({"fullyQualifiedName": str(loc["sheet"]), "kind": "element"})
    if "name" in loc:
        out.append({"fullyQualifiedName": f"name:{loc['name']}", "kind": "variable"})
    if "part" in loc:
        out.append({"fullyQualifiedName": str(loc["part"]), "kind": "resource"})
    return out


def render_sarif(rep: dict[str, Any], catalog: dict[str, dict] | None = None) -> dict[str, Any]:
    inp = rep["input"]
    rules, index = [], {}
    for r in rep["results"]:
        index[r["rule_id"]] = len(rules)
        meta = (catalog or {}).get(r["rule_id"], {})
        rule: dict[str, Any] = {
            "id": r["rule_id"], "name": r["rule_id"].replace("-", ""),
            "shortDescription": {"text": r["title"]},
            "defaultConfiguration": {"level": LEVEL_OF_SEVERITY.get(r["severity"], "warning")},
            "properties": {"layer": r["layer"], "axis": r["axis"], "category": r["category"],
                           "severity": r["severity"], "confidence": r["confidence"],
                           "rule_version": r["rule_version"]},
        }
        if meta.get("rationale"):
            rule["fullDescription"] = {"text": meta["rationale"]}
        if meta.get("remedy") or r.get("remedy"):
            rule["help"] = {"text": meta.get("remedy") or r.get("remedy")}
        rules.append(rule)
    results, notes = [], []
    for r in rep["results"]:
        evidence = r.get("evidence", [])
        logical = []
        for ev in evidence:
            for ll in _logical(ev):
                if ll not in logical:
                    logical.append(ll)
        location: dict[str, Any] = {"physicalLocation": {"artifactLocation": {"uri": inp["file_name"], "index": 0}}}
        if logical:
            location["logicalLocations"] = logical[:50]
        res: dict[str, Any] = {
            "ruleId": r["rule_id"], "ruleIndex": index[r["rule_id"]], "kind": KIND[r["status"]], "level": _level(r),
            "message": {"text": r["message"]}, "locations": [location],
            "properties": {"eae_status": r["status"], "severity": r["severity"], "confidence": r["confidence"],
                           "reproduce": r["reproduce"]},
        }
        if evidence:
            res["properties"]["evidence"] = evidence
        if r.get("evidence_truncated"):
            res["properties"]["evidence_truncated"] = r["evidence_truncated"]
        if r.get("reason"):
            res["properties"]["reason"] = r["reason"]
        if r["status"] == "ACCEPTED_EXCEPTION":
            w = r.get("waiver") or {}
            res["suppressions"] = [{"kind": "external", "status": "accepted",
                                    "justification": f"{w.get('reason', '')} (approved by {w.get('approver', '?')}, "
                                                     f"expires {w.get('expires', '?')})"}]
        results.append(res)
        if r["status"] in ("NOT_TESTED", "INCONCLUSIVE", "ERROR_DURING_TEST"):
            notes.append({"descriptor": {"id": r["rule_id"], "index": index[r["rule_id"]]},
                          "level": "error" if r["status"] == "ERROR_DURING_TEST" else "warning",
                          "message": {"text": f"{r['status']}: {r.get('reason') or r['message']}"}})
    v = rep["verdict"]
    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "Excel Assurance Engine", "version": rep["engine"]["version"],
                                "semanticVersion": rep["engine"]["version"], "rules": rules,
                                "properties": {"rule_catalog_version": rep["engine"]["rule_catalog_version"]}}},
            "artifacts": [{"location": {"uri": inp["file_name"]}, "length": inp["size_bytes"],
                           "hashes": {"sha-256": inp["sha256"]}}],
            "invocations": [{"executionSuccessful": not any(r["status"] == "ERROR_DURING_TEST"
                                                            for r in rep["results"]),
                             "toolExecutionNotifications": notes}],
            "results": results,
            "properties": {"verdict": v["overall"], "axes": v["axes"], "full_verification": v["full_verification"],
                           "statement": v["statement"], "profile": rep["profile"]["id"],
                           "profile_version": rep["profile"]["version"]},
        }],
    }
