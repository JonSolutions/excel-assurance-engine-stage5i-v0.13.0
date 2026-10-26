"""Layer A intake: read the input once, hash exactly the bytes that will be analysed, sniff the container type.

The original file is opened read-only and never written. All later layers work on the in-memory snapshot, so the
SHA-256 in the report always identifies the bytes that were analysed (no time-of-check/time-of-use gap).
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_LOCAL_MAGIC = b"PK\x03\x04"
ZIP_EMPTY_MAGIC = b"PK\x05\x06"

SUPPORTED_EXTENSIONS = (".xlsx", ".xlsm", ".xltx", ".xltm")
KNOWN_UNSUPPORTED = (".xls", ".xlsb", ".xlt", ".ods", ".csv")


class InputTooLarge(Exception):
    pass


@dataclass(frozen=True)
class Intake:
    path: str
    file_name: str
    extension: str
    size_bytes: int
    sha256: str
    data: bytes
    container: str                 # zip | cfb-encrypted-ooxml | cfb-legacy-xls | cfb-other | empty | unknown
    container_evidence: str

    def summary(self) -> dict:
        return {"file_name": self.file_name, "extension": self.extension, "size_bytes": self.size_bytes,
                "sha256": self.sha256, "container": self.container}


def _utf16(s: str) -> bytes:
    return s.encode("utf-16-le")


def sniff_container(data: bytes) -> tuple[str, str]:
    if not data:
        return "empty", "file has 0 bytes"
    if data.startswith(CFB_MAGIC):
        # Heuristic: look for CFB directory stream names (UTF-16LE). A full CFB parser is a later-stage item.
        if _utf16("EncryptionInfo") in data and _utf16("EncryptedPackage") in data:
            return "cfb-encrypted-ooxml", ("OLE2/CFB magic D0CF11E0A1B11AE1 at offset 0 and UTF-16LE stream names "
                                           "'EncryptionInfo' and 'EncryptedPackage' present")
        if _utf16("Workbook") in data or _utf16("Book") in data:
            return "cfb-legacy-xls", "OLE2/CFB magic at offset 0 and a 'Workbook'/'Book' stream name (BIFF .xls)"
        return "cfb-other", "OLE2/CFB magic at offset 0; no workbook or encryption stream names recognised"
    if data.startswith(ZIP_LOCAL_MAGIC) or data.startswith(ZIP_EMPTY_MAGIC):
        return "zip", f"ZIP signature {data[:4].hex()} at offset 0"
    if b"PK\x05\x06" in data[-(65535 + 22):]:
        # ZIP end record exists but the file does not start with a local header: prepended data (possible polyglot).
        return "zip", "no ZIP signature at offset 0, but an end-of-central-directory record exists (prepended data)"
    return "unknown", f"first bytes {data[:8].hex()} match no supported container"


def read_input(path: str | os.PathLike[str], max_bytes: int) -> Intake:
    p = Path(path)
    with open(p, "rb") as fh:          # read-only; the audit never opens the input for writing
        size = os.fstat(fh.fileno()).st_size
        if size > max_bytes:
            raise InputTooLarge(f"input exceeds max_file_bytes={max_bytes}")
        # Read what the file holds (plus one byte to notice growth), never a max_bytes-sized buffer: reading
        # with the limit as the size reserves that much address space up front.
        chunks, total = [], 0
        while True:
            chunk = fh.read(min(max(size, 1 << 16), max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                break
        data = b"".join(chunks)
    if len(data) > max_bytes:
        raise InputTooLarge(f"input exceeds max_file_bytes={max_bytes}")
    container, why = sniff_container(data)
    return Intake(path=str(p), file_name=p.name, extension=p.suffix.lower(), size_bytes=len(data),
                  sha256=hashlib.sha256(data).hexdigest(), data=data, container=container, container_evidence=why)
