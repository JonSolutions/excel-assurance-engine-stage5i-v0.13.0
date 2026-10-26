"""Layer A ZIP container rules."""
from __future__ import annotations

import unicodedata
from collections import defaultdict

from ..context import AuditContext
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from ..zipscan import FLAG_DATA_DESCRIPTOR, FLAG_ENCRYPTED, METHOD_DEFLATE, METHOD_STORED
from ._common import OPC_REF, OWASP_UPLOAD, ZIP_LIST_CMD, ZIP_REF, ev_entry, ev_file

UNSAFE_DESC = "absolute path, drive letter, '..' segment, backslash, NUL or control character"


@rule(id="A-ZIP-001", title="ZIP end record and central directory are readable and consistent", layer="A",
      axis=Axis.TECHNICAL, category="container", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Truncated or inconsistent archives are read differently by different tools; Excel may refuse or "
                "'repair' them, silently discarding content.",
      detection="Independent parse of the end-of-central-directory record (and ZIP64 records) and every central "
                "directory record, with bounds checks.",
      remedy="Re-save the workbook from the authoring application; do not hand-repack the archive.",
      references=(ZIP_REF, OPC_REF), needs=("zip_parse",), reproduce=ZIP_LIST_CMD)
def central_directory(ctx: AuditContext, meta):
    zp = ctx.get("zip_parse")
    if zp is None:
        return ctx.not_applicable(meta, "Not a ZIP container (see A-INT-002).")
    if zp.error is not None:
        loc = {"byte_offset": zp.error.offset} if zp.error.offset is not None else {}
        return ctx.make(meta, Status.FAIL, f"ZIP structure is unreadable: {zp.error}",
                        [ev_file(str(zp.error), "valid end-of-central-directory and central directory", **loc)])
    m = zp.model
    ev = []
    if m.multi_disk:
        ev.append(ev_file("multi-disk (spanned) archive markers", "single-disk archive", byte_offset=m.eocd_offset))
    if m.entries_declared != len(m.entries):
        ev.append(ev_file(f"{len(m.entries)} central directory records parsed",
                          f"{m.entries_declared} declared in end record", byte_offset=m.eocd_offset))
    if ev:
        return ctx.make(meta, Status.FAIL, "ZIP end record disagrees with the central directory.", ev)
    return ctx.passed(meta, f"{len(m.entries)} central directory records parsed"
                      f"{' (ZIP64)' if m.zip64 else ''}; end record consistent.")


@rule(id="A-ZIP-002", title="Entry names are within the configured length limit", layer="A", axis=Axis.SECURITY,
      category="container", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Oversized entry names are used to exhaust parsers and to hide content in listings.",
      detection="Byte length of each central directory file name versus limits.max_name_bytes.",
      remedy="Re-save from the authoring application.", references=(OWASP_UPLOAD,), needs=("zip",),
      reproduce=ZIP_LIST_CMD)
def name_length(ctx: AuditContext, meta):
    m = ctx.get("zip")
    lim = ctx.limits.max_name_bytes
    bad = [ev_entry(e, f"{len(e.raw_name)} bytes", f"<= {lim} bytes") for e in m.entries if len(e.raw_name) > lim]
    if bad:
        return ctx.make(meta, Status.FAIL, f"{len(bad)} entry name(s) exceed {lim} bytes.", bad)
    return ctx.passed(meta, f"All {len(m.entries)} entry names are <= {lim} bytes.")


@rule(id="A-ZIP-003", title="No duplicate entry names", layer="A", axis=Axis.SECURITY, category="container",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="With duplicate names, different readers pick different copies: a reviewer and Excel can see "
                "different content in the same file.",
      detection="Exact byte comparison of central directory names.", remedy="Re-save from the authoring "
      "application.", references=(ZIP_REF, OPC_REF), needs=("zip",), reproduce=ZIP_LIST_CMD)
def duplicates(ctx: AuditContext, meta):
    m = ctx.get("zip")
    groups = defaultdict(list)
    for e in m.entries:
        groups[e.raw_name].append(e)
    ev = [ev_entry(e, f"name occurs {len(es)} times", "unique", note=f"copy {i + 1} of {len(es)}")
          for es in groups.values() if len(es) > 1 for i, e in enumerate(es)]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{sum(1 for es in groups.values() if len(es) > 1)} entry name(s) "
                        "occur more than once.", ev)
    return ctx.passed(meta, "All entry names are unique.")


