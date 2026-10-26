"""Hardened XML parsing for untrusted package parts.

Pass 1 is a streaming expat scan that rejects DTDs and entity declarations (XXE, billion laughs), bounds nesting
depth and records the exact line/column/byte position of any problem. A tree is built only on demand (``.root``),
with defusedxml as a second, independent guard, so large worksheets are never materialised as element trees. No
external resource is ever resolved.
"""
from __future__ import annotations

import re
import xml.parsers.expat as expat
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as DET

XINCLUDE_NS = "http://www.w3.org/2001/XInclude"
_DECL_RE = re.compile(rb"""^\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
ALLOWED_ENCODINGS = {"utf-8", "utf8", "utf-16", "utf-16le", "utf-16be", "utf16"}


@dataclass
class XmlProblem:
    kind: str            # malformed | dtd | entity | depth | encoding | xinclude
    message: str
    line: int | None = None
    column: int | None = None
    byte_offset: int | None = None


@dataclass
class XmlResult:
    parsed: bool                     # passed the safety scan and is well-formed
    encoding: str
    problems: list[XmlProblem]
    max_depth: int
    root_tag: str = ""               # "{namespace}local" of the root element
    root_attrs: dict[str, str] = field(default_factory=dict)   # "{ns}local" keys
    declared_prefixes: dict[str, str] = field(default_factory=dict)
    held: bytes = field(default=b"", repr=False)
    # Large parts are not held: ``source`` re-inflates them from the compressed file, chunk by chunk.
    source: Callable[[], Iterator[bytes]] | None = field(default=None, repr=False)
    size: int = 0
    _tree: Element | None = field(default=None, repr=False)
    _tree_done: bool = field(default=False, repr=False)

    def chunks(self) -> Iterator[bytes]:
        """The part's bytes in pieces: what streaming readers use, whatever the part's size."""
        if self.source is not None:
            return self.source()
        return iter((self.held,))

    @property
    def data(self) -> bytes:
        """The whole part as one bytes object. Only for small parts; large ones are read with ``chunks()``."""
        return self.held if self.source is None else b"".join(self.source())

    @property
    def root(self) -> Element | None:
        """Element tree, built lazily (and only for parts that passed the safety scan)."""
        if not self._tree_done:
            self._tree_done = True
            if self.parsed:
                try:
                    self._tree = DET.fromstring(self.data, forbid_dtd=True, forbid_entities=True,
                                                forbid_external=True)
                except Exception as exc:  # the second guard disagrees with the first: never trust silently
                    self.parsed = False
                    self.problems.append(XmlProblem("malformed", f"defusedxml rejected the part: {exc}"))
        return self._tree


def detect_encoding(data: bytes) -> tuple[str, bool]:
    """Return (encoding label, allowed?) using BOM, then the XML declaration, defaulting to UTF-8."""
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8 (BOM)", True
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return "utf-16 (BOM)", True
    m = _DECL_RE.match(data[:512])
    if m:
        enc = m.group(1).decode("ascii", "replace").lower()
        return enc, enc in ALLOWED_ENCODINGS
    return "utf-8 (default)", True


class _Abort(Exception):
    pass


def _qname(name: str) -> str:
    uri, _, local = name.rpartition(" ")
    return f"{{{uri}}}{local}" if uri else local


def parse(data: bytes, max_depth: int, source: Callable[[], Iterator[bytes]] | None = None,
          size: int = 0) -> XmlResult:
    """Safety scan. ``data`` is the whole part, or, with ``source``, only its first bytes (the part is then read
    chunk by chunk from ``source`` and never held)."""
    held = b"" if source is not None else data
    size = size or len(data)
    enc, enc_ok = detect_encoding(data)
    problems: list[XmlProblem] = []
    if not enc_ok:
        problems.append(XmlProblem("encoding", f"declared encoding '{enc}' is not UTF-8 or UTF-16", 1, 0, 0))
        return XmlResult(False, enc, problems, 0, held=held, source=source, size=size)   # never hand an unknown
        #                                                                                  codec to the parser
    p = expat.ParserCreate(namespace_separator=" ")
    state: dict = {"depth": 0, "max": 0, "root": "", "attrs": {}, "prefixes": {}}
    pending_ns: dict[str, str] = {}

    def where() -> tuple[int, int, int]:
        return p.CurrentLineNumber, p.CurrentColumnNumber, p.CurrentByteIndex

    def fail(kind: str, msg: str) -> None:
        ln, col, bi = where()
        problems.append(XmlProblem(kind, msg, ln, col, bi))
        raise _Abort()

    def doctype(name, sysid, pubid, has_internal):  # noqa: ANN001
        fail("dtd", f"DOCTYPE declaration '{name}' (DTDs are forbidden: XXE / entity-expansion risk)")

    def entity(name, is_pe, value, base, sysid, pubid, notation):  # noqa: ANN001
        fail("entity", f"ENTITY declaration '{name}' (entity expansion forbidden)")

    def start_ns(prefix, uri):  # noqa: ANN001
        if state["depth"] == 0:
            pending_ns[prefix or ""] = uri

    def start(name, attrs):  # noqa: ANN001
        state["depth"] += 1
        if state["depth"] == 1:
            state["root"] = _qname(name)
            state["attrs"] = {_qname(k): v for k, v in attrs.items()}
            state["prefixes"] = dict(pending_ns)
        if state["depth"] > state["max"]:
            state["max"] = state["depth"]
        if state["depth"] > max_depth:
            fail("depth", f"element nesting exceeds max_xml_depth={max_depth}")
        if name.startswith(XINCLUDE_NS + " "):
            ln, col, bi = where()
            problems.append(XmlProblem("xinclude", "XInclude element present (never resolved by this engine)",
                                       ln, col, bi))

    def end(name):  # noqa: ANN001
        state["depth"] -= 1

    p.StartDoctypeDeclHandler = doctype
    p.EntityDeclHandler = entity
    p.StartNamespaceDeclHandler = start_ns
    p.StartElementHandler = start
    p.EndElementHandler = end
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    ok = False
    try:
        if source is None:
            p.Parse(data, True)
        else:
            for piece in source():
                p.Parse(piece, False)
            p.Parse(b"", True)
        ok = True
    except _Abort:
        pass
    except expat.ExpatError as exc:
        problems.append(XmlProblem("malformed", str(exc), exc.lineno, exc.offset, p.CurrentByteIndex))
    except (LookupError, ValueError, UnicodeError) as exc:   # e.g. corrupted encoding declaration
        problems.append(XmlProblem("malformed", f"{type(exc).__name__}: {exc}", p.CurrentLineNumber,
                                   p.CurrentColumnNumber, p.CurrentByteIndex))
    return XmlResult(ok, enc, problems, state["max"], state["root"], state["attrs"], state["prefixes"], held=held,
                     source=source, size=size)


def stream(data: "bytes | XmlResult | Iterable[bytes]", start: Callable[[str, dict], None],
           end: Callable[[str], None] | None = None, text: Callable[[str], None] | None = None) -> None:
    """Streaming parse of a part that already passed ``parse`` (so it has no DTD). Names are local names.
    ``data`` may be bytes, an XmlResult (read chunk by chunk) or any iterable of byte chunks."""
    p = expat.ParserCreate(namespace_separator=" ")
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def deny(*_a):  # defence in depth: a DTD here means the caller skipped the safety scan
        raise ValueError("DTD not allowed")
    p.StartDoctypeDeclHandler = deny
    p.EntityDeclHandler = deny
    p.StartElementHandler = lambda n, a: start(n.rpartition(" ")[2], {k.rpartition(" ")[2]: v for k, v in a.items()})
    if end:
        p.EndElementHandler = lambda n: end(n.rpartition(" ")[2])
    if text:
        p.CharacterDataHandler = text
    p.buffer_text = True
    if isinstance(data, (bytes, bytearray)):
        p.Parse(data, True)
        return
    for piece in (data.chunks() if isinstance(data, XmlResult) else data):
        p.Parse(piece, False)
    p.Parse(b"", True)


def lname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def ns(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""
