"""Independent, bounds-checked ZIP container parser (Layer A).

Python's ``zipfile`` silently tolerates several structures that matter for assurance (prepended data, duplicate
names, local/central header disagreement, overlapping entries). This module parses the end-of-central-directory
record, the central directory and every local header itself, records every anomaly with byte offsets, and inflates
entries with caps on the *actual* output so a lying header cannot exhaust memory.
"""
from __future__ import annotations

import struct
import time
import zlib
from dataclasses import dataclass, field

from .limits import Limits

SIG_LOCAL = 0x04034B50
SIG_CENTRAL = 0x02014B50
SIG_EOCD = 0x06054B50
SIG_EOCD64 = 0x06064B50
SIG_EOCD64_LOC = 0x07064B50
EOCD_MIN = 22
MAX_COMMENT = 65535

FLAG_ENCRYPTED = 0x0001
FLAG_DATA_DESCRIPTOR = 0x0008
FLAG_UTF8 = 0x0800

METHOD_STORED = 0
METHOD_DEFLATE = 8

RETAIN_SUFFIXES = (".xml", ".rels", ".vml")


class ZipStructureError(Exception):
    def __init__(self, message: str, offset: int | None = None):
        super().__init__(message)
        self.offset = offset


class BudgetExceeded(Exception):
    pass


@dataclass
class Entry:
    index: int                 # position in the central directory
    name: str
    raw_name: bytes
    flags: int
    method: int
    crc: int
    csize: int
    usize: int
    lh_offset: int             # as declared in the central directory
    external_attr: int
    create_system: int
    zip64: bool
    cd_offset: int             # absolute offset of this central-directory record
    # filled from the local header
    lh_abs: int | None = None  # absolute local header offset after applying any prepended-data shift
    data_start: int | None = None
    data_end: int | None = None
    lh_name: bytes | None = None
    lh_method: int | None = None
    lh_flags: int | None = None
    lh_csize: int | None = None
    lh_usize: int | None = None
    lh_crc: int | None = None
    lh_error: str = ""
    # filled when inflating
    inflated: bool = False
    actual_size: int | None = None
    actual_crc: int | None = None
    inflate_error: str = ""
    inflate_skipped: str = ""
    head: bytes = b""          # first 16 bytes of the inflated content, for content sniffing

    @property
    def is_dir(self) -> bool:
        return self.name.endswith("/")

    @property
    def is_symlink(self) -> bool:
        return self.create_system == 3 and ((self.external_attr >> 16) & 0o170000) == 0o120000


@dataclass
class ZipModel:
    size: int
    eocd_offset: int
    eocd_candidates: list[int]
    cd_offset_declared: int
    cd_offset_actual: int
    cd_size: int
    entries_declared: int
    comment: bytes
    zip64: bool
    multi_disk: bool
    prepended_bytes: int
    trailing_bytes: int
    entries: list[Entry] = field(default_factory=list)
    retained: dict[str, bytes] = field(default_factory=dict)   # name -> inflated bytes (XML-like parts only)
    retained_skipped: dict[str, str] = field(default_factory=dict)
    streamed: dict[str, "Entry"] = field(default_factory=dict)   # large XML parts re-inflated on demand
    total_actual: int = 0
    inflate_stopped: str = ""  # non-empty if the cumulative cap or time budget stopped inflation

    def by_name(self) -> dict[str, Entry]:
        out: dict[str, Entry] = {}
        for e in self.entries:
            out.setdefault(e.name, e)
        return out


def _u(fmt: str, data: bytes, off: int) -> tuple:
    size = struct.calcsize(fmt)
    if off < 0 or off + size > len(data):
        raise ZipStructureError(f"structure at offset {off} runs past end of file", off)
    return struct.unpack_from(fmt, data, off)


def _decode_name(raw: bytes, flags: int) -> str:
    if flags & FLAG_UTF8:
        return raw.decode("utf-8", "replace")
    return raw.decode("cp437")


