"""Deterministic CI/test failure triage with explicit UNKNOWN state.

Categories:
    NONE | INFRA_FLAKY | BASELINE_BROKEN | PRODUCT_DEFECT | UNKNOWN | CANCELLED | SUPERSEDED
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TriageDecision:
    status: str  # PASSED | FAILED | CANCELLED | SUPERSEDED | UNKNOWN
    category: str
    rerun_allowed: bool
    reason: str

    def to_contract_dict(self, rerun_count: int = 0) -> dict[str, Any]:
        return {
            "status": self.status,
            "category": self.category,
            "rerun_count": rerun_count,
            "source": "control_plane",
        }


_INFRA_SIGNATURES = (
    "connection reset by peer",
    "502 bad gateway",
    "503 service unavailable",
    "runner lost communication",
    "failed to pull image",
    "temporary failure in name resolution",
)

_PRODUCT_SIGNATURES = (
    "assertionerror",
    "syntaxerror",
    "typeerror",
    "importerror",
    "modulenotfounderror",
    "tsc error ts",
    "failed tests",
)


def classify_ci_failure(
    *,
    exit_code: int,
    log_text: str,
    cancelled: bool = False,
    superseded: bool = False,
    baseline_also_failed: bool | None = None,
    rerun_count: int = 0,
    max_flaky_reruns: int = 1,
) -> TriageDecision:
    """Deterministically classify a CI result; ambiguous timeouts/OOM stay UNKNOWN (never auto-green)."""
    if superseded:
        return TriageDecision("SUPERSEDED", "SUPERSEDED", False, "superseded by newer candidate or deployment")
    if cancelled:
        return TriageDecision("CANCELLED", "CANCELLED", False, "workflow cancelled")
    if exit_code == 0:
        return TriageDecision("PASSED", "NONE", False, "checks passed")
    if baseline_also_failed is True:
        return TriageDecision("FAILED", "BASELINE_BROKEN", False, "same failing check reproduces on base_sha")

    lower = log_text.lower()
    if any(sig in lower for sig in _PRODUCT_SIGNATURES) and any(sig in lower for sig in _INFRA_SIGNATURES):
        return TriageDecision("UNKNOWN", "UNKNOWN", False, "conflicting product and infrastructure signals")
    if any(sig in lower for sig in _PRODUCT_SIGNATURES):
        return TriageDecision("FAILED", "PRODUCT_DEFECT", False, "deterministic compile/test assertion failure")
    if any(sig in lower for sig in _INFRA_SIGNATURES):
        can_rerun = rerun_count < max_flaky_reruns
        return TriageDecision(
            "FAILED",
            "INFRA_FLAKY" if can_rerun else "UNKNOWN",
            can_rerun,
            "recognized runner/network infrastructure error" if can_rerun else "infra rerun budget exhausted",
        )

    # Ambiguous failures (e.g. generic timeout, OOM killed, unknown exit) remain UNKNOWN.
    return TriageDecision("UNKNOWN", "UNKNOWN", False, f"unclassified failure (exit_code={exit_code})")
