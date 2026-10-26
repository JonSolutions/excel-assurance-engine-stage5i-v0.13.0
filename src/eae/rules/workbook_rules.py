"""Stage 2 rules: inventory, calculation settings, hidden content, stored errors, caches, privacy, secrets,
submission eligibility. Values are read exactly as stored; nothing is recalculated."""
from __future__ import annotations

import re

from ..context import AuditContext
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from ..xmlsafe import detect_encoding
from ._common import CALCCHAIN_REF, SML_REF, ev_part

MS_ERRORS = "Microsoft Support: How to correct a #REF!, #DIV/0!, #N/A ... error"
MS_PRECISION = "Microsoft Support: Change formula recalculation, iteration, or precision in Excel"
MS_INSPECTOR = ("Microsoft Support: Remove hidden data and personal information by inspecting documents, "
                "presentations, or workbooks")
SHOW_SHEET = "unzip -p {file} <part> | grep -o '<c r=\"<cell>\"[^/]*</c>'"

BUILTIN_NAME_PREFIXES = ("_xlnm.", "_xlfn.", "_xlpm.", "_xll.", "_xlws.")


def mask(s: str, keep: int = 1) -> str:
    s = s.strip()
    if len(s) <= 2:
        return "*" * len(s)
    return s[:keep] + "*" * max(3, len(s) - 2 * keep) + s[-keep:]


def _cell_ev(st, cell: str, observed, expected=None, note: str = "") -> Evidence:
    return Evidence("cell", {"part": st.part, "sheet": st.name, "cell": cell}, observed, expected, note)


@rule(id="C-INV-001", title="Workbook inventory completed for every worksheet", layer="C", axis=Axis.TECHNICAL,
      category="inventory", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="Every later check depends on a complete inventory; a sheet that could not be scanned is a gap "
                "that must be visible.",
      detection="Streaming scan of every worksheet part reachable from the workbook (cells, formulas, cached values, "
                "types, errors, merges, validations, conditional formats), plus shared strings, comments, document "
                "properties and feature parts.",
      remedy="If a sheet could not be scanned, see the related A-/B- rules for the cause.",
      references=(SML_REF,), needs=("inventory",), reproduce="eae audit {file} --json | jq .inventory")
def inventory_complete(ctx: AuditContext, meta):
    inv = ctx.get("inventory")
    if inv.workbook is None:
        return ctx.not_tested(meta, "workbook part could not be read (see B-REL-001, A-XML-001)")
    if inv.sheet_failures:
        return ctx.make(meta, Status.INCONCLUSIVE, f"{len(inv.sheet_failures)} worksheet(s) could not be scanned.",
                        [ev_part(p, why) for p, why in sorted(inv.sheet_failures.items())],
                        reason="some worksheets were not scanned")
    cells = sum(s.cells for s in inv.sheets)
    formulas = sum(s.formulas for s in inv.sheets)
    return ctx.passed(meta, f"{len(inv.sheets)} worksheet(s) scanned: {cells} populated cells, {formulas} formulas.")


@rule(id="C-CALC-001", title="Calculation settings do not silently alter or freeze results", layer="C",
      axis=Axis.NUMERICAL, category="calculation", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="'Set precision as displayed' permanently rounds stored values at the next recalculation; manual "
                "calculation mode lets saved results go stale; iterative calculation hides circular references "
                "unless convergence is documented.",
      detection="calcPr attributes in the workbook part: fullPrecision, calcMode, iterate, iterateCount, "
                "iterateDelta.",
      remedy="File > Options > Formulas: automatic calculation, full precision; document any intended iteration.",
      false_positives="Iterative calculation is legitimate for documented interest/cash-sweep circularities; it is "
                      "reported as WARN, never FAIL.",
      references=(MS_PRECISION, SML_REF), needs=("workbook",), reproduce="unzip -p {file} xl/workbook.xml | "
      "grep -o '<calcPr[^>]*>'")
