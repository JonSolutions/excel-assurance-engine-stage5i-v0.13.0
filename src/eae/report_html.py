"""Self-contained HTML report and CSV issue inventory, both derived only from report.json (so they cannot disagree)."""
from __future__ import annotations

import csv
import html
import io
import json
from typing import Any

ISSUE_STATUSES = ("FAIL", "WARN", "REVIEW_REQUIRED", "INCONCLUSIVE", "ERROR_DURING_TEST", "ACCEPTED_EXCEPTION")
VERDICT_CLASS = {"PASS": "ok", "PASS_WITH_WARNINGS": "warn", "FAIL": "bad", "ERROR_DURING_TEST": "bad",
                 "REVIEW_REQUIRED": "warn", "INCONCLUSIVE": "gap", "INCOMPLETE": "gap", "NOT_TESTED": "gap"}
STATUS_CLASS = {"PASS": "ok", "FAIL": "bad", "ERROR_DURING_TEST": "bad", "WARN": "warn", "REVIEW_REQUIRED": "warn",
                "INCONCLUSIVE": "gap", "NOT_TESTED": "gap", "NOT_APPLICABLE": "na", "ACCEPTED_EXCEPTION": "na"}

CSS = """
:root{--bg:#fbfbfa;--fg:#1d1f21;--muted:#5f6368;--card:#fff;--line:#e3e3e0;--ok:#1e7d43;--bad:#b3261e;
--warn:#8a5a00;--gap:#5b4bb7;--na:#6b6b6b;--okbg:#e6f4ea;--badbg:#fce8e6;--warnbg:#fef3d6;--gapbg:#ece9fb;--nabg:#efefef}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#151617;--fg:#e8e8e6;--muted:#a3a7ab;
--card:#1e2022;--line:#34373a;--ok:#7fd49b;--bad:#ff8a80;--warn:#f2c46b;--gap:#b4a9ff;--na:#a0a0a0;--okbg:#17321f;
--badbg:#3a1b19;--warnbg:#3a2e12;--gapbg:#27223f;--nabg:#2a2a2a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}h1{font-size:22px;margin:0 0 4px}
h2{font-size:16px;margin:28px 0 8px}.muted{color:var(--muted)}code{font-family:ui-monospace,Menlo,Consolas,monospace;
font-size:12.5px;word-break:break-all}
.banner{border:1px solid var(--line);background:var(--card);border-radius:10px;padding:16px;margin:16px 0}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-weight:600;font-size:12px;white-space:nowrap}
.ok{color:var(--ok);background:var(--okbg)}.bad{color:var(--bad);background:var(--badbg)}
.warn{color:var(--warn);background:var(--warnbg)}.gap{color:var(--gap);background:var(--gapbg)}
.na{color:var(--na);background:var(--nabg)}.big{font-size:16px;padding:4px 12px}
.axes{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,210px),1fr));gap:8px}
.axes div{border:1px solid var(--line);background:var(--card);border-radius:8px;padding:8px 10px;display:flex;
justify-content:space-between;gap:8px;align-items:center}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px;background:var(--card)}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);
vertical-align:top}th{cursor:pointer;user-select:none;font-size:12px;color:var(--muted);white-space:nowrap}
tr:last-child td{border-bottom:none}details summary{cursor:pointer;color:var(--muted)}ul{margin:4px 0;padding-left:18px}
.controls{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}.controls label{font-size:13px}
td code{word-break:normal;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere}
@media (max-width:640px){table.stack thead{display:none}table.stack tr{display:block;padding:8px 0;
border-bottom:1px solid var(--line)}table.stack td{display:block;border:none;padding:3px 12px}
table.stack tr:last-child{border-bottom:none}}
"""

JS = """
document.querySelectorAll('th[data-k]').forEach(th=>th.addEventListener('click',()=>{
 const tb=th.closest('table').tBodies[0],k=+th.dataset.k,asc=th.dataset.asc!=='1';th.dataset.asc=asc?'1':'0';
 [...tb.rows].sort((a,b)=>{const x=a.cells[k].dataset.s||a.cells[k].innerText,y=b.cells[k].dataset.s||b.cells[k].innerText;
 return (x>y?1:x<y?-1:0)*(asc?1:-1)}).forEach(r=>tb.appendChild(r))}));
const f=document.getElementById('flt');if(f)f.addEventListener('change',()=>{document.querySelectorAll('#all tbody tr')
 .forEach(r=>{r.style.display=(f.checked&&['PASS','NOT_APPLICABLE'].includes(r.dataset.st))?'none':''})});
"""