@rule(id="A-ZIP-004", title="No case-insensitive or Unicode-normalisation name collisions", layer="A",
      axis=Axis.TECHNICAL, category="container", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="OPC part names are compared case-insensitively; names that differ only by case or Unicode "
                "normalisation are the same part to a conforming consumer.",
      detection="Group distinct names by NFC-normalised, case-folded form.",
      remedy="Remove or rename the colliding part after confirming which copy is authoritative.",
      references=(OPC_REF,), needs=("zip",), reproduce=ZIP_LIST_CMD)
def collisions(ctx: AuditContext, meta):
    m = ctx.get("zip")
    groups = defaultdict(set)
    first = {}
    for e in m.entries:
        key = unicodedata.normalize("NFC", e.name).casefold()
        groups[key].add(e.name)
        first.setdefault(e.name, e)
    ev = []
    for names in groups.values():
        if len(names) > 1:
            for n in sorted(names):
                ev.append(ev_entry(first[n], n, "no other entry equal under case-folding/NFC",
                                   note="collides with " + ", ".join(repr(x) for x in sorted(names) if x != n)))
    if ev:
        return ctx.make(meta, Status.FAIL, "Distinct entry names collide under case-insensitive comparison.", ev)
    return ctx.passed(meta, "No case or normalisation collisions.")


@rule(id="A-ZIP-005", title="No unsafe entry paths (zip-slip)", layer="A", axis=Axis.SECURITY, category="container",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="Absolute paths, '..' segments, drive letters and backslashes can write outside an extraction "
                "directory in naive tools (zip-slip).",
      detection=f"Each entry name is checked for: {UNSAFE_DESC}.", remedy="Reject the file; re-export cleanly.",
      references=(OWASP_UPLOAD, ZIP_REF), needs=("zip",), reproduce=ZIP_LIST_CMD)
def unsafe_paths(ctx: AuditContext, meta):
    m = ctx.get("zip")
    ev = []
    for e in m.entries:
        n = e.name
        why = []
        if n.startswith("/") or n.startswith("\\"):
            why.append("absolute path")
        if len(n) > 1 and n[1] == ":":
            why.append("drive letter")
        if ".." in n.replace("\\", "/").split("/"):
            why.append("'..' segment")
        if "\\" in n:
            why.append("backslash")
        if any(ord(c) < 0x20 for c in n):
            why.append("control/NUL character")
        if why:
            ev.append(ev_entry(e, ", ".join(why), "relative path inside the package"))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} entry path(s) are unsafe.", ev)
    return ctx.passed(meta, "No unsafe entry paths.")


@rule(id="A-ZIP-006", title="No symbolic-link entries", layer="A", axis=Axis.SECURITY, category="container",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="Symlink entries can redirect extraction to arbitrary filesystem locations; OOXML never needs them.",
      detection="Unix mode bits (S_IFLNK) in the external attributes of entries made on Unix.",
      remedy="Reject the file.", references=(OWASP_UPLOAD,), needs=("zip",),
      reproduce="zipinfo {file}")
def symlinks(ctx: AuditContext, meta):
    m = ctx.get("zip")
    ev = [ev_entry(e, f"external_attr={e.external_attr:#010x} (S_IFLNK)", "regular file") for e in m.entries
          if e.is_symlink]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} symbolic-link entr{'y' if len(ev) == 1 else 'ies'}.", ev)
    return ctx.passed(meta, "No symbolic-link entries.")


@rule(id="A-ZIP-007", title="No ZIP-level encrypted entries", layer="A", axis=Axis.TECHNICAL, category="container",
      severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="OPC packages must not use ZIP encryption; encrypted entries cannot be inspected.",
      detection="General-purpose flag bit 0 in the central directory.", remedy="Remove ZIP encryption.",
      references=(OPC_REF, ZIP_REF), needs=("zip",), reproduce="zipinfo -v {file}")
