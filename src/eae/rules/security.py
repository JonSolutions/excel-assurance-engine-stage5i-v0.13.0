"""Layer I package-level security rules. Nothing is ever executed, refreshed or fetched."""
from __future__ import annotations

import re

from ..context import AuditContext
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from ._common import OPC_REF, OWASP_UPLOAD, ZIP_LIST_CMD, ev_entry, ev_part

MS_MACRO = "Microsoft: Macro security in Office files; Excel 4.0 (XLM) macro guidance"
AUTO_NAMES = re.compile(r"^(?:_xlnm\.)?auto_(?:open|close|activate|deactivate)\w*$", re.I)
SCRIPT_SCHEMES = ("javascript:", "vbscript:", "data:")
RISKY_SCHEMES = ("file:", "smb:", "ms-", "search-ms:", "shell:", "\\\\", "//")

EXEC_MAGIC = {b"MZ": "Windows PE/MZ executable", b"\x7fELF": "ELF executable", b"\xca\xfe\xba\xbe": "Mach-O/Java",
              b"\xcf\xfa\xed\xfe": "Mach-O executable", b"\xfe\xed\xfa\xcf": "Mach-O executable", b"#!": "script"}


def _macro_parts(ctx: AuditContext) -> list[Evidence]:
    opc = ctx.get("opc")
    ct = opc.content_types
    ev: list[Evidence] = []
    for p in opc.parts:
        low = p.lower()
        ctype = ct.of(p) if ct else None
        reasons = []
        if low.endswith("vbaproject.bin"):
            reasons.append("named vbaProject.bin")
        if ctype and ("vbaproject" in ctype.lower() or "macrosheet" in ctype.lower()):
            reasons.append(f"content type {ctype}")
        if "/macrosheets/" in low or low.startswith("xl/macrosheets/"):
            reasons.append("Excel 4.0 macro sheet folder")
        if reasons:
            ev.append(ev_part(p, "; ".join(reasons), "no macro content"))
    for r in opc.relationships:
        if r.short_type in ("vbaProject", "macrosheet", "xlMacrosheet", "xlIntlMacrosheet"):
            ev.append(Evidence("relationship", {"part": r.rels_part, "relationship_id": r.id},
                               f"{r.short_type} relationship to {r.target}", "no macro relationships"))
    return ev


@rule(id="I-MAC-001", title="Macro content (VBA project, Excel 4.0 macro sheets)", layer="I", axis=Axis.SECURITY,
      category="macros", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="Macros are executable code. In a macro-free format (.xlsx/.xltx) they indicate a disguised "
                "package; in a macro-enabled format they require explicit review.",
      detection="Part names, content types and relationship types for vbaProject and macro sheets.",
      remedy="Remove macros in Excel and save as .xlsx, or obtain an approved exception for a reviewed .xlsm.",
      applicability="All packages; outcome depends on extension and profile 'macros' policy.",
      references=(MS_MACRO, OPC_REF), needs=("opc",), reproduce=ZIP_LIST_CMD)
def macros(ctx: AuditContext, meta):
    ev = _macro_parts(ctx)
    if not ev:
        return ctx.passed(meta, "No VBA project or macro-sheet parts found (by name, content type or relationship).")
    if ctx.intake.extension in (".xlsx", ".xltx"):
        return ctx.make(meta, Status.FAIL, f"Macro content inside a macro-free '{ctx.intake.extension}' package.", ev)
    if ctx.profile.macros == "fail":
        return ctx.make(meta, Status.FAIL, f"Macro content present; profile '{ctx.profile.id}' forbids macros.", ev)
    return ctx.make(meta, Status.REVIEW_REQUIRED, "Macro content present; the code was not analysed in this build.",
                    ev)


@rule(id="I-MAC-002", title="Auto-run defined names (Auto_Open and similar)", layer="I", axis=Axis.SECURITY,
      category="macros", severity=Severity.CRITICAL, confidence=Confidence.MEDIUM,
      rationale="Defined names such as Auto_Open trigger Excel 4.0 macros automatically when the file opens.",
      detection="Defined names in the workbook part matching auto_open/close/activate/deactivate.",
      remedy="Remove the auto-run name and its macro.", references=(MS_MACRO,), needs=("workbook",),
      reproduce="unzip -p {file} xl/workbook.xml | grep -io 'definedName[^>]*auto_[a-z]*'")
