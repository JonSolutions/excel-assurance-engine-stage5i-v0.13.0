"""Rule registry with stable IDs and full rule metadata.

Rule IDs are permanent: a rule may be deprecated, never renumbered or reused. ID format is
``<layer>-<area>-<nnn>`` where layer is the inspection layer A..K from the master specification.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable

from .models import Axis, Confidence, RuleResult, Severity

if TYPE_CHECKING:  # pragma: no cover
    from .context import AuditContext

RULE_CATALOG_VERSION = "2026.10.10"

LAYERS = {
    "A": "Safe upload / packaging",
    "B": "Format, schema and relationships",
    "C": "Workbook structure and features",
    "D": "Calculation and static formula graph",
    "E": "Independent recalculation and round-trip",
    "F": "Financial, accounting and quantitative",
    "G": "Source, provenance and authorship policy",
    "H": "Usability, accessibility and presentation",
    "I": "Security and privacy",
    "J": "Cross-engine and performance",
    "K": "Evidence, reporting and human review",
}


@dataclass(frozen=True)
class RuleMeta:
    id: str
    title: str
    layer: str
    axis: Axis
    category: str
    severity: Severity
    confidence: Confidence
    rationale: str
    detection: str
    remedy: str
    references: tuple[str, ...] = ()
    applicability: str = "All OOXML spreadsheet packages"
    false_positives: str = ""
    remedy_risk: str = ""
    ground_truth: str = ""
    follow_up: str = ""
    reviewer_effort: str = ""
    reproduce: str = "eae audit {file} --only {rule_id}"
    needs: tuple[str, ...] = ()
    version: str = "1.0"
    implemented: bool = True

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["axis"] = self.axis.value
        d["severity"] = self.severity.value
        d["confidence"] = self.confidence.value
        d["references"] = list(self.references)
        d["needs"] = list(self.needs)
        d.pop("reproduce")
        d["reproduce_template"] = self.reproduce
        return d


RuleFn = Callable[["AuditContext", RuleMeta], Iterable[RuleResult] | RuleResult]


@dataclass
class _Registry:
    rules: dict[str, tuple[RuleMeta, RuleFn | None]] = field(default_factory=dict)

    def add(self, meta: RuleMeta, fn: RuleFn | None) -> None:
        if meta.id in self.rules:
            raise ValueError(f"duplicate rule id {meta.id}")
        if meta.layer not in LAYERS:
            raise ValueError(f"{meta.id}: unknown layer {meta.layer}")
        if not meta.id.startswith(meta.layer + "-"):
            raise ValueError(f"{meta.id}: id must start with its layer letter")
        self.rules[meta.id] = (meta, fn)

    def get(self, rule_id: str) -> tuple[RuleMeta, RuleFn | None]:
        return self.rules[rule_id]

    def all(self) -> list[tuple[RuleMeta, RuleFn | None]]:
        return [self.rules[k] for k in sorted(self.rules)]


REGISTRY = _Registry()


def rule(**kwargs: Any) -> Callable[[RuleFn], RuleFn]:
    """Decorator registering an implemented rule."""
    def deco(fn: RuleFn) -> RuleFn:
        REGISTRY.add(RuleMeta(**kwargs), fn)
        return fn
    return deco


def declare_unimplemented(**kwargs: Any) -> None:
    """Register a capability that is known to be required but is not implemented in this build.

    It always reports NOT_TESTED with an explicit reason, so the gap is visible in every report.
    """
    kwargs.setdefault("implemented", False)
    REGISTRY.add(RuleMeta(**kwargs), None)


def load_all() -> _Registry:
    from . import rules  # noqa: F401  (import side effect registers every rule)
    return REGISTRY


def catalog() -> list[dict[str, Any]]:
    load_all()
    return [m.to_dict() for m, _ in REGISTRY.all()]
