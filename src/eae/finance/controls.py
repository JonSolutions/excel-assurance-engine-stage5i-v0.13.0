"""Control effectiveness: can the model's own checks actually fail?

A "check" is a formula that compares two quantities (``=A=B``, ``=ABS(A-B)<0.01``, ``=IF(ROUND(A-B,2)=0,"OK",
"Error")``, a difference labelled "check", ...). For each check the engine

1. evaluates each compared side separately on a fresh evaluator and records every cell it reads
   (dependency equivalence: if both sides read exactly the same cells, nothing can make them disagree);
2. resolves pure copies (``=Sheet!B9``): comparing a value with a copy of itself is not a control;
3. injects faults on in-memory copies: one cell read by only one side at a time is replaced by a different value,
   the check is recomputed, and the engine records whether the check's result changed.

A check that no injected fault can change is ineffective. Every fault is listed in the evidence (cell, original
value, injected value, check result), so the experiment can be repeated by hand in Excel on a copy.
Nothing is written to the workbook.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .. import evaluator as E
from .. import formula as F
from .. import formulas as FM
from .labels import Labels

# "balance" alone is a noun in models (receivable balance, closing balance): it marks a check only as a verb or a
# state ("balance sheet balances", "balanced", "out of balance", "balance check").
CHECK_WORDS = re.compile(r"(?<![a-z])(check|chk|control|reconcil\w*|tie[- ]?out|integrity|balanced|unbalanced|"
                         r"imbalance|(?:in|out of) balance|balance (?:check|test|control)|balances\W*$|variance|"
                         r"diff(erence)?|error|sanity|test)(?![a-z])", re.I)
OK_WORDS = {"OK", "TRUE", "PASS", "PASSED", "BALANCED", "CHECK OK", "NO ERROR", "NO ERRORS", "✓", "✔", "GOOD",
            "CORRECT", "YES", "BALANCES", "IN BALANCE", "OKAY", "TIES", "MATCH", "MATCHES"}
ERR_WORDS = {"ERROR", "ERR", "FAIL", "FAILED", "CHECK", "X", "✗", "✘", "NOT OK", "IMBALANCE", "UNBALANCED", "WRONG",
             "MISMATCH", "NO", "DOES NOT BALANCE", "OUT OF BALANCE", "ERROR!", "CHECK!"}
# Business-test outcomes (a covenant or liquidity test in a scenario): the test worked and reports a result of the
# case being modelled, which is not an integrity error of the model.
OUTCOME_WORDS = {"BREACH", "COVENANT BREACH", "BREACHED", "SHORTFALL", "CASH SHORTFALL", "LOCK-UP", "LOCKUP",
                 "LOCK UP", "DEFAULT", "EVENT OF DEFAULT", "TRIGGERED", "DISTRIBUTION BLOCKED", "BLOCKED"}
# Texts a model returns from its own guard branch when a check does not apply in a period (no debt outstanding, ...).
# They count as "not applicable" only when the check formula itself contains that text as an outcome.
NA_WORDS = {"N/A", "NA", "N.A.", "N.A", "NOT APPLICABLE", "NOT APPL.", "-", "–", "N/M", "NM"}
_CMP = {"=", "<>", "<", ">", "<=", ">="}
MAX_CHECKS = 2000
FAULTS_PER_SIDE = 8


@dataclass
class Check:
    nid: int
    label: str
    pairs: list[tuple[F.Node, F.Node, str]]      # (left, right, how they are compared)
    tolerance: F.Node | None = None               # tolerance expression for ABS(a-b) < tol style checks
    polarity: str = "unknown"                     # "true-ok" | "true-error" | "zero-ok" | "text" | "unknown"
    outcomes: tuple[str, ...] = ()                # literal texts the IF/IFS tree can return
    computed_outcome: bool = False                # some outcome is computed (not a literal text)


@dataclass
class Fault:
    cell: str
    side: str
    original: object
    injected: object
    result: object
    detected: bool
    reached: bool = True      # the fault changed at least one compared amount


@dataclass
class CheckResult:
    check: Check
    verdict: str              # effective | ineffective | equivalent | copy | untestable
    baseline: object = None
    faults: list[Fault] = field(default_factory=list)
    detail: str = ""
    tolerance_ratio: float | None = None


def _unwrap(n: F.Node) -> F.Node:
    while n.kind == "paren" or (n.kind == "func" and F.func_name(n.value) in ("ROUND", "ROUNDUP", "ROUNDDOWN",
                                                                               "ABS", "INT", "TRUNC", "N")
                                and n.args):
        n = n.args[0]
    return n


def _is_literal(n: F.Node) -> bool:
    n = _unwrap(n)
    return n.kind in ("num", "str", "bool") or (n.kind == "unop" and n.args and n.args[0].kind == "num")


def _split_difference(n: F.Node) -> tuple[F.Node, F.Node] | None:
    n = _unwrap(n)
    if n.kind == "binop" and n.value == "-":
        return n.args[0], n.args[1]
    return None


def _comparisons(n: F.Node, out: list, tol: list) -> None:
    n = n.args[0] if n.kind == "paren" else n
    if n.kind == "func":
        name = F.func_name(n.value)
        if name in ("IF", "IFS") and n.args:
            _comparisons(n.args[0], out, tol)
            return
        if name in ("AND", "OR", "NOT"):
            for a in n.args:
                _comparisons(a, out, tol)
            return
        if name in ("ROUND", "ABS", "ROUNDUP", "ROUNDDOWN", "INT", "TRUNC") and n.args:
            d = _split_difference(n.args[0])
            if d:
                out.append((d[0], d[1], "difference"))
            return
        if name == "EXACT" and len(n.args) == 2:
            out.append((n.args[0], n.args[1], "EXACT"))
        return
    if n.kind == "binop" and n.value in _CMP:
        a, b = n.args
        for x, y in ((a, b), (b, a)):
            d = _split_difference(x)
            if d and _is_literal(y) or (d and n.value in ("<", "<=", ">", ">=")):
                out.append((d[0], d[1], f"difference {n.value} {'literal' if _is_literal(y) else 'tolerance'}"))
                if n.value in ("<", "<=", ">", ">="):
                    tol.append(y)
                return
        out.append((a, b, n.value))
        return
    d = _split_difference(n)
    if d:
        out.append((d[0], d[1], "difference"))


def _if_leaves(node: F.Node) -> list[F.Node | None]:
    """The outcome expressions of an IF tree (None for an omitted FALSE branch)."""
    n = node.args[0] if node.kind == "paren" and node.args else node
    if n.kind == "func" and F.func_name(n.value) == "IF" and n.args:
        out: list = []
        for b in list(n.args[1:3]) + ([] if len(n.args) >= 3 else [None]):
            out += [None] if b is None or b.kind == "missing" else _if_leaves(b)
        return out
    return [n]


def _polarity(node: F.Node) -> str:
    n = node.args[0] if node.kind == "paren" else node
    if n.kind == "func" and F.func_name(n.value) == "IF":
        # IF(guard, 0, a - b): every outcome is a zero literal or a difference, so 0 means OK
        leaves = _if_leaves(n)
        if all(x is not None and ((_unwrap(x).kind == "num" and float(_unwrap(x).value) == 0) or
                                  _split_difference(x)) for x in leaves) and any(
                x is not None and _split_difference(x) for x in leaves):
            return "zero-ok"
        return "text"
    if n.kind == "binop" and n.value in _CMP:
        a, b = n.args
        diff_side = _split_difference(a) or _split_difference(b)
        if n.value == "=":
            return "true-ok"
        if n.value == "<>":
            return "true-error"
        if diff_side:          # ABS(a-b) < tol  -> TRUE is ok ; ABS(a-b) > tol -> TRUE is an error
            left_is_diff = bool(_split_difference(a))
            less = n.value in ("<", "<=")
            return "true-ok" if less == left_is_diff else "true-error"
        return "unknown"
    if _split_difference(n):
        return "zero-ok"
    return "unknown"


def _outcomes(node: F.Node) -> tuple[list[str], bool]:
    """Literal texts an IF/IFS tree can return, and whether some outcome is computed instead."""
    n = node.args[0] if node.kind == "paren" and node.args else node
    if n.kind == "func" and F.func_name(n.value) == "IF" and n.args:
        texts, computed = [], False
        branches = list(n.args[1:3]) + ([] if len(n.args) >= 3 else [None])
        for b in branches:
            if b is None or b.kind == "missing":
                computed = True            # FALSE or 0: not a status text
                continue
            t, c = _outcomes(b)
            texts += t
            computed = computed or c
        return texts, computed
    if n.kind == "func" and F.func_name(n.value) == "IFS" and n.args:
        texts, computed = [], False
        for b in n.args[1::2]:
            t, c = _outcomes(b)
            texts += t
            computed = computed or c
        return texts, computed
    if n.kind == "str":
        return [n.value[1:-1].replace('""', '"')], False
    return [], True


def _has_status_strings(node: F.Node) -> bool:
    """True when an IF/IFS returns an OK/Error-type string (a string compared as data, ="TRUE"<>B1, does not count)."""
    def status(a: F.Node) -> bool:
        a = a.args[0] if a.kind == "paren" and a.args else a
        return a.kind == "str" and a.value[1:-1].strip().upper() in OK_WORDS | ERR_WORDS
    for x, _, _ in F.walk(node):
        if x.kind != "func":
            continue
        name = F.func_name(x.value)
        if name == "IF" and any(status(a) for a in x.args[1:3]):
            return True
        if name == "IFS" and any(status(a) for a in x.args[1::2]):
            return True
    return False


CONE_CAP = 20000


def cone_size(m: FM.FormulaModel, nid: int, cap: int = CONE_CAP) -> int:
    """How many graph nodes (formula cells, ranges, names) a cell depends on, counted up to `cap`: a cheap
    estimate of what evaluating it, and so fault-testing it, costs."""
    seen = {nid}
    stack = [nid]
    adj = m.adj
    while stack and len(seen) < cap:
        for p in adj[stack.pop()]:
            if p not in seen:
                seen.add(p)
                stack.append(p)
    return len(seen)


def find_checks(m: FM.FormulaModel, labels: Labels) -> list[Check]:
    out = []
    for nid, fc in enumerate(m.cells):
        if not fc.text or fc.kind not in ("normal", "shared"):
            continue
        p = m.parsed.get(fc.text)
        if p is None or not p.ok or not (p.refs or p.names or p.structs):
            continue
        try:
            node = E._ast(fc.text)
        except F.FormulaSyntaxError:
            continue
        label = labels.row_label(fc.sheet, fc.row, fc.col)
        header = labels.col_header(fc.sheet, fc.row, fc.col)
        flag = _flag(node)
        named = bool(CHECK_WORDS.search(label) or CHECK_WORDS.search(header) or
                     (flag and CHECK_SHEET.search(m.sheets[fc.sheet].name)))
        if not (named or _has_status_strings(node)):
            continue
        pairs: list = []
        tol: list = []
        _comparisons(node, pairs, tol)
        pairs = [x for x in pairs if not (_is_literal(x[0]) and _is_literal(x[1]))]
        if not pairs:
            continue
        texts, computed = _outcomes(node)
        pol = _polarity(node)
        if flag and pol in ("text", "unknown"):
            pol = _flag_polarity(labels, fc.sheet, flag)
        out.append(Check(nid, label or header, pairs, tol[0] if tol else None, pol, tuple(texts), computed))
    return out


CHECK_SHEET = re.compile(r"checks?|controls?|integrity|\btests?\b|reconciliation|error", re.I)
ONE_OK = re.compile(r"\b1\s*(=|means|is|for)\s*(a\s+)?(pass|ok|true|good|correct)", re.I)
ONE_ERR = re.compile(r"\b1\s*(=|means|is|for)\s*(an?\s+)?(error|fail|problem|wrong)", re.I)


def _flag(node: F.Node) -> str:
    """'eq' / 'ne' / 'other' for IF(condition, 1, 0) or IF(condition, 0, 1) (a 1/0 pass flag), else ''."""
    n = node.args[0] if node.kind == "paren" and node.args else node
    if not (n.kind == "func" and F.func_name(n.value) == "IF" and len(n.args) == 3):
        return ""
    a, b = _unwrap(n.args[1]), _unwrap(n.args[2])
    if a.kind != "num" or b.kind != "num" or {float(a.value), float(b.value)} != {0.0, 1.0}:
        return ""
    c = n.args[0].args[0] if n.args[0].kind == "paren" and n.args[0].args else n.args[0]
    op = c.value if c.kind == "binop" else ""
    inverted = float(a.value) == 0.0
    kind = "ne" if op == "<>" else "eq" if op in _CMP or c.kind == "func" else "other"
    if inverted:
        kind = {"eq": "ne", "ne": "eq"}.get(kind, kind)
    return kind + (":inv" if inverted else "")


def _flag_polarity(labels: Labels, sheet: int, flag: str) -> str:
    """For a 1/0 flag: the sheet's own legend decides ('1 means pass'); otherwise a passing condition (an equality
    or bound) gives 1 = OK, a '<>' condition 1 = error."""
    for v in labels.text[sheet].values():
        # the legend says what the value means, whichever way round the formula is written
        if ONE_OK.search(v):
            return "one-ok"
        if ONE_ERR.search(v):
            return "zero-ok-flag"
    one_ok = not flag.startswith("ne")
    if flag.endswith(":inv"):
        one_ok = not one_ok
    return "one-ok" if one_ok else "zero-ok-flag"


def _env(ev: E.Evaluator, fc: FM.FCell) -> E._Env:
    dr, dc = (fc.row - fc.origin[0], fc.col - fc.origin[1]) if fc.origin else (0, 0)
    return E._Env(ev, fc.sheet, fc.row, fc.col, dr, dc, array=False)


def _side_cells(m: FM.FormulaModel, fc: FM.FCell, node: F.Node, shared: E.Evaluator | None = None
                ) -> tuple[set, object]:
    """Every cell a compared side reads, directly or through formula cells, and its value. With a shared evaluator
    (dependencies recorded) the cells come from the recorded dependencies instead of a fresh full evaluation."""
    if shared is None or shared.deps is None:
        ev = E.Evaluator(m)
        ev.trace = set()
        env = _env(ev, fc)
        v = env.ev(node)
        if isinstance(v, E.Rng):
            val = env.values2d(v)
            v = val[0][0] if len(val) == 1 and len(val[0]) == 1 else val
        return ev.trace, v
    side = ("side", fc.sheet, fc.row, fc.col)
    shared.deps[side] = set()
    shared._stack.append(side)                     # noqa: SLF001 - reads of the side expression land here
    try:
        env = _env(shared, fc)
        v = env.ev(node)
        if isinstance(v, E.Rng):
            val = env.values2d(v)
            v = val[0][0] if len(val) == 1 and len(val[0]) == 1 else val
    finally:
        shared._stack.pop()                        # noqa: SLF001
        direct = shared.deps.pop(side)
    cells: set = set()
    done: set = set()
    todo = list(direct)
    while todo:
        d = todo.pop()
        if isinstance(d, E.Rng):
            maxr, maxc = shared.bounds[d.sheet]
            pos = m.pos_index[d.sheet]
            for r in range(d.r1, min(d.r2, maxr) + 1):
                for c in range(d.c1, min(d.c2, maxc) + 1):
                    k = (d.sheet, r, c)
                    if k not in cells:
                        cells.add(k)
                        if (r, c) in pos:
                            todo.append(k)
            continue
        if d in done:
            continue
        done.add(d)
        cells.add(d)
        if (d[1], d[2]) in m.pos_index[d[0]]:
            todo.extend(shared.deps.get(d, ()))
    return cells, v


def _direct_cells(m: FM.FormulaModel, fc: FM.FCell, node: F.Node) -> list[tuple[int, int, int]]:
    """Single cells written literally in the expression, in order (the most natural places to inject a fault)."""
    out = []
    env = _env(E.Evaluator(m), fc)
    for x, _, _ in F.walk(node):
        if x.kind == "ref" and x.ref is not None and x.ref.area is not None and x.ref.book is None:
            try:
                rg = env.ref(x.ref)
            except E.Unsupported:
                continue
            if isinstance(rg, E.Rng) and rg.single:
                out.append((rg.sheet, rg.r1, rg.c1))
    return out


def _follow_copies(m: FM.FormulaModel, key: tuple[int, int, int], limit: int = 20) -> tuple[int, int, int]:
    """Follow formulas that are a bare reference to another cell (=Sheet!B9) to the original cell."""
    for _ in range(limit):
        nid = m.pos_index[key[0]].get((key[1], key[2]))
        if nid is None:
            return key
        fc = m.cells[nid]
        try:
            node = _unwrap(E._ast(fc.text or ""))
        except F.FormulaSyntaxError:
            return key
        if node.kind != "ref" or node.ref is None or node.ref.area is None or not node.ref.area.single:
            return key
        env = _env(E.Evaluator(m), fc)
        try:
            rg = env.ref(node.ref)
        except E.Unsupported:
            return key
        if not isinstance(rg, E.Rng):
            return key
        key = (rg.sheet, rg.r1, rg.c1)
    return key


def _label(m: FM.FormulaModel, key: tuple[int, int, int]) -> str:
    return f"{m.sheets[key[0]].name}!{F.n_to_col(key[2])}{key[1]}"


def _perturb(v, direction: int = 1):
    if isinstance(v, bool) or not E.is_num(v):
        return None
    return v + direction * max(1.0, abs(v) * 0.5)


# ---------------------------------------------------------------------------------------- algebraic identity
# A difference check whose two sides are the same linear combination of the same cells, once every formula they
# read is written out, is zero for every input value: it cannot fail, whatever fault is injected. Proving that by
# substitution needs no evaluation, so it also settles checks on registers too large to fault-test in time.
LINEAR_MAX_NODES = 60000     # cells written out per check (shared cells written out once per audit)
LARGE_INPUTS = 1000         # inputs read by a check above which algebra is tried before fault injection
LINEAR_MAX_RANGE = 20000     # a SUM over at most this many cells is written out cell by cell
LINEAR_SECONDS = 3.0         # time for writing out one check


class _NotLinear(Exception):
    pass


class _Timeout(Exception):
    pass


class _Linear:
    def __init__(self, m: FM.FormulaModel):
        self.m = m
        self.ev = E.Evaluator(m)
        self.memo: dict[tuple[int, int, int], dict | None] = {}
        self.busy: set = set()
        self.budget = LINEAR_MAX_NODES
        self.until = float("inf")
        self.used = 0

    def start(self) -> None:
        """A new check: a fresh node budget and time limit; what earlier checks wrote out stays memoised."""
        self.budget, self.used = LINEAR_MAX_NODES, 0
        self.until = time.monotonic() + LINEAR_SECONDS

    def cell(self, key: tuple[int, int, int]) -> dict:
        """The cell as {atom: coefficient} (None = constant term). An input, or a formula that is not linear, is
        an atom of its own."""
        if key in self.memo:
            got = self.memo[key]
            if got is not None:
                self.used += 1
            return dict(got) if got is not None else {key: 1.0}
        nid = self.m.pos_index[key[0]].get((key[1], key[2]))
        out = None
        if nid is not None and key not in self.busy:
            if self.budget <= 0:
                raise _Timeout          # not memoised as an atom: a later check may have the budget to write it out
            self.budget -= 1
            self.used += 1
            if not self.budget & 255 and time.monotonic() > self.until:
                raise _Timeout
            fc = self.m.cells[nid]
            p = self.m.parsed.get(fc.text or "")
            if fc.kind in ("normal", "shared") and p is not None and p.ok and not (set(p.funcs) & E.VOLATILE):
                self.busy.add(key)
                try:
                    out = self.node(_env(self.ev, fc), E._ast(fc.text))      # noqa: SLF001
                except (_NotLinear, E.Unsupported, RecursionError):
                    out = None
                finally:
                    self.busy.discard(key)
        self.memo[key] = out
        return dict(out) if out is not None else {key: 1.0}

    def node(self, env, n: F.Node) -> dict:
        k = n.kind
        if k == "paren" and n.args:
            return self.node(env, n.args[0])
        if k == "num":
            return {None: float(n.value)}
        if k == "unop" and n.args and n.value in ("-", "+"):
            d = self.node(env, n.args[0])
            return d if n.value == "+" else {a: -c for a, c in d.items()}
        if k == "binop" and len(n.args) == 2 and n.value in ("+", "-", "*", "/"):
            a, b = self.node(env, n.args[0]), self.node(env, n.args[1])
            if n.value in ("+", "-"):
                sign = 1.0 if n.value == "+" else -1.0
                out = dict(a)
                for x, c in b.items():
                    out[x] = out.get(x, 0.0) + sign * c
                return out
            ca, cb = set(a) <= {None}, set(b) <= {None}
            if n.value == "*" and (ca or cb):
                f, d = (a.get(None, 0.0), b) if ca else (b.get(None, 0.0), a)
                return {x: f * c for x, c in d.items()}
            if n.value == "/" and cb and b.get(None, 0.0) != 0:
                return {x: c / b[None] for x, c in a.items()}
            raise _NotLinear
        if k == "ref" and n.ref is not None and n.ref.area is not None and n.ref.book is None:
            rg = env.ref(n.ref)
            if isinstance(rg, E.Rng) and rg.single:
                return self.cell((rg.sheet, rg.r1, rg.c1))
            raise _NotLinear
        if k == "name":
            v = env.name(n.value)
            if isinstance(v, E.Rng) and v.single:
                return self.cell((v.sheet, v.r1, v.c1))
            if E.is_num(v) and not isinstance(v, bool):
                return {None: float(v)}
            raise _NotLinear
        if k == "func" and F.func_name(n.value) == "SUM":
            out: dict = {}
            for arg in n.args:
                rg = None
                if arg.kind == "ref" and arg.ref is not None and arg.ref.area is not None and arg.ref.book is None:
                    rg = env.ref(arg.ref)
                elif arg.kind == "name":
                    rg = env.name(arg.value)
                if rg is not None:
                    if isinstance(rg, E.Rng) and not rg.single:
                        if (rg.r2 - rg.r1 + 1) * (rg.c2 - rg.c1 + 1) > LINEAR_MAX_RANGE:
                            raise _NotLinear
                        for r in range(rg.r1, rg.r2 + 1):
                            for c in range(rg.c1, rg.c2 + 1):
                                if self.m.pos_index[rg.sheet].get((r, c)) is None and \
                                        (r, c) not in self.m.sheets[rg.sheet].constants:
                                    continue          # a blank cell adds nothing
                                for x, v in self.cell((rg.sheet, r, c)).items():
                                    out[x] = out.get(x, 0.0) + v
                        continue
                d = self.node(env, arg)
                for x, v in d.items():
                    out[x] = out.get(x, 0.0) + v
            return out
        raise _NotLinear


def _linear(m: FM.FormulaModel, shared: E.Evaluator | None) -> _Linear:
    """One writer-out per audit (kept on the shared evaluator): cells shared by many checks are written out once."""
    lin = getattr(shared, "_eae_linear", None) if shared is not None else None
    if lin is None or lin.m is not m:
        lin = _Linear(m)
        if shared is not None:
            shared._eae_linear = lin          # noqa: SLF001
    lin.start()
    return lin


def _identity(m: FM.FormulaModel, fc: FM.FCell, pairs, shared: E.Evaluator | None = None) -> int | None:
    """The number of cells written out when every compared pair is the same linear combination on both sides
    (so the difference is zero for any input), else None."""
    lin = _linear(m, shared)
    env = _env(lin.ev, fc)
    try:
        for left, right, _how in pairs:
            a, b = lin.node(env, _unwrap(left)), lin.node(env, _unwrap(right))
            # the two sides may differ only by a constant (a tolerance, or 0 against a difference that is
            # identically 0): then the comparison, and so the check, gives the same answer for every input
            keys = (set(a) | set(b)) - {None}
            if not keys:
                return None                    # two typed constants: nothing of the model is compared
            scale = max([abs(v) for v in list(a.values()) + list(b.values())] + [1.0])
            if any(abs(a.get(x, 0.0) - b.get(x, 0.0)) > 1e-9 * scale for x in keys):
                return None
    except (_NotLinear, _Timeout, E.Unsupported, RecursionError):
        return None
    return max(lin.used, 1)


def _reads(m: FM.FormulaModel, fc: FM.FCell, env) -> list[tuple[int, int, int]] | None:
    """Every cell the check's own formula reads (ranges written out), or None if one cannot be resolved."""
    out: list[tuple[int, int, int]] = []
    stack = [E._ast(fc.text)]                  # noqa: SLF001
    while stack:
        n = stack.pop()
        rg = None
        if n.kind == "ref":
            if n.ref is None or n.ref.area is None or n.ref.book is not None:
                return None
            rg = env.ref(n.ref)
        elif n.kind == "name":
            rg = env.name(n.value)
            if E.is_num(rg) or isinstance(rg, str):
                continue
        elif n.kind in ("struct", "dde"):
            return None
        if rg is not None:
            if not isinstance(rg, E.Rng) or (rg.r2 - rg.r1 + 1) * (rg.c2 - rg.c1 + 1) > LINEAR_MAX_RANGE:
                return None
            out += [(rg.sheet, r, c) for r in range(rg.r1, rg.r2 + 1) for c in range(rg.c1, rg.c2 + 1)
                    if (r, c) in m.pos_index[rg.sheet] or (r, c) in m.sheets[rg.sheet].constants]
            continue
        stack.extend(n.args)
    return out


