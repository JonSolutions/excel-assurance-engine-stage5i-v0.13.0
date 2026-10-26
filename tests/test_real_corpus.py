"""Real-world workbooks (Apache POI test data, mostly saved by Microsoft Excel): reviewed verdicts must not drift."""
import dataclasses
import hashlib
import json

import pytest
from conftest import ROOT

from eae import libreoffice as LO
from eae.profiles import load_profile
from eae.runner import audit_in_process

CORPUS = ROOT / "fixtures" / "real" / "apache-poi"
EXPECT = json.loads((CORPUS / "expectations.json").read_text())
# Verdicts are pinned without the optional second engine so they do not depend on what is installed.
PROFILE = dataclasses.replace(load_profile(EXPECT["profile"]), **EXPECT["profile_overrides"])


@pytest.mark.parametrize("name", sorted(EXPECT["files"]))
def test_real_file_verdict(name):
    exp = EXPECT["files"][name]
    path = CORPUS / name
    assert hashlib.sha256(path.read_bytes()).hexdigest() == exp["sha256"], "corpus file changed"
    o = audit_in_process(str(path), PROFILE, None, [])
    flagged = sorted(m.id for m, r in o.results if r.status.value in ("FAIL", "WARN", "REVIEW_REQUIRED",
                                                                      "INCONCLUSIVE"))
    assert not any(r.status.value == "ERROR_DURING_TEST" for _, r in o.results)
    assert (o.overall.value, flagged) == (exp["overall"], exp["flagged_rules"]), exp.get("note", "")


def test_unflagged_real_files_are_the_majority():
    files = EXPECT["files"].values()
    assert sum(1 for f in files if f["overall"] == "PASS") >= 50


def test_every_flagged_real_file_has_a_review_note():
    missing = [n for n, f in EXPECT["files"].items() if f["flagged_rules"] and not f.get("note")]
    assert not missing, f"flagged real files need a reviewed note: {missing}"


LO_FILES = sorted(n for n, e in EXPECT["files"].items()
                  if e["e_rec_001_with_libreoffice"] not in ("NOT_APPLICABLE", "NOT_TESTED"))


@pytest.mark.skipif(LO.find_soffice() is None, reason="LibreOffice not installed")
@pytest.mark.parametrize("name", LO_FILES)
def test_real_file_recalculation_with_libreoffice(name):
    """E-REC-001 with the second engine: never a FAIL or REVIEW on these Excel-saved files (Excel's own values)."""
    o = audit_in_process(str(CORPUS / name), load_profile(EXPECT["profile"]), None, [])
    r = dict((m.id, r) for m, r in o.results)["E-REC-001"]
    assert r.status.value == EXPECT["files"][name]["e_rec_001_with_libreoffice"], r.message