def _find_eocd(data: bytes) -> list[int]:
    start = max(0, len(data) - (MAX_COMMENT + EOCD_MIN))
    found = []
    pos = len(data) - EOCD_MIN
    while pos >= start:
        pos = data.rfind(b"PK\x05\x06", start, pos + 4)
        if pos < 0:
            break
        found.append(pos)
        pos -= 1
    return found


def _zip64_extra(extra: bytes, need_usize: bool, need_csize: bool, need_off: bool) -> tuple[int | None, ...]:
    pos = 0
    while pos + 4 <= len(extra):
        hid, hlen = struct.unpack_from("<HH", extra, pos)
        body = extra[pos + 4: pos + 4 + hlen]
        if hid == 0x0001:
            vals: list[int | None] = []
            bpos = 0
            for need in (need_usize, need_csize, need_off):
                if need:
                    if bpos + 8 > len(body):
                        raise ZipStructureError("truncated ZIP64 extra field")
                    vals.append(struct.unpack_from("<Q", body, bpos)[0])
                    bpos += 8
                else:
                    vals.append(None)
            return tuple(vals)
        pos += 4 + hlen
    raise ZipStructureError("ZIP64 sizes required but no ZIP64 extra field present")


def parse(data: bytes, limits: Limits) -> ZipModel:
    """Parse container structure. Raises ZipStructureError if no usable central directory exists."""
    if len(data) < EOCD_MIN:
        raise ZipStructureError(f"file is {len(data)} bytes; smaller than an end-of-central-directory record", 0)
    cands = _find_eocd(data)
    # A valid EOCD's comment must end exactly at end-of-file; prefer that one.
    eocd = None
    for c in cands:
        (clen,) = _u("<H", data, c + 20)
        if c + EOCD_MIN + clen == len(data):
            eocd = c
            break
    trailing = 0
    if eocd is None:
        if not cands:
            raise ZipStructureError("no end-of-central-directory record found (truncated or not a ZIP)", None)
        eocd = cands[0]
        (clen,) = _u("<H", data, eocd + 20)
        trailing = len(data) - (eocd + EOCD_MIN + clen)
        if trailing < 0:
            raise ZipStructureError("end-of-central-directory comment runs past end of file", eocd)
    _, disk, cd_disk, n_disk, n_total, cd_size, cd_off, clen = _u("<IHHHHIIH", data, eocd)
    comment = data[eocd + EOCD_MIN: eocd + EOCD_MIN + clen]
    zip64 = False
    cd_end = eocd
    multi_disk = disk != 0 or cd_disk != 0 or n_disk != n_total
    if n_total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:
        loc = eocd - 20
        (sig,) = _u("<I", data, loc) if loc >= 0 else (0,)
        if sig != SIG_EOCD64_LOC:
            raise ZipStructureError("ZIP64 values in EOCD but no ZIP64 locator", eocd)
        _, _, e64_off, _ = _u("<IIQI", data, loc)
        (sig64,) = _u("<I", data, e64_off)
        if sig64 != SIG_EOCD64:
            raise ZipStructureError("ZIP64 locator points to a non-ZIP64 record", e64_off)
        (_, _, _, _, d64, cd64, nd64, nt64, cds64, cdo64) = _u("<IQHHIIQQQQ", data, e64_off)
        n_total, cd_size, cd_off = nt64, cds64, cdo64
        multi_disk = multi_disk and not (d64 == 0 and cd64 == 0 and nd64 == nt64)
        zip64 = True
        cd_end = e64_off
    if n_total > limits.max_entries:
        raise ZipStructureError(f"central directory declares {n_total} entries; limit is {limits.max_entries}", eocd)
    cd_actual = cd_end - cd_size
    if cd_actual < 0:
        raise ZipStructureError("central directory size exceeds the space before the end record", eocd)
    prepended = cd_actual - cd_off
    model = ZipModel(size=len(data), eocd_offset=eocd, eocd_candidates=sorted(cands), cd_offset_declared=cd_off,
                     cd_offset_actual=cd_actual, cd_size=cd_size, entries_declared=n_total, comment=comment,
                     zip64=zip64, multi_disk=multi_disk, prepended_bytes=prepended, trailing_bytes=trailing)
    pos = cd_actual
    idx = 0
    while pos < cd_end:
        (sig,) = _u("<I", data, pos)
        if sig != SIG_CENTRAL:
            if sig in (SIG_EOCD64, SIG_EOCD):
                break
            raise ZipStructureError(f"expected central directory record, found signature {sig:#010x}", pos)
        (_, made_by, _need, flags, method, _t, _d, crc, csize, usize, nlen, xlen, mlen, _ds, _ia, ea,
         lho) = _u("<IHHHHHHIIIHHHHHII", data, pos)
        rec_end = pos + 46 + nlen + xlen + mlen
        if rec_end > cd_end:
            raise ZipStructureError("central directory record runs past the end of the central directory", pos)
        raw = data[pos + 46: pos + 46 + nlen]
        extra = data[pos + 46 + nlen: pos + 46 + nlen + xlen]
        e64 = False
        if usize == 0xFFFFFFFF or csize == 0xFFFFFFFF or lho == 0xFFFFFFFF:
            u64, c64, o64 = _zip64_extra(extra, usize == 0xFFFFFFFF, csize == 0xFFFFFFFF, lho == 0xFFFFFFFF)
            usize = u64 if u64 is not None else usize
            csize = c64 if c64 is not None else csize
            lho = o64 if o64 is not None else lho
            e64 = True
        model.entries.append(Entry(index=idx, name=_decode_name(raw, flags), raw_name=raw, flags=flags,
                                   method=method, crc=crc, csize=csize, usize=usize, lh_offset=lho,
                                   external_attr=ea, create_system=made_by >> 8, zip64=e64, cd_offset=pos))
        idx += 1
        if idx > limits.max_entries:
            raise ZipStructureError(f"more than {limits.max_entries} central directory records", pos)
        pos = rec_end
    for e in model.entries:
        _read_local(data, e, prepended)
    return model


