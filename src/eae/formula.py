"""Excel formula tokenizer and parser for formulas as stored in SpreadsheetML (ECMA-376 Part 1, 18.17).

Stored formulas use the invariant (en-US) grammar: no leading '=', ',' as the argument separator, ';' as the array
row separator, A1 references and function names in English, with newer functions prefixed (_xlfn., _xlws., _xlpm.).

The parser never evaluates anything. It produces an AST from which later stages read references, function calls,
literals and errors. A formula it cannot parse raises ``FormulaSyntaxError`` with the character offset, and the caller
must treat that formula as *not analysed* (never as clean).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_ROW = 1_048_576
MAX_COL = 16_384
ERRORS = ("#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#GETTING_DATA", "#SPILL!", "#CALC!",
          "#FIELD!", "#BLOCKED!", "#CONNECT!", "#BUSY!", "#UNKNOWN!", "#EXTERNAL!", "#PYTHON!")


class FormulaSyntaxError(ValueError):
    def __init__(self, message: str, offset: int):
        super().__init__(f"{message} at offset {offset}")
        self.offset = offset


def col_to_n(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n


def n_to_col(n: int) -> str:
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


# ------------------------------------------------------------------------------------------------------- tokens
@dataclass
class Tok:
    kind: str      # num str bool err ref name func op lparen rparen comma semi lbrace rbrace ws struct spill
    text: str
    pos: int
    # parsed reference details (kind == "ref")
    ref: "RefSpec | None" = None


@dataclass(frozen=True)
class Area:
    """A rectangular area. None for row bounds means a whole-column reference; None columns a whole-row reference."""
    r1: int | None
    c1: int | None
    r2: int | None
    c2: int | None
    r1_abs: bool = False
    c1_abs: bool = False
    r2_abs: bool = False
    c2_abs: bool = False

    @property
    def single(self) -> bool:
        return self.r1 == self.r2 and self.c1 == self.c2 and self.r1 is not None and self.c1 is not None

    def bounds(self) -> tuple[int, int, int, int]:
        return (self.r1 or 1, self.c1 or 1, self.r2 or MAX_ROW, self.c2 or MAX_COL)

    def a1(self) -> str:
        def cell(r, c, ra, ca):
            return f"{'$' if ca else ''}{n_to_col(c)}{'$' if ra else ''}{r}"
        if self.r1 is None:
            return f"{'$' if self.c1_abs else ''}{n_to_col(self.c1)}:{'$' if self.c2_abs else ''}{n_to_col(self.c2)}"
        if self.c1 is None:
            return f"{'$' if self.r1_abs else ''}{self.r1}:{'$' if self.r2_abs else ''}{self.r2}"
        a = cell(self.r1, self.c1, self.r1_abs, self.c1_abs)
        return a if self.single else a + ":" + cell(self.r2, self.c2, self.r2_abs, self.c2_abs)


@dataclass(frozen=True)
class RefSpec:
    """A reference as written: optional external book index, sheet (or 3-D sheet span) and area."""
    sheet: str | None            # None = the formula's own sheet
    sheet2: str | None           # set for 3-D references Sheet1:Sheet3!A1
    book: str | None             # external workbook index as written inside [...] (e.g. "1"), else None
    area: Area | None            # None for a reference to an external defined name ([1]!Name) or #REF!
    name: str | None = None      # external/sheet-qualified defined name
    ref_error: bool = False      # Sheet1!#REF!


# A1 cell, column range, row range. Bounds are checked after matching.
_CELL = r"(\$?)([A-Za-z]{1,3})(\$?)([0-9]{1,7})"
_CELL_RE = re.compile(_CELL + r"(?![A-Za-z0-9_.(\[])")
_CELL_RANGE_RE = re.compile(_CELL + ":" + _CELL + r"(?![A-Za-z0-9_.(\[])")
_COL_RANGE_RE = re.compile(r"(\$?)([A-Za-z]{1,3}):(\$?)([A-Za-z]{1,3})(?![A-Za-z0-9_.(\[!])")
_ROW_RANGE_RE = re.compile(r"(\$?)([0-9]{1,7}):(\$?)([0-9]{1,7})(?![0-9A-Za-z_.(])")
_NUM_RE = re.compile(r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_NAME_RE = re.compile(r"[A-Za-z_\\ -￿][A-Za-z0-9_.\\? -￿]*")
_SHEET_UNQUOTED_RE = re.compile(r"[A-Za-z0-9_. -￿]+(?::[A-Za-z0-9_. -￿]+)?!")
_DDE_RE = re.compile(r"([A-Za-z0-9_.]+)\|('(?:[^']|'')*'|[A-Za-z0-9_.]+)!")
_BOOK_RE = re.compile(r"\[([^\]\[]+)\]")


def _area_from_cells(m: re.Match, off: int = 0) -> Area:
    g = m.groups()
    if len(g) == 4:
        r, c = int(g[3]), col_to_n(g[1])
        return Area(r, c, r, c, bool(g[2]), bool(g[0]), bool(g[2]), bool(g[0]))
    r1, c1, r2, c2 = int(g[3]), col_to_n(g[1]), int(g[7]), col_to_n(g[5])
    a1, a2 = (r1, c1, bool(g[2]), bool(g[0])), (r2, c2, bool(g[6]), bool(g[4]))
    return Area(min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2),
                a1[2] if r1 <= r2 else a2[2], a1[3] if c1 <= c2 else a2[3],
                a2[2] if r1 <= r2 else a1[2], a2[3] if c1 <= c2 else a1[3])


def _valid(area: Area) -> bool:
    for r in (area.r1, area.r2):
        if r is not None and not 1 <= r <= MAX_ROW:
            return False
    for c in (area.c1, area.c2):
        if c is not None and not 1 <= c <= MAX_COL:
            return False
    return True


def _match_area(s: str, i: int) -> tuple[Area, int] | None:
    for rx in (_CELL_RANGE_RE, _CELL_RE):
        m = rx.match(s, i)
        if m:
            a = _area_from_cells(m)
            if _valid(a):
                return a, m.end()
    m = _COL_RANGE_RE.match(s, i)
    if m:
        c1, c2 = col_to_n(m.group(2)), col_to_n(m.group(4))
        a = Area(None, min(c1, c2), None, max(c1, c2), False, bool(m.group(1)), False, bool(m.group(3)))
        if _valid(a):
            return a, m.end()
    m = _ROW_RANGE_RE.match(s, i)
    if m:
        r1, r2 = int(m.group(2)), int(m.group(4))
        a = Area(min(r1, r2), None, max(r1, r2), None, bool(m.group(1)), False, bool(m.group(3)), False)
        if _valid(a):
            return a, m.end()
    return None


def _read_quoted(s: str, i: int, q: str) -> int:
    """Return the index just past the closing quote of a quoted run starting at s[i] == q (doubled quote escapes)."""
    j = i + 1
    while j < len(s):
        if s[j] == q:
            if j + 1 < len(s) and s[j + 1] == q:
                j += 2
                continue
            return j + 1
        j += 1
    raise FormulaSyntaxError(f"unterminated {q}-quoted text", i)


def _read_brackets(s: str, i: int) -> int:
    """Index past the bracket group starting at s[i] == '[' (nested brackets; "'" escapes the next character)."""
    depth, j = 0, i
    while j < len(s):
        ch = s[j]
        if ch == "'":
            j += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise FormulaSyntaxError("unterminated '['", i)


def _sheet_prefix(s: str, i: int) -> tuple[str | None, str | None, str | None, int] | None:
    """Parse an optional [book]sheet(:sheet2)! prefix at i. Returns (book, sheet, sheet2, index after '!')."""
    j, book = i, None
    if j < len(s) and s[j] == "'":
        end = _read_quoted(s, j, "'")
        if end >= len(s) or s[end] != "!":
            return None
        inner = s[j + 1:end - 1].replace("''", "'")
        m = _BOOK_RE.match(inner)
        if m:
            book, inner = m.group(1), inner[m.end():]
        sh, _, sh2 = inner.partition(":")
        return book, (sh or None), (sh2 or None), end + 1
    m = _BOOK_RE.match(s, j)
    if m and (m.group(1).isdigit() or "." in m.group(1)):   # [1] as Excel stores it, or [Book.xlsx]
        book, j = m.group(1), m.end()
        if j < len(s) and s[j] == "!":     # [1]!Name : external workbook-level name
            return book, None, None, j + 1
        if j < len(s) and s[j] == "'":
            r = _sheet_prefix(s, j)
            if r is None:
                return None
            return book, r[1], r[2], r[3]
    m = _SHEET_UNQUOTED_RE.match(s, j)
    if not m:
        return None
    body = m.group(0)[:-1]
    sh, _, sh2 = body.partition(":")
    return book, sh, (sh2 or None), m.end()


_OP2 = ("<>", "<=", ">=")
_OP1 = "+-*/^&=<>%:@"


def tokenize(s: str) -> list[Tok]:
    toks: list[Tok] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in " \t\r\n":
            j = i
            while j < n and s[j] in " \t\r\n":
                j += 1
            toks.append(Tok("ws", s[i:j], i))
            i = j
            continue
        if ch == '"':
            j = _read_quoted(s, i, '"')
            toks.append(Tok("str", s[i:j], i))
            i = j
            continue
        if ch == "#":
            if toks and toks[-1].kind == "ref":     # spilled-range operator A1#
                toks.append(Tok("spill", "#", i))
                i += 1
                continue
            for e in ERRORS:
                if s.startswith(e, i) or s[i:i + len(e)].upper() == e:
                    toks.append(Tok("err", e, i))
                    i += len(e)
                    break
            else:
                raise FormulaSyntaxError("unknown error literal", i)
            continue
        if ch == "{":
            toks.append(Tok("lbrace", ch, i)); i += 1; continue  # noqa: E702
        if ch == "}":
            toks.append(Tok("rbrace", ch, i)); i += 1; continue  # noqa: E702
        if ch == "(":
            toks.append(Tok("lparen", ch, i)); i += 1; continue  # noqa: E702
        if ch == ")":
            toks.append(Tok("rparen", ch, i)); i += 1; continue  # noqa: E702
        if ch == ",":
            toks.append(Tok("comma", ch, i)); i += 1; continue  # noqa: E702
        if ch == ";":
            toks.append(Tok("semi", ch, i)); i += 1; continue  # noqa: E702
        if s.startswith(_OP2, i):
            toks.append(Tok("op", s[i:i + 2], i)); i += 2; continue  # noqa: E702
        # DDE remote reference: app|'topic'!item  (security relevant: executes on refresh)
        m = _DDE_RE.match(s, i)
        if m:
            j = m.end()
            m2 = re.match(r"('(?:[^']|'')*'|[A-Za-z0-9_.$]+)", s[j:])
            j += m2.end() if m2 else 0
            toks.append(Tok("dde", s[i:j], i))
            i = j
            continue
        # sheet / book prefixed reference or name
        pref = _sheet_prefix(s, i) if (ch in "'[" or ch.isalnum() or ch == "_" or ord(ch) > 127) else None
        if pref is not None:
            book, sh, sh2, j = pref
            if s.startswith("#REF!", j):
                toks.append(Tok("ref", s[i:j + 5], i, RefSpec(sh, sh2, book, None, ref_error=True)))
                i = j + 5
                continue
            am = _match_area(s, j)
            if am:
                area, k = am
                toks.append(Tok("ref", s[i:k], i, RefSpec(sh, sh2, book, area)))
                i = k
                continue
            nm = _NAME_RE.match(s, j)
            if nm and nm.end() < n and s[nm.end()] == "(":      # [1]!AddInFunction( : external user function
                toks.append(Tok("func", s[i:nm.end()], i))
                i = nm.end()
                continue
            if nm:
                toks.append(Tok("ref", s[i:nm.end()], i, RefSpec(sh, sh2, book, None, name=nm.group(0))))
                i = nm.end()
                continue
            raise FormulaSyntaxError("sheet prefix not followed by a reference", j)
        if ch.isdigit() or (ch == "." and i + 1 < n and s[i + 1].isdigit()) or ch == "$":
            am = _match_area(s, i)
            if am and (ch == "$" or not _NUM_RE.fullmatch(s[i:am[1]])):
                area, k = am
                toks.append(Tok("ref", s[i:k], i, RefSpec(None, None, None, area)))
                i = k
                continue
            m = _NUM_RE.match(s, i)
            if not m:
                raise FormulaSyntaxError("bad number or reference", i)
            toks.append(Tok("num", m.group(0), i))
            i = m.end()
            continue
        if ch.isalpha() or ch in "_\\" or ord(ch) > 127:
            am = _match_area(s, i)
            if am:
                area, k = am
                toks.append(Tok("ref", s[i:k], i, RefSpec(None, None, None, area)))
                i = k
                continue
            m = _NAME_RE.match(s, i)
            if not m:
                raise FormulaSyntaxError("bad identifier", i)
            word, j = m.group(0), m.end()
            if j < n and s[j] == "(":
                toks.append(Tok("func", word, i))
            elif j < n and s[j] == "[":
                k = _read_brackets(s, j)
                toks.append(Tok("struct", s[i:k], i))
                j = k
            elif word.upper() in ("TRUE", "FALSE"):
                toks.append(Tok("bool", word.upper(), i))
            else:
                toks.append(Tok("name", word, i))
            i = j
            continue
        if ch == "[":      # unqualified structured reference (only valid inside a table)
            k = _read_brackets(s, i)
            toks.append(Tok("struct", s[i:k], i))
            i = k
            continue
        if ch in _OP1:
            toks.append(Tok("op", ch, i))
            i += 1
            continue
        raise FormulaSyntaxError(f"unexpected character {ch!r}", i)
    return toks


# ------------------------------------------------------------------------------------------------------- AST
@dataclass
class Node:
    kind: str                         # num str bool err ref name struct dde func unop binop postfix array missing
    value: str = ""                   # literal text / operator / function name / name
    args: list["Node"] = field(default_factory=list)
    ref: RefSpec | None = None
    spill: bool = False
    pos: int = 0


_BIN_PREC = {":": 8, " ": 7, ",": 6, "^": 4, "*": 3, "/": 3, "+": 2, "-": 2, "&": 1,
             "=": 0, "<>": 0, "<": 0, ">": 0, "<=": 0, ">=": 0}
_RIGHT_ASSOC: set[str] = set()
_PREFIX_PREC = 5     # unary +/-/@ bind tighter than ^ in Excel (-2^2 = 4)
_POSTFIX_PREC = 5    # percent


class _Parser:
    def __init__(self, text: str, toks: list[Tok]):
        self.text = text
        self.t = toks
        self.i = 0
        self.depth = 0

    def peek(self, skip_ws: bool = True) -> Tok | None:
        j = self.i
        while skip_ws and j < len(self.t) and self.t[j].kind == "ws":
            j += 1
        return self.t[j] if j < len(self.t) else None

    def take(self) -> Tok:
        while self.i < len(self.t) and self.t[self.i].kind == "ws":
            self.i += 1
        if self.i >= len(self.t):
            raise FormulaSyntaxError("unexpected end of formula", len(self.text))
        tok = self.t[self.i]
        self.i += 1
        return tok

    def expect(self, kind: str) -> Tok:
        tok = self.take()
        if tok.kind != kind:
            raise FormulaSyntaxError(f"expected {kind}, found {tok.text!r}", tok.pos)
        return tok

    def _intersection_follows(self) -> bool:
        """A whitespace run between two operands is Excel's intersection operator."""
        if self.i >= len(self.t) or self.t[self.i].kind != "ws":
            return False
        j = self.i
        while j < len(self.t) and self.t[j].kind == "ws":
            j += 1
        return j < len(self.t) and self.t[j].kind in ("ref", "name", "lparen", "func", "struct")

    def expr(self, min_prec: int = 0, in_parens: bool = False) -> Node:
        self.depth += 1
        if self.depth > 200:
            raise FormulaSyntaxError("formula nesting too deep", self.peek().pos if self.peek() else 0)
        left = self.prefix(in_parens)
        while True:
            if self._intersection_follows() and _BIN_PREC[" "] >= min_prec and self._is_refish(left):
                self.i += 1   # consume the whitespace
                right = self.expr(_BIN_PREC[" "] + 1, in_parens)
                left = Node("binop", " ", [left, right], pos=right.pos)
                continue
            tok = self.peek()
            if tok is None:
                break
            if tok.kind == "op" and tok.text == "%" and _POSTFIX_PREC >= min_prec:
                self.take()
                left = Node("postfix", "%", [left], pos=tok.pos)
                continue
            if tok.kind == "spill":
                self.take()
                left.spill = True
                continue
            op = tok.text if tok.kind == "op" else ("," if tok.kind == "comma" and in_parens else None)
            if op is None or op not in _BIN_PREC:
                break
            prec = _BIN_PREC[op]
            if prec < min_prec:
                break
            self.take()
            right = self.expr(prec if op in _RIGHT_ASSOC else prec + 1, in_parens)
            left = Node("binop", op, [left, right], pos=tok.pos)
        self.depth -= 1
        return left

    @staticmethod
    def _is_refish(n: Node) -> bool:
        return n.kind in ("ref", "name", "struct", "func", "binop", "paren")

    def prefix(self, in_parens: bool) -> Node:
        tok = self.take()
        k = tok.kind
        if k == "op" and tok.text in "+-@":
            operand = self.expr(_PREFIX_PREC, in_parens)
            return Node("unop", tok.text, [operand], pos=tok.pos)
        if k in ("num", "str", "bool", "err", "name", "struct", "dde"):
            return Node(k, tok.text, pos=tok.pos)
        if k == "ref":
            return Node("ref", tok.text, ref=tok.ref, pos=tok.pos)
        if k == "lparen":
            inner = self.expr(0, in_parens=True)
            self.expect("rparen")
            return Node("paren", "()", [inner], pos=tok.pos)
        if k == "func":
            return self.call(tok)
        if k == "lbrace":
            return self.array(tok)
        raise FormulaSyntaxError(f"unexpected {tok.text!r}", tok.pos)

    def call(self, tok: Tok) -> Node:
        self.expect("lparen")
        args: list[Node] = []
        nxt = self.peek()
        if nxt is not None and nxt.kind == "rparen":
            self.take()
            return Node("func", tok.text, args, pos=tok.pos)
        while True:
            nxt = self.peek()
            if nxt is not None and nxt.kind in ("comma", "rparen"):
                args.append(Node("missing", pos=nxt.pos))
            else:
                args.append(self.expr(0, in_parens=False))
            sep = self.take()
            if sep.kind == "rparen":
                break
            if sep.kind != "comma":
                raise FormulaSyntaxError(f"expected ',' or ')' in {tok.text}(), found {sep.text!r}", sep.pos)
        return Node("func", tok.text, args, pos=tok.pos)

    def array(self, tok: Tok) -> Node:
        rows: list[Node] = []
        row: list[Node] = []
        while True:
            t = self.take()
            neg = False
            if t.kind == "op" and t.text in "+-":
                neg = t.text == "-"
                t = self.take()
            if t.kind not in ("num", "str", "bool", "err"):
                raise FormulaSyntaxError("array constants may contain only literals", t.pos)
            row.append(Node(t.kind, ("-" if neg else "") + t.text, pos=t.pos))
            sep = self.take()
            if sep.kind == "comma":
                continue
            rows.append(Node("array_row", args=row, pos=tok.pos))
            row = []
            if sep.kind == "semi":
                continue
            if sep.kind == "rbrace":
                break
            raise FormulaSyntaxError(f"unexpected {sep.text!r} in array constant", sep.pos)
        return Node("array", "{}", rows, pos=tok.pos)


