"""Open Packaging Conventions model: part names, content types and relationships (Layer B).

The model only *describes* the package; judgments are made by rules so every judgment has its own rule ID.
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from urllib.parse import unquote

from .xmlsafe import XmlResult, lname, ns
from .zipscan import ZipModel

CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
SML_TRANSITIONAL = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SML_STRICT = "http://purl.oclc.org/ooxml/spreadsheetml/main"
R_TRANSITIONAL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
R_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships"

CT_PREFIX = "application/vnd.openxmlformats-officedocument.spreadsheetml."
WORKBOOK_CT = {
    ".xlsx": CT_PREFIX + "sheet.main+xml",
    ".xltx": CT_PREFIX + "template.main+xml",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
    ".xltm": "application/vnd.ms-excel.template.macroEnabled.main+xml",
}
CT_TO_EXT = {v: k for k, v in WORKBOOK_CT.items()}
MACRO_WORKBOOK_CT = {WORKBOOK_CT[".xlsm"], WORKBOOK_CT[".xltm"]}

# relationship type (last URI segment) -> acceptable target content types. Unlisted types are counted as
# "not checked" in the evidence; they are never assumed to be correct.
REL_TARGET_CT: dict[str, set[str]] = {
    "officeDocument": set(WORKBOOK_CT.values()),
    "worksheet": {CT_PREFIX + "worksheet+xml"},
    "chartsheet": {CT_PREFIX + "chartsheet+xml"},
    "dialogsheet": {CT_PREFIX + "dialogsheet+xml"},
    "macrosheet": {"application/vnd.ms-excel.macrosheet+xml", "application/vnd.ms-excel.intlmacrosheet+xml"},
    "styles": {CT_PREFIX + "styles+xml"},
    "sharedStrings": {CT_PREFIX + "sharedStrings+xml"},
    "theme": {"application/vnd.openxmlformats-officedocument.theme+xml"},
    "calcChain": {CT_PREFIX + "calcChain+xml"},
    "externalLink": {CT_PREFIX + "externalLink+xml"},
    "table": {CT_PREFIX + "table+xml"},
    "comments": {CT_PREFIX + "comments+xml"},
    "drawing": {"application/vnd.openxmlformats-officedocument.drawing+xml"},
    "chart": {"application/vnd.openxmlformats-officedocument.drawingml.chart+xml"},
    "pivotTable": {CT_PREFIX + "pivotTable+xml"},
    "pivotCacheDefinition": {CT_PREFIX + "pivotCacheDefinition+xml"},
    "pivotCacheRecords": {CT_PREFIX + "pivotCacheRecords+xml"},
    "connections": {CT_PREFIX + "connections+xml"},
    "queryTable": {CT_PREFIX + "queryTable+xml"},
    "core-properties": {"application/vnd.openxmlformats-package.core-properties+xml"},
    "extended-properties": {"application/vnd.openxmlformats-officedocument.extended-properties+xml"},
    "custom-properties": {"application/vnd.openxmlformats-officedocument.custom-properties+xml"},
    "vbaProject": {"application/vnd.ms-office.vbaProject"},
}

_RELS_RE = re.compile(r"^(?P<dir>(?:.*/)?)_rels/(?P<base>[^/]*)\.rels$")
_XSD_ID_RE = re.compile(r"^[A-Za-z_][\w.\-]*$")


@dataclass
class Relationship:
    rels_part: str            # e.g. "xl/_rels/workbook.xml.rels"
    source: str               # source part name without leading slash; "" for the package root
    id: str | None
    type: str | None
    target: str | None
    mode: str | None          # raw TargetMode attribute (None = Internal)
    resolved: str | None = None   # resolved internal part (no leading slash)
    resolve_error: str = ""
    line: int | None = None

    @property
    def short_type(self) -> str:
        return (self.type or "").rstrip("/").rsplit("/", 1)[-1]

    @property
    def external(self) -> bool:
        return self.mode == "External"


@dataclass
class ContentTypes:
    root_ok: bool = False
    root_ns: str = ""
    defaults: dict[str, str] = field(default_factory=dict)        # lower-case extension -> content type
    overrides: dict[str, str] = field(default_factory=dict)       # lower-case part name (no slash) -> content type
    override_names: dict[str, str] = field(default_factory=dict)  # lower-case -> as written
    problems: list[str] = field(default_factory=list)

    def of(self, part: str) -> str | None:
        key = part.lower()
        if key in self.overrides:
            return self.overrides[key]
        base = part.rsplit("/", 1)[-1]
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        return self.defaults.get(ext)


@dataclass
class OpcModel:
    parts: list[str]                         # every non-directory entry name (first occurrence)
    content_types: ContentTypes | None
    relationships: list[Relationship]
    rels_parse_errors: dict[str, str]
    rels_problems: list[tuple[str, str]]      # (rels part, problem)
    workbook_part: str | None
    reachable: set[str]

    def rels_from(self, source: str) -> list[Relationship]:
        return [r for r in self.relationships if r.source == source]


def source_of_rels(rels_name: str) -> str | None:
    m = _RELS_RE.match(rels_name)
    if not m:
        return None
    return m.group("dir") + m.group("base")


def resolve_target(source: str, target: str) -> tuple[str | None, str]:
    t = target.split("#", 1)[0]
    if not t:
        if target.startswith("#") and source:
            # Fragment-only reference (e.g. Mac Excel shape hyperlink Target="#Sheet1!A1"): RFC 3986 same-document
            # reference, i.e. the source part itself.
            return source, ""
        return None, "empty target"
    if re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", t):
        return None, "absolute URI used with an internal TargetMode"
    t = unquote(t)
    if t.startswith("/"):
        joined = t[1:]
    else:
        base_dir = posixpath.dirname(source) if source else ""
        joined = posixpath.join(base_dir, t)
    norm = posixpath.normpath(joined)
    if norm.startswith("..") or norm.startswith("/") or norm == ".":
        return None, "target escapes the package root"
    return norm, ""


def parse_content_types(res: XmlResult | None) -> ContentTypes:
    ct = ContentTypes()
    if res is None or res.root is None:
        return ct
    root = res.root
    ct.root_ns = ns(root.tag)
    ct.root_ok = ct.root_ns == CT_NS and lname(root.tag) == "Types"
    for el in root:
        kind = lname(el.tag)
        ctype = el.get("ContentType")
        if kind == "Default":
            ext = el.get("Extension")
            if not ext or not ctype:
                ct.problems.append(f"Default element missing Extension or ContentType: {dict(el.attrib)}")
                continue
            key = ext.lower()
            if key in ct.defaults:
                ct.problems.append(f"duplicate Default for extension '{ext}'")
            ct.defaults.setdefault(key, ctype)
        elif kind == "Override":
            pn = el.get("PartName")
            if not pn or not ctype:
                ct.problems.append(f"Override element missing PartName or ContentType: {dict(el.attrib)}")
                continue
            if not pn.startswith("/"):
                ct.problems.append(f"Override PartName '{pn}' does not start with '/'")
            key = unquote(pn.lstrip("/")).lower()
            if key in ct.overrides:
                ct.problems.append(f"duplicate Override for part '{pn}'")
            ct.overrides.setdefault(key, ctype)
            ct.override_names.setdefault(key, pn)
        else:
            ct.problems.append(f"unexpected element '{lname(el.tag)}' in [Content_Types].xml")
    return ct


def build(zm: ZipModel, xml: dict[str, XmlResult]) -> OpcModel:
    parts: list[str] = []
    seen: set[str] = set()
    for e in zm.entries:
        if e.is_dir or e.name in seen:
            continue
        seen.add(e.name)
        parts.append(e.name)
    ct = parse_content_types(xml.get("[Content_Types].xml")) if "[Content_Types].xml" in seen else None
    rels: list[Relationship] = []
    rels_errors: dict[str, str] = {}
    rels_problems: list[tuple[str, str]] = []
    for name in parts:
        src = source_of_rels(name)
        if src is None:
            continue
        res = xml.get(name)
        if res is None or res.root is None:
            why = "; ".join(p.message for p in res.problems) if res else "part not parsed (size or decompression)"
            rels_errors[name] = why
            continue
        root = res.root
        if ns(root.tag) != REL_NS or lname(root.tag) != "Relationships":
            rels_problems.append((name, f"root element is {root.tag!r}; expected {{{REL_NS}}}Relationships"))
        for el in root:
            if lname(el.tag) != "Relationship":
                rels_problems.append((name, f"unexpected element {el.tag!r}"))
                continue
            r = Relationship(rels_part=name, source=src, id=el.get("Id"), type=el.get("Type"),
                             target=el.get("Target"), mode=el.get("TargetMode"))
            if r.mode not in (None, "Internal", "External"):
                r.resolve_error = f"invalid TargetMode '{r.mode}'"
            elif not r.external and r.target is not None:
                r.resolved, r.resolve_error = resolve_target(src, r.target)
            rels.append(r)
    # workbook part = target of the root officeDocument relationship
    wb = None
    for r in rels:
        if r.source == "" and r.short_type == "officeDocument" and not r.external and r.resolved:
            wb = r.resolved
            break
    # reachability from the package root through internal relationships
    reachable: set[str] = set()
    frontier = [""]
    by_source: dict[str, list[Relationship]] = {}
    for r in rels:
        by_source.setdefault(r.source, []).append(r)
    while frontier:
        s = frontier.pop()
        for r in by_source.get(s, []):
            if r.external or not r.resolved or r.resolved in reachable:
                continue
            reachable.add(r.resolved)
            frontier.append(r.resolved)
    return OpcModel(parts=parts, content_types=ct, relationships=rels, rels_parse_errors=rels_errors,
                    rels_problems=rels_problems, workbook_part=wb, reachable=reachable)


def part_name_problems(name: str) -> list[str]:
    """Checks derived from the OPC part-name grammar (ECMA-376 Part 2). Input is the ZIP item name."""
    out = []
    if name.startswith("/"):
        out.append("ZIP item name starts with '/' (absolute path)")
    segs = name.split("/")
    for s in segs:
        if s == "":
            out.append("empty path segment")
            break
    for s in segs:
        if s.endswith("."):
            out.append(f"segment '{s}' ends with '.'")
        if s in (".", ".."):
            out.append(f"relative segment '{s}'")
    low = name.lower()
    if "%2f" in low or "%5c" in low:
        out.append("percent-encoded '/' or '\\' in part name")
    if "\\" in name:
        out.append("backslash in part name")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        out.append("control character in part name")
    return out