def encrypted_entries(ctx: AuditContext, meta):
    m = ctx.get("zip")
    ev = [ev_entry(e, f"flags={e.flags:#06x} (bit 0 set)", "bit 0 clear") for e in m.entries
          if e.flags & FLAG_ENCRYPTED]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} encrypted entr{'y' if len(ev) == 1 else 'ies'}.", ev)
    return ctx.passed(meta, "No encrypted entries.")


@rule(id="A-ZIP-008", title="Only stored or deflate compression is used", layer="A", axis=Axis.TECHNICAL,
      category="container", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="OPC permits only the stored (0) and deflate (8) methods; anything else is unreadable to Office.",
      detection="Compression method field of each central directory record.", remedy="Re-save the workbook.",
      references=(OPC_REF,), needs=("zip",), reproduce="zipinfo -v {file}")
def methods(ctx: AuditContext, meta):
    m = ctx.get("zip")
    ev = [ev_entry(e, f"method {e.method}", "0 (stored) or 8 (deflate)") for e in m.entries
          if not e.is_dir and e.method not in (METHOD_STORED, METHOD_DEFLATE)]
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} entr{'y uses' if len(ev) == 1 else 'ies use'} a "
                        "non-OPC compression method.", ev)
    return ctx.passed(meta, "All entries use stored or deflate compression.")


@rule(id="A-ZIP-009", title="Local headers agree with the central directory", layer="A", axis=Axis.SECURITY,
      category="container", severity=Severity.CRITICAL, confidence=Confidence.HIGH,
      rationale="Streaming readers use local headers, Office uses the central directory. Disagreement means two "
                "tools can extract different files from the same archive.",
      detection="For each central record: local header signature at the referenced offset, identical name, "
                "method and flags; CRC and sizes too when no data descriptor is used.",
      remedy="Reject; re-save from the authoring application.", references=(ZIP_REF,), needs=("zip",),
      reproduce=ZIP_LIST_CMD)
def local_headers(ctx: AuditContext, meta):
    m = ctx.get("zip")
    ev = []
    for e in m.entries:
        if e.lh_error:
            ev.append(ev_entry(e, e.lh_error, "valid local header"))
            continue
        if e.lh_name != e.raw_name:
            ev.append(ev_entry(e, f"local header name {e.lh_name!r}", f"{e.raw_name!r}"))
        if e.lh_method != e.method:
            ev.append(ev_entry(e, f"local method {e.lh_method}", f"central method {e.method}"))
        if not (e.flags & FLAG_DATA_DESCRIPTOR) and not e.zip64:
            if e.lh_crc != e.crc:
                ev.append(ev_entry(e, f"local CRC {e.lh_crc:#010x}", f"central CRC {e.crc:#010x}"))
            if e.lh_csize != e.csize or e.lh_usize != e.usize:
                ev.append(ev_entry(e, f"local sizes {e.lh_csize}/{e.lh_usize}",
                                   f"central sizes {e.csize}/{e.usize}"))
    if ev:
        return ctx.make(meta, Status.FAIL, "Local headers disagree with the central directory.", ev)
    return ctx.passed(meta, f"All {len(m.entries)} local headers agree with the central directory.")


@rule(id="A-ZIP-010", title="No overlapping entries", layer="A", axis=Axis.SECURITY, category="container",
      severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Overlapping entries are the basis of non-recursive ZIP bombs and of hiding one part inside "
                "another.",
      detection="Byte ranges [local header, end of data] of all entries sorted by offset must not intersect.",
      remedy="Reject the file.", references=(ZIP_REF, OWASP_UPLOAD), needs=("zip",), reproduce=ZIP_LIST_CMD)
def overlaps(ctx: AuditContext, meta):
    m = ctx.get("zip")
    spans = sorted((e.lh_abs, e.data_end, e) for e in m.entries if e.lh_abs is not None and e.data_end is not None)
    ev = []
    for (s1, end1, e1), (s2, _end2, e2) in zip(spans, spans[1:]):
        if s2 < end1:
            ev.append(ev_entry(e2, f"starts at {s2}, inside entry {e1.name!r} [{s1}, {end1})",
                               f"start >= {end1}"))
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} overlapping entr{'y' if len(ev) == 1 else 'ies'}.", ev)
    return ctx.passed(meta, "No entries overlap.")