def parse(text: str) -> Node:
    """Parse a stored formula (without the leading '='). Raises FormulaSyntaxError."""
    src = text[1:] if text.startswith("=") else text
    return parse_tokens(src, tokenize(src))


def parse_tokens(src: str, toks: list[Tok], allow_union: bool = False) -> Node:
    """``allow_union``: a top-level ',' is the union operator (defined names such as Print_Titles)."""
    if not any(t.kind != "ws" for t in toks):
        raise FormulaSyntaxError("empty formula", 0)
    p = _Parser(src, toks)
    node = p.expr(0, in_parens=allow_union)
    rest = p.peek()
    if rest is not None:
        raise FormulaSyntaxError(f"unexpected {rest.text!r} after end of expression", rest.pos)
    return node


# ------------------------------------------------------------------------------------------------------- analysis
def walk(node: Node):
    stack = [(node, None, -1)]
    while stack:
        n, parent, idx = stack.pop()
        yield n, parent, idx
        for k in range(len(n.args) - 1, -1, -1):
            stack.append((n.args[k], n, k))


def func_name(raw: str) -> str:
    """Canonical function name: upper case without the _xlfn./_xlws. storage prefixes."""
    u = raw.upper()
    for p in ("_XLFN.", "_XLWS."):
        while u.startswith(p):
            u = u[len(p):]
    return u


