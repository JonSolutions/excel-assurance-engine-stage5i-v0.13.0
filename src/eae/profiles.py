"""Policy-as-code profiles. A profile is versioned JSON; unknown keys are rejected so typos cannot weaken a policy."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .limits import Limits
from .models import Axis, Severity

PROFILE_DIR = Path(__file__).resolve().parent / "profile_data"

_KEYS = {"category", "id", "version", "description", "required_axes", "macros", "external_links", "supported_extensions",
         "disabled_rules", "severity_overrides", "accepted_not_tested", "limits", "scope_statement", "privacy",
         "precision_as_displayed", "submission", "sheet_roles", "second_engine",
         "compat_target"}
SHEET_ROLES = ("input", "calculation", "output", "data", "documentation", "mixed", "empty")
SUBMISSION_KEYS = {"max_file_bytes": int, "min_worksheets": int, "min_formula_cells": int,
                   "require_formula_caches": bool, "forbid_hidden_sheets": bool, "forbid_very_hidden_sheets": bool}


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    id: str
    version: str
    description: str
    required_axes: tuple[Axis, ...]
    macros: str = "fail"                    # fail | review   (macro-enabled formats)
    external_links: str = "warn"            # fail | warn | review
    supported_extensions: tuple[str, ...] = (".xlsx", ".xlsm", ".xltx", ".xltm")
    disabled_rules: tuple[str, ...] = ()
    severity_overrides: dict[str, Severity] = field(default_factory=dict)
    accepted_not_tested: tuple[str, ...] = ()
    limits: Limits = field(default_factory=Limits)
    scope_statement: str = ""
    privacy: str = "standard"               # standard | strict
    precision_as_displayed: str = "warn"    # warn | fail
    submission: dict[str, Any] = field(default_factory=dict)
    sheet_roles: dict[str, str] = field(default_factory=dict)   # sheet name -> declared role (overrides discovery)
    second_engine: str = "libreoffice"      # libreoffice | off   (cross-checking recalculation, used if installed)
    compat_target: str = ""                 # oldest Excel version the workbook must work in (J-CMP-001); "" = none
    sha256: str = ""
    category: str = "auto"                  # model category (eae.categories); auto = detect, Other when unsure

    def summary(self) -> dict[str, Any]:
        return {"id": self.id, "version": self.version, "sha256": self.sha256, "submission": dict(self.submission),
                "required_axes": [a.value for a in self.required_axes],
                "accepted_not_tested": list(self.accepted_not_tested),
                "disabled_rules": list(self.disabled_rules), "scope_statement": self.scope_statement,
                "sheet_roles": dict(sorted(self.sheet_roles.items())), "second_engine": self.second_engine,
                "compat_target": self.compat_target, "category": self.category}


def parse_profile(raw: dict[str, Any], sha256: str = "") -> Profile:
    if not isinstance(raw, dict):
        raise ProfileError("profile must be a JSON object")
    unknown = set(raw) - _KEYS
    if unknown:
        raise ProfileError(f"unknown profile keys: {sorted(unknown)}")
    for k in ("id", "version", "description", "required_axes"):
        if k not in raw:
            raise ProfileError(f"missing required key '{k}'")
    try:
        axes = tuple(Axis(a) for a in raw["required_axes"])
    except ValueError as exc:
        raise ProfileError(f"invalid axis: {exc}") from None
    if raw.get("macros", "fail") not in ("fail", "review"):
        raise ProfileError("macros must be 'fail' or 'review'")
    if raw.get("external_links", "warn") not in ("fail", "warn", "review"):
        raise ProfileError("external_links must be 'fail', 'warn' or 'review'")
    if raw.get("privacy", "standard") not in ("standard", "strict"):
        raise ProfileError("privacy must be 'standard' or 'strict'")
    if raw.get("second_engine", "libreoffice") not in ("libreoffice", "off"):
        raise ProfileError("second_engine must be 'libreoffice' or 'off'")
    from .functions import EXCEL_VERSIONS
    if raw.get("compat_target", "") not in ("", *EXCEL_VERSIONS):
        raise ProfileError(f"compat_target must be one of {list(EXCEL_VERSIONS)}")
    if raw.get("precision_as_displayed", "warn") not in ("warn", "fail"):
        raise ProfileError("precision_as_displayed must be 'warn' or 'fail'")
    sub = raw.get("submission", {})
    if not isinstance(sub, dict):
        raise ProfileError("submission must be an object")
    for k, v in sub.items():
        if k not in SUBMISSION_KEYS:
            raise ProfileError(f"unknown submission constraint '{k}'; supported: {sorted(SUBMISSION_KEYS)}")
        if type(v) is not SUBMISSION_KEYS[k]:
            raise ProfileError(f"submission.{k} must be {SUBMISSION_KEYS[k].__name__}")
    roles = raw.get("sheet_roles", {})
    if not isinstance(roles, dict) or any(not isinstance(k, str) or v not in SHEET_ROLES for k, v in roles.items()):
        raise ProfileError(f"sheet_roles must map sheet names to one of {list(SHEET_ROLES)}")
    try:
        sev = {k: Severity(v) for k, v in raw.get("severity_overrides", {}).items()}
    except ValueError as exc:
        raise ProfileError(f"invalid severity: {exc}") from None
    try:
        limits = Limits.from_dict(raw.get("limits", {}))
    except (TypeError, ValueError) as exc:
        raise ProfileError(str(exc)) from None
    from .registry import REGISTRY, load_all
    load_all()
    for key in ("disabled_rules", "accepted_not_tested"):
        for rid in raw.get(key, []):
            if rid not in REGISTRY.rules:
                raise ProfileError(f"{key}: unknown rule id {rid}")
    for rid in sev:
        if rid not in REGISTRY.rules:
            raise ProfileError(f"severity_overrides: unknown rule id {rid}")
    exts = tuple(e.lower() for e in raw.get("supported_extensions", Profile.__dataclass_fields__[
        "supported_extensions"].default))
    return Profile(id=raw["id"], version=str(raw["version"]), description=raw["description"], required_axes=axes,
                   macros=raw.get("macros", "fail"), external_links=raw.get("external_links", "warn"),
                   supported_extensions=exts, disabled_rules=tuple(raw.get("disabled_rules", [])),
                   severity_overrides=sev, accepted_not_tested=tuple(raw.get("accepted_not_tested", [])),
                   limits=limits, scope_statement=raw.get("scope_statement", ""),
                   privacy=raw.get("privacy", "standard"),
                   precision_as_displayed=raw.get("precision_as_displayed", "warn"), submission=dict(sub),
                   sheet_roles=dict(roles), second_engine=raw.get("second_engine", "libreoffice"),
                   compat_target=raw.get("compat_target", ""), sha256=sha256,
                   category=_category(raw.get("category", "auto")))


def _category(name) -> str:
    from .categories import resolve
    try:
        return resolve(str(name))
    except ValueError as exc:
        raise ProfileError(str(exc)) from None


CATEGORY_SEP = "#category="


def with_category(profile_ref: str, category: str | None) -> str:
    """A profile reference that also carries a model category (passed as text to isolated workers)."""
    if not category:
        return profile_ref
    _category(category)                      # reject an unknown category before any work starts
    return profile_ref.split(CATEGORY_SEP)[0] + CATEGORY_SEP + category


def load_profile(name_or_path: str) -> Profile:
    name_or_path, _, cat = name_or_path.partition(CATEGORY_SEP)
    prof = _load_profile(name_or_path)
    if cat:
        import dataclasses
        prof = dataclasses.replace(prof, category=_category(cat))
    return prof


def _load_profile(name_or_path: str) -> Profile:
    p = Path(name_or_path)
    if not p.suffix:
        p = PROFILE_DIR / f"{name_or_path}.json"
    if not p.is_file():
        available = sorted(x.stem for x in PROFILE_DIR.glob("*.json"))
        raise ProfileError(f"profile '{name_or_path}' not found; built-in profiles: {available}")
    data = p.read_bytes()
    try:
        raw = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProfileError(f"{p}: invalid JSON: {exc}") from None
    return parse_profile(raw, hashlib.sha256(data).hexdigest())


def builtin_profiles() -> list[str]:
    return sorted(x.stem for x in PROFILE_DIR.glob("*.json"))
