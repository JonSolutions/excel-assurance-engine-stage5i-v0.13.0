"""Audit context: intake snapshot, profile, and lazily-built facts shared by rules.

A fact is built once by a provider. If the provider cannot build it for a known reason (for example the file is
encrypted, or the ZIP central directory is unreadable) the fact is *unavailable* and every rule that needs it is
reported NOT_TESTED with that reason. If the provider crashes, dependent rules are ERROR_DURING_TEST: a pipeline error
is never allowed to look like a pass.
"""
from __future__ import annotations

import os
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from . import memstat
from .intake import Intake
from .limits import Limits
from .models import Evidence, RuleResult, Status
from .profiles import Profile
from .registry import RuleMeta


class FactUnavailable(Exception):
    """Raised by a provider when a fact cannot be built for a known, reportable reason."""


@dataclass
class Fact:
    value: Any = None
    state: str = "ok"          # ok | unavailable | error
    reason: str = ""


@dataclass
class AuditContext:
    intake: Intake
    profile: Profile
    providers: dict[str, Callable[["AuditContext"], Any]]
    facts: dict[str, Fact] = field(default_factory=dict)
    deadline: float = 0.0

    @property
    def limits(self) -> Limits:
        return self.profile.limits

    def fact(self, name: str) -> Fact:
        if name not in self.facts:
            provider = self.providers[name]
            t0 = memstat.enter(f"building '{name}'")
            try:
                if os.environ.get("EAE_TEST_MEMORY_ERROR_IN") == name:
                    # Test hook: simulate running out of memory in this stage (it can only make a run fail).
                    raise MemoryError(f"simulated by EAE_TEST_MEMORY_ERROR_IN={name}")
                self.facts[name] = Fact(provider(self))
                memstat.record(f"build {name}", t0)
            except FactUnavailable as exc:
                self.facts[name] = Fact(None, "unavailable", str(exc))
            except MemoryError:
                raise                 # the worker reports which stage ran out of memory and falls back
            except Exception as exc:  # noqa: BLE001 - isolate any provider failure
                tb = traceback.format_exception_only(type(exc), exc)[-1].strip()
                self.facts[name] = Fact(None, "error", f"provider '{name}' crashed: {tb}")
        return self.facts[name]

    def get(self, name: str) -> Any:
        f = self.fact(name)
        if f.state != "ok":
            raise FactUnavailable(f.reason)
        return f.value

    def time_left(self) -> float:
        return self.deadline - time.monotonic()

    # convenience constructors used by rules -------------------------------------------------------------------
    @staticmethod
    def passed(meta: RuleMeta, message: str, evidence: list[Evidence] | None = None) -> RuleResult:
        return RuleResult(meta.id, Status.PASS, message, evidence or [])

    @staticmethod
    def make(meta: RuleMeta, status: Status, message: str, evidence: list[Evidence] | None = None,
             reason: str = "") -> RuleResult:
        return RuleResult(meta.id, status, message, evidence or [], reason=reason)

    @staticmethod
    def not_applicable(meta: RuleMeta, reason: str) -> RuleResult:
        return RuleResult(meta.id, Status.NOT_APPLICABLE, reason, reason=reason)

    @staticmethod
    def not_tested(meta: RuleMeta, reason: str) -> RuleResult:
        return RuleResult(meta.id, Status.NOT_TESTED, f"Not tested: {reason}", reason=reason)
