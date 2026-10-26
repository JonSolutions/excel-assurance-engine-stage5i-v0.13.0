"""Capabilities the specification requires but this build does not implement.

Each is registered with a stable ID and always reports NOT_TESTED with the reason, so every report shows exactly what
was not checked. Removing an entry here requires shipping the real check with tests.
"""
from __future__ import annotations

from ..models import Axis, Confidence, Severity
from ..registry import declare_unimplemented

_D = [
    ("B-SCH-001", "B", Axis.TECHNICAL, "Schema validation of every part against ECMA-376 (Open XML SDK "
     "OpenXmlValidator or XSD)", "Planned stage 6 (.NET OpenXmlValidator bridge)."),
    ("E-NAT-001", "E", Axis.TECHNICAL, "Opens, recalculates and saves in Microsoft Excel without a repair prompt",
     "Planned stage 7 (optional Windows Excel Desktop agent). Never inferred from parser success."),
    ("E-RTR-001", "E", Axis.TECHNICAL, "Excel save round-trip preserves formulas, dates, names and styles "
     "(verify-excel-save)", "Manual today: save a copy in Excel, then run 'eae diff ORIGINAL RESAVED' (formulas, "
     "values, names, sheets, calc settings). Automated native save planned for stage 7."),
    ("F-VAL-001", "F", Axis.FINANCIAL, "Valuation plugins (DCF, LBO, comps, project finance) with independent "
     "Decimal recomputation", "Planned stage 5."),
    ("G-SRC-001", "G", Axis.SOURCING, "Primary-source verification of material inputs (network-consent profile "
     "only)", "Planned stage 8."),
    ("G-PRV-001", "G", Axis.PROVENANCE, "Provenance consistency against a declared author/provenance record "
     "(never authorship inference)", "Planned stage 6."),
    ("H-UX-001", "H", Axis.USER_EXPERIENCE, "Presentation, accessibility and print checks", "Planned stage 6."),
    ("I-VBA-001", "I", Axis.SECURITY, "VBA / XLM macro source analysis", "Planned stage 6."),
    ("I-NEST-001", "I", Axis.SECURITY, "Recursive inspection of embedded packages and OLE objects",
     "Planned stage 6."),
]

for rid, layer, axis, title, plan in _D:
    declare_unimplemented(
        id=rid, title=title, layer=layer, axis=axis, category="not-implemented", severity=Severity.MAJOR,
        confidence=Confidence.HIGH, rationale="Required by the master specification.",
        detection="Not implemented in this build; always reported NOT_TESTED.", remedy="n/a",
        follow_up=plan)
