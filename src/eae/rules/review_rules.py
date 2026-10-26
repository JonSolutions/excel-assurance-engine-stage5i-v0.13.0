"""v0.12.0: model-structure findings from a reviewer's rejection of a securitisation model.

  D-YEAR-001  period headers typed as text while the model declares a start-year input
  D-HDR-001   two adjacent rows with the same label, one a copy of the other
  F-STAT-001  the headline status (on the cover, or labelled overall) leaves out another check summary
  F-SCN-001   a deal-sizing cell (purchase price, tranche amounts) moves with the scenario selector

Each finding rests on the formula graph and the stored values; labels only decide where to look. F-SCN-001 is a
question of intent (should the deal be re-sized in every case?) and is reported for review, never as an error.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .. import evaluator as E
from .. import formula as F
from .. import formulas as FM
from ..context import AuditContext
from ..formula import n_to_col
from ..models import Axis, Confidence, Evidence, Severity, Status
from ..registry import rule
from .formula_rules import TRACE

FAST = "FAST Standard 02c, sections on timelines, labels and error checks"
ICAEW = "ICAEW Financial Modelling Code (2nd edition), sections on structure, checks and scenarios"

MIN_RUN = 3
HEADER_WORD = re.compile(r"\b(year|period|date|month|quarter|fy|fiscal|half|week|case|scenario|timeline|header)s?\b", re.I)
YEAR_TEXT = re.compile(r"^(?P<pre>(?:FY|CY|FYE|YE)?\s?'?)(?P<y>(?:19|20)\d{2})(?P<suf>\s?[A-Za-z]{0,2})$", re.I)
START_LABEL = re.compile(r"\byear\b|\bFY\b|start|commenc|first period|acquisition|closing|\bclose\b|valuation date|"
                         r"base date|inception|transaction date", re.I)
CLOSE_LABEL = re.compile(r"acquisition|closing|\bclose\b|transaction|purchase|deal", re.I)
OVERALL_LABEL = re.compile(r"overall|status|all checks|model check|summary|master check", re.I)
OVERALL_ONLY = re.compile(r"overall|all checks|model check|master check", re.I)
OVERALL_CHECK = re.compile(r"overall|all checks|model check|master check|summary check", re.I)
HEADLINE_SHEET = re.compile(r"cover|summary|dashboard|front|overview|contents|key|output|home|title", re.I)
SIZING_LABEL = re.compile(r"purchase price|price paid|acquisition (?:price|cost|funding)|deal size|transaction (?:size|"
                          r"value)|consideration|enterprise value|debt (?:size|quantum|amount)|note (?:size|amount)|"
                          r"tranche (?:size|amount)|amount at closing|loan amount|facility (?:size|amount)|"
                          r"equity (?:cheque|check|contribution|investment|put in)|sources of funds|"
                          r"initial (?:debt|equity|balance)|sizing", re.I)
SELECTOR_NAME = re.compile(r"case|scen|switch|selector|sens", re.I)
MAX_OPTIONS = 10
BFS_CAP = 300_000


def _loc(m: FM.FormulaModel, s: int, r: int, c: int) -> dict:
    sc = m.sheets[s]
    return {"part": sc.part, "sheet": sc.name, "cell": f"{n_to_col(c)}{r}"}


def where(m: FM.FormulaModel, s: int, r: int, c: int) -> str:
    name = m.sheets[s].name
    q = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) else "'" + name.replace("'", "''") + "'"
    return f"{q}!{n_to_col(c)}{r}"


def abs_ref(m: FM.FormulaModel, s: int, r: int, c: int, from_sheet: int, row_abs: bool = True,
            col_abs: bool = True) -> str:
    a = f"{'$' if col_abs else ''}{n_to_col(c)}{'$' if row_abs else ''}{r}"
    if s == from_sheet:
        return a
    return where(m, s, 1, 1).rsplit("!", 1)[0] + "!" + a


def _stored(m: FM.FormulaModel, nid: int):
    try:
        return E.cached_value(m.cells[nid], m.shared_strings)
    except E.Unsupported:
        return None


def _value(m: FM.FormulaModel, labels, s: int, r: int, c: int):
    """The value a cell shows: a formula's stored result, a typed number, or a text label."""
    nid = m.pos_index[s].get((r, c))
    if nid is not None:
        return _stored(m, nid)
    v = m.sheets[s].constants.get((r, c))
    if v is not None:
        try:
            return float(v)
        except ValueError:
            return None
    return labels.text[s].get((r, c))


def direct_cells(m: FM.FormulaModel, nid: int, ev: E.Evaluator) -> list[tuple[int, int, int]]:
    """Single cells a formula reads directly (references and names that point at one cell)."""
    fc = m.cells[nid]
    if not fc.text:
        return []
    p = m.parsed.get(fc.text)
    if p is None or not p.ok:
        return []
    dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
    env = E._Env(ev, fc.sheet, fc.row, fc.col, dr, dc, array=False)      # noqa: SLF001
    out = []
    stack = [E._ast(fc.text)]                                             # noqa: SLF001
    while stack:
        n = stack.pop()
        try:
            if n.kind == "ref" and n.ref is not None and n.ref.area is not None and n.ref.book is None:
                rg = env.ref(n.ref)
                if isinstance(rg, E.Rng) and rg.single:
                    out.append((rg.sheet, rg.r1, rg.c1))
            elif n.kind == "name":
                rg = env.name(n.value)
                if isinstance(rg, E.Rng) and rg.single:
                    out.append((rg.sheet, rg.r1, rg.c1))
        except E.Unsupported:
            pass
        stack.extend(n.args)
    return out


