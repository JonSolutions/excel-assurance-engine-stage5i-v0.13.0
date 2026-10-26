"""Differential fuzz: random formulas over random inputs; LibreOffice vs built-in evaluator (non-local).

Usage: python tools/differential_fuzz_libreoffice.py SEED N [numeric]
"numeric" drops comparisons, concatenation, string literals and text inputs."""
import sys, random, time, collections
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from eae.testing.fixtures import formula_workbook
from eae import libreoffice as LO, evaluator as E
from eae.orchestrator import PROVIDERS
from eae.context import AuditContext
from eae.intake import Intake, sniff_container
from eae.profiles import load_profile
import hashlib

seed = int(sys.argv[1]) if len(sys.argv) > 1 else 1
N = int(sys.argv[2]) if len(sys.argv) > 2 else 300
NUMERIC = len(sys.argv) > 3 and sys.argv[3] == "numeric"
rnd = random.Random(seed)
COLS = "ABCDE"
def num():
    return rnd.choice([0, 1, -1, 2, 0.5, -2.5, 3.14159, 10, 100, 1e-3, 123456.789, -0.1, 7, 0.3, 1e10])
def ref():
    return f"{rnd.choice(COLS)}{rnd.randint(1,6)}"
def rng():
    c = rnd.choice(COLS); r1 = rnd.randint(1, 5); return f"{c}{r1}:{c}{rnd.randint(r1, 6)}"
def rng2():
    c1, c2 = sorted(rnd.sample(range(5), 2)); r1 = rnd.randint(1, 5)
    return f"{COLS[c1]}{r1}:{COLS[c2]}{rnd.randint(r1, 6)}"
def strlit():
    return rnd.choice(['"abc"', '"A b C"', '""', '"12"', '"1.5"', '" x "', '"a*c"'])
def expr(d=0):
    k = rnd.random()
    if d > 3 or k < 0.25:
        return rnd.choice([str(num()), ref(), ref()] + ([] if NUMERIC else [strlit()]))
    if k < 0.5:
        op = rnd.choice(["+", "-", "*", "/", "^"] + ([] if NUMERIC else ["&", "=", "<>", "<", ">", "<=", ">="]))
        return f"({expr(d+1)}{op}{expr(d+1)})"
    f = rnd.choice(FUNS)
    return f(d)