def calc_settings(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    c = wb.calc_pr
    hard, soft = [], []
    if c.get("fullPrecision") in ("0", "false"):
        (hard if ctx.profile.precision_as_displayed == "fail" else soft).append(
            ev_part(wb.part, 'calcPr fullPrecision="0" (precision as displayed)', "full precision"))
    if c.get("calcMode") == "manual":
        soft.append(ev_part(wb.part, 'calcPr calcMode="manual"', "automatic",
                            note="saved results may not reflect current inputs"))
    if c.get("iterate") in ("1", "true"):
        soft.append(ev_part(wb.part, f'calcPr iterate="1" iterateCount={c.get("iterateCount", "100 (default)")} '
                            f'iterateDelta={c.get("iterateDelta", "0.001 (default)")}', "no iteration, or documented "
                            "convergence"))
    if hard:
        return ctx.make(meta, Status.FAIL, "Precision-as-displayed is on; the profile forbids it.", hard + soft)
    if soft:
        return ctx.make(meta, Status.WARN, f"{len(soft)} calculation setting(s) need attention.", soft)
    return ctx.passed(meta, "Automatic, full-precision calculation without iteration.",
                      [ev_part(wb.part, f"calcPr {dict(sorted(c.items()))}")] if c else [])


@rule(id="C-HID-001", title="Very hidden sheets and hidden user-defined names", layer="C", axis=Axis.USER_EXPERIENCE,
      category="hidden-content", severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="'veryHidden' sheets and hidden names cannot be revealed from Excel's normal interface, so a "
                "reviewer may never see the logic or data they contain.",
      detection="Sheet state='veryHidden'; definedName hidden='1' excluding Excel's built-in prefixes (_xlnm., "
                "_xlfn., _xlpm., _xll., _xlws.). Ordinary hidden sheets are listed but not flagged.",
      remedy="Unhide (VBA editor or a reviewed re-save) or document why the content is hidden.",
      false_positives="Add-ins (e.g. Solver) create hidden names legitimately; review the listed names.",
      references=(SML_REF, MS_INSPECTOR), needs=("workbook",), reproduce="unzip -p {file} xl/workbook.xml | "
      "grep -oE 'state=\"veryHidden\"|<definedName[^>]*hidden=\"1\"[^>]*>'")
def hidden_content(ctx: AuditContext, meta):
    wb = ctx.get("workbook")
    if wb is None:
        return ctx.not_tested(meta, "workbook part could not be read")
    root = ctx.get("xml").results[wb.part].root
    hidden_names = []
    if root is not None:
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1] == "definedName" and el.get("hidden") in ("1", "true"):
                n = el.get("name") or ""
                if not n.startswith(BUILTIN_NAME_PREFIXES):
                    hidden_names.append(n)
    flagged = [ev_part(wb.part, f"sheet '{s.name}' state=veryHidden", "visible or hidden", sheet_position=s.position)
               for s in wb.sheets if s.state == "veryHidden"]
    flagged += [ev_part(wb.part, f"hidden defined name '{n}'", "visible name") for n in hidden_names]
    if flagged:
        return ctx.make(meta, Status.WARN, f"{len(flagged)} very hidden sheet(s) or hidden name(s).", flagged)
    info = [ev_part(wb.part, f"sheet '{s.name}' state=hidden", sheet_position=s.position) for s in wb.sheets
            if s.state == "hidden"]
    return ctx.passed(meta, f"No very hidden sheets or hidden user-defined names ({len(info)} ordinary hidden "
                      "sheet(s) listed).", info)


@rule(id="D-ERR-001", title="No stored formula error values", layer="D", axis=Axis.NUMERICAL, category="errors",
      severity=Severity.CRITICAL, confidence=Confidence.MEDIUM,
      rationale="Cells whose saved value is #REF!, #DIV/0!, #VALUE!, #NAME? etc. are broken results that "
                "propagate into totals and outputs.",
      detection="Cells with t=\"e\" in every worksheet, split into formula results and typed error constants, and "
                "formula results stored as text (t=\"str\") that spell an error code (#NAME?, #REF!, ...; written "
                "that way by some non-Excel applications). Values are as cached in the file; they are not "
                "recalculated (see E-REC-001).",
      remedy="Fix the formula or its inputs; avoid masking with IFERROR unless the fallback is intended.",
      false_positives="#N/A is used deliberately for chart gaps and lookups with no match; #N/A alone is a WARN. "
                      "Stale caches can show errors that a recalculation would clear (or hide errors it would "
                      "produce).",
      references=(MS_ERRORS, SML_REF), needs=("inventory",), reproduce=SHOW_SHEET)