# ------------------------------------------------------------------------------------------------ year labels
@dataclass
class LabelRun:
    sheet: int
    row: int
    cols: list[int]
    years: list[int]
    pre: str
    suf: str
    numeric: bool
    linked: bool = False                # every label is a formula (already follows something)
    counter_row: int | None = None
    counter_first: int | None = None

    @property
    def texts(self) -> list[str]:
        return [f"{self.pre}{y}{self.suf}" for y in self.years]


def _year_of(v) -> tuple[int, str, str, bool] | None:
    if isinstance(v, str):
        mt = YEAR_TEXT.match(v.strip())
        if mt:
            return int(mt.group("y")), mt.group("pre"), mt.group("suf"), False
        return None
    if isinstance(v, float) and v.is_integer() and 1900 <= v <= 2100:
        return int(v), "", "", True
    return None


def label_runs(m: FM.FormulaModel, labels) -> list[LabelRun]:
    """Rows of three or more typed (not calculated) year labels in adjacent columns, one year apart."""
    out = []
    for s, sc in enumerate(m.sheets):
        rows: dict[int, dict[int, tuple]] = {}
        for (r, c), v in labels.text[s].items():
            y = _year_of(v)
            if y:
                rows.setdefault(r, {})[c] = y
        for (r, c), v in sc.constants.items():
            try:
                y = _year_of(float(v))
            except ValueError:
                y = None
            if y:
                rows.setdefault(r, {})[c] = y
        formula_cells = set()
        for fc in sc.formulas:
            if fc.cached_type in ("str", "s", "inlineStr") or fc.cached_type == "n":
                nid = m.pos_index[s].get((fc.row, fc.col))
                v = _stored(m, nid) if nid is not None else None
                y = _year_of(v if isinstance(v, str) else (float(v) if E.is_num(v) and not isinstance(v, bool)
                                                             else None))
                if y and isinstance(v, str):          # calculated numbers that look like years are not headers
                    rows.setdefault(fc.row, {})[fc.col] = y
                    formula_cells.add((fc.row, fc.col))
        for r, cells in rows.items():
            cols = sorted(cells)
            i = 0
            while i < len(cols):
                j = i
                while j + 1 < len(cols) and cols[j + 1] == cols[j] + 1 and \
                        cells[cols[j + 1]][0] == cells[cols[j]][0] + 1 and \
                        cells[cols[j + 1]][1:] == cells[cols[i]][1:]:
                    j += 1
                if j - i + 1 >= MIN_RUN:
                    run_cols = cols[i:j + 1]
                    y0, pre, suf, num = cells[cols[i]]
                    out.append(LabelRun(s, r, run_cols, [cells[c][0] for c in run_cols], pre, suf, num,
                                        linked=all((r, c) in formula_cells for c in run_cols)))
                i = j + 1
    for run in out:
        _find_counter(m, labels, run)
    return out


def _find_counter(m: FM.FormulaModel, labels, run: LabelRun) -> None:
    """A row near the labels counting periods (1, 2, 3 ...) in the same columns."""
    for d in sorted(range(-10, 11), key=abs):
        r = run.row + d
        if d == 0 or r < 1:
            continue
        vals = [_value(m, labels, run.sheet, r, c) for c in run.cols]
        if all(E.is_num(v) and not isinstance(v, bool) and float(v).is_integer() and 0 <= v < 1000 for v in vals) \
                and all(float(b) - float(a) == 1 for a, b in zip(vals, vals[1:])):
            run.counter_row, run.counter_first = r, int(vals[0])
            return


def start_inputs(ctx: AuditContext) -> list[tuple]:
    from .input_rules import inputs_of
    inp = inputs_of(ctx)
    return [x for x in inp.inputs if float(x[3]).is_integer() and 1900 <= x[3] <= 2100 and START_LABEL.search(x[4])]


@dataclass
class YearFinding:
    run: LabelRun
    start: tuple                       # (sheet, row, col, value, label) of the start-year input
    offset: int | None                 # label year - start year - period counter (constant along the run)
    question: str = ""                 # judgment: period 1 labelled as the closing year, labels far from start


def year_findings(ctx: AuditContext) -> tuple[list[YearFinding], list[tuple]]:
    cache = getattr(ctx, "_year_cache", None)
    if cache is not None:
        return cache
    m = ctx.get("formulas")
    _m, labels, _checks = ctx.get("finance_checks")
    starts = start_inputs(ctx)
    out: list[YearFinding] = []
    if starts:
        runs = label_runs(m, labels)
        for run in runs:
            # the start input whose year the labels are closest to
            st = min(starts, key=lambda x: (abs(run.years[0] - x[3]), x[0], x[1]))
            off = None
            q = ""
            if run.counter_row is not None:
                off = run.years[0] - int(st[3]) - run.counter_first
            if abs(run.years[0] - st[3]) > 1:
                q = (f"the labels start in {run.years[0]}, {run.years[0] - int(st[3])} years from the start-year input "
                     f"({int(st[3])})")
            elif run.counter_first == 1 and run.years[0] == st[3] and CLOSE_LABEL.search(st[4]):
                q = (f"period 1 is labelled {run.texts[0]}, the {st[4][:40].lower()} itself; if period 1 is the first "
                     f"year after closing it should read {run.pre}{run.years[0] + 1}{run.suf}")
            if run.linked and not q:
                continue                  # already a formula: nothing typed to link, no question to ask
            out.append(YearFinding(run, st, off, q))
    ctx._year_cache = (out, starts)          # noqa: SLF001
    return out, starts