def _constant(m: FM.FormulaModel, fc: FM.FCell, shared: E.Evaluator | None = None) -> tuple[int, int] | None:
    """(cells read, cells written out) when every number the check's formula reads is the same for every input
    value (each one, written out, is a constant: a difference of two copies of one sum), else None. The check's
    own logic then sees the same numbers whatever the inputs, so it cannot change. A typed status or text the
    formula reads is not a number and stops the proof."""
    lin = _linear(m, shared)
    env = _env(lin.ev, fc)
    try:
        cells = _reads(m, fc, env)
        if not cells:
            return None
        for key in cells:
            if lin.m.pos_index[key[0]].get(key[1:]) is None:
                return None                    # a typed value: an input the check reads directly
            d = lin.cell(key)
            if set(d) - {None}:
                return None
    except (_NotLinear, _Timeout, E.Unsupported, RecursionError):
        return None
    return len(cells), max(lin.used, 1)


def prove(m: FM.FormulaModel, chk: Check, shared: E.Evaluator) -> CheckResult | None:
    """The cheap first pass: a check that currently passes and whose sides are the same sum of the same cells is
    settled by algebra, before any check spends time on fault injection."""
    try:
        base = shared.eval_cell(chk.nid)
    except E.Unsupported:
        return None
    if baseline_state(chk, base) in ("failing", "outcome", "not-applicable"):
        return None
    n = _identity(m, m.cells[chk.nid], chk.pairs, shared) if chk.pairs else None
    if n is not None:
        return CheckResult(chk, "equivalent", base, detail=(
            f"algebraically identical: writing out the {n} formula cell(s) the sides read, both are the same sum of "
            "the same cells (up to a constant), so the check gives the same result for every input value"))
    k = _constant(m, m.cells[chk.nid], shared)
    if k is None:
        return None
    return CheckResult(chk, "equivalent", base, detail=(
        f"algebraically identical: each of the {k[0]} number(s) it reads is a difference that is zero (or the same "
        f"constant) for every input value, writing out {k[1]} formula cell(s), so the check gives the same result "
        "whatever the inputs"))