def auto_names(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    ev = [ev_part(wb.part, f"definedName '{n}' -> {t[:120]!r}", "no auto-run names") for n, t, _ in wb.defined_names
          if AUTO_NAMES.match(n)]
    if ev:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(ev)} auto-run defined name(s).", ev)
    return ctx.passed(meta, f"{len(wb.defined_names)} defined names checked; none are auto-run names.")


@rule(id="I-OLE-001", title="Embedded OLE objects and ActiveX controls", layer="I", axis=Axis.SECURITY,
      category="embedded", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="OLE objects and ActiveX controls can carry executable content or links; this build does not "
                "inspect their contents.",
      detection="Parts under xl/embeddings/ or xl/activeX/, oleObject/control relationships, OLE/ActiveX content "
                "types.", remedy="Remove the objects or have them reviewed.", references=(OWASP_UPLOAD,),
      needs=("opc",), reproduce=ZIP_LIST_CMD)
def ole(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ct = opc.content_types
    ev = []
    for p in opc.parts:
        low = p.lower()
        ctype = (ct.of(p) if ct else None) or ""
        if "/embeddings/" in low or "/activex/" in low or "oleobject" in ctype.lower() or "activex" in ctype.lower():
            ev.append(ev_part(p, f"embedded object part ({ctype or 'no content type'})"))
    for r in opc.relationships:
        if r.short_type in ("oleObject", "control", "package") and r.external:
            ev.append(Evidence("relationship", {"part": r.rels_part, "relationship_id": r.id},
                               f"external {r.short_type} -> {r.target}"))
    if ev:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(ev)} embedded object(s)/control(s); contents not "
                        "inspected.", ev)
    return ctx.passed(meta, "No embedded OLE objects or ActiveX controls.")


@rule(id="I-EXT-001", title="External (non-hyperlink) relationships: linked workbooks, remote resources",
      layer="I", axis=Axis.SECURITY, category="external", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="External targets make results depend on files the reviewer does not have and can leak paths or "
                "fetch remote content when opened.",
      detection="Relationships with TargetMode=External whose type is not hyperlink.",
      remedy="Break links in Excel (Data > Edit Links) after pasting verified values, or include the sources.",
      applicability="Outcome follows the profile 'external_links' policy (fail | warn | review).",
      references=(OWASP_UPLOAD,), needs=("opc",), reproduce="unzip -p {file} 'xl/externalLinks/_rels/*'")
