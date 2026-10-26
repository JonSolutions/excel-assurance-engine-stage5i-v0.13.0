"""Layer B package rules: content types, relationships, part names, namespaces, workbook linkage, calcChain."""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..context import AuditContext
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..opc import (CT_TO_EXT, MC_NS, REL_TARGET_CT, SML_STRICT, SML_TRANSITIONAL, WORKBOOK_CT, part_name_problems)
from ..registry import rule
from ..xmlsafe import lname, ns
from ._common import CALCCHAIN_REF, MCE_REF, OPC_REF, SML_REF, ZIP_LIST_CMD, ev_part

SHOW_CT = "unzip -p {file} '[Content_Types].xml'"
SHOW_RELS = "unzip -l {file} '*.rels' && unzip -p {file} '_rels/.rels' 'xl/_rels/workbook.xml.rels'"
SHEET_RELS = {"worksheet", "chartsheet", "dialogsheet", "macrosheet"}
_XSD_ID = re.compile(r"^[A-Za-z_][\w.\-]*$")
_BAD_SHEET_CHARS = set('[]:*?/\\')


def _rel_ev(r, observed, expected=None) -> Evidence:
    loc = {"part": r.rels_part}
    if r.id:
        loc["relationship_id"] = r.id
    return Evidence("relationship", loc, observed, expected, note=f"Type={r.type} Target={r.target}")