def analyse(m: FM.FormulaModel, chk: Check, deadline: float, shared: E.Evaluator | None = None) -> CheckResult:
    """shared: one evaluator for all checks of a workbook, created with deps = {} (checks often read the same
    precedents, such as a large register's totals, so each is evaluated once)."""
    fc = m.cells[chk.nid]
    if shared is not None and shared.deps is not None:
        base_ev = shared
    else:
        base_ev = E.Evaluator(m)
        base_ev.deps = {}
    try:
        base = base_ev.eval_cell(chk.nid)
    except E.Unsupported as exc:
        return CheckResult(chk, "untestable", detail=f"the check itself cannot be evaluated: {exc}")
    res = CheckResult(chk, "effective", base)
    try:
        side_sets = []
        for left, right, how in chk.pairs:
            lc, lv = _side_cells(m, fc, left, base_ev)
            rc, rv = _side_cells(m, fc, right, base_ev)
            side_sets.append((left, right, how, lc, rc, lv, rv))
    except E.Unsupported as exc:
        return CheckResult(chk, "untestable", base, detail=f"a compared side cannot be evaluated: {exc}")
    # tolerance relative to the compared magnitudes
    if chk.tolerance is not None:
        try:
            t = _env(base_ev, fc).scalar(_env(base_ev, fc).ev(chk.tolerance))
            mags = [abs(x) for s in side_sets for x in (s[5], s[6]) if E.is_num(x) and not isinstance(x, bool)]
            if E.is_num(t) and mags and max(mags) > 0:
                res.tolerance_ratio = abs(t) / max(mags)
        except E.Unsupported:
            pass
    state = baseline_state(chk, base)
    if state in ("failing", "outcome"):
        res.detail = ("currently reports an error, so it can fail (see F-CHK-001)" if state == "failing" else
                      f"currently reports '{base}', so it can change (see F-CHK-001)")
        return res
    if state == "not-applicable":
        res.verdict = "inactive"
        res.detail = f"returns its own '{base}' outcome here (the model declares the check not applicable)"
        return res
    # Faults go into inputs only (constants and blank cells read by a side), never into formula results: the
    # question is whether any error in the model's inputs can reach the check. Inputs read by only one side are
    # tried first; then inputs read by both, which is how a check whose two sides compute the same thing is shown
    # to be tautological (every fault moves both sides equally).
    copy_pairs = []
    one_sided: list[tuple[str, list]] = []
    shared: set = set()
    leaves_equal = True
    for left, right, how, lc, rc, lv, rv in side_sets:
        dl, dr_ = _direct_cells(m, fc, left), _direct_cells(m, fc, right)
        if len(dl) == 1 and len(dr_) == 1 and _unwrap(left).kind == "ref" and _unwrap(right).kind == "ref":
            if dl[0] == dr_[0]:
                res.verdict = "equivalent"
                res.detail = f"compares {_label(m, dl[0])} with itself"
                return res
            if _follow_copies(m, dl[0]) == _follow_copies(m, dr_[0]):
                copy_pairs.append((dl[0], dr_[0]))
                continue
        ll, rl = _leaves(m, lc), _leaves(m, rc)
        leaves_equal = leaves_equal and ll == rl
        one_sided += [("left", sorted(ll - rl)), ("right", sorted(rl - ll))]
        shared |= ll & rl
    if copy_pairs and len(copy_pairs) == len(side_sets):
        a, b = copy_pairs[0]
        res.verdict = "copy"
        res.detail = (f"compares {_label(m, a)} with {_label(m, b)}, and both are copies of "
                      f"{_label(m, _follow_copies(m, a))}: the check can only fail if a copy formula is overwritten")
        return res
    one_sided.append(("both", sorted(shared)))

    def proved() -> bool:
        n = _identity(m, fc, chk.pairs, base_ev) if chk.pairs else None
        if n is not None:
            res.verdict, res.faults = "equivalent", []
            res.detail = (f"algebraically identical: writing out the {n} formula cell(s) the sides read, both are "
                          "the same sum of the same cells (up to a constant), so the check gives the same result for "
                          "every input value")
        return n is not None
    # on large registers each fault recalculates them: settle a check whose sides are the same sum by algebra first
    if sum(len(k) for _side, k in one_sided) > LARGE_INPUTS and proved():
        return res
    reach = _Reach.of(base_ev) if INCREMENTAL else None
    # a difference check sits at 0 while its sides are large: a change below floating-point noise on the sides
    # (1e-12 on 13,500) is no change at all
    scale = max([abs(x) for st in side_sets for x in (st[5], st[6]) if E.is_num(x) and not isinstance(x, bool)]
                + [0.0])
    timed_out = False

    # the formula cells the check reads, directly or not: a fault that changes none of them never reached it
    cone = {k for st in side_sets for k in (st[3] | st[4])
            if m.pos_index[k[0]].get((k[1], k[2])) is not None and k != (fc.sheet, fc.row, fc.col)}

    own = (fc.sheet, fc.row, fc.col)

    def reached_by(key, ev) -> bool:
        """The fault changed a formula the check reads, or is read directly (not inside a range) by one of them or
        by the check: a direct input that cancels out is exactly what a check that cannot fail looks like."""
        if reach is None:
            return True
        if set(reach.rev.get(key, ())) & (cone | {own}):
            return True
        try:
            near = cone & reach.dirty(key, deadline)
            return any(_moved(base_ev.cell(*k), ev.cell(*k), 0.0) for k in near)
        except E.Unsupported:
            return True                       # cannot tell: count it, as before
    seen_vals: set = set()
    for side, ordered in one_sided:
        tried = attempts = 0
        for key in _spread(ordered, 4 * FAULTS_PER_SIDE):
            if tried >= FAULTS_PER_SIDE or attempts >= 4 * FAULTS_PER_SIDE:
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
            if key == (fc.sheet, fc.row, fc.col):
                continue
            const = m.sheets[key[0]].constants.get((key[1], key[2]))
            try:
                orig = E.Evaluator(m).cell(*key) if const is not None or (key[1], key[2]) in \
                    m.pos_index[key[0]] else E.BLANK
            except E.Unsupported:
                continue
            # one fault per value of a column: in a register, the next 2023 in the year column tells nothing the
            # first did not; moving on finds the 2024 and 2025 rows a criteria count reads
            sig = (key[0], key[2], orig if not isinstance(orig, float) else round(orig, 12))
            if sig in seen_vals:
                continue
            seen_vals.add(sig)
            # Raise the input first, then lower it: a one-sided test (a minimum balance, a covenant floor) only
            # reacts to a fault in one direction.
            injected = False
            for direction in (1, -1):
                new = _perturb(orig if orig is not E.BLANK else 0.0, direction)
                if new is None:
                    break
                try:
                    ev = reach.evaluator(key, deadline, new) if reach is not None else E.Evaluator(m)
                    ev.deadline = deadline
                    ev.overrides[key] = new
                    v = ev.eval_cell(chk.nid)
                except E.Unsupported:
                    if time.monotonic() > deadline:
                        timed_out = True
                        break
                    continue
                injected = True
                detected = _moved(base, v, scale)
                reached = detected or reached_by(key, ev)
                fault = Fault(_label(m, key), side, orig, new, v, detected, reached)
                res.faults.append(fault)
                if fault.detected or not reached:
                    break                     # lowering an input that raising did not reach will not reach either
            attempts += injected
            # a fault that moved neither compared amount (a register row the check's criteria skip) says nothing
            # about the check: it does not count toward the faults tried on this side
            tried += injected and res.faults[-1].reached
    if not any(f.detected for f in res.faults) and (timed_out or not res.faults or
                                                    not any(f.reached for f in res.faults)) and proved():
        return res
    if timed_out and not any(f.detected for f in res.faults):
        # stopped before every planned fault ran: not shown ineffective, not shown effective
        res.verdict = "untestable"
        res.detail = (f"its time share ran out after {len(res.faults)} injected fault(s), none detected yet (the "
                      "check reads large ranges; each fault recalculates them)")
    elif not res.faults:
        res.verdict = "untestable"
        res.detail = "no numeric input read by the check could be perturbed"
    elif not any(f.detected or f.reached for f in res.faults):
        res.verdict = "untestable"
        res.detail = (f"none of {len(res.faults)} injected fault(s) changed any formula the check reads (they went "
                      "to cells its criteria or lookups skip), so the faults say nothing about the check")
    elif not any(f.detected for f in res.faults):
        if leaves_equal and not copy_pairs:
            res.verdict = "equivalent"
            res.detail = (f"both sides read exactly the same {len(shared)} input cell(s) and none of "
                          f"{len(res.faults)} injected fault(s) changed the check's result: the two sides compute "
                          "the same quantity")
        else:
            res.verdict = "ineffective"
            res.detail = f"none of {len(res.faults)} injected fault(s) changed the check's result"
    return res


