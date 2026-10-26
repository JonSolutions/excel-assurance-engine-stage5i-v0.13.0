"""Re-record reviewed verdicts for the real-file corpus. Run only after reviewing every changed verdict by hand;
notes are preserved and must explain each flagged file.

Verdicts are recorded with the second engine off (so the pinned verdicts do not depend on what is installed);
E-REC-001 with LibreOffice is recorded separately when LibreOffice is available."""
import dataclasses
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from eae import libreoffice as LO  # noqa: E402
from eae.profiles import load_profile  # noqa: E402
from eae.runner import audit_in_process  # noqa: E402

corpus = ROOT / "fixtures" / "real" / "apache-poi"
path = corpus / "expectations.json"
prev_doc = json.loads(path.read_text()) if path.exists() else {}
old = prev_doc.get("files", {})
overrides = {"second_engine": "off"}
base = load_profile("package")
prof = dataclasses.replace(base, **overrides)
with_lo = LO.find_soffice() is not None
out = {}
for f in sorted(corpus.glob("*.xls*")):
    o = audit_in_process(str(f), prof, None, [])
    flagged = sorted(m.id for m, r in o.results if r.status.value in ("FAIL", "WARN", "REVIEW_REQUIRED",
                                                                      "INCONCLUSIVE"))
    entry = {"sha256": hashlib.sha256(f.read_bytes()).hexdigest(), "overall": o.overall.value,
             "flagged_rules": flagged}
    prev = old.get(f.name, {})
    if prev.get("note"):
        entry["note"] = prev["note"]
    if with_lo:
        o2 = audit_in_process(str(f), base, None, [])
        entry["e_rec_001_with_libreoffice"] = dict((m.id, r) for m, r in o2.results)["E-REC-001"].status.value
    elif "e_rec_001_with_libreoffice" in prev:
        entry["e_rec_001_with_libreoffice"] = prev["e_rec_001_with_libreoffice"]
    if prev and (prev.get("overall"), prev.get("flagged_rules"), prev.get("e_rec_001_with_libreoffice")) != \
            (entry["overall"], flagged, entry.get("e_rec_001_with_libreoffice")):
        print(f"CHANGED {f.name}: {prev.get('overall')} {prev.get('flagged_rules')} "
              f"{prev.get('e_rec_001_with_libreoffice')} -> {entry['overall']} {flagged} "
              f"{entry.get('e_rec_001_with_libreoffice')}")
    out[f.name] = entry
doc = {"profile": "package", "profile_overrides": overrides, "files": out,
       "libreoffice_note": prev_doc.get("libreoffice_note", "")}
path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