def _read_local(data: bytes, e: Entry, shift: int) -> None:
    off = e.lh_offset + shift
    e.lh_abs = off
    try:
        (sig, _v, flags, method, _t, _d, crc, csize, usize, nlen, xlen) = _u("<IHHHHHIIIHH", data, off)
    except ZipStructureError as exc:
        e.lh_error = str(exc)
        return
    if sig != SIG_LOCAL:
        e.lh_error = f"no local header signature at offset {off} (found {sig:#010x})"
        return
    e.lh_name = data[off + 30: off + 30 + nlen]
    if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF:
        # Local ZIP64 extra carries both sizes (uncompressed first) whenever either is 0xFFFFFFFF.
        try:
            u64, c64, _ = _zip64_extra(data[off + 30 + nlen: off + 30 + nlen + xlen], True, True, False)
            usize, csize = u64, c64
        except ZipStructureError as exc:
            e.lh_error = f"local header: {exc}"
    e.lh_flags, e.lh_method, e.lh_crc, e.lh_csize, e.lh_usize = flags, method, crc, csize, usize
    e.data_start = off + 30 + nlen + xlen
    e.data_end = e.data_start + e.csize
    if e.data_end > len(data):
        e.lh_error = f"entry data ({e.csize} bytes from offset {e.data_start}) runs past end of file"