# Re-evaluate, for each injected fault, only the formula cells that read the faulted input (directly, through a
# range, or through other such cells); every other value is taken from the baseline evaluation. Same results as a
# fresh evaluation (tests compare the two), at a fraction of the cost on models whose checks sit on large registers.
INCREMENTAL = True
PATCH_MIN_ROWS = 1000        # cached ranges at least this long are patched rather than re-read after a fault
PATCH_MAX_CELLS = 64         # ... when the fault reaches at most this many of their cells


class _Reach:
    def __init__(self, base: E.Evaluator):
        self.base = base
        self.rev: dict[tuple[int, int, int], set] = {}
        # ranges read, bucketed by (sheet, column) so a cell is tested only against ranges over its column
        self.cols: dict[tuple[int, int], list[tuple[int, int, tuple]]] = {}
        self.indexed: set = set()
        self.update()

    @classmethod
    def of(cls, base: E.Evaluator) -> "_Reach":
        """One index per evaluator, extended with the formulas evaluated since (a shared evaluator grows)."""
        r = getattr(base, "_reach", None)
        if r is None:
            r = base._reach = cls(base)                # noqa: SLF001
        else:
            r.update()
        return r

    def update(self) -> None:
        base = self.base
        for x, ds in base.deps.items():
            if x in self.indexed:
                continue
            self.indexed.add(x)
            for d in ds:
                if isinstance(d, E.Rng):
                    for c in range(d.c1, min(d.c2, base.bounds[d.sheet][1]) + 1):
                        self.cols.setdefault((d.sheet, c), []).append((d.r1, d.r2, x))
                else:
                    self.rev.setdefault(d, set()).add(x)

    @staticmethod
    def _inside(rg: E.Rng, k: tuple[int, int, int]) -> bool:
        return rg.sheet == k[0] and rg.r1 <= k[1] <= rg.r2 and rg.c1 <= k[2] <= rg.c2

    def dirty(self, key: tuple[int, int, int], deadline: float) -> set:
        out: set = set()
        todo = [key]
        n = 0
        while todo:
            y = todo.pop()
            n += 1
            if n % 4096 == 0 and time.monotonic() > deadline:
                raise E.Unsupported("time share ran out while tracing what the fault reaches")
            ups = set(self.rev.get(y, ()))
            ups.update(x for r1, r2, x in self.cols.get((y[0], y[2]), ()) if r1 <= y[1] <= r2)
            for x in ups - out:
                out.add(x)
                todo.append(x)
        return out

    def evaluator(self, key: tuple[int, int, int], deadline: float = float("inf"), value=None) -> E.Evaluator:
        """An evaluator that recomputes only what the fault at key reaches. With value, the fault is set and every
        large cached range that holds a few reached cells (one register row) is copied with just those cells
        recomputed, instead of re-reading the whole register for every fault."""
        dirty = self.dirty(key, deadline)
        by_sheet: dict[int, list] = {}
        for h in dirty | {key}:
            by_sheet.setdefault(h[0], []).append(h)
        ev = E.Evaluator(self.base.m)
        ev.memo = _Overlay(self.base.memo, dirty)
        patch = []
        for ck, rows in self.base.rv_cache.items():
            hs = [h for h in by_sheet.get(ck[0].sheet, ()) if self._inside(ck[0], h)]
            if not hs:
                ev.rv_cache[ck] = rows
            elif value is not None and len(hs) <= PATCH_MAX_CELLS and len(rows) >= PATCH_MIN_ROWS:
                patch.append((ck, rows, hs))
        if value is not None:
            ev.overrides[key] = value
            for ck, rows, hs in sorted(patch, key=lambda x: -len(x[1])):
                rg, out = ck[0], list(rows)
                for h in hs:
                    i, j = h[1] - rg.r1, h[2] - rg.c1
                    if i < len(out) and j < len(out[i]):
                        if out[i] is rows[i]:
                            out[i] = list(rows[i])
                        out[i][j] = ev.cell(h[0], h[1], h[2], False)
                ev.rv_cache[ck] = out
        return ev