def external_rels(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ev = [Evidence("relationship", {"part": r.rels_part, "relationship_id": r.id},
                   f"{r.short_type} -> {r.target}", "no external dependencies")
          for r in opc.relationships if r.external and r.short_type != "hyperlink"]
    ev += [ev_part(p, "external link part") for p in opc.parts if p.lower().startswith("xl/externallinks/")
           and not p.endswith(".rels")]
    if not ev:
        return ctx.passed(meta, "No external relationships other than hyperlinks.")
    status = {"fail": Status.FAIL, "warn": Status.WARN, "review": Status.REVIEW_REQUIRED}[ctx.profile.external_links]
    return ctx.make(meta, status, f"{len(ev)} external dependenc{'y' if len(ev) == 1 else 'ies'}.", ev)


@rule(id="I-EXT-002", title="Data connections and query tables", layer="I", axis=Axis.SECURITY,
      category="external", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Connections (ODBC/OLEDB/web/Power Query) can refresh from remote sources; this engine never "
                "refreshes them, so their results are unverified.",
      detection="connections, queryTable and customData/Power Query parts by content type or name.",
      remedy="Document each connection's source, or convert to static values with source citations.",
      references=(OWASP_UPLOAD,), needs=("opc",), reproduce=ZIP_LIST_CMD)
def connections(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ct = opc.content_types
    ev = []
    for p in opc.parts:
        ctype = ((ct.of(p) if ct else None) or "").lower()
        low = p.lower()
        if "connections+xml" in ctype or "querytable+xml" in ctype or low.endswith("connections.xml") \
                or "/querytables/" in low:
            ev.append(ev_part(p, f"data connection part ({ctype or 'by name'})"))
    if ev:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(ev)} data connection part(s); not refreshed.", ev)
    return ctx.passed(meta, "No data connection or query table parts.")


@rule(id="I-HYP-001", title="Hyperlinks use safe schemes", layer="I", axis=Axis.SECURITY, category="external",
      severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Script schemes run code when clicked; file/UNC/protocol-handler links can leak credentials or "
                "launch local handlers.",
      detection="Targets of external hyperlink relationships, by scheme.",
      remedy="Replace with https links or remove.", references=(OWASP_UPLOAD,), needs=("opc",),
      reproduce="unzip -p {file} 'xl/worksheets/_rels/*'")
def hyperlinks(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    hard, soft, n = [], [], 0
    for r in opc.relationships:
        if r.short_type != "hyperlink" or not r.external:
            continue
        n += 1
        t = (r.target or "").strip().lower()
        loc = {"part": r.rels_part, "relationship_id": r.id}
        if t.startswith(SCRIPT_SCHEMES):
            hard.append(Evidence("relationship", loc, r.target, "http(s) or mailto link"))
        elif t.startswith(RISKY_SCHEMES):
            soft.append(Evidence("relationship", loc, r.target, "http(s) or mailto link"))
    if hard:
        return ctx.make(meta, Status.FAIL, f"{len(hard)} hyperlink(s) with script schemes.", hard + soft)
    if soft:
        return ctx.make(meta, Status.WARN, f"{len(soft)} hyperlink(s) to local files, UNC paths or protocol "
                        "handlers.", soft)
    return ctx.passed(meta, f"{n} external hyperlink(s) checked; none use risky schemes.")


@rule(id="I-SNF-001", title="No executable payloads inside the package", layer="I", axis=Axis.SECURITY,
      category="content-sniffing", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Executables or scripts have no place in a workbook package regardless of their part name.",
      detection="Magic bytes at the start of every inflated entry: MZ (PE), ELF, Mach-O, '#!' scripts.",
      remedy="Reject the file.", false_positives="A 2-byte 'MZ' or '#!' prefix can occur in arbitrary binary "
      "data; evidence shows the part so a reviewer can confirm.", references=(OWASP_UPLOAD,), needs=("inflated",),
      reproduce="unzip -p {file} <part> | xxd | head -2")
def executables(ctx: AuditContext, meta):
    m = ctx.get("inflated")
    ev = []
    for e in m.entries:
        for magic, what in EXEC_MAGIC.items():
            if e.head.startswith(magic):
                ev.append(ev_entry(e, f"{what} (starts {e.head[:8].hex()})", "no executable content"))
                break
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} executable-looking payload(s).", ev)
    return ctx.passed(meta, f"{len(m.entries)} entries sniffed; no executable signatures.")


@rule(id="I-SIG-001", title="Package digital signatures", layer="I", axis=Axis.SECURITY, category="signatures",
      severity=Severity.INFO, confidence=Confidence.HIGH,
      rationale="Signed packages carry integrity claims that must be verified, not assumed.",
      detection="Presence of _xmlsignatures parts or digital-signature relationships.",
      remedy="None required if absent.", references=(OPC_REF,), needs=("opc",), reproduce=ZIP_LIST_CMD)
def signatures(ctx: AuditContext, meta):
    opc = ctx.get("opc")
    ev = [ev_part(p, "digital signature part") for p in opc.parts if p.lower().startswith("_xmlsignatures/")]
    if not ev:
        return ctx.not_applicable(meta, "No package digital signature parts.")
    return ctx.make(meta, Status.NOT_TESTED, f"{len(ev)} signature part(s) present; signature verification is not "
                    "implemented in this build.", ev, reason="XML-DSig verification not implemented")


@rule(id="K-ENG-001", title="Audit worker completed within its resource limits", layer="K", axis=Axis.TECHNICAL,
      category="engine", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="If the isolated worker is killed (time, memory, crash) no other result can be trusted, and the "
                "run must never read as a pass.",
      detection="Set by the supervisor: PASS when the worker returned a report; ERROR_DURING_TEST otherwise, with "
                "the limit, the peak memory and the stage that was running. After a failed full audit the worker is "
                "run again in light mode (package, security and inventory rules only; every rule that needs the "
                "formula model is NOT_TESTED with the reason), so the package-level results are still reported.",
      remedy="Re-run with a larger limit on a trusted file (eae audit --memory-mb N, or the profile limit "
             "worker_memory_mb; --verbose shows memory per stage), or treat the file as hostile.",
      references=(OWASP_UPLOAD,), reproduce="eae audit {file} --timeout 600 --memory-mb 4096")
def engine_completed(ctx: AuditContext, meta):
    return ctx.passed(meta, "The audit ran to completion inside the worker.")
