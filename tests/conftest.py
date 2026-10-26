from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from eae.orchestrator import AuditOutcome  # noqa: E402
from eae.profiles import load_profile, parse_profile  # noqa: E402
from eae.runner import audit_in_process  # noqa: E402


def run_bytes(tmp_path: Path, data: bytes, name: str = "model.xlsx", profile: str = "package",
              **kw) -> AuditOutcome:
    p = tmp_path / name
    p.write_bytes(data)
    prof = load_profile(profile) if isinstance(profile, str) else profile
    return audit_in_process(str(p), prof, kw.get("only"), kw.get("waivers", []))


def statuses(o: AuditOutcome) -> dict[str, str]:
    return {m.id: r.status.value for m, r in o.results}


def custom_profile(**overrides):
    import json
    raw = json.loads((ROOT / "src/eae/profile_data/package.json").read_text())
    limits = overrides.pop("limits", None)
    raw.update(overrides)
    if limits:
        raw["limits"] = limits
    return parse_profile(raw)


@pytest.fixture
def audit(tmp_path):
    def _run(data: bytes, name: str = "model.xlsx", profile="package", **kw):
        return run_bytes(tmp_path, data, name, profile, **kw)
    return _run
