"""Command-line interface: eae audit | trace | diff | rule-list | explain | validate-config | doctor | self-test."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from . import __version__
from .models import Verdict
from .profiles import ProfileError, builtin_profiles, load_profile
from .registry import RULE_CATALOG_VERSION, REGISTRY, catalog, load_all
from .fixer import CLASSES, DEFAULT_CLASSES, OPT_IN
from .report import dumps, render_text

EXIT = {Verdict.PASS: 0, Verdict.FAIL: 1, Verdict.ERROR_DURING_TEST: 3, Verdict.REVIEW_REQUIRED: 4,
        Verdict.INCONCLUSIVE: 5, Verdict.INCOMPLETE: 5, Verdict.NOT_TESTED: 5, Verdict.PASS_WITH_WARNINGS: 6}
EXIT_USAGE = 2
EXIT_HELP = """exit codes (worst file wins when several are audited):
  0 PASS               1 FAIL                2 usage / configuration error
  3 ERROR_DURING_TEST  4 REVIEW_REQUIRED     5 INCOMPLETE / INCONCLUSIVE / NOT_TESTED (not a pass)
  6 PASS_WITH_WARNINGS"""
SEVERITY_OF_EXIT = [2, 1, 3, 4, 5, 6, 0]   # a usage error (missing file) outranks every verdict


def _worst(codes: list[int]) -> int:
    return min(codes, key=SEVERITY_OF_EXIT.index) if codes else 0


def render_resources(meta: dict) -> str:
    """--verbose: file size, worker memory limit and memory after each stage, for pasting into a bug report."""
    res = meta.get("resources") or {}
    lines = ["", "Resources:", f"  file size        {meta.get('file_bytes', 0):,} bytes",
             f"  isolation        {meta.get('isolation', '')}",
             f"  duration         {meta.get('duration_seconds', 0)} s",
             f"  python           {meta.get('python', '')} on {meta.get('platform', '')}"]
    if res.get("memory_limit_mb"):
        lines.append(f"  memory limit     {res['memory_limit_mb']} MiB address space (--memory-mb to change)")
        if res.get("memory_limit_source"):
            lines.append(f"                   {res['memory_limit_source']}")
    if res.get("timeout_seconds"):
        lines.append(f"  time limit       {res['timeout_seconds']} s wall clock (--timeout to change)")
    for key, title in (("full", "full audit"), ("light", "light mode")):
        d = res.get(key)
        if not d:
            continue
        failure = res.get(f"{key}_failure")
        lines.append(f"  {title}: " + (f"FAILED: {failure}" if failure else "completed"))
        peak = d.get("peak") or {}
        if peak:
            lines.append("    peak           " + ", ".join(f"{k} {v} MiB" for k, v in sorted(peak.items())))
        if d.get("stages"):
            lines.append(f"    {'stage':<28} {'sec':>7} {'rss MiB':>8} {'peak rss':>9} {'vsz MiB':>8}")
            for st in d["stages"]:
                lines.append(f"    {st['stage'][:28]:<28} {st['seconds']:>7} {st.get('rss', '-'):>8} "
                             f"{st.get('peak_rss', '-'):>9} {st.get('vsz', '-'):>8}")
        if d.get("failed_stage"):
            lines.append(f"    stopped while  {d['failed_stage']}")
    return "\n".join(lines) + "\n"


def cmd_audit(a: argparse.Namespace) -> int:
    from .profiles import with_category
    from .runner import run, write_outputs
    try:
        a.profile = with_category(a.profile, a.category)
        load_profile(a.profile)
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    load_all()
    bad = [r for r in a.only or [] if r not in REGISTRY.rules]
    if bad:
        print(f"error: unknown rule id(s): {bad}", file=sys.stderr)
        return EXIT_USAGE
    codes = []
    for f in a.files:
        if not Path(f).is_file():
            print(f"error: not a file: {f}", file=sys.stderr)
            codes.append(EXIT_USAGE)
            continue
        report, meta = run(f, a.profile, a.only, a.waivers, isolate=not a.no_isolation, timeout_s=a.timeout,
                           memory_mb=a.memory_mb)
        if a.output:
            d = write_outputs(report, meta, a.output)
            if not a.quiet:
                print(f"report: {d / 'report.json'}")
        if a.json:
            sys.stdout.write(dumps(report))
        elif not a.quiet:
            sys.stdout.write(render_text(report, a.verbose))
        if a.verbose and not a.json:
            sys.stdout.write(render_resources(meta))
        codes.append(EXIT[Verdict(report["verdict"]["overall"])])
    return _worst(codes)


def cmd_rule_list(a: argparse.Namespace) -> int:
    cat = catalog()
    if a.json:
        sys.stdout.write(dumps({"rule_catalog_version": RULE_CATALOG_VERSION, "rules": cat}))
        return 0
    for r in cat:
        flag = "" if r["implemented"] else "  [not implemented]"
        print(f"{r['id']:<11} {r['axis']:<16} {r['severity']:<8} {r['title']}{flag}")
    print(f"\n{len(cat)} rules ({sum(1 for r in cat if r['implemented'])} implemented), "
          f"catalogue {RULE_CATALOG_VERSION}")
    return 0


def cmd_explain(a: argparse.Namespace) -> int:
    load_all()
    if a.rule_id not in REGISTRY.rules:
        print(f"error: unknown rule id {a.rule_id}", file=sys.stderr)
        return EXIT_USAGE
    meta, fn = REGISTRY.get(a.rule_id)
    d = meta.to_dict()
    for k in ("id", "title", "layer", "axis", "category", "severity", "confidence", "version", "implemented",
              "rationale", "detection", "applicability", "false_positives", "remedy", "remedy_risk", "references",
              "needs", "reproduce_template", "follow_up"):
        v = d.get(k)
        if v in ("", [], None):
            continue
        print(f"{k:>20}: {', '.join(v) if isinstance(v, list) else v}")
    return 0


def cmd_validate_config(a: argparse.Namespace) -> int:
    try:
        p = load_profile(a.profile)
    except ProfileError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"OK: profile '{p.id}' v{p.version} sha256={p.sha256}")
    return 0


def cmd_doctor(a: argparse.Namespace) -> int:
    import platform
    checks = []
    try:
        import defusedxml
        checks.append(("defusedxml", True, defusedxml.__version__))
    except ImportError:
        checks.append(("defusedxml", False, "missing (required)"))
    checks.append(("python >= 3.12", sys.version_info >= (3, 12), sys.version.split()[0]))
    from . import libreoffice as LO
    soffice = LO.find_soffice()
    checks.append(("LibreOffice second engine (optional)", bool(soffice),
                   f"{soffice} ({LO.version()}); network isolation: "
                   f"{'empty network namespace' if LO.netns_available() else 'unavailable (risky workbooks skipped)'}"
                   if soffice else "not found; E-REC-001 uses the built-in evaluator only"))
    dotnet = shutil.which("dotnet")
    checks.append(("dotnet (optional, stage 6)", bool(dotnet), dotnet or "not found; not used by this build"))
    excel = sys.platform == "win32"
    checks.append(("Microsoft Excel Desktop agent (optional, stage 7)", False,
                   "not implemented in this build" + ("" if excel else "; requires Windows")))
    print(f"eae {__version__}  catalogue {RULE_CATALOG_VERSION}  {platform.platform()}")
    for name, ok, info in checks:
        print(f"  [{'ok' if ok else '--'}] {name}: {info}")
    print(f"  profiles: {', '.join(builtin_profiles())}")
    return 0 if checks[0][1] and checks[1][1] else 1


def cmd_diff(a: argparse.Namespace) -> int:
    """Compare two workbooks (typically before/after a save in another application). Neither file is modified."""
    from . import diff as D
    r = D.compare(a.original, a.resaved, load_profile(a.profile), a.limit)
    print(json.dumps(r.to_dict(), indent=2, default=str) if a.json else D.render_text(r))
    if r.a.problem or r.b.problem:
        return 3
    return 0 if not r.differences and not r.truncated else 1


def cmd_fix(a: argparse.Namespace) -> int:
    """Write a corrected copy for the safe fix classes and re-audit it. The input file is never modified."""
    from . import budget
    from .fixer import FixRefused, fix, render
    if not Path(a.file).is_file():
        print(f"error: not a file: {a.file}", file=sys.stderr)
        return EXIT_USAGE
    try:
        from .profiles import with_category
        a.profile = with_category(a.profile, a.category)
        prof = load_profile(a.profile)
        budget.limit_bytes(a.memory_mb or prof.limits.worker_memory_mb)
        classes = [c for c in (a.classes or DEFAULT_CLASSES) if c not in set(a.skip)] if a.skip else a.classes
        log = fix(a.file, a.output, a.profile, classes)
    except (ProfileError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except FixRefused as exc:
        print(f"not fixed: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(dumps(log) if a.json else render(log))
    return EXIT[Verdict(log["verification"]["after"]["overall"])]


def cmd_self_test(a: argparse.Namespace) -> int:
    """Build every synthetic fixture, audit it, and compare with the expected statuses."""
    from .profiles import load_profile as lp
    from .runner import audit_in_process
    from .testing.fixtures import FIXTURES
    profile = lp(a.profile)
    failures = 0
    with tempfile.TemporaryDirectory(prefix="eae-selftest-") as td:
        for name, (desc, build, expect) in FIXTURES.items():
            path = Path(td) / f"{name}.xlsx"
            path.write_bytes(build())
            o = audit_in_process(str(path), profile, None, [])
            got = {m.id: r.status.value for m, r in o.results}
            bad = {k: (v, got.get(k)) for k, v in expect.items() if got.get(k) != v}
            ok = not bad and (name.startswith("valid") or o.overall is not Verdict.PASS)   # defects never PASS
            failures += 0 if ok else 1
            print(f"  [{'ok' if ok else 'FAIL'}] {name:<22} overall={o.overall.value:<18} {desc}")
            for k, (want, have) in bad.items():
                print(f"         {k}: expected {want}, got {have}")
    print(f"\nself-test: {len(FIXTURES) - failures}/{len(FIXTURES)} fixtures behaved as expected")
    return 0 if failures == 0 else 1


def cmd_trace(a: argparse.Namespace) -> int:
    """Show how the engine reads one formula cell: stored text, references, precedents, dependents, cycles."""
    import re
    import time

    from . import formulas as FM
    from .context import AuditContext
    from .intake import read_input
    from .orchestrator import PROVIDERS
    from .runner import network_blocked
    profile = load_profile(a.profile)
    m = re.match(r"^(?:'((?:[^']|'')+)'|([^!]+))!\$?([A-Za-z]{1,3})\$?(\d+)$", a.cell)
    if not m:
        print("error: cell must look like Sheet1!B7 or 'My Sheet'!B7", file=sys.stderr)
        return EXIT_USAGE
    sheet = (m.group(1) or "").replace("''", "'") or m.group(2)
    cell = f"{m.group(3).upper()}{m.group(4)}"
    with network_blocked():
        intake = read_input(a.file, profile.limits.max_file_bytes)
        ctx = AuditContext(intake=intake, profile=profile, providers=PROVIDERS,
                           deadline=time.monotonic() + profile.limits.time_budget(intake.size_bytes))
        f = ctx.fact("formulas")
    if f.state != "ok":
        print(f"error: formulas could not be analysed: {f.reason}", file=sys.stderr)
        return 3
    model = f.value
    nid = FM.find_cell(model, sheet, cell)
    if nid is None:
        print(f"{sheet}!{cell}: not a formula cell (or the sheet does not exist)")
        sc = model.sheet_index.get(sheet.lower())
        if sc is not None:
            mm = re.match(r"([A-Z]+)(\d+)", cell)
            from .formula import col_to_n
            v = model.sheets[sc].constants.get((int(mm.group(2)), col_to_n(mm.group(1))))
            if v is not None:
                print(f"  numeric constant: {v}")
        return 0
    fc = model.cells[nid]
    sig = FM.signatures(model)[nid]
    print(f"{model.node_label[nid]}  ({fc.kind} formula, part {model.sheets[fc.sheet].part})")
    print(f"  stored formula : ={fc.text}" if fc.text else "  stored formula : (shared child; master missing)")
    if fc.origin and fc.origin != (fc.row, fc.col):
        print(f"  shared from    : row {fc.origin[0]}, column {fc.origin[1]} (references shifted to this cell)")
    print(f"  R1C1 signature : {sig}")
    print(f"  cached value   : {fc.cached!r} (t={fc.cached_type})")
    from . import evaluator as E
    try:
        rv = E.Evaluator(model, local=True).check(nid)
        try:
            cv = E.cached_value(fc, model.shared_strings)
        except E.Unsupported:
            cv = None
        verdict = "" if cv is None else ("  (matches the stored value)" if E.same(cv, rv) else
                                         "  (DIFFERS from the stored value)")
        print(f"  recalculated   : {E.show(rv)}  [from the stored values of its inputs]{verdict}")
    except E.Unsupported as exc:
        print(f"  recalculated   : not verifiable by this engine ({exc})")
    p = model.parsed.get(fc.text or "")
    if p is not None and not p.ok:
        print(f"  PARSE ERROR    : {p.error}")
    elif p is not None:
        print(f"  references     : {', '.join(r.area.a1() if r.area else (r.name or '#REF!') for r in p.refs) or '-'}"
              "  (as written at the anchor cell)")
        if p.names:
            print(f"  names          : {', '.join(p.names)}")
        if p.funcs:
            print(f"  functions      : {', '.join(sorted(p.funcs))}")
    prec = FM.precedents(model, nid)
    print(f"  precedents     : {', '.join(model.node_label[x] for x in prec) or '-'}  (formula cells only)")
    deps = FM.dependents(model, nid)
    print(f"  dependents     : {', '.join(model.node_label[x] for x in deps[:50]) or '-'}"
          + (f" ... (+{len(deps) - 50})" if len(deps) > 50 else ""))
    if nid in model.dynamic_cells:
        print(f"  computed refs  : {'; '.join(model.dynamic_cells[nid])}")
    for u in model.unresolved:
        if u.node == nid:
            print(f"  UNRESOLVED     : {u.what}: {u.detail}")
    for comp in model.sccs:
        if nid in comp:
            path = FM.cycle_path(model, [nid] + [x for x in comp if x != nid])
            print(f"  CIRCULAR       : {' -> '.join(model.node_label[x] for x in path)}")
    if nid in model.self_loops:
        print("  CIRCULAR       : refers to itself")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="eae", description="Excel Assurance Engine",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EXIT_HELP)
    p.add_argument("--version", action="version", version=f"eae {__version__} (rules {RULE_CATALOG_VERSION})")
    sub = p.add_subparsers(dest="cmd", required=True)
    au = sub.add_parser("audit", help="audit one or more workbooks (read-only)", epilog=EXIT_HELP,
                        formatter_class=argparse.RawDescriptionHelpFormatter)
    au.add_argument("files", nargs="+")
    au.add_argument("--profile", default="general", help="built-in profile name or path to a profile JSON")
    au.add_argument("--output", help="directory for report.json and run.json")
    au.add_argument("--category", default=None,
                    help="model category as the submission reviewer files it: auto (default: detect, Other when "
                         "unsure), dcf, operating, lbo, comps, project_finance, multi_tranche, dataroom, other. It "
                         "selects category-specific checks and calibrates the fix-plan estimate (docs/categories.md)")
    au.add_argument("--only", action="append", metavar="RULE_ID", help="run only these rules (never a PASS)")
    au.add_argument("--waivers", help="JSON list of waivers bound to file SHA-256")
    au.add_argument("--json", action="store_true", help="print report.json to stdout")
    au.add_argument("--verbose", "-v", action="store_true")
    au.add_argument("--quiet", "-q", action="store_true")
    au.add_argument("--no-isolation", action="store_true", help="run in-process (no worker limits)")
    au.add_argument("--timeout", type=float, default=None,
                    help="worker wall-clock limit in seconds (default: the audit's time budget plus 120 s; the "
                         "budget is 300 s plus 20 s per MiB of input unless the profile sets time_budget_seconds)")
    au.add_argument("--memory-mb", type=int, default=None,
                    help="worker address-space limit in MiB (POSIX; default: profile limit worker_memory_mb, or "
                         "85%% of the memory available now when that is 0)")
    au.add_argument("--no-network", action="store_true", help="accepted for compatibility; network is always off")
    au.set_defaults(fn=cmd_audit)
    rl = sub.add_parser("rule-list", help="list rules")
    rl.add_argument("--json", action="store_true")
    rl.set_defaults(fn=cmd_rule_list)
    ex = sub.add_parser("explain", help="show a rule's full definition")
    ex.add_argument("rule_id")
    ex.set_defaults(fn=cmd_explain)
    vc = sub.add_parser("validate-config", help="validate a profile")
    vc.add_argument("profile")
    vc.set_defaults(fn=cmd_validate_config)
    dr = sub.add_parser("doctor", help="check the environment and optional engines")
    dr.set_defaults(fn=cmd_doctor)
    tr = sub.add_parser("trace", help="explain how one formula cell is read (references, precedents, cycles)")
    tr.add_argument("file")
    tr.add_argument("cell", help="Sheet1!B7 or 'My Sheet'!B7")
    tr.add_argument("--profile", default="general")
    tr.set_defaults(fn=cmd_trace)
    df = sub.add_parser("diff", help="compare a workbook with a re-saved copy (formulas, values, names, sheets)",
                        epilog="exit codes: 0 no differences in the compared scope, 1 differences, "
                               "3 a file could not be fully read")
    df.add_argument("original")
    df.add_argument("resaved")
    df.add_argument("--json", action="store_true")
    df.add_argument("--profile", default="general")
    df.add_argument("--limit", type=int, default=500, help="maximum differences listed")
    df.set_defaults(fn=cmd_diff)
    fx = sub.add_parser("fix", help="write a corrected COPY for safe, mechanical findings and re-audit it",
                        description="Applies only changes that keep every formula's meaning and input value "
                                    f"(classes: {', '.join(DEFAULT_CLASSES)}; only with --class: {', '.join(OPT_IN)}), "
                                    "re-audits the copy, and drops any class that does not remove its findings or "
                                    "makes another rule worse. Everything else stays in the fix plan for a human. "
                                    "The input file is never modified.",
                        epilog="exit code: the re-audited copy's verdict (see eae audit), 1 if the file must be "
                               "repaired or replaced first, 2 usage error")
    fx.add_argument("file")
    fx.add_argument("--output", "-o", required=True, help="folder for <name>.fixed.xlsx, the change log and the "
                    "re-audit (after/)")
    fx.add_argument("--profile", default="general")
    fx.add_argument("--category", default=None, help="model category (see eae audit --help)")
    fx.add_argument("--class", dest="classes", action="append", help="limit to these fix classes (repeatable)")
    fx.add_argument("--skip", dest="skip", action="append", default=[],
                    help="leave out these fix classes (repeatable), e.g. --skip extract-typed-numbers")
    fx.add_argument("--memory-mb", type=int, default=None)
    fx.add_argument("--json", action="store_true", help="print the change log as JSON")
    fx.set_defaults(fn=cmd_fix)
    st = sub.add_parser("self-test", help="audit built-in synthetic fixtures and compare with expectations")
    st.add_argument("--profile", default="general")
    st.set_defaults(fn=cmd_self_test)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except (ProfileError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
