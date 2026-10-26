"""Core data model: statuses, severities, evidence, rule results and verdicts.

The model enforces the engine's central honesty invariants at construction time:

* a result that reports a problem (FAIL, WARN, REVIEW_REQUIRED) must carry at least one piece of evidence;
* a result that could not establish an answer (NOT_TESTED, INCONCLUSIVE, ERROR_DURING_TEST, NOT_APPLICABLE)
  must carry a reason;
* an ACCEPTED_EXCEPTION must keep the original status and the waiver that changed it.

Violations raise ``ResultInvariantError``; the orchestrator converts such a rule into ERROR_DURING_TEST rather than
letting an unsupported finding (or an unexplained gap) reach the report.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    WARN = "WARN"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    NOT_TESTED = "NOT_TESTED"
    ERROR_DURING_TEST = "ERROR_DURING_TEST"
    ACCEPTED_EXCEPTION = "ACCEPTED_EXCEPTION"


PROBLEM_STATUSES = {Status.FAIL, Status.WARN, Status.REVIEW_REQUIRED}
REASON_STATUSES = {Status.NOT_TESTED, Status.INCONCLUSIVE, Status.ERROR_DURING_TEST, Status.NOT_APPLICABLE}


class Severity(str, Enum):
    BLOCKER = "BLOCKER"
    CRITICAL = "CRITICAL"
    MAJOR = "MAJOR"
    MINOR = "MINOR"
    INFO = "INFO"


class Confidence(str, Enum):
    HIGH = "HIGH"        # deterministic structural fact, independently reproducible
    MEDIUM = "MEDIUM"    # deterministic detection, interpretation may depend on context
    LOW = "LOW"          # heuristic signal only


class Axis(str, Enum):
    """Orthogonal verdict axes. There is deliberately no combined quality score."""
    SECURITY = "security"
    TECHNICAL = "technical"
    NUMERICAL = "numerical"
    FINANCIAL = "financial"
    SOURCING = "sourcing"
    SUBMISSION = "submission"
    PROVENANCE = "provenance"
    USER_EXPERIENCE = "user_experience"


class Verdict(str, Enum):
    """Verdict for an axis or for the run as a whole.

    INCOMPLETE means nothing failed among the tests that ran, but required coverage is missing, so the result must not
    be read as a pass. PASS is only produced when every required axis ran every applicable rule.
    """
    FAIL = "FAIL"
    ERROR_DURING_TEST = "ERROR_DURING_TEST"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INCONCLUSIVE = "INCONCLUSIVE"
    INCOMPLETE = "INCOMPLETE"
    NOT_TESTED = "NOT_TESTED"
    PASS_WITH_WARNINGS = "PASS_WITH_WARNINGS"
    PASS = "PASS"


class ResultInvariantError(ValueError):
    pass


@dataclass(frozen=True)
class Evidence:
    """One independently checkable observation.

    ``location`` uses package coordinates: ``part`` (ZIP entry / OPC part name), and optionally ``byte_offset`` (into
    the original file), ``entry_index`` (central-directory index), ``line``/``column`` (XML position),
    ``relationship_id`` or ``cell``.
    """
    kind: str
    location: dict[str, Any]
    observed: Any
    expected: Any = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "location": dict(sorted(self.location.items())),
                             "observed": self.observed}
        if self.expected is not None:
            d["expected"] = self.expected
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class Waiver:
    rule_id: str
    file_sha256: str
    reason: str
    approver: str
    expires: str           # ISO date, inclusive
    scope: str = ""        # optional: restrict to evidence whose part equals this value

    def to_dict(self) -> dict[str, Any]:
        return {"rule_id": self.rule_id, "file_sha256": self.file_sha256, "reason": self.reason,
                "approver": self.approver, "expires": self.expires, "scope": self.scope}


@dataclass
class RuleResult:
    rule_id: str
    status: Status
    message: str
    evidence: list[Evidence] = field(default_factory=list)
    reason: str = ""
    severity: Severity | None = None          # filled from the rule / profile if None
    confidence: Confidence | None = None
    original_status: Status | None = None     # set when a waiver turns a problem into ACCEPTED_EXCEPTION
    waiver: Waiver | None = None
    evidence_truncated: int = 0               # number of evidence items omitted for size
    # every item before the report's cap (kept in memory for `eae fix`, never serialised)
    evidence_full: list[Evidence] | None = field(default=None, repr=False, compare=False)

    def all_evidence(self) -> list[Evidence]:
        return self.evidence_full if self.evidence_full is not None else self.evidence

    def __post_init__(self) -> None:
        self.status = Status(self.status)
        self.validate()

    def validate(self) -> None:
        if self.status in PROBLEM_STATUSES and not self.evidence:
            raise ResultInvariantError(f"{self.rule_id}: {self.status.value} without evidence is not allowed")
        if self.status in REASON_STATUSES and not self.reason.strip():
            raise ResultInvariantError(f"{self.rule_id}: {self.status.value} requires a reason")
        if self.status is Status.ACCEPTED_EXCEPTION and (self.waiver is None or self.original_status is None):
            raise ResultInvariantError(f"{self.rule_id}: ACCEPTED_EXCEPTION requires the waiver and original status")
        if not self.message.strip():
            raise ResultInvariantError(f"{self.rule_id}: empty message")
