"""Layer A intake rules."""
from __future__ import annotations

from ..context import AuditContext
from ..models import Axis, Confidence, Severity, Status
from ..registry import rule
from ._common import OWASP_UPLOAD, ev_file


@rule(id="A-INT-001", title="Input file is non-empty", layer="A", axis=Axis.TECHNICAL, category="intake",
      severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="A zero-byte upload cannot be a workbook; it usually indicates a failed transfer.",
      detection="Byte length of the snapshot read at intake.", remedy="Re-export or re-upload the workbook.",
      references=(OWASP_UPLOAD,), reproduce="wc -c {file}")
def non_empty(ctx: AuditContext, meta):
    n = ctx.intake.size_bytes
    if n == 0:
        return ctx.make(meta, Status.FAIL, "The file is empty (0 bytes).",
                        [ev_file("0 bytes", "> 0 bytes", byte_offset=0)])
    return ctx.passed(meta, f"File has {n} bytes.")


@rule(id="A-INT-002", title="Container is a supported OOXML (ZIP) package", layer="A", axis=Axis.TECHNICAL,
      category="intake", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="OOXML workbooks are ZIP packages. OLE2/CFB containers are either legacy .xls or encrypted / "
                "rights-managed OOXML, which this engine never decrypts.",
      detection="Magic bytes at offset 0, plus CFB stream-name sniffing for encryption (heuristic, see evidence).",
      remedy="Provide an unencrypted .xlsx/.xlsm. If encrypted, supply an authorised decrypted copy.",
      false_positives="CFB stream-name sniffing is a heuristic; a CFB file is never reported as PASS either way.",
      references=(OWASP_UPLOAD, "MS-OFFCRYPTO: Office Document Cryptography Structure"),
      reproduce="xxd -l 16 {file}")
def container(ctx: AuditContext, meta):
    c, why = ctx.intake.container, ctx.intake.container_evidence
    head = ctx.intake.data[:8].hex()
    if c == "zip":
        return ctx.passed(meta, "ZIP container detected.", [ev_file(why, byte_offset=0)])
    if c == "empty":
        return ctx.not_applicable(meta, "Empty file; reported by A-INT-001.")
    if c == "cfb-encrypted-ooxml":
        r = ctx.make(meta, Status.INCONCLUSIVE, "LOCKED_OR_ENCRYPTED: the workbook is an encrypted OOXML package. "
                     "No decryption was attempted, so no content check below could run.",
                     [ev_file(why, byte_offset=0)], reason="LOCKED_OR_ENCRYPTED")
        return r
    if c in ("cfb-legacy-xls", "cfb-other"):
        return ctx.make(meta, Status.INCONCLUSIVE, f"Unsupported container ({c}); this build analyses OOXML only.",
                        [ev_file(why, byte_offset=0)],
                        reason=f"container '{c}' is not supported by this build")
    return ctx.make(meta, Status.FAIL, "The file is not a ZIP/OOXML package.",
                    [ev_file(f"first 8 bytes {head}", "50 4b 03 04 (ZIP local header)", byte_offset=0)])


@rule(id="A-INT-003", title="File extension is allowed by the profile and consistent with the container",
      layer="A", axis=Axis.TECHNICAL, category="intake", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Extensions select the application's trust behaviour; a mismatch can hide macros or legacy formats.",
      detection="Lower-cased file extension compared with the profile allow-list and the sniffed container.",
      remedy="Save the workbook in an allowed format with the matching extension.",
      references=(OWASP_UPLOAD,), reproduce="file {file}")
def extension(ctx: AuditContext, meta):
    ext, c = ctx.intake.extension, ctx.intake.container
    allowed = ctx.profile.supported_extensions
    if ext not in allowed:
        return ctx.make(meta, Status.FAIL, f"Extension '{ext or '(none)'}' is not allowed by profile "
                        f"'{ctx.profile.id}'.", [ev_file(ext or "(none)", list(allowed), file_name=ctx.intake.file_name)])
    if c == "cfb-legacy-xls":
        return ctx.make(meta, Status.FAIL, f"Extension '{ext}' but the content is a legacy BIFF .xls container.",
                        [ev_file(ctx.intake.container_evidence, "ZIP container for " + ext, byte_offset=0)])
    return ctx.passed(meta, f"Extension '{ext}' is allowed and consistent with container '{c}'.")