def stored_errors(ctx: AuditContext, meta):
    inv = ctx.get("inventory")
    if not inv.sheets:
        return ctx.not_applicable(meta, "No worksheets were scanned (see C-INV-001).")
    hard, soft = [], []
    for st in inv.sheets:
        for e in st.errors:
            what = f"{e.value} ({'formula result' if e.is_formula else 'typed constant'})"
            note = f"formula: ={e.formula}" if e.formula else ""
            if e.as_text:
                what = f"{e.value} (formula result stored as text, t=\"str\")"
                note = "; ".join(x for x in (note, "Excel stores error results as t=\"e\"; this file was saved by "
                                             "another application" + (", and '#ERROR!' is not an Excel error code"
                                                                      if e.value == "#ERROR!" else "")) if x)
            ev = _cell_ev(st, e.cell, what, "a non-error value", note=note)
            (soft if e.value == "#N/A" else hard).append(ev)
    total = sum(sum(st.error_counts.values()) for st in inv.sheets)
    counts = {}
    for st in inv.sheets:
        for k, v in st.error_counts.items():
            counts[k] = counts.get(k, 0) + v
    if hard:
        msg = f"{total} cell(s) store error values {dict(sorted(counts.items()))} (as cached; not recalculated)."
        org = _error_origins(ctx)
        if org:
            cells, patterns, by_code = org
            first = {(o[0], o[1]) for o in cells[:25]}
            hard = [e for e in hard if (e.location.get("sheet"), e.location.get("cell")) not in first]
            msg += (f" Origins: {len(cells)} cell(s) produce an error from inputs that are not errors "
                    f"({patterns} distinct formula(s); by error {dict(sorted(by_code.items()))}); every other "
                    "error cell inherits one. Fix the origins; the rest clear on recalculation.")
            hard = [_origin_ev(c) for c in cells[:25]] + hard
        return ctx.make(meta, Status.FAIL, msg, hard + soft)
    if soft:
        return ctx.make(meta, Status.WARN, f"{total} cell(s) store #N/A; confirm each is intended.", soft)
    return ctx.passed(meta, f"No stored error values in {sum(s.cells for s in inv.sheets)} cells (cached values "
                      "only; see E-REC-001 for recalculation).")


def _error_origins(ctx: AuditContext):
    """Error formula cells none of whose formula-cell precedents holds an error: where each error chain starts.
    None when the formula graph is unavailable (the count is then not reported)."""
    f = ctx.fact("formulas")
    if f.state != "ok":
        return None
    from .. import formula as F
    from .. import formulas as FM
    from ..inventory import TEXT_ERROR_CODES
    m = f.value
    err = {i for i, fc in enumerate(m.cells) if fc.cached and (
        fc.cached_type == "e" or (fc.cached_type == "str" and fc.cached.strip() in TEXT_ERROR_CODES))}
    if not err:
        return None
    sigs = FM.signatures(m)
    origins, pats, by_code = [], set(), {}
    for i in sorted(err):
        if any(p in err for p in FM.precedents(m, i)):
            continue
        fc = m.cells[i]
        code = fc.cached.strip()
        origins.append((m.sheets[fc.sheet].name, f"{F.n_to_col(fc.col)}{fc.row}", code, fc.text, m.sheets[fc.sheet]))
        if (fc.sheet, sigs[i]) not in pats:
            pats.add((fc.sheet, sigs[i]))
            by_code[code] = by_code.get(code, 0) + 1
    return origins, len(pats), by_code


def _origin_ev(o) -> Evidence:
    name, cell, code, text, sh = o
    return Evidence("cell", {"part": getattr(sh, "part", ""), "sheet": name, "cell": cell}, f"{code} (error origin)",
                    "a non-error value", f"formula: ={text}; no input of this cell holds an error" if text else
                    "no input of this cell holds an error")


@rule(id="D-CACHE-001", title="Formula cells carry cached results", layer="D", axis=Axis.NUMERICAL,
      category="caches", severity=Severity.MAJOR, confidence=Confidence.HIGH,
      rationale="A formula without a cached value has no result until a spreadsheet engine recalculates it, so "
                "viewers, previews and graders that do not recalculate see blanks. This is NOT evidence of how or by "
                "whom the file was made.",
      detection="Cells with an <f> element and no non-empty <v> element.",
      remedy="Open in Excel, recalculate (Ctrl+Alt+F9) and save.",
      false_positives="Files written by libraries (openpyxl, XlsxWriter) legitimately omit caches.",
      references=(CALCCHAIN_REF, SML_REF), needs=("inventory",), reproduce=SHOW_SHEET)