class _Overlay(dict):
    """A memo that reads through to the baseline's values except for the cells a fault makes dirty."""

    def __init__(self, base: dict, dirty: set):
        super().__init__()
        self.base, self.dirty = base, dirty

    def __contains__(self, k) -> bool:
        return dict.__contains__(self, k) or (k not in self.dirty and k in self.base)

    def __getitem__(self, k):
        if dict.__contains__(self, k):
            return dict.__getitem__(self, k)
        if k in self.dirty:
            raise KeyError(k)
        return self.base[k]

    def get(self, k, default=None):
        return self[k] if k in self else default


def _spread(keys: list, n: int) -> list:
    """The keys reordered so the first n are spread evenly across them (a register sorted by year would otherwise
    receive every fault in its first year), then the rest in order."""
    if len(keys) <= n:
        return keys
    picks = sorted({round(i * (len(keys) - 1) / (n - 1)) for i in range(n)})
    chosen = set(picks)
    return [keys[i] for i in picks] + [k for i, k in enumerate(keys) if i not in chosen]


def _moved(base, v, scale: float) -> bool:
    """Whether a fault changed the check's result; numeric changes within rounding noise of the compared amounts
    do not count."""
    if isinstance(base, str) and isinstance(v, str):
        return base != v
    if E.is_num(base) and E.is_num(v) and not isinstance(base, bool) and not isinstance(v, bool):
        return abs(v - base) > 1e-9 * max(scale, abs(base), abs(v), 1.0)
    return not E.same(base, v)