def shift_area(a: Area, dr: int, dc: int) -> Area | None:
    """Shift the relative parts of an area (shared formula expansion). None if it leaves the grid (#REF!)."""
    def sh(v, absolute, d, hi):
        if v is None or absolute:
            return v
        v += d
        return v if 1 <= v <= hi else -1
    r1, r2 = sh(a.r1, a.r1_abs, dr, MAX_ROW), sh(a.r2, a.r2_abs, dr, MAX_ROW)
    c1, c2 = sh(a.c1, a.c1_abs, dc, MAX_COL), sh(a.c2, a.c2_abs, dc, MAX_COL)
    if -1 in (r1, r2, c1, c2):
        return None
    return Area(r1, c1, r2, c2, a.r1_abs, a.c1_abs, a.r2_abs, a.c2_abs)


def r1c1_signature(text: str, row: int, col: int) -> str:
    """Formula text with every reference rewritten relative to (row, col), so copied formulas compare equal.

    Raises FormulaSyntaxError if the text does not tokenize.
    """
    return signature(tokenize(text[1:] if text.startswith("=") else text), row, col)


def signature(toks: list[Tok], row: int, col: int) -> str:
    out = []
    for t in toks:
        if t.kind == "ws":
            continue
        if t.kind == "ref" and t.ref is not None and t.ref.area is not None:
            a = t.ref.area
            pre = ""
            if t.ref.book or t.ref.sheet:
                pre = (f"[{t.ref.book}]" if t.ref.book else "") + (t.ref.sheet or "") + \
                      (":" + t.ref.sheet2 if t.ref.sheet2 else "") + "!"

            def rc(v, absolute, base, axis):
                if v is None:
                    return ""
                return f"{axis}{v}" if absolute else f"{axis}[{v - base}]"
            p1 = rc(a.r1, a.r1_abs, row, "R") + rc(a.c1, a.c1_abs, col, "C")
            p2 = rc(a.r2, a.r2_abs, row, "R") + rc(a.c2, a.c2_abs, col, "C")
            out.append(pre.upper() + (p1 if a.single else f"{p1}:{p2}"))
        elif t.kind in ("func", "name", "bool"):
            out.append(t.text.upper())
        else:
            out.append(t.text)
    return " ".join(out)


def shift_formula(text: str, dr: int, dc: int) -> str | None:
    """The formula text as Excel writes it when copied dr rows and dc columns away (relative parts move). None
    when a reference would fall off the sheet or cannot be rewritten (names, structured or 3-D references)."""
    if dr == 0 and dc == 0:
        return text
    try:
        toks = tokenize(text)
    except FormulaSyntaxError:
        return None
    out, last = [], 0
    for t in toks:
        if t.kind in ("struct", "spill"):
            return None
        if t.kind != "ref" or t.ref is None or t.ref.area is None:
            continue
        if t.ref.sheet2 or t.ref.book or t.ref.name:
            return None
        a = shift_area(t.ref.area, dr, dc)
        if a is None:
            return None
        bang = t.text.rfind("!")
        out.append(text[last:t.pos])
        out.append((t.text[:bang + 1] if bang >= 0 else "") + a.a1())
        last = t.pos + len(t.text)
    out.append(text[last:])
    return "".join(out)