FUNS = [
    lambda d: f"SUM({rng()},{expr(d+1)})", lambda d: f"AVERAGE({rng2()})", lambda d: f"MIN({rng()},{expr(d+1)})",
    lambda d: f"MAX({rng2()})", lambda d: f"COUNT({rng2()})", lambda d: f"COUNTA({rng2()})",
    lambda d: f"ROUND({expr(d+1)},{rnd.randint(-2,3)})", lambda d: f"ROUNDUP({expr(d+1)},{rnd.randint(-1,2)})",
    lambda d: f"ROUNDDOWN({expr(d+1)},{rnd.randint(-1,2)})", lambda d: f"INT({expr(d+1)})",
    lambda d: f"MOD({expr(d+1)},{expr(d+1)})", lambda d: f"ABS({expr(d+1)})", lambda d: f"SQRT({expr(d+1)})",
    lambda d: f"IF({expr(d+1)},{expr(d+1)},{expr(d+1)})", lambda d: f"IFERROR({expr(d+1)},{expr(d+1)})",
    lambda d: f"AND({expr(d+1)},{expr(d+1)})", lambda d: f"OR({expr(d+1)},{expr(d+1)})", lambda d: f"NOT({expr(d+1)})",
    lambda d: f"LEN({expr(d+1)})", lambda d: f"LEFT({expr(d+1)},{rnd.randint(0,3)})", lambda d: f"MID({expr(d+1)},{rnd.randint(1,3)},{rnd.randint(0,3)})",
    lambda d: f"UPPER({expr(d+1)})", lambda d: f"TRIM({expr(d+1)})", lambda d: f"CONCATENATE({expr(d+1)},{expr(d+1)})",
    lambda d: f"VALUE({expr(d+1)})", lambda d: f"SUMIF({rng()},\">1\")", lambda d: f"COUNTIF({rng2()},{rnd.choice(['1','\"<0\"','\"a*\"','\"abc\"'])})",
    lambda d: f"SUMPRODUCT({rng()},{rng()})" , lambda d: f"VLOOKUP({expr(d+1)},A1:C6,{rnd.randint(1,3)},FALSE)",
    lambda d: f"MATCH({expr(d+1)},{rng()},0)", lambda d: f"INDEX({rng2()},{rnd.randint(1,3)},{rnd.randint(1,2)})",
    lambda d: f"PRODUCT({rng2()})", lambda d: f"STDEV({rng2()})", lambda d: f"MEDIAN({rng2()})",
    lambda d: f"YEAR({rnd.randint(0,60000)})", lambda d: f"MONTH({expr(d+1)})", lambda d: f"DATE({rnd.randint(1899,2100)},{rnd.randint(-3,15)},{rnd.randint(-3,40)})",
    lambda d: f"ISNUMBER({expr(d+1)})", lambda d: f"ISTEXT({expr(d+1)})", lambda d: f"N({expr(d+1)})",
    lambda d: f"SUBSTITUTE({expr(d+1)},\"a\",\"x\")", lambda d: f"FIND(\"b\",{expr(d+1)})", lambda d: f"SEARCH(\"B\",{expr(d+1)})",
    lambda d: f"CHOOSE({rnd.randint(1,3)},{expr(d+1)},{expr(d+1)},{expr(d+1)})", lambda d: f"LOG({expr(d+1)})",
    lambda d: f"POWER({expr(d+1)},{expr(d+1)})", lambda d: f"SIGN({expr(d+1)})", lambda d: f"TRUNC({expr(d+1)},{rnd.randint(-1,2)})",
    lambda d: f"CEILING({expr(d+1)},{rnd.choice(['1','0.5','-1','2'])})", lambda d: f"FLOOR({expr(d+1)},{rnd.choice(['1','0.5','-1','2'])})",
    lambda d: f"EXACT({expr(d+1)},{expr(d+1)})", lambda d: f"REPT({strlit()},{rnd.randint(0,3)})",
]
cells = {}
for r in range(1, 7):
    for c in COLS:
        k = rnd.random()
        cells[f"{c}{r}"] = num() if k < 0.6 else (None if NUMERIC else rnd.choice(["abc", "a", "12", "x y"]) if k < 0.85 else None)
cells = {k: v for k, v in cells.items() if v is not None}
forms = {}
for i in range(N):
    forms[f"H{i+1}"] = "=" + expr()
data = formula_workbook({"S": {**cells, **forms}})
run = LO.recalculate(data, ".xlsx", 120, 4096, [])
prof = load_profile("general")
def model(b):
    c, why = sniff_container(b)
    ctx = AuditContext(intake=Intake("x", "x.xlsx", ".xlsx", len(b), hashlib.sha256(b).hexdigest(), b, c, why), profile=prof, providers=PROVIDERS, deadline=time.monotonic()+100)
    return ctx.fact("formulas").value
m0, m1 = model(data), model(run.output)
idx = {(fc.row, fc.col): fc for fc in m1.sheets[0].formulas}
ev = E.Evaluator(m0)
stats = collections.Counter(); bad = []
for nid, fc in enumerate(m0.cells):
    lfc = idx.get((fc.row, fc.col))
    lv = E.cached_value(lfc, m1.shared_strings) if lfc else None
    try:
        v = ev.eval_cell(nid)
    except E.Unsupported as x:
        stats["unsupported"] += 1; continue
    if lv is None:
        stats["lo-none"] += 1; continue
    if E.same(lv, v): stats["agree"] += 1
    else:
        stats["DISAGREE"] += 1; bad.append((fc.text, E.show(v), E.show(lv)))
print(seed, dict(stats))
for b in bad[:40]: print("  ", b)