def _leaves(m: FM.FormulaModel, cells: set) -> set:
    """The inputs among the cells a side read: constants and blanks (not formula cells)."""
    return {k for k in cells if m.pos_index[k[0]].get((k[1], k[2])) is None}


def baseline_state(chk: Check, value) -> str:
    """'ok', 'failing' or 'unknown' for a check's (stored) result."""
    if isinstance(value, E.XLErr):
        return "failing"
    declared = {o.strip().upper() for o in chk.outcomes}
    if isinstance(value, str) and value.strip().upper() in NA_WORDS and value.strip().upper() in declared:
        return "not-applicable"
    if isinstance(value, str) and value.strip().upper() in OUTCOME_WORDS and value.strip().upper() in declared:
        return "outcome"
    if chk.polarity == "text" or isinstance(value, str):
        t = str(value).strip().upper() if isinstance(value, str) else None
        if t in OK_WORDS:
            return "ok"
        if t in ERR_WORDS:
            return "failing"
        # IF(diff < tol, "OK", diff): every OK outcome is a literal text, so a result that is none of the literal
        # texts came from a computed branch, which is not the OK branch.
        if chk.computed_outcome and declared & OK_WORDS and \
                (t is None or t not in declared) and not isinstance(value, bool):
            return "failing"
        return "unknown"
    if isinstance(value, bool):
        if chk.polarity == "true-ok":
            return "ok" if value else "failing"
        if chk.polarity == "true-error":
            return "failing" if value else "ok"
        return "unknown"
    if E.is_num(value) and chk.polarity == "zero-ok":
        return "ok" if abs(value) < 1e-6 else "failing"
    if E.is_num(value) and chk.polarity in ("one-ok", "zero-ok-flag"):
        good = 1.0 if chk.polarity == "one-ok" else 0.0
        return "ok" if float(value) == good else "failing"
    return "unknown"


def manual_statuses(m: FM.FormulaModel, labels: Labels, checks: list[Check]) -> list[tuple[int, int, int, str, bool]]:
    """Typed OK-type statuses in check rows/columns. Returns (sheet, row, col, text, beside_check_formulas)."""
    check_pos = {(m.cells[c.nid].sheet, m.cells[c.nid].row, m.cells[c.nid].col) for c in checks}
    rows = {(s, r) for s, r, _ in check_pos}
    out = []
    for s, d in enumerate(labels.text):
        for (r, c), v in d.items():
            if v.strip().upper() not in OK_WORDS:
                continue
            # beside check formulas: same row (period columns) or the same column within three rows
            beside = (s, r) in rows or any((s, r + k, c) in check_pos for k in (-3, -2, -1, 1, 2, 3))
            row_label = labels.row_label(s, r, c)
            header = labels.col_header(s, r, c)
            if beside or (CHECK_WORDS.search(row_label) and row_label != v) or \
                    (CHECK_WORDS.search(header) and header != v):
                if not beside and labels.first_label(s, r) == v:
                    continue        # the text is itself the row's label
                out.append((s, r, c, v, beside))
    return out