def inflate_all(data: bytes, model: ZipModel, limits: Limits, deadline: float | None = None) -> None:
    """Decompress every entry with hard caps on actual output; record CRC and size results per entry."""
    total = 0
    retained_total = 0
    for e in model.entries:
        if deadline is not None and time.monotonic() > deadline:
            model.inflate_stopped = "time budget exceeded during decompression"
            break
        if e.is_dir:
            e.inflate_skipped = "directory entry"
            continue
        if e.lh_error or e.data_start is None:
            e.inflate_skipped = f"local header unusable: {e.lh_error}"
            continue
        if e.flags & FLAG_ENCRYPTED:
            e.inflate_skipped = "entry is encrypted (general-purpose flag bit 0)"
            continue
        if e.method not in (METHOD_STORED, METHOD_DEFLATE):
            e.inflate_skipped = f"compression method {e.method} is not permitted in OPC packages"
            continue
        remaining_total = limits.max_total_uncompressed - total
        cap = min(limits.max_entry_uncompressed, remaining_total)
        want_retain = e.name.lower().endswith(RETAIN_SUFFIXES)
        hold = want_retain and (e.usize or 0) <= limits.stream_parts_above_bytes   # declared size: only a hint
        out_parts: list[bytes] = []
        produced = 0
        crc = 0
        comp = memoryview(data)[e.data_start: e.data_end]     # no copy of the compressed bytes
        try:
            if e.method == METHOD_STORED:
                chunk = comp[: cap + 1]
                produced = len(chunk)
                if produced > cap:
                    raise _CapHit(produced)
                crc = zlib.crc32(chunk)
                if hold:
                    out_parts.append(bytes(chunk))
                e.head = bytes(chunk[:16])
            else:
                d = zlib.decompressobj(-15)
                buf = comp
                while True:
                    step = 1 << 20
                    piece = d.decompress(buf, step)
                    buf = d.unconsumed_tail
                    if piece:
                        if not e.head:
                            e.head = piece[:16]
                        produced += len(piece)
                        if produced > cap:
                            raise _CapHit(produced)
                        if produced > limits.ratio_floor_bytes and produced / max(e.csize, 1) > limits.max_ratio:
                            raise _RatioHit(produced)
                        crc = zlib.crc32(piece, crc)
                        if hold:
                            out_parts.append(piece)
                            if produced > limits.stream_parts_above_bytes:
                                hold = False            # declared size was wrong: stop holding, stream instead
                                out_parts = []
                    if deadline is not None and time.monotonic() > deadline:
                        raise BudgetExceeded()
                    if d.eof:
                        break
                    if not piece and not buf:
                        raise zlib.error("deflate stream ended before its end-of-block marker (truncated data)")
                if d.unused_data:
                    e.inflate_error = f"{len(d.unused_data)} bytes after the end of the deflate stream"
        except _CapHit as hit:
            e.inflate_error = (f"inflated output exceeded cap of {cap} bytes (stopped at {hit.args[0]}); "
                               f"declared uncompressed size {e.usize}")
            e.actual_size = hit.args[0]
            total += hit.args[0]
            if cap == remaining_total:
                model.inflate_stopped = "cumulative uncompressed cap reached"
                break
            continue
        except _RatioHit as hit:
            e.inflate_error = (f"compression ratio exceeded {limits.max_ratio}:1 after {hit.args[0]} bytes from "
                               f"{e.csize} compressed bytes")
            e.actual_size = hit.args[0]
            total += hit.args[0]
            continue
        except BudgetExceeded:
            model.inflate_stopped = "time budget exceeded during decompression"
            e.inflate_skipped = "time budget exceeded"
            break
        except zlib.error as exc:
            e.inflate_error = f"deflate error: {exc}"
            e.actual_size = produced
            continue
        e.inflated = True
        e.actual_size = produced
        e.actual_crc = crc & 0xFFFFFFFF
        total += produced
        if want_retain:
            if produced > limits.max_xml_bytes:
                model.retained_skipped[e.name] = f"{produced} bytes exceeds max_xml_bytes={limits.max_xml_bytes}"
            elif not hold or produced > limits.stream_parts_above_bytes or \
                    retained_total + produced > limits.max_retained_bytes:
                # Not held in memory: re-inflated from the (CRC-verified) compressed bytes whenever it is read.
                model.streamed.setdefault(e.name, e)
            else:
                retained_total += produced
                model.retained.setdefault(e.name, b"".join(out_parts))
    model.total_actual = total


def reinflate(data: bytes, e: "Entry", step: int = 1 << 20):
    """The inflated bytes of an entry that ``inflate_all`` already decompressed and verified, in chunks."""
    comp = memoryview(data)[e.data_start: e.data_end]
    if e.method == METHOD_STORED:
        for i in range(0, len(comp), step):
            yield bytes(comp[i: i + step])
        return
    d = zlib.decompressobj(-15)
    buf = comp
    while True:
        piece = d.decompress(buf, step)
        buf = d.unconsumed_tail
        if piece:
            yield piece
        if d.eof or (not piece and not buf):
            return


class _CapHit(Exception):
    pass


class _RatioHit(Exception):
    pass