@rule(id="D-YEAR-001", title="Period headers follow the model's start-year input", layer="D", axis=Axis.NUMERICAL,
      category="timeline", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A model that declares a start year but types its period headers ('2026E', '2027E' ...) keeps the "
                "old years when the input changes, and the typed headers can disagree with the input today. A "
                "reviewer reads the input as dead and the headers as unsupported.",
      detection="A labelled input holding a year (1900-2100, label mentioning year, start, acquisition, closing ...) "
                "and rows of three or more typed year labels in adjacent columns one year apart (text such as "
                "2026E or FY2027, or typed numbers). Each such row is reported. When a period counter (1, 2, 3 ...) "
                "sits near the labels, the formula that reproduces them from the input is given. Labels whose period 1 "
                "is the closing/acquisition year itself, or that start more than a year from the input, are a "
                "question of intent and make the result REVIEW_REQUIRED.",
      remedy="Write the first header row as a formula of the start-year input and the period counter (for example "
             "=(Inputs!$B$39+C$4-1)&\"E\") and link every other sheet's headers to it. `eae fix` does this when the "
             "formulas reproduce today's labels exactly (link-period-labels); whether period 1 is the closing year "
             "or the first year after it is for the modeller to decide.",
      false_positives="Historical columns typed as actuals (2023A ...) are reported too when a start-year input "
                      "exists; link them as well, or ignore them if they are deliberate.",
      references=(FAST, ICAEW), needs=("formulas", "finance_checks"), reproduce=TRACE)
def year_labels(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    found, starts = year_findings(ctx)
    if not starts:
        return ctx.not_applicable(meta, "No labelled start-year input was found, so typed year headers have no "
                                  "input to follow.")
    if not found:
        return ctx.passed(meta, f"No typed year-header rows; the start-year input(s) "
                          f"{', '.join(where(m, *x[:3]) for x in starts)} are the only years typed.")
    ev = []
    questions = 0
    for f in found:
        run, st = f.run, f.start
        first, last = run.cols[0], run.cols[-1]
        rng = f"{n_to_col(first)}{run.row}:{n_to_col(last)}{run.row}"
        if f.offset is not None:
            body = f"{abs_ref(m, st[0], st[1], st[2], run.sheet)}+{n_to_col(first)}${run.counter_row}" + \
                (f"{f.offset:+d}" if f.offset else "")
            expected = f"=({body})" + (f"&\"{run.suf}\"" if run.suf else "") if not run.numeric else f"={body}"
            if run.pre and not run.numeric:
                expected = f"=\"{run.pre}\"&({body})" + (f"&\"{run.suf}\"" if run.suf else "")
        else:
            expected = f"a formula of {where(m, *st[:3])}, or a link to the first linked header row"
        read = FM.is_read(m, st[0], st[1], st[2])
        note = (f"typed {len(run.cols)} labels {run.texts[0]} to {run.texts[-1]} in {rng}; the start-year input "
                f"{where(m, *st[:3])} ('{st[4][:50]}' = {int(st[3])}) is "
                + ("read by the model" if read else "read by no formula"))
        if f.question:
            questions += 1
            note += f"; review: {f.question}"
        if run.linked:
            note = (f"{len(run.cols)} calculated labels {run.texts[0]} to {run.texts[-1]} in {rng}; review: {f.question}")
            ev.append(Evidence("cell", _loc(m, run.sheet, run.row, first), f"'{run.texts[0]}'",
                               "period 1 labelled as intended", note))
            continue
        ev.append(Evidence("cell", _loc(m, run.sheet, run.row, first), f"typed '{run.texts[0]}'", expected, note))
    typed = [f for f in found if not f.run.linked]
    sheets = sorted({m.sheets[f.run.sheet].name for f in typed})
    if not typed:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"Every year header is calculated; {questions} row(s) raise a "
                        "question of intent (which year period 1 is).", ev,
                        reason="which year period 1 is depends on the deal's timeline")
    msg = (f"{len(typed)} row(s) of typed year headers on {len(sheets)} sheet(s) ({', '.join(sheets[:8])}) while "
           f"the model declares a start year ({', '.join(where(m, *x[:3]) for x in starts)}).")
    if questions:
        return ctx.make(meta, Status.REVIEW_REQUIRED, msg + f" {questions} header row(s) raise a question of intent "
                        "(which year period 1 is).", ev, reason="which year period 1 is depends on the deal's timeline")
    return ctx.make(meta, Status.WARN, msg, ev)