def caches(ctx: AuditContext, meta):
    inv = ctx.get("inventory")
    total = sum(s.formulas for s in inv.sheets)
    if total == 0:
        return ctx.not_applicable(meta, "No formulas in scanned worksheets.")
    missing = sum(s.formulas_without_cache for s in inv.sheets)
    if missing:
        ev = [_cell_ev(st, c, "formula with no cached value", "cached result") for st in inv.sheets
              for c in st.no_cache_examples]
        ev.insert(0, Evidence("count", {}, f"{missing} of {total} formula cells have no cached value"))
        wb = inv.workbook
        if wb is not None and wb.calc_pr.get("fullCalcOnLoad") in ("1", "true"):
            ev.insert(1, ev_part(wb.part, 'calcPr fullCalcOnLoad="1": the workbook asks Excel to recalculate on open',
                                 note="Excel will compute values on open; other consumers may not"))
        return ctx.make(meta, Status.WARN, f"{missing} of {total} formulas have no cached result; values are unknown "
                        "until recalculated.", ev)
    return ctx.passed(meta, f"All {total} formula cells carry cached results (not verified; see E-REC-001).")


# ------------------------------------------------------------------------------------------------ privacy & secrets
PATH_PATTERNS = [
    ("Windows user folder", re.compile(r"[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/]([^\\/<>\"'|*?\r\n]+)[\\/]")),
    ("macOS user folder", re.compile(r"(?<![\w.])/Users/([^/<>\"'\s]+)/")),
    ("Linux home folder", re.compile(r"(?<![\w.])/home/([^/<>\"'\s]+)/")),
    ("UNC network path", re.compile(r"\\\\([A-Za-z0-9][A-Za-z0-9._$-]*)\\([^\\<>\"'\r\n]+)")),
]
SECRET_PATTERNS = [
    ("AWS access key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key block", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Stripe live key", re.compile(r"\b[sr]k_live_[0-9A-Za-z]{16,}\b")),
    ("password in connection string", re.compile(r"(?i)\b(?:password|pwd)\s*=\s*(?!;|&quot;|\"|')([^;&\"'<\s]{1,})")),
]
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _decode(data: bytes) -> str:
    enc, _ = detect_encoding(data)
    try:
        return data.decode("utf-16" if enc.startswith("utf-16") else "utf-8", "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def _in_url(text: str, pos: int) -> bool:
    window = text[max(0, pos - 300):pos]
    cut = max(window.rfind('"'), window.rfind("'"), window.rfind(" "), window.rfind(">"))
    return "://" in window[cut + 1:] and not window[cut + 1:].lower().startswith("file:")


class _At:
    """A regex match re-based to its offset in the whole part (parts are scanned in overlapping windows)."""
    def __init__(self, m: re.Match, base: int):
        self._m, self._base = m, base

    def group(self, *a):
        return self._m.group(*a)

    def start(self) -> int:
        return self._base + self._m.start()


_WINDOW, _OVERLAP = 1 << 20, 4096


def _texts(res):
    """(offset, text) windows over a part's decoded text; consecutive windows overlap by _OVERLAP characters, so
    a match up to that length is never cut, and the whole part is never held as one string."""
    import codecs
    enc, _ = detect_encoding(res.held or next(res.chunks(), b"")[:512])
    try:
        dec = codecs.getincrementaldecoder("utf-16" if enc.startswith("utf-16") else "utf-8")("replace")
    except LookupError:
        dec = codecs.getincrementaldecoder("utf-8")("replace")
    carry, base = "", 0
    for piece in res.chunks():
        text = carry + dec.decode(piece)
        if len(text) >= _WINDOW:
            yield base, text
            carry = text[-_OVERLAP:]
            base += len(text) - len(carry)
        else:
            carry = text
    text = carry + dec.decode(b"", True)
    if text:
        yield base, text


def _scan_parts(ctx: AuditContext, patterns):
    xs = ctx.get("xml")
    hits = []
    for name in sorted(xs.results):
        res = xs.results[name]
        if not res.parsed:
            continue
        seen: set[tuple[str, int]] = set()
        for base, text in _texts(res):
            for label, rx in patterns:
                for m in rx.finditer(text):
                    if (label, base + m.start()) in seen:
                        continue            # found already in the overlap of the previous window
                    if label.endswith("folder") and _in_url(text, m.start()):
                        continue
                    seen.add((label, base + m.start()))
                    hits.append((name, label, _At(m, base), None))
                    if len(hits) > 500:
                        return hits
    return hits


@rule(id="I-PII-001", title="No local file paths or user names embedded in the package", layer="I",
      axis=Axis.SECURITY, category="privacy", severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="Absolute paths (e.g. x15ac:absPath, external-link paths, connection files) reveal user names, "
                "folder structures and network shares to every recipient.",
      detection="Regular expressions for Windows/macOS/Linux user folders and UNC paths over the decoded text of "
                "every XML part. Values in the report are masked; the part and character offset locate the original.",
      remedy="Use Excel's Document Inspector on a COPY, or re-save from a neutral location; check external links.",
      false_positives="Paths inside http(s) URLs are ignored.", references=(MS_INSPECTOR,), needs=("xml",),
      reproduce="unzip -p {file} <part> | grep -aoE '[A-Za-z]:\\\\Users\\\\[^\\\\]+'")
def local_paths(ctx: AuditContext, meta):
    hits = _scan_parts(ctx, PATH_PATTERNS)
    if not hits:
        return ctx.passed(meta, "No local user-folder or UNC paths found in XML parts.")
    ev = []
    for name, label, m, _ in hits:
        masked = m.group(0).replace(m.group(1), mask(m.group(1)))
        ev.append(ev_part(name, f"{label}: {masked}", "no local paths", char_offset=m.start()))
    return ctx.make(meta, Status.WARN, f"{len(hits)} local path(s) found (user names masked in this report).", ev)


@rule(id="I-PII-002", title="Personal identifiers in properties, comments and cell text", layer="I",
      axis=Axis.SECURITY, category="privacy", severity=Severity.MINOR, confidence=Confidence.MEDIUM,
      rationale="Author names, companies, comment authors and e-mail addresses travel with the file. Whether that "
                "is acceptable is a policy decision; under the 'strict' privacy policy it is a WARN.",
      detection="docProps core/app/custom (creator, lastModifiedBy, Company, Manager), legacy and threaded comment "
                "authors, and e-mail addresses in shared strings, inline strings and comments. Values are masked.",
      remedy="Run Document Inspector on a COPY (it can remove substantive data), or remove the identifiers manually.",
      false_positives="Names are listed, never judged: nothing here is evidence of authorship.",
      references=(MS_INSPECTOR,), needs=("inventory",), reproduce="unzip -p {file} docProps/core.xml")
def personal_identifiers(ctx: AuditContext, meta):
    inv = ctx.get("inventory")
    ev = []
    for key, part in (("creator", "docProps/core.xml"), ("lastModifiedBy", "docProps/core.xml"),
                      ("Company", "docProps/app.xml"), ("Manager", "docProps/app.xml")):
        src = inv.core if part.endswith("core.xml") else inv.app
        if src.get(key):
            ev.append(ev_part(part, f"{key}: {mask(src[key])}"))
    for k, v in inv.custom.items():
        if v and EMAIL.search(v):
            ev.append(ev_part("docProps/custom.xml", f"{k}: contains an e-mail address"))
    for part, a in sorted(set(inv.comment_authors)):
        ev.append(ev_part(part, f"comment author: {mask(a)}"))
    texts = [("xl/sharedStrings.xml", t) for t in inv.shared_strings] + inv.comment_texts + \
        [(st.part, t) for st in inv.sheets for _, t in st.inline_strings]
    emails = 0
    for part, t in texts:
        for m in EMAIL.finditer(t):
            emails += 1
            if emails <= 25:
                local, _, domain = m.group(0).partition("@")
                ev.append(ev_part(part, f"e-mail address {mask(local)}@{domain}"))
    if not ev:
        return ctx.passed(meta, "No personal identifiers found in properties, comments or cell text.")
    if ctx.profile.privacy == "strict":
        return ctx.make(meta, Status.WARN, f"{len(ev)} personal identifier(s); profile requires none.", ev)
    return ctx.passed(meta, f"{len(ev)} personal identifier(s) listed for information (privacy policy "
                      "'standard').", ev)


@rule(id="I-SEC-002", title="No embedded credentials or secret keys", layer="I", axis=Axis.SECURITY,
      category="secrets", severity=Severity.CRITICAL, confidence=Confidence.MEDIUM,
      rationale="Passwords in data-connection strings and API keys or private keys pasted into cells are exposed "
                "to every recipient.",
      detection="Patterns for connection-string passwords, private-key blocks and well-known API token formats "
                "over every XML part. Matches are masked in the report.",
      remedy="Remove the secret, rotate it, and use integrated authentication or a credential store.",
      false_positives="A cell that documents the pattern itself (e.g. 'Password=<your password>') can match.",
      references=("OWASP Secrets Management Cheat Sheet",), needs=("xml",),
      reproduce="unzip -p {file} <part> | grep -aoiE 'password=[^;]+'")
def secrets(ctx: AuditContext, meta):
    hits = _scan_parts(ctx, SECRET_PATTERNS)
    if not hits:
        return ctx.passed(meta, "No credential or key patterns found.")
    ev = [ev_part(name, f"{label}: {mask(m.group(0), 2)}", "no secrets", char_offset=m.start())
          for name, label, m, _ in hits]
    return ctx.make(meta, Status.FAIL, f"{len(hits)} credential-like value(s) found (masked).", ev)


# ------------------------------------------------------------------------------------------------ submission
@rule(id="K-SUB-001", title="Workbook meets the profile's submission constraints", layer="K", axis=Axis.SUBMISSION,
      category="eligibility", severity=Severity.BLOCKER, confidence=Confidence.HIGH,
      rationale="Platforms impose explicit, versioned eligibility rules. They are policy, not evidence of quality, "
                "and are checked only when the profile states them.",
      detection="Each constraint in profile.submission: max_file_bytes, min_worksheets, min_formula_cells, "
                "require_formula_caches, forbid_hidden_sheets, forbid_very_hidden_sheets.",
      remedy="Meet the constraint with real content. Never pad files or add filler formulas to reach thresholds.",
      references=("Profile-defined platform rules",), needs=("inventory",),
      reproduce="eae audit {file} --profile <profile> --only K-SUB-001")
def submission(ctx: AuditContext, meta):
    rules = ctx.profile.submission
    if not rules:
        return ctx.not_applicable(meta, f"Profile '{ctx.profile.id}' defines no submission constraints.")
    inv = ctx.get("inventory")
    wb = inv.workbook
    ev, ok = [], []
    size = ctx.intake.size_bytes
    if "max_file_bytes" in rules:
        (ev if size > rules["max_file_bytes"] else ok).append(
            Evidence("file", {}, f"{size} bytes", f"<= {rules['max_file_bytes']} bytes"))
    if "min_worksheets" in rules:
        n = len(inv.sheets)
        (ev if n < rules["min_worksheets"] else ok).append(
            Evidence("count", {}, f"{n} worksheets scanned", f">= {rules['min_worksheets']}"))
    if "min_formula_cells" in rules:
        n = sum(s.formulas for s in inv.sheets)
        (ev if n < rules["min_formula_cells"] else ok).append(
            Evidence("count", {}, f"{n} formula cells", f">= {rules['min_formula_cells']}"))
    if rules.get("require_formula_caches"):
        n = sum(s.formulas_without_cache for s in inv.sheets)
        (ev if n else ok).append(Evidence("count", {}, f"{n} formulas without cached values", "0"))
    if wb is not None:
        for key, states in (("forbid_hidden_sheets", ("hidden", "veryHidden")), ("forbid_very_hidden_sheets",
                                                                                ("veryHidden",))):
            if rules.get(key):
                bad = [s for s in wb.sheets if s.state in states]
                (ev if bad else ok).append(Evidence("count", {"part": wb.part},
                                                    f"{len(bad)} sheet(s) with state in {list(states)}"
                                                    + (f": {[s.name for s in bad]}" if bad else ""), "0"))
    if inv.sheet_failures:
        return ctx.make(meta, Status.INCONCLUSIVE, "Some worksheets were not scanned, so constraints could not be "
                        "fully evaluated.", ev + ok, reason="incomplete inventory (see C-INV-001)")
    if ev:
        return ctx.make(meta, Status.FAIL, f"{len(ev)} submission constraint(s) not met.", ev + ok)
    return ctx.passed(meta, f"All {len(ok)} submission constraint(s) met.", ok)