@rule(id="A-ZIP-011", title="No data outside the ZIP structure (polyglot / hidden content)", layer="A",
      axis=Axis.SECURITY, category="container", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Bytes before the first entry, between entries, or after the end record let one file be valid as "
                "two formats (polyglot) or carry content no listing shows.",
      detection="Prepended bytes from the central-directory offset shift; trailing bytes after the end record; gaps "
                "between consecutive entries larger than a data descriptor (24 bytes); local-header signatures in "
                "gaps; multiple end-record signatures.",
      remedy="Reject or re-save from the authoring application.",
      false_positives="Some signing tools append data; such files are reported, never silently accepted.",
      references=(ZIP_REF, OWASP_UPLOAD), needs=("zip",), reproduce="xxd {file} | head")
def outside_data(ctx: AuditContext, meta):
    m = ctx.get("zip")
    data = ctx.intake.data
    ev: list[Evidence] = []
    fail = False
    if m.prepended_bytes > 0:
        fail = True
        ev.append(ev_file(f"{m.prepended_bytes} bytes before the archive (starts {data[:8].hex()})", "0 bytes",
                          byte_offset=0))
    if m.prepended_bytes < 0:
        fail = True
        ev.append(ev_file(f"central directory offset points {-m.prepended_bytes} bytes past its actual position",
                          "declared offset == actual offset", byte_offset=m.cd_offset_actual))
    if m.trailing_bytes > 0:
        fail = True
        ev.append(ev_file(f"{m.trailing_bytes} bytes after the end-of-central-directory record", "0 bytes",
                          byte_offset=len(data) - m.trailing_bytes))
    spans = sorted((e.lh_abs, e.data_end) for e in m.entries if e.lh_abs is not None and e.data_end is not None)
    expected_start = max(m.prepended_bytes, 0)
    if spans and spans[0][0] > expected_start:
        gap = data[expected_start: spans[0][0]]
        fail = True
        ev.append(ev_file(f"{len(gap)} unreferenced bytes before the first entry", "0", byte_offset=expected_start))
    for (s1, end1), (s2, _) in zip(spans, spans[1:]):
        gap = s2 - end1
        if gap > 24:
            hidden = b"PK\x03\x04" in data[end1:s2]
            fail = fail or hidden
            ev.append(ev_file(f"{gap} unreferenced bytes between entries"
                              f"{' containing a local-header signature (hidden entry)' if hidden else ''}",
                              "<= 24 bytes (data descriptor)", byte_offset=end1))
    if spans and m.cd_offset_actual - spans[-1][1] > 24:
        gap_start = spans[-1][1]
        hidden = b"PK\x03\x04" in data[gap_start:m.cd_offset_actual]
        fail = fail or hidden
        ev.append(ev_file(f"{m.cd_offset_actual - gap_start} unreferenced bytes before the central directory"
                          f"{' containing a local-header signature' if hidden else ''}", "<= 24 bytes",
                          byte_offset=gap_start))
    if len(m.eocd_candidates) > 1:
        ev.append(ev_file(f"{len(m.eocd_candidates)} end-record signatures at offsets {m.eocd_candidates}",
                          "exactly one", byte_offset=m.eocd_candidates[0]))
    if ev:
        return ctx.make(meta, Status.FAIL if fail else Status.WARN,
                        "Data exists outside the entries the central directory describes.", ev)
    return ctx.passed(meta, "Every byte belongs to an entry, the central directory or the end record.")


@rule(id="A-ZIP-012", title="Decompressed sizes and ratios stay within limits (ZIP bomb guard)", layer="A",
      axis=Axis.SECURITY, category="container", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Declared sizes can lie. Limits are enforced on bytes actually produced while inflating.",
      detection="Streaming inflate of every entry with per-entry, cumulative and ratio caps on actual output "
                "(defaults 4 GiB per entry, 16 GiB in total, 500:1 above 10 MiB). Large parts are streamed, not "
                "held, so the caps bound work rather than memory and an honest large workbook stays well inside "
                "them.",
      remedy="Reject the file, or for a trusted, explained workbook raise the profile limits "
             "max_entry_uncompressed, max_total_uncompressed, max_ratio or ratio_floor_bytes in a custom profile.",
      references=(OWASP_UPLOAD,), needs=("inflated",), reproduce=ZIP_LIST_CMD)