# ------------------------------------------------------------------------------------------------ duplicate rows
def duplicate_rows(m: FM.FormulaModel, labels) -> list[tuple[int, int, int, int, str, int]]:
    """(sheet, original row, duplicate row, label column, label, cells) for a row whose label repeats the row just
    above (one or two rows up) and whose cells copy it (=C4 below C4) or equal it in every column."""
    out = []
    for s, rows in enumerate(labels._rows):                 # noqa: SLF001
        pos = m.pos_index[s]
        for r, items in rows.items():
            lc, lab = items[0]
            for d in (1, 2):
                up = rows.get(r - d)
                if not up or up[0][0] != lc or up[0][1].strip().lower() != lab.strip().lower() or len(lab) < 2:
                    continue
                cols = sorted({c for (rr, c) in pos if rr == r and c > lc} |
                              {c for (rr, c) in m.sheets[s].constants.keys() if rr == r and c > lc}) \
                    if len(pos) < 200_000 else []
                if len(cols) < MIN_RUN:
                    continue
                same = copies = 0
                for c in cols:
                    nid = pos.get((r, c))
                    a = _value(m, labels, s, r - d, c)
                    b = _value(m, labels, s, r, c)
                    copy = nid is not None and (m.cells[nid].text or "").replace("$", "").upper() == \
                        f"{n_to_col(c)}{r - d}"
                    copies += copy
                    if copy or (a is not None and b is not None and E.same(a, b)):
                        same += 1
                # a header row (year, period, date ...) or a row of formulas copying the row above; two rows of
                # typed data that happen to match are data, not a duplicated header
                if same == len(cols) and (copies or HEADER_WORD.search(lab)):
                    out.append((s, r - d, r, lc, lab, len(cols)))
                break
    return out


@rule(id="D-HDR-001", title="No duplicate header rows", layer="D", axis=Axis.USER_EXPERIENCE, category="layout",
      severity=Severity.MINOR, confidence=Confidence.HIGH,
      rationale="Two adjacent rows with the same label, one a copy of the other, leave the reader guessing which "
                "one the model uses and invite edits to the wrong one.",
      detection="A row whose leftmost label equals the label one or two rows above (same column, ignoring case) "
                "and whose every cell copies the cell above (=C4 under C4) or shows the same value.",
      remedy="Delete the copy and point its readers at the original, or relabel it to say why it exists. `eae fix` "
             "relabels it as a copy of the original row (relabel-duplicate-rows); results do not change.",
      false_positives="Deliberate helper rows; relabelling them still helps the reader.",
      references=(FAST,), needs=("formulas", "finance_checks"), reproduce=TRACE)