SEV_ORDER = {"BLOCKER": "0", "CRITICAL": "1", "MAJOR": "2", "MINOR": "3", "INFO": "4"}


def _e(x: Any) -> str:
    return html.escape(str(x), quote=True)


def _pill(text: str, cls: str, big: bool = False) -> str:
    return f'<span class="pill {cls}{" big" if big else ""}">{_e(text)}</span>'


def _evidence(r: dict) -> str:
    ev = r.get("evidence", [])
    if not ev:
        return ""
    items = []
    for e in ev[:20]:
        loc = ", ".join(f"{k}={v}" for k, v in sorted(e["location"].items()))
        exp = f" <span class='muted'>(expected: {_e(e['expected'])})</span>" if "expected" in e else ""
        note = f" <span class='muted'>{_e(e['note'])}</span>" if e.get("note") else ""
        items.append(f"<li><code>{_e(loc)}</code> {_e(e['observed'])}{exp}{note}</li>")
    more = len(ev) - 20 + r.get("evidence_truncated", 0)
    tail = f"<li class='muted'>{more} more in report.json</li>" if more > 0 else ""
    return f"<details><summary>{len(ev)} evidence item(s)</summary><ul>{''.join(items)}{tail}</ul></details>"


def _fix_plan(fp: dict[str, Any] | None) -> str:
    if not fp:
        return ""
    rows = []
    for f in fp["findings"]:
        mins = {"reject": "reject", "auto": "eae fix"}.get(f["kind"]) or f"~{f['minutes_estimate']:g} min"
        steps = "".join(f"<li>{_e(x)}</li>" for x in f["steps"][:10])
        extra = "".join(f"<br><span class=muted>{_e(k.replace('_', ' '))}: {_e(f[k])}</span>"
                        for k in ("likely_causes", "diagnose") if f.get(k))
        rows.append(f"<tr><td>{f['rank']}</td><td>{_e(mins)}</td><td><code>{_e(f['rule_id'])}</code></td>"
                    f"<td><strong>{_e(f['title'])}</strong> <span class=muted>({f['items']} item(s), "
                    f"{_e(f['kind'])})</span><br>{_e(f['action'])}{extra}<ul>{steps}</ul></td></tr>")
    table = ("<p class=muted>Nothing to fix.</p>" if not rows else
             '<div class="tablewrap"><table class="stack"><thead><tr><th>#</th><th>Effort (estimate)</th>'
             f'<th>Rule</th><th>What to change</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')
    return (f"<h2>Fix plan</h2><p>{_e(fp['statement'])}</p><p class=muted>{_e(fp['estimate_basis'])}</p>{table}")