@rule(id="B-OPC-001", title="[Content_Types].xml is present, parseable and in the OPC namespace", layer="B",
      axis=Axis.TECHNICAL, category="package", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Without a valid content-types stream no part has a defined type; Excel refuses or repairs.",
      detection="Presence of the ZIP item, well-formed parse, root element {OPC content-types namespace}Types.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("opc",), reproduce=SHOW_CT)
def content_types_present(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    xs = ctx.get("xml")
    if opc.content_types is None:
        return ctx.make(meta, Status.FAIL, "[Content_Types].xml is missing.",
                        [ev_part("[Content_Types].xml", "absent", "present at package root")])
    res = xs.results.get("[Content_Types].xml")
    if res is None or res.root is None:
        return ctx.make(meta, Status.FAIL, "[Content_Types].xml could not be parsed.",
                        [ev_part("[Content_Types].xml", "; ".join(p.message for p in res.problems) if res else
                                 xs.skipped.get("[Content_Types].xml", "not parsed"), "well-formed XML")])
    if not opc.content_types.root_ok:
        return ctx.make(meta, Status.FAIL, "[Content_Types].xml has the wrong root element or namespace.",
                        [ev_part("[Content_Types].xml", res.root.tag,
                                 "{http://schemas.openxmlformats.org/package/2006/content-types}Types")])
    return ctx.passed(meta, "[Content_Types].xml present and valid at the root level.")


@rule(id="B-OPC-002", title="Content-type declarations are unique, complete and refer to existing parts",
      layer="B", axis=Axis.TECHNICAL, category="package", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Duplicate or incomplete declarations are ambiguous; overrides for absent parts indicate a package "
                "assembled or edited outside the authoring application.",
      detection="Defaults unique per extension (case-insensitive), Overrides unique per part name, required "
                "attributes present, Override part names start with '/', and each Override names an existing part.",
      remedy="Re-save from the authoring application.",
      false_positives="Overrides for absent parts are tolerated by Excel; reported as WARN, not FAIL.",
      references=(OPC_REF,), needs=("opc",), reproduce=SHOW_CT)
def content_type_decls(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ct = opc.content_types
    if ct is None or not ct.root_ok:
        return ctx.not_tested(meta, "content types unavailable (see B-OPC-001)")
    hard = [ev_part("[Content_Types].xml", p) for p in ct.problems]
    parts_lower = {p.lower() for p in opc.parts}
    soft = [ev_part("[Content_Types].xml", f"Override for '{ct.override_names[k]}' but the part does not exist",
                    "every Override names an existing part") for k in sorted(ct.overrides) if k not in parts_lower]
    if hard:
        return ctx.make(meta, Status.FAIL, f"{len(hard)} invalid content-type declaration(s).", hard + soft)
    if soft:
        return ctx.make(meta, Status.WARN, f"{len(soft)} Override(s) refer to parts that do not exist.", soft)
    return ctx.passed(meta, f"{len(ct.defaults)} Default and {len(ct.overrides)} Override declarations are valid.")


@rule(id="B-OPC-003", title="Every part has a content type", layer="B", axis=Axis.TECHNICAL, category="package",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="A part without a content type is not a valid OPC part; Excel shows a repair prompt.",
      detection="Each ZIP item (except [Content_Types].xml) must match an Override or a Default extension.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("opc",), reproduce=SHOW_CT)
def content_type_coverage(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ct = opc.content_types
    if ct is None or not ct.root_ok:
        return ctx.not_tested(meta, "content types unavailable (see B-OPC-001)")
    ev = [ev_part(p, "no Override and no Default for its extension", "a declared content type")
          for p in opc.parts if p != "[Content_Types].xml" and ct.of(p) is None]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} part(s) have no content type.", ev)
    return ctx.passed(meta, f"All {len(opc.parts) - 1} parts have a content type.")


@rule(id="B-OPC-004", title="Part names follow the OPC part-name grammar", layer="B", axis=Axis.TECHNICAL,
      category="package", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Invalid part names (empty segments, trailing dots, encoded separators) are rejected or remapped "
                "inconsistently by consumers.",
      detection="Segment checks derived from the OPC part-name rules.", remedy="Re-save from the authoring "
      "application.", references=(OPC_REF,), needs=("opc",), reproduce=ZIP_LIST_CMD)
def part_names(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ev = [ev_part(p, "; ".join(probs), "valid OPC part name") for p in opc.parts
          if (probs := part_name_problems(p))]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} invalid part name(s).", ev)
    return ctx.passed(meta, f"All {len(opc.parts)} part names are valid.")


@rule(id="B-REL-001", title="Package root relationships identify exactly one main workbook part", layer="B",
      axis=Axis.TECHNICAL, category="relationships", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Excel locates the workbook only through the officeDocument relationship in _rels/.rels.",
      detection="Parse _rels/.rels; exactly one internal officeDocument relationship whose target exists.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("opc",), reproduce=SHOW_RELS)
def root_rels(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    if "_rels/.rels" not in opc.parts:
        return ctx.make(meta, Status.FAIL, "_rels/.rels is missing.", [ev_part("_rels/.rels", "absent", "present")])
    if "_rels/.rels" in opc.rels_parse_errors:
        return ctx.make(meta, Status.FAIL, "_rels/.rels could not be parsed.",
                        [ev_part("_rels/.rels", opc.rels_parse_errors["_rels/.rels"], "well-formed XML")])
    docs = [r for r in opc.rels_from("") if r.short_type == "officeDocument"]
    if len(docs) != 1:
        return ctx.make(meta, Status.FAIL, f"{len(docs)} officeDocument relationships in _rels/.rels.",
                        [ev_part("_rels/.rels", f"{len(docs)} officeDocument relationships", "exactly 1")]
                        + [_rel_ev(r, "officeDocument relationship") for r in docs])
    r = docs[0]
    if r.external or not r.resolved or r.resolved not in opc.parts:
        return ctx.make(meta, Status.FAIL, "The officeDocument relationship does not resolve to a part.",
                        [_rel_ev(r, r.resolve_error or f"target '{r.resolved}' not in package", "existing part")])
    return ctx.passed(meta, f"Main workbook part is '{r.resolved}'.",
                      [_rel_ev(r, f"resolves to {r.resolved}")])


@rule(id="B-REL-002", title="Relationship parts are well-formed (namespace, attributes, unique valid Ids)",
      layer="B", axis=Axis.TECHNICAL, category="relationships", severity=Severity.CRITICAL,
      confidence=Confidence.HIGH,
      rationale="Duplicate or missing relationship Ids make references ambiguous; Excel repairs such files.",
      detection="Each .rels part: root {OPC relationships namespace}Relationships; each Relationship has Id, Type "
                "and Target; Ids unique within the part and valid xsd:ID; TargetMode is Internal or External.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("opc",), reproduce=SHOW_RELS)
def rels_wellformed(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ev = [ev_part(p, why, "parseable relationships part") for p, why in sorted(opc.rels_parse_errors.items())]
    ev += [ev_part(p, why) for p, why in opc.rels_problems]
    ids = defaultdict(Counter)
    for r in opc.relationships:
        missing = [a for a, v in (("Id", r.id), ("Type", r.type), ("Target", r.target)) if not v]
        if missing:
            ev.append(_rel_ev(r, f"missing attribute(s): {', '.join(missing)}", "Id, Type and Target present"))
        if r.id:
            ids[r.rels_part][r.id] += 1
            if not _XSD_ID.match(r.id):
                ev.append(_rel_ev(r, f"Id '{r.id}' is not a valid xsd:ID", "xsd:ID"))
        if r.resolve_error.startswith("invalid TargetMode"):
            ev.append(_rel_ev(r, r.resolve_error, "Internal or External"))
    for part, counter in ids.items():
        for rid, n in counter.items():
            if n > 1:
                ev.append(ev_part(part, f"relationship Id '{rid}' used {n} times", "unique Id",
                                  relationship_id=rid))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} relationship-part problem(s).", ev)
    n = len({r.rels_part for r in opc.relationships})
    return ctx.passed(meta, f"{len(opc.relationships)} relationships in {n} relationship parts are well-formed.")


@rule(id="B-REL-003", title="Internal relationship targets resolve to existing parts", layer="B",
      axis=Axis.TECHNICAL, category="relationships", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="A dangling relationship points to content that does not exist; Excel repairs or refuses.",
      detection="Each internal Target resolved against its source part (RFC 3986 relative reference, percent-"
                "decoded) must name an existing part inside the package.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("opc",), reproduce=SHOW_RELS)
def dangling(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    parts = set(opc.parts)
    ev = []
    n = 0
    for r in opc.relationships:
        if r.external or r.target is None or r.resolve_error.startswith("invalid TargetMode"):
            continue
        n += 1
        if r.resolve_error:
            ev.append(_rel_ev(r, r.resolve_error, "target inside the package"))
        elif r.resolved not in parts:
            ev.append(_rel_ev(r, f"resolves to '{r.resolved}', which does not exist", "existing part"))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} dangling internal relationship(s).", ev)
    return ctx.passed(meta, f"All {n} internal relationship targets exist.")


@rule(id="B-REL-004", title="Relationship targets have the content type their relationship type requires",
      layer="B", axis=Axis.TECHNICAL, category="relationships", severity=Severity.CRITICAL,
      confidence=Confidence.HIGH,
      rationale="A worksheet relationship pointing at a styles part (for example) breaks loading.",
      detection="For relationship types in the engine's table, the target's declared content type must be in the "
                "allowed set. Relationship types outside the table are listed as not checked.",
      remedy="Re-save from the authoring application.", references=(OPC_REF, SML_REF), needs=("opc",),
      reproduce=SHOW_RELS)
def rel_content_types(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ct = opc.content_types
    if ct is None or not ct.root_ok:
        return ctx.not_tested(meta, "content types unavailable (see B-OPC-001)")
    parts = set(opc.parts)
    ev, unchecked, checked = [], Counter(), 0
    for r in opc.relationships:
        if r.external or not r.resolved or r.resolved not in parts:
            continue
        allowed = REL_TARGET_CT.get(r.short_type)
        if allowed is None:
            unchecked[r.short_type] += 1
            continue
        checked += 1
        actual = ct.of(r.resolved)
        if actual not in allowed:
            ev.append(_rel_ev(r, f"target content type {actual!r}", sorted(allowed)))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} relationship(s) target a part of the wrong type.", ev)
    note = [Evidence("coverage", {}, f"relationship types not checked: {dict(sorted(unchecked.items()))}")] \
        if unchecked else []
    return ctx.passed(meta, f"{checked} relationship(s) checked; {sum(unchecked.values())} of unlisted types not "
                      "checked.", note)


@rule(id="B-REL-005", title="Relationship parts belong to existing source parts", layer="B", axis=Axis.TECHNICAL,
      category="relationships", severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="A .rels part whose source part is missing is a leftover from incomplete editing.",
      detection="Source part derived from the .rels path (dir/_rels/name.rels -> dir/name) must exist.",
      remedy="Remove the orphan relationships part after confirming it is unused.", references=(OPC_REF,),
      needs=("opc",), reproduce=ZIP_LIST_CMD)
def rels_source(ctx: AuditContext, meta):
    from ..opc import source_of_rels
    opc = ctx.get("opc")
    parts = set(opc.parts)
    ev = []
    for p in opc.parts:
        src = source_of_rels(p)
        if src is None:
            if p.endswith(".rels"):
                ev.append(ev_part(p, "'.rels' part not inside a '_rels' folder", "<dir>/_rels/<name>.rels"))
            continue
        if src and src not in parts:
            ev.append(ev_part(p, f"source part '{src}' does not exist", "existing source part"))
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} relationship part(s) have no source part.", ev)
    return ctx.passed(meta, "Every relationship part has an existing source part.")


@rule(id="B-REL-006", title="No relationship targets [Content_Types].xml or a relationships part", layer="B",
      axis=Axis.TECHNICAL, category="relationships", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="OPC forbids relationships to the content-types stream or to relationship parts.",
      detection="Resolved internal targets compared with '[Content_Types].xml' and '*.rels'.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("opc",), reproduce=SHOW_RELS)
def rel_forbidden_targets(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ev = [_rel_ev(r, f"targets '{r.resolved}'", "a normal part") for r in opc.relationships
          if r.resolved and (r.resolved == "[Content_Types].xml" or r.resolved.endswith(".rels"))]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} forbidden relationship target(s).", ev)
    return ctx.passed(meta, "No relationship targets a forbidden part.")


@rule(id="B-PKG-001", title="No orphaned parts (unreachable from the package root)", layer="B",
      axis=Axis.TECHNICAL, category="package", severity=Severity.MINOR, confidence=Confidence.MEDIUM,
      rationale="Parts no relationship chain reaches are invisible to Excel but still travel with the file; they "
                "can carry stale or hidden data.",
      detection="Breadth-first walk of internal relationships from _rels/.rels; parts never reached are listed.",
      remedy="Inspect orphaned parts; remove them in a reviewed re-save if they are not needed.",
      false_positives="Some third-party tools leave harmless leftovers (e.g. unreferenced thumbnails).",
      references=(OPC_REF,), needs=("opc",), reproduce=SHOW_RELS)
def orphans(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ev = [ev_part(p, "not reachable from _rels/.rels", "referenced by a relationship chain") for p in opc.parts
          if p != "[Content_Types].xml" and not p.endswith(".rels") and p not in opc.reachable]
    if ev:
        return ctx.make(meta, Status.WARN, f"{len(ev)} orphaned part(s).", ev)
    return ctx.passed(meta, "Every part is reachable from the package root.")


@rule(id="B-PKG-002", title="Workbook content type matches the file extension", layer="B", axis=Axis.TECHNICAL,
      category="package", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="A macro-enabled workbook renamed to .xlsx (or vice versa) misleads users and gatekeepers; Excel "
                "refuses to open such files.",
      detection="Declared content type of the main workbook part compared with the content type implied by the "
                "extension.", remedy="Save with the extension that matches the workbook type.",
      references=(OPC_REF, SML_REF), needs=("opc",), reproduce=SHOW_CT)
def workbook_ct(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ct = opc.content_types
    if ct is None or not ct.root_ok or not opc.workbook_part:
        return ctx.not_tested(meta, "workbook part or content types unavailable (see B-OPC-001, B-REL-001)")
    actual = ct.of(opc.workbook_part)
    ext = ctx.intake.extension
    expected = WORKBOOK_CT.get(ext)
    if actual not in CT_TO_EXT:
        return ctx.make(meta, Status.FAIL, "The main part does not have a SpreadsheetML workbook content type.",
                        [ev_part(opc.workbook_part, actual, sorted(CT_TO_EXT))])
    if expected and actual != expected:
        return ctx.make(meta, Status.FAIL, f"Extension '{ext}' but the package declares a "
                        f"'{CT_TO_EXT[actual]}' workbook.", [ev_part(opc.workbook_part, actual, expected)])
    return ctx.passed(meta, f"Workbook content type matches '{ext}'.")


@rule(id="B-PKG-003", title="SpreadsheetML parts use the correct root namespace consistently", layer="B",
      axis=Axis.TECHNICAL, category="package", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="A wrong root namespace makes the part unreadable; mixing Strict and Transitional namespaces in one "
                "package is not a valid conformance class.",
      detection="Root element namespace of the workbook part and of every worksheet/chartsheet part.",
      remedy="Re-save from the authoring application.", references=(SML_REF,), needs=("opc",),
      reproduce="unzip -p {file} xl/workbook.xml | head -c 600")
def namespaces(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    xs = ctx.get("xml")
    if not opc.workbook_part:
        return ctx.not_tested(meta, "workbook part unavailable (see B-REL-001)")
    targets = [opc.workbook_part] + [r.resolved for r in opc.rels_from(opc.workbook_part)
                                     if r.short_type in ("worksheet", "chartsheet") and r.resolved]
    ev, seen = [], set()
    for part in targets:
        res = xs.results.get(part)
        if res is None or not res.parsed:
            continue
        uri = ns(res.root_tag)
        if uri not in (SML_TRANSITIONAL, SML_STRICT):
            ev.append(ev_part(part, f"root {res.root_tag}", f"{{{SML_TRANSITIONAL}}} or {{{SML_STRICT}}}"))
        else:
            seen.add(uri)
    if len(seen) > 1:
        ev.append(ev_part(opc.workbook_part, "Strict and Transitional SpreadsheetML namespaces mixed",
                          "one conformance class"))
    if ev:
        return ctx.make(meta, Status.FAIL, "SpreadsheetML namespace problem(s).", ev)
    cls = "Strict" if seen == {SML_STRICT} else "Transitional"
    return ctx.passed(meta, f"{len(targets)} SpreadsheetML part(s) use the {cls} namespace.")


@rule(id="B-PKG-004", title="mc:Ignorable prefixes are declared", layer="B", axis=Axis.TECHNICAL,
      category="package", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Markup Compatibility requires every prefix listed in mc:Ignorable to be a declared namespace; "
                "otherwise conforming consumers must treat the part as an error.",
      detection="For each parsed part root, each token of mc:Ignorable must be declared on the root element.",
      remedy="Re-save from the authoring application.",
      false_positives="Prefixes declared on an ancestor are impossible for a root element, so none expected.",
      references=(MCE_REF,), needs=("xml",), reproduce="unzip -p {file} <part> | head -c 800")
def ignorable(ctx: AuditContext, meta):
    xs = ctx.get("xml")
    ev = []
    checked = 0
    for name, res in sorted(xs.results.items()):
        if not res.parsed:
            continue
        val = res.root_attrs.get(f"{{{MC_NS}}}Ignorable")
        if not val:
            continue
        checked += 1
        declared = res.declared_prefixes or {}
        for prefix in val.split():
            if prefix not in declared:
                ev.append(ev_part(name, f"mc:Ignorable lists undeclared prefix '{prefix}'",
                                  "declared namespace prefix", line=1))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} undeclared ignorable prefix(es).", ev)
    return ctx.passed(meta, f"{checked} part(s) with mc:Ignorable checked; all prefixes declared.")


@rule(id="B-WB-001", title="Workbook sheet entries resolve to sheet parts", layer="B", axis=Axis.TECHNICAL,
      category="workbook", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Each <sheet r:id> must reference a worksheet/chartsheet/dialogsheet/macrosheet relationship whose "
                "target exists, or the sheet cannot load.",
      detection="Match every sheet's r:id against the workbook part's relationships.",
      remedy="Re-save from the authoring application.", references=(SML_REF,), needs=("workbook", "opc"),
      reproduce="unzip -p {file} xl/workbook.xml xl/_rels/workbook.xml.rels")
def sheets_resolve(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    opc = ctx.get("opc")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read (see B-REL-001, A-XML-001)")
    rels = {r.id: r for r in opc.rels_from(wb.part)}
    parts = set(opc.parts)
    ev = []
    if not wb.sheets:
        ev.append(ev_part(wb.part, "no <sheet> elements", "at least one sheet"))
    for s in wb.sheets:
        r = rels.get(s.rid)
        if r is None:
            ev.append(ev_part(wb.part, f"sheet '{s.name}' r:id={s.rid!r} has no relationship", "existing r:id",
                              sheet_position=s.position))
        elif r.short_type not in SHEET_RELS:
            ev.append(ev_part(wb.part, f"sheet '{s.name}' r:id={s.rid} is a '{r.short_type}' relationship",
                              sorted(SHEET_RELS), sheet_position=s.position))
        elif not r.resolved or r.resolved not in parts:
            ev.append(ev_part(wb.part, f"sheet '{s.name}' target '{r.resolved}' does not exist", "existing part",
                              sheet_position=s.position))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} sheet linkage problem(s).", ev)
    return ctx.passed(meta, f"All {len(wb.sheets)} sheets resolve to sheet parts.")


@rule(id="B-WB-002", title="Sheet names are valid and unique", layer="B", axis=Axis.TECHNICAL, category="workbook",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="Excel requires sheet names of 1-31 characters, without []:*?/\\, not beginning or ending with an "
                "apostrophe, and unique ignoring case.",
      detection="Each sheet name attribute in the workbook part.", remedy="Rename the sheet in Excel.",
      references=(SML_REF, "Microsoft Excel specifications and limits"), needs=("workbook",),
      reproduce="unzip -p {file} xl/workbook.xml")
def sheet_names(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    ev, seen = [], {}
    for s in wb.sheets:
        n = s.name or ""
        why = []
        if not n:
            why.append("empty")
        if len(n) > 31:
            why.append(f"{len(n)} characters")
        if set(n) & _BAD_SHEET_CHARS:
            why.append("contains one of []:*?/\\")
        if n.startswith("'") or n.endswith("'"):
            why.append("begins or ends with an apostrophe")
        key = n.casefold()
        if key in seen:
            why.append(f"duplicates sheet {seen[key]} (case-insensitive)")
        seen.setdefault(key, s.position)
        if why:
            ev.append(ev_part(wb.part, f"sheet name {n!r}: {', '.join(why)}", "valid unique sheet name",
                              sheet_position=s.position))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} invalid sheet name(s).", ev)
    return ctx.passed(meta, f"{len(wb.sheets)} sheet names are valid and unique.")


@rule(id="B-WB-003", title="sheetId values are unique positive integers", layer="B", axis=Axis.TECHNICAL,
      category="workbook", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Duplicate or invalid sheetId values break calcChain and defined-name scoping.",
      detection="sheetId attribute of every sheet element.", remedy="Re-save from the authoring application.",
      references=(SML_REF,), needs=("workbook",), reproduce="unzip -p {file} xl/workbook.xml")
def sheet_ids(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    ev = []
    counts = Counter(s.sheet_id for s in wb.sheets)
    for s in wb.sheets:
        if not (s.sheet_id or "").isdigit() or int(s.sheet_id) < 1:
            ev.append(ev_part(wb.part, f"sheet '{s.name}' sheetId={s.sheet_id!r}", "positive integer",
                              sheet_position=s.position))
        elif counts[s.sheet_id] > 1:
            ev.append(ev_part(wb.part, f"sheet '{s.name}' sheetId={s.sheet_id} is shared by {counts[s.sheet_id]} "
                              "sheets", "unique", sheet_position=s.position))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} sheetId problem(s).", ev)
    return ctx.passed(meta, f"{len(wb.sheets)} sheetId values are unique positive integers.")


@rule(id="B-WB-004", title="At least one sheet is visible", layer="B", axis=Axis.USER_EXPERIENCE,
      category="workbook", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A workbook whose sheets are all hidden or veryHidden is unusable without repair or VBA.",
      detection="state attribute of every sheet element (absent means visible).",
      remedy="Unhide at least one sheet in Excel.", references=(SML_REF,), needs=("workbook",),
      reproduce="unzip -p {file} xl/workbook.xml")
def visible_sheet(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    if not wb.sheets:
        return ctx.not_applicable(meta, "No sheets (reported by B-WB-001).")
    if all(s.state in ("hidden", "veryHidden") for s in wb.sheets):
        return ctx.make(meta, Status.WARN, "Every sheet is hidden.",
                        [ev_part(wb.part, f"sheet '{s.name}' state={s.state}", "at least one visible",
                                 sheet_position=s.position) for s in wb.sheets])
    hidden = [s for s in wb.sheets if s.state != "visible"]
    return ctx.passed(meta, f"{len(wb.sheets) - len(hidden)} visible sheet(s); {len(hidden)} hidden.",
                      [ev_part(wb.part, f"sheet '{s.name}' state={s.state}", sheet_position=s.position)
                       for s in hidden])


@rule(id="B-CALC-001", title="calcChain.xml, if present, refers only to existing sheets", layer="B",
      axis=Axis.TECHNICAL, category="calculation", severity=Severity.MINOR, confidence=Confidence.MEDIUM,
      rationale="calcChain.xml is OPTIONAL: its absence is legal, is not corruption and is not evidence of how the "
                "file was authored (Excel rebuilds the chain at load). A chain that names non-existent sheets is "
                "stale and can trigger Excel's repair prompt.",
      detection="If the calcChain part exists, every <c> element's effective i (sheet id, inherited from the "
                "previous element when omitted) must be a sheetId in the workbook.",
      remedy="Let Excel rebuild the chain (remove calcChain.xml and its relationship in a reviewed re-save).",
      false_positives="NEGATIVE CONTROL: a missing calcChain.xml must never be reported as a defect.",
      references=(CALCCHAIN_REF, SML_REF), needs=("opc", "workbook"),
      reproduce="unzip -p {file} xl/calcChain.xml | head -c 2000")
def calc_chain(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    wb = ctx.get("workbook")
    xs = ctx.get("xml")
    chain = None
    if opc.workbook_part:
        chain = next((r.resolved for r in opc.rels_from(opc.workbook_part) if r.short_type == "calcChain"), None)
    if chain is None or chain not in opc.parts:
        return ctx.not_applicable(meta, "No calcChain.xml. This is permitted: the calculation chain is optional and "
                                  "Excel rebuilds it on load. Not a defect and not evidence of authorship.")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    res = xs.results.get(chain)
    if res is None or res.root is None:
        return ctx.not_tested(meta, "calcChain part could not be parsed (see A-XML-001)")
    ids = {s.sheet_id for s in wb.sheets}
    bad: dict[str, int] = Counter()
    first_cell: dict[str, str] = {}
    current = None
    n = 0
    for el in res.root:
        if lname(el.tag) != "c":
            continue
        n += 1
        current = el.get("i", current)
        if current is not None and current not in ids:
            bad[current] += 1
            first_cell.setdefault(current, el.get("r", "?"))
    if bad:
        return ctx.make(meta, Status.WARN, "calcChain.xml refers to sheet ids that do not exist (stale chain).",
                        [ev_part(chain, f"i={i} used by {c} cell(s), first at {first_cell[i]}",
                                 f"one of sheetIds {sorted(ids)}") for i, c in sorted(bad.items())])
    return ctx.passed(meta, f"calcChain.xml present; {n} entries refer to existing sheets.")