def bombs(ctx: AuditContext, meta):
    m = ctx.get("inflated")
    lim = ctx.limits
    ev = [ev_entry(e, e.inflate_error, f"<= {lim.max_entry_uncompressed} bytes and ratio <= {lim.max_ratio}")
          for e in m.entries if e.inflate_error and ("exceeded" in e.inflate_error)]
    if m.inflate_stopped == "cumulative uncompressed cap reached":
        ev.append(ev_file(f"cumulative inflated bytes reached {lim.max_total_uncompressed}",
                          f"< {lim.max_total_uncompressed}"))
    if ev:
        return ctx.make(meta, Status.FAIL, "Decompression exceeded configured resource limits (profile limits "
                        "max_entry_uncompressed, max_total_uncompressed, max_ratio).", ev)
    if m.inflate_stopped:
        return ctx.make(meta, Status.INCONCLUSIVE, f"Decompression stopped early: {m.inflate_stopped}.",
                        reason=m.inflate_stopped)
    return ctx.passed(meta, f"{m.total_actual} bytes inflated in total; all entries within limits.")


@rule(id="A-ZIP-013", title="Every entry decompresses with matching CRC-32 and size", layer="A",
      axis=Axis.TECHNICAL, category="container", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="A CRC or size mismatch means corruption or tampering after the archive was written.",
      detection="CRC-32 and byte count of the inflated stream compared with the central directory.",
      remedy="Obtain an uncorrupted copy; do not repair by repacking.", references=(ZIP_REF,), needs=("inflated",),
      reproduce="python3 -m zipfile -t {file}")
def crc(ctx: AuditContext, meta):
    m = ctx.get("inflated")
    ev, unchecked = [], []
    for e in m.entries:
        if e.is_dir:
            continue
        if e.inflated:
            if e.actual_crc != e.crc:
                ev.append(ev_entry(e, f"CRC-32 {e.actual_crc:#010x}", f"{e.crc:#010x} (central directory)"))
            if e.actual_size != e.usize:
                ev.append(ev_entry(e, f"{e.actual_size} bytes inflated", f"{e.usize} bytes declared"))
            if e.inflate_error:
                ev.append(ev_entry(e, e.inflate_error, "no trailing data"))
        elif e.inflate_error and "deflate error" in e.inflate_error:
            ev.append(ev_entry(e, e.inflate_error, "valid deflate stream"))
        else:
            unchecked.append(e)
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} integrity mismatch(es).", ev)
    if unchecked:
        return ctx.make(meta, Status.INCONCLUSIVE, f"{len(unchecked)} entr{'y' if len(unchecked) == 1 else 'ies'} "
                        "could not be integrity-checked.",
                        [ev_entry(e, e.inflate_skipped or e.inflate_error or "not inflated") for e in unchecked],
                        reason="some entries were not decompressed (see evidence and related rules)")
    return ctx.passed(meta, f"All {sum(1 for e in m.entries if not e.is_dir)} entries match their CRC-32 and size.")


@rule(id="A-ZIP-014", title="Nested containers are identified (not recursively inspected in this build)",
      layer="A", axis=Axis.SECURITY, category="container", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Embedded ZIP or OLE/CFB payloads can carry their own macros, links or malware.",
      detection="Magic bytes at the start of every inflated entry (PK.., D0CF11E0).",
      remedy="Inspect embedded objects separately, or remove them in the authoring application.",
      references=(OWASP_UPLOAD,), needs=("inflated",), reproduce=ZIP_LIST_CMD)
def nested(ctx: AuditContext, meta):
    m = ctx.get("inflated")
    found = []
    for e in m.entries:
        if e.head.startswith(b"PK\x03\x04"):
            found.append(ev_entry(e, "ZIP container"))
        elif e.head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            found.append(ev_entry(e, "OLE2/CFB container"))
    if not found:
        return ctx.not_applicable(meta, "No nested ZIP or OLE/CFB containers found.")
    r = ctx.make(meta, Status.NOT_TESTED, f"{len(found)} nested container(s) found; their contents were not "
                 "inspected.", found, reason="recursive inspection of embedded containers is not implemented")
    return r