def duplicate_headers(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    _m, labels, _checks = ctx.get("finance_checks")
    dups = duplicate_rows(m, labels)
    if not dups:
        return ctx.passed(meta, "No row repeats the label and contents of the row above it.")
    ev = [Evidence("cell", _loc(m, s, r2, lc), f"'{lab[:40]}' (row {r2}, {n} cell(s) copying row {r1})",
                   "one row per label", f"row {r2} repeats row {r1}: same label '{lab[:40]}' and the same values")
          for s, r1, r2, lc, lab, n in dups]
    return ctx.make(meta, Status.WARN, f"{len(dups)} duplicate header row(s).", ev)


# ------------------------------------------------------------------------------------------------ overall status
@dataclass
class StatusGap:
    headline: int                       # node id of the headline status cell
    shows: list[int]                    # check summaries it reads
    missing: list[int]                  # top-level summaries it leaves out (minimal cover)
    uncovered: int                      # checks reached by those summaries and not by the headline


@dataclass
class _Checks:
    ids: set[int]
    reads: dict[int, set[int]] = field(default_factory=dict)       # check -> checks it reads (stopping at checks)

    def closure(self, start: set[int]) -> set[int]:
        out, todo = set(), list(start)
        while todo:
            x = todo.pop()
            if x in out:
                continue
            out.add(x)
            todo.extend(self.reads.get(x, ()))
        return out


def _reached_checks(m: FM.FormulaModel, nid: int, ids: set[int], deadline: float, cap: int = BFS_CAP
                    ) -> set[int] | None:
    """Checks a cell reads, directly or through formulas that are not checks (the search stops at each check)."""
    n_cells = len(m.cells)
    seen = {nid}
    todo = list(m.adj[nid])
    out = set()
    while todo:
        x = todo.pop()
        if x in seen:
            continue
        seen.add(x)
        if len(seen) > cap or (not len(seen) & 4095 and time.monotonic() > deadline):
            return None
        if x < n_cells and x in ids:
            out.add(x)
            continue
        todo.extend(m.adj[x])
    return out


def status_gaps(ctx: AuditContext) -> tuple[list[StatusGap], int] | None:
    cache = getattr(ctx, "_status_cache", None)
    if cache is not None:
        return cache
    m = ctx.get("formulas")
    _m, labels, checks = ctx.get("finance_checks")
    ids = {c.nid for c in checks}
    deadline = min(ctx.deadline, time.monotonic() + 60)
    g = _Checks(ids)
    # which checks read each check: walk dependents from every check and stop at the first check on each path
    # (a check's own inputs can be a whole simulation; what reads a check is usually a handful of cells)
    n_cells = len(m.cells)
    rev: dict[int, list[int]] = {}
    for a, lst in enumerate(m.adj):
        for b in lst:
            rev.setdefault(b, []).append(a)
    g.reads = {n: set() for n in ids}
    for k in ids:
        seen = {k}
        todo = list(rev.get(k, ()))
        while todo:
            x = todo.pop()
            if x in seen:
                continue
            seen.add(x)
            if len(seen) > BFS_CAP or (not len(seen) & 4095 and time.monotonic() > deadline):
                ctx._status_cache = None        # noqa: SLF001
                return None
            if x < n_cells and x in ids:
                g.reads[x].add(k)
                continue
            todo.extend(rev.get(x, ()))
    summaries = {n for n, rd in g.reads.items() if rd}
    read_by_check = set().union(*g.reads.values()) if g.reads else set()
    top = sorted(summaries - read_by_check)
    # headline cells: a formula on a cover/summary sheet, or labelled overall/status, that reads a check summary;
    # a check counts as the headline only when labelled overall (a per-row 'status' check is not the headline)
    heads: list[tuple[int, set[int], bool]] = []
    for s, sc in enumerate(m.sheets):
        on_cover = bool(HEADLINE_SHEET.search(sc.name))
        rows = {r for r, items in labels._rows[s].items() if any(OVERALL_LABEL.search(v) for _c, v in items)}  # noqa: SLF001
        if not on_cover and not rows:
            continue
        for fc in sc.formulas:
            if not on_cover and fc.row not in rows:
                continue
            nid = m.pos_index[s].get((fc.row, fc.col))
            if nid is None:
                continue
            label = labels.row_label(s, fc.row, fc.col)
            if nid in ids:
                if nid not in top or not (on_cover or OVERALL_CHECK.search(label)):
                    continue
                heads.append((nid, {nid}, on_cover))
                continue
            if not (on_cover or OVERALL_LABEL.search(label)):
                continue
            rd = _reached_checks(m, nid, ids, deadline, cap=50_000)
            if rd and rd & summaries:
                heads.append((nid, rd, on_cover))
    # the cover/summary sheet's status is the headline when there is one; a sheet's own summary check ('Audit
    # summary check') is then one of the summaries the headline should read, not a second headline
    if any(h[2] for h in heads):
        heads = [h for h in heads if h[2]]
    elif len(heads) > 1:
        # no cover: only the summaries labelled overall/all checks/master, not every 'summary check'
        heads = [h for h in heads if OVERALL_ONLY.search(labels.row_label(m.cells[h[0]].sheet, m.cells[h[0]].row,
                                                                         m.cells[h[0]].col))] or heads[:0]
    out = []
    for nid, rd, _cover in heads:
        covered = g.closure(rd)
        missing, extra = [], set()
        cands = [t for t in top if t not in covered]
        while cands:
            best = max(cands, key=lambda t: (len(g.closure({t}) - covered - extra), -t))
            gain = g.closure({best}) - covered - extra
            if not gain:
                break
            missing.append(best)
            extra |= gain
            cands.remove(best)
        if missing:
            out.append(StatusGap(nid, sorted(rd & summaries) or [nid], missing, len(extra)))
    ctx._status_cache = (out, len(top))     # noqa: SLF001
    return out, len(top)


def _ranges(m: FM.FormulaModel, nids: list[int], lim: int) -> str:
    """Cells as ranges: a row of per-period checks reads 'Sheet'!C46:Q46, not fifteen cells."""
    cells = sorted({(m.cells[x].sheet, m.cells[x].row, m.cells[x].col) for x in nids})
    runs: list[list[tuple[int, int, int]]] = []
    for k in cells:
        if runs and runs[-1][-1][:2] == k[:2] and runs[-1][-1][2] + 1 == k[2]:
            runs[-1].append(k)
        else:
            runs.append([k])
    out = []
    for run in runs[:lim]:
        a = where(m, *run[0])
        out.append(a if len(run) == 1 else f"{a}:{n_to_col(run[-1][2])}{run[-1][1]}")
    return ", ".join(out) + (f" and {len(runs) - lim} more" if len(runs) > lim else "")


@rule(id="F-STAT-001", title="The headline status covers every check summary", layer="F", axis=Axis.FINANCIAL,
      category="controls", severity=Severity.MAJOR, confidence=Confidence.MEDIUM,
      rationale="A cover or overall status that reads one check sheet while another sheet holds its own summary "
                "check shows OK even when that other summary fails: the reader is told the model is clean when "
                "part of it is not checked.",
      detection="Checks are found as in F-CTL-001. A summary is a check that reads other checks (directly or through "
                "formulas that are not checks); a top-level summary is one no other check reads. The headline is a "
                "formula on a cover/summary/dashboard sheet, or labelled overall/status, that reads a summary. The "
                "headline is reported when a top-level summary is outside what it reads; the evidence names the "
                "fewest summaries that would complete it.",
      remedy="Point the headline at an overall cell that combines every top-level summary (for example "
             "=IF(AND(Checks!B28=\"OK\",'Forecast Audit'!B18=\"PASS\"),\"OK\",\"CHECK\")). `eae fix` rewrites the "
             "headline that way when today's result does not change (wire-headline-status).",
      false_positives="A summary deliberately kept out of the headline (a memo test); say so next to it.",
      references=(ICAEW, FAST), needs=("formulas", "finance_checks"), reproduce=TRACE)
def headline_status(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    _m, _labels, checks = ctx.get("finance_checks")
    if not checks:
        return ctx.not_applicable(meta, "No check formulas were found.")
    got = status_gaps(ctx)
    if got is None:
        return ctx.not_tested(meta, "the check graph was too large to walk within the time limit")
    gaps, n_top = got
    if not gaps:
        return ctx.passed(meta, f"Every headline status reads every top-level check summary ({n_top} found).")
    ev = []
    for gp in gaps:
        h = m.cells[gp.headline]
        shows = _ranges(m, gp.shows, 3)
        miss = _ranges(m, gp.missing, 6)
        ev.append(Evidence("cell", _loc(m, h.sheet, h.row, h.col), f"={h.text}", f"a status that also reads {miss}",
                           f"shows {shows} but not {miss}, which test(s) {gp.uncovered} more check cell(s); the "
                           "headline would stay OK if they failed"))
    return ctx.make(meta, Status.FAIL, f"{len(gaps)} headline status cell(s) leave out a check summary.", ev)


# ------------------------------------------------------------------------------------------------ scenario sizing
@dataclass
class Selector:
    cell: tuple[int, int, int]
    value: int
    options: list[int]
    readers: set[int]


def selectors(ctx: AuditContext) -> list[Selector]:
    cache = getattr(ctx, "_selector_cache", None)
    if cache is not None:
        return cache
    m = ctx.get("formulas")
    ev = E.Evaluator(m)
    by_text: dict[str, list[int]] = {}
    for nid, fc in enumerate(m.cells):
        if fc.text:
            by_text.setdefault(fc.text, []).append(nid)
    opts: dict[tuple, set[int]] = {}
    readers: dict[tuple, set[int]] = {}
    strong: set[tuple] = set()
    for text, nids in by_text.items():
        p = m.parsed.get(text)
        if p is None or not p.ok:
            continue
        funcs = {F.func_name(f) for f in p.funcs}
        if not ({"CHOOSE", "SWITCH", "IF", "IFS", "INDEX"} & funcs):
            continue
        for nid in nids[:1] + nids[1:]:
            fc = m.cells[nid]
            dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
            env = E._Env(ev, fc.sheet, fc.row, fc.col, dr, dc, array=False)       # noqa: SLF001

            def target(n):
                try:
                    if n.kind == "ref" and n.ref is not None and n.ref.area is not None and n.ref.book is None:
                        rg = env.ref(n.ref)
                    elif n.kind == "name":
                        rg = env.name(n.value)
                    else:
                        return None
                except E.Unsupported:
                    return None
                return (rg.sheet, rg.r1, rg.c1) if isinstance(rg, E.Rng) and rg.single else None
            stack = [E._ast(text)]                                                # noqa: SLF001
            while stack:
                n = stack.pop()
                if n.kind == "func" and F.func_name(n.value) in ("CHOOSE", "SWITCH") and n.args:
                    t = target(n.args[0])
                    if t:
                        k = len(n.args) - 1 if F.func_name(n.value) == "CHOOSE" else 0
                        opts.setdefault(t, set()).update(range(1, min(k, MAX_OPTIONS) + 1))
                        readers.setdefault(t, set()).add(nid)
                        strong.add(t)
                if n.kind == "binop" and n.value == "=" and len(n.args) == 2:
                    for a, b in (n.args, n.args[::-1]):
                        if b.kind == "num" and float(b.value).is_integer():
                            t = target(a)
                            if t:
                                opts.setdefault(t, set()).add(int(float(b.value)))
                                readers.setdefault(t, set()).add(nid)
                stack.extend(n.args)
            if len(nids) > 50 and nid == nids[0]:
                # copies of one formula read the same absolute selector: count them as readers without re-parsing
                for t, rd in readers.items():
                    if nid in rd:
                        rd.update(nids)
                break
    out = []
    for t, o in opts.items():
        s, r, c = t
        if (r, c) in m.pos_index[s]:
            continue                                  # a calculated value, not a switch someone sets
        v = m.sheets[s].constants.get((r, c))
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        o = {x for x in o if 1 <= x <= MAX_OPTIONS}
        if not v.is_integer() or int(v) not in o and t not in strong:
            continue
        o.add(int(v))
        if len(o) < 2 or (t not in strong and len(o) < 3 and not _named_selector(m, t)):
            continue
        out.append(Selector(t, int(v), sorted(o), readers[t]))
    ctx._selector_cache = out          # noqa: SLF001
    return out


def _named_selector(m: FM.FormulaModel, t: tuple) -> bool:
    for (scope, nm), (text, _p) in m.name_parsed.items():
        if SELECTOR_NAME.search(nm) and text.replace("$", "").lower().endswith(
                f"!{n_to_col(t[2])}{t[1]}".lower()):
            return True
    return False


@dataclass
class SizingFinding:
    nid: int
    label: str
    selector: Selector
    path: list[int]
    values: dict[int, object]


def _path_to(m: FM.FormulaModel, start: int, targets: set[int], deadline: float) -> list[int] | None:
    parent = {start: -1}
    todo = [start]
    while todo:
        nxt = []
        for x in todo:
            for p in m.adj[x]:
                if p in parent:
                    continue
                parent[p] = x
                if p in targets:
                    path = [p]
                    while parent[path[-1]] != -1:
                        path.append(parent[path[-1]])
                    return path[::-1]
                nxt.append(p)
        if len(parent) > BFS_CAP or time.monotonic() > deadline:
            return None
        todo = nxt
    return None


def sizing_findings(ctx: AuditContext) -> list[SizingFinding]:
    cache = getattr(ctx, "_sizing_cache", None)
    if cache is not None:
        return cache
    m = ctx.get("formulas")
    _m, labels, _checks = ctx.get("finance_checks")
    sels = selectors(ctx)
    out: list[SizingFinding] = []
    if not sels:
        ctx._sizing_cache = out        # noqa: SLF001
        return out
    deadline = min(ctx.deadline, time.monotonic() + 90)
    cands: list[tuple[int, str]] = []
    for s, d in enumerate(labels.text):
        for (r, c), v in d.items():
            if not SIZING_LABEL.search(v) or len(v) > 120:
                continue
            for cc in range(c + 1, c + 4):
                nid = m.pos_index[s].get((r, cc))
                if nid is not None:
                    cands.append((nid, v))
                    break
    ids = {n for n, _ in cands}
    hits = []
    for nid, label in cands:
        for sel in sels:
            path = _path_to(m, nid, sel.readers, deadline)
            if path:
                hits.append((nid, label, sel, path))
                break
    hit_ids = {h[0] for h in hits}
    for nid, label, sel, path in hits:
        if any(p in hit_ids for p in path[1:]):
            continue                    # reached through another sizing cell: report the first one only
        if _path_to(m, nid, hit_ids - {nid}, deadline):
            continue
        fc = m.cells[nid]
        vals: dict[int, object] = {}
        for o in sel.options:
            ev = E.Evaluator(m, deadline=min(ctx.deadline, time.monotonic() + 30))
            ev.overrides[sel.cell] = float(o)
            try:
                vals[o] = ev.cell(fc.sheet, fc.row, fc.col)
            except (E.Unsupported, RecursionError):
                vals[o] = None
        out.append(SizingFinding(nid, label, sel, path, vals))
    del ids
    ctx._sizing_cache = out            # noqa: SLF001
    return out


@rule(id="F-SCN-001", title="Deal sizing does not move with the scenario selector", layer="F", axis=Axis.FINANCIAL,
      category="scenarios", severity=Severity.CRITICAL, confidence=Confidence.MEDIUM,
      rationale="When the purchase price or the tranche amounts are computed from the selected case, switching to "
                "the downside also shrinks the deal: every tranche is re-sized on the weaker cash flows and the "
                "downside looks safer than it is. Whether that is intended is a judgment for the modeller.",
      detection="A scenario selector is a typed integer that formulas use as a CHOOSE/SWITCH index or compare with "
                "two or more integers. A sizing cell is a formula labelled purchase price, deal size, tranche or "
                "note amount, amount at closing, sources of funds and the like. A sizing cell that depends on the "
                "selector through formulas is reported once (the first one on the path), with its value recomputed "
                "for every option of the selector.",
      remedy="Size the deal on a fixed case (for example the base case's own projection, "
             "='Case Royalty Base'!C909*(1-i_Svc)-i_Trust) so that switching case changes performance, not the "
             "amounts raised; or state on the inputs sheet that re-sizing per case is intended.",
      false_positives="Models built to compare deals sized on each case; the result is REVIEW_REQUIRED, not FAIL.",
      references=(ICAEW,), needs=("formulas", "finance_checks"), reproduce=TRACE)
def scenario_sizing(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    if not m.cells:
        return ctx.not_applicable(meta, "The workbook contains no formula cells.")
    sels = selectors(ctx)
    if not sels:
        return ctx.not_applicable(meta, "No scenario selector (a typed integer used as a CHOOSE index or compared "
                                  "with several integers) was found.")
    found = sizing_findings(ctx)
    if not found:
        return ctx.passed(meta, f"No sizing cell depends on the scenario selector(s) "
                          f"{', '.join(where(m, *s.cell) for s in sels)}.")
    ev = []
    for f in found:
        fc = m.cells[f.nid]
        sel = f.selector
        base = f.values.get(sel.value)
        parts = []
        for o, v in f.values.items():
            txt = E.show(v) if v is not None else "(not evaluable)"
            if E.is_num(v) and E.is_num(base) and base and o != sel.value:
                txt += f" ({(v - base) / abs(base):+.1%})"
            parts.append(f"{o}: {txt}" + (" (selected)" if o == sel.value else ""))
        chain = " <- ".join(m.node_label[x] for x in f.path[:8]) + (" ..." if len(f.path) > 8 else "")
        ev.append(Evidence("cell", _loc(m, fc.sheet, fc.row, fc.col), f"'{f.label[:50]}' by selector value: "
                           + "; ".join(parts), "the same amount in every case (sized on a fixed case)",
                           f"depends on the selector {where(m, *sel.cell)} through {chain} <- {where(m, *sel.cell)}; "
                           "review: should switching case re-size the deal?"))
    return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(found)} deal-sizing cell(s) move with the scenario "
                    "selector: changing the case also changes the amounts raised.", ev,
                    reason="whether the deal should be re-sized in every case is the modeller's decision")


# ------------------------------------------------------------------------------------------------ equity leakage
DIST_LABEL = re.compile(r"residual|distribution|dividend|to equity|equity cash ?flow|cash to sponsor|equity release",
                        re.I)
SENIOR_LABEL = re.compile(r"(class a|senior|tranche a|first lien|term loan a|\bnotes?\b|\bdebt\b|\bloan\b|facility)"
                          r".*(balance|outstanding)|(balance|outstanding).*(class a|senior|tranche a|debt|loan)", re.I)
GATE_LABEL = re.compile(r"trigger|lock-?up|cash trap|covenant|\btest\b|dscr|cover|sweep|default", re.I)


def _row_values(m: FM.FormulaModel, labels, s: int, r: int, lc: int) -> dict[int, float]:
    out = {}
    for (rr, c), nid in m.pos_index[s].items():
        if rr == r and c > lc:
            v = _stored(m, nid)
            if E.is_num(v) and not isinstance(v, bool):
                out[c] = float(v)
    return out


@rule(id="F-WF-001", title="Cash leaks to equity only past the intended lock-up tests", layer="F",
      axis=Axis.FINANCIAL, category="waterfall", severity=Severity.MAJOR, confidence=Confidence.LOW,
      rationale="In a multi-tranche, LBO or project-finance waterfall, cash paid to equity while senior debt is "
                "outstanding is leakage. Reviewers expect it to pass a lock-up or cash-trap test (often two: a "
                "cover ratio and a balance or rating test). With one gate, a single good year sends cash out that "
                "the senior class may later need. Whether that is the deal's intent is a judgment.",
      detection="Category-specific (Multi-Tranche Returns, LBO, Project Finance). A row labelled residual/"
                "distribution/to equity and a row labelled as the senior balance (Class A, senior, notes, debt) on "
                "the same sheet; periods where equity receives cash while the senior balance is outstanding are "
                "counted, and the formula cells labelled trigger/lock-up/cover/test that the distribution depends on "
                "are listed as its gates. One gate or none, with leakage, is reported for review.",
      remedy="Add a second lock-up condition (for example no equity release until the senior balance falls below a "
             "target, or a cash trap when cover falls below a second threshold), or state on the inputs sheet that "
             "the single trigger is the intended structure.",
      false_positives="Structures where equity is meant to receive excess spread from day one; confirm and note it.",
      references=(ICAEW,), needs=("formulas", "finance_checks"), reproduce=TRACE)
def equity_leakage(ctx: AuditContext, meta):
    m = ctx.get("formulas")
    _m, labels, _checks = ctx.get("finance_checks")
    ev = []
    gated = 0
    pairs = 0
    for s, rows in enumerate(labels._rows):                  # noqa: SLF001
        dists = [(r, items[0]) for r, items in rows.items() if DIST_LABEL.search(items[0][1]) and
                 not re.search(r"cumulative|share|%|percent|yield|irr|multiple", items[0][1], re.I)]
        seniors = [(r, items[0]) for r, items in rows.items() if SENIOR_LABEL.search(items[0][1])]
        if not dists or not seniors:
            continue
        seniors.sort(key=lambda x: (not re.search(r"class a|senior|tranche a", x[1][1], re.I), x[0]))
        sr, (slc, slab) = seniors[0]
        bal = _row_values(m, labels, s, sr, slc)
        for dr, (dlc, dlab) in sorted(dists):
            dist = _row_values(m, labels, s, dr, dlc)
            if len(dist) < MIN_RUN or len(bal) < MIN_RUN:
                continue
            pairs += 1
            # outstanding at the start of the period: the previous column's closing balance (or this one's)
            leak = [c for c, v in sorted(dist.items()) if v > 1e-9 and max(bal.get(c - 1, 0.0), bal.get(c, 0.0)) > 1e-6]
            if not leak:
                continue
            first = leak[0]
            nid = m.pos_index[s][(dr, first)]
            gates: dict[tuple[int, int], str] = {}
            seen = {nid}
            todo = [nid]
            n_cells = len(m.cells)
            while todo and len(seen) < 20_000:
                x = todo.pop()
                for p in m.adj[x]:
                    if p in seen:
                        continue
                    seen.add(p)
                    todo.append(p)
                    if p < n_cells:
                        fc = m.cells[p]
                        lab = labels.first_label(fc.sheet, fc.row)
                        v = _stored(m, p)
                        if GATE_LABEL.search(lab) and (isinstance(v, bool) or (E.is_num(v) and v in (0, 1))):
                            gates[(fc.sheet, fc.row)] = lab
            if len(gates) >= 2:
                gated += 1
                continue
            gate_txt = ("gated only by " + "; ".join(f"'{lab[:50]}' ({m.sheets[gs].name} row {gr})"
                                                     for (gs, gr), lab in gates.items())) if gates else \
                "no trigger, lock-up or cover test feeds it"
            ev.append(Evidence("cell", _loc(m, s, dr, first),
                               f"'{dlab[:40]}' {E.show(dist[first])} while '{slab[:40]}' is "
                               f"{E.show(max(bal.get(first - 1, 0.0), bal.get(first, 0.0)))}",
                               "equity paid only past the intended lock-up tests",
                               f"equity receives cash in {len(leak)} of {len(dist)} period(s) while the senior "
                               f"balance is outstanding; {gate_txt}; review: is one gate the intended structure?"))
    if ev:
        return ctx.make(meta, Status.REVIEW_REQUIRED, f"{len(ev)} equity distribution row(s) pay out while senior "
                        "debt is outstanding behind at most one lock-up test.", ev,
                        reason="whether one trigger is enough is a structuring judgment")
    if not pairs:
        return ctx.not_applicable(meta, "No equity distribution row next to a senior balance row was found.")
    return ctx.passed(meta, f"{pairs} distribution row(s) checked; " + (f"{gated} gated by two or more tests"
                      if gated else "none pays equity while senior debt is outstanding") + ".")
