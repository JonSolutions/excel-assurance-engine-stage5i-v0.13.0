"""Layer A XML safety and well-formedness rules (applied to every .xml and .rels part)."""
from __future__ import annotations

from ..context import AuditContext
from ..models import Axis, Confidence, Severity, Status
from ..registry import rule
from ._common import OPC_REF, OWASP_UPLOAD, ev_part

XML_REF = "W3C XML 1.0 (Fifth Edition)"
SHOW_PART = "unzip -p {file} <part> | head -c 2000"


def _problem_rule(ctx: AuditContext, meta, kinds: set[str], fail_msg: str, ok_msg: str, expected: str):
    xs = ctx.get("xml")
    ev = []
    for name in sorted(xs.results):
        for p in xs.results[name].problems:
            if p.kind in kinds:
                loc = {k: v for k, v in (("line", p.line), ("column", p.column), ("byte_offset_in_part",
                                                                                  p.byte_offset)) if v is not None}
                ev.append(ev_part(name, p.message, expected, **loc))
    if ev:
        return ctx.make(meta, Status.FAIL, fail_msg.format(n=len(ev)), ev)
    return ctx.passed(meta, ok_msg.format(n=len(xs.results)))


@rule(id="A-XML-001", title="XML parts are well-formed", layer="A", axis=Axis.TECHNICAL, category="xml",
      severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="A malformed part makes Excel refuse the file or 'repair' it by discarding content.",
      detection="Streaming expat parse of every .xml/.rels part, then a defusedxml tree build.",
      remedy="Re-save from the authoring application; never patch XML by hand without a diff.",
      references=(XML_REF, OPC_REF), needs=("xml",), reproduce=SHOW_PART)
def well_formed(ctx: AuditContext, meta):
    xs = ctx.get("xml")
    r = _problem_rule(ctx, meta, {"malformed"}, "{n} malformed XML part(s).", "{n} XML parts are well-formed.",
                      "well-formed XML")
    if r.status is not Status.PASS:
        return r
    unparsed = dict(xs.skipped)
    for name, res in xs.results.items():
        if not res.parsed:
            unparsed[name] = "parse stopped by a safety rule: " + "; ".join(p.message for p in res.problems)
    if unparsed:
        ok = len(xs.results) + len(xs.skipped) - len(unparsed)
        return ctx.make(meta, Status.INCONCLUSIVE, f"{ok} XML parts well-formed; {len(unparsed)} part(s) could not "
                        "be fully parsed.", [ev_part(n, why) for n, why in sorted(unparsed.items())],
                        reason="some XML parts were not fully parsed (limits, decompression or safety rules)")
    return r


@rule(id="A-XML-002", title="No DTD or entity declarations (XXE / entity expansion)", layer="A", axis=Axis.SECURITY,
      category="xml", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="OOXML never needs a DTD. DOCTYPE and ENTITY declarations enable external entity (XXE) reads and "
                "billion-laughs expansion in vulnerable consumers.",
      detection="expat DOCTYPE/ENTITY handlers abort the parse at the declaration; nothing is expanded or fetched.",
      remedy="Reject the file.", references=(OWASP_UPLOAD, "OWASP XML External Entity Prevention Cheat Sheet"),
      needs=("xml",), reproduce=SHOW_PART)
def dtd(ctx: AuditContext, meta):
    return _problem_rule(ctx, meta, {"dtd", "entity"}, "{n} DTD/entity declaration(s) found.",
                         "No DTD or entity declarations in {n} XML parts.", "no DOCTYPE/ENTITY")


@rule(id="A-XML-003", title="XML nesting depth within limit", layer="A", axis=Axis.SECURITY, category="xml",
      severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Pathologically deep nesting exhausts recursive consumers (stack exhaustion).",
      detection="Element depth counted during the streaming parse against limits.max_xml_depth.",
      remedy="Reject the file.", references=(OWASP_UPLOAD,), needs=("xml",), reproduce=SHOW_PART)
def depth(ctx: AuditContext, meta):
    return _problem_rule(ctx, meta, {"depth"}, "{n} part(s) exceed the nesting limit.",
                         "All {n} XML parts within the nesting limit.", f"depth <= {ctx.limits.max_xml_depth}")


@rule(id="A-XML-004", title="XML parts are encoded as UTF-8 or UTF-16", layer="A", axis=Axis.TECHNICAL,
      category="xml", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="OPC requires XML parts to use UTF-8 or UTF-16.",
      detection="Byte-order mark, else the encoding pseudo-attribute of the XML declaration.",
      remedy="Re-save from the authoring application.", references=(OPC_REF,), needs=("xml",), reproduce=SHOW_PART)
def encoding(ctx: AuditContext, meta):
    return _problem_rule(ctx, meta, {"encoding"}, "{n} part(s) declare a non-Unicode encoding.",
                         "All {n} XML parts use UTF-8 or UTF-16.", "UTF-8 or UTF-16")


@rule(id="A-XML-005", title="No XInclude elements", layer="A", axis=Axis.SECURITY, category="xml",
      severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="XInclude can pull external content into a document in consumers that process it; OOXML does "
                "not use it.", detection="Elements in the XInclude namespace during the streaming parse.",
      remedy="Reject the file.", references=(OWASP_UPLOAD,), needs=("xml",), reproduce=SHOW_PART)
def xinclude(ctx: AuditContext, meta):
    return _problem_rule(ctx, meta, {"xinclude"}, "{n} XInclude element(s) found.",
                         "No XInclude elements in {n} XML parts.", "no XInclude")