def render_html(rep: dict[str, Any]) -> str:
    v = rep["verdict"]
    inp = rep["input"]
    title = f"EAE report: {inp['file_name']}"
    axes = "".join(f"<div><span>{_e(a)}</span>{_pill(av, VERDICT_CLASS.get(av, 'na'))}</div>"
                   for a, av in v["axes"].items())
    issues = [r for r in rep["results"] if r["status"] in ISSUE_STATUSES]
    issue_rows = "".join(
        f"<tr><td data-s='{SEV_ORDER[r['severity']]}'>{_pill(r['severity'], 'na')}</td>"
        f"<td>{_pill(r['status'], STATUS_CLASS[r['status']])}</td><td><code>{_e(r['rule_id'])}</code></td>"
        f"<td><strong>{_e(r['title'])}</strong><br>{_e(r['message'])}"
        f"{'<br><span class=muted>Remedy: ' + _e(r['remedy']) + '</span>' if r.get('remedy') else ''}"
        f"{_evidence(r)}<div class='muted'>Reproduce: <code>{_e(r['reproduce']['engine'])}</code><br>"
        f"Independently: <code>{_e(r['reproduce']['independent'])}</code></div></td></tr>" for r in issues)
    all_rows = "".join(
        f"<tr data-st='{_e(r['status'])}'><td><code>{_e(r['rule_id'])}</code></td><td>{_e(r['axis'])}</td>"
        f"<td>{_pill(r['status'], STATUS_CLASS[r['status']])}</td><td>{_e(r['title'])}<br>"
        f"<span class='muted'>{_e(r.get('reason') or r['message'])}</span></td></tr>" for r in rep["results"])
    nt = rep["coverage"]["not_tested"]
    nt_rows = "".join(f"<li><code>{_e(x['rule_id'])}</code> {_e(x['title'])} <span class='muted'>"
                      f"({_e(x['reason'])})</span></li>" for x in nt)
    layers = "".join(f"<li><strong>{_e(k)}</strong> {_e(x['name'])}: {_e(x['status'])}</li>"
                     for k, x in rep["coverage"]["layers"].items())
    lim = "".join(f"<li>{_e(x)}</li>" for x in rep["limitations"])
    inv = _e(json.dumps(rep["inventory"], indent=2, sort_keys=True, ensure_ascii=False))
    counts = " · ".join(f"{_e(k)} {n}" for k, n in rep["counts"].items())
    fix = _fix_plan(rep.get("fix_plan"))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{_e(title)}</title><style>{CSS}</style></head>
<body><main>
<h1>{_e(inp['file_name'])}</h1>
<div class="muted">SHA-256 <code>{_e(inp['sha256'])}</code> · {inp['size_bytes']} bytes · profile
<code>{_e(rep['profile']['id'])} v{_e(rep['profile']['version'])}</code> · engine {_e(rep['engine']['version'])} ·
rules {_e(rep['engine']['rule_catalog_version'])}</div>
<div class="banner">{_pill(v['overall'], VERDICT_CLASS.get(v['overall'], 'na'), True)}
<span class="muted">full verification: {'yes' if v['full_verification'] else 'no'}</span>
<p>{_e(v['statement'])}</p><div class="muted">{counts}</div></div>
<h2>Verdict by axis</h2><div class="axes">{axes}</div>
<h2>Findings needing attention ({len(issues)})</h2>
{'<p class=muted>None.</p>' if not issues else f'<div class="tablewrap"><table class="stack"><thead><tr><th data-k="0">Severity</th><th data-k="1">Status</th><th data-k="2">Rule</th><th>Finding and evidence</th></tr></thead><tbody>{issue_rows}</tbody></table></div>'}
{fix}
<h2>Not tested ({len(nt)})</h2><ul>{nt_rows or '<li class=muted>Nothing.</li>'}</ul>
<h2>All rules</h2><div class="controls"><label><input type="checkbox" id="flt"> hide PASS and NOT_APPLICABLE</label></div>
<div class="tablewrap"><table id="all" class="stack"><thead><tr><th data-k="0">Rule</th><th data-k="1">Axis</th><th data-k="2">Status</th>
<th>Title / reason</th></tr></thead><tbody>{all_rows}</tbody></table></div>
<h2>Coverage by layer</h2><ul>{layers}</ul>
<h2>Limitations</h2><ul>{lim}</ul>
<h2>Inventory</h2><details><summary>Show inventory JSON</summary><pre><code>{inv}</code></pre></details>
</main><script>{JS}</script></body></html>
"""


def render_csv(rep: dict[str, Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["file", "sha256", "rule_id", "status", "severity", "axis", "title", "message", "evidence_count",
                "first_location", "first_observed", "reproduce"])
    for r in rep["results"]:
        if r["status"] not in ISSUE_STATUSES + ("NOT_TESTED",):
            continue
        ev = r.get("evidence", [])
        first = ev[0] if ev else {}
        w.writerow([rep["input"]["file_name"], rep["input"]["sha256"], r["rule_id"], r["status"], r["severity"],
                    r["axis"], r["title"], r.get("reason") or r["message"], len(ev),
                    json.dumps(first.get("location", {}), sort_keys=True) if first else "",
                    str(first.get("observed", "")) if first else "", r["reproduce"]["engine"]])
    return buf.getvalue()
