"""Tribunal verdict aggregation, rebuttal ruling checks, and oscillation detection."""

from __future__ import annotations

from typing import Any

from gateforge.contracts.schemas import validate_verification_verdict
from gateforge.core.redactor import redact_obj
from gateforge.core.store import utc_now_iso


def detect_code_oscillation(
    *,
    current_diff_sha256: str,
    prior_handoffs: list[dict[str, Any]],
    current_human_authored: bool = False,
    triggered_by_infra_rerun: bool = False,
) -> bool:
    """Detect repeated identical diff hashes while excluding human commits and infra-flaky reruns."""
    if current_human_authored or triggered_by_infra_rerun:
        return False
    seen = {
        h["candidate"]["canonical_diff_sha256"]
        for h in prior_handoffs
        if not h.get("human_authored", False) and h.get("candidate", {}).get("canonical_diff_sha256")
    }
    return current_diff_sha256 in seen


def build_verdict(
    *,
    verdict_id: str,
    run_id: str,
    round_num: int,
    bound_candidate_id: str,
    ci_triage: dict[str, Any],
    findings: list[dict[str, Any]],
    oscillation_detected: bool,
    total_files: int = 0,
    reviewed_files: int = 0,
    batched: bool = False,
    crossproof_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble and validate verification_verdict.v1 from control-plane & reviewer facts."""
    ci_cat = ci_triage.get("category")
    ci_status = ci_triage.get("status")

    unresolved_blocking = [
        f
        for f in findings
        if f.get("severity") == "blocking"
    ]
    escalated = [f for f in unresolved_blocking if f.get("grounding_status") == "escalated_human"]
    crossproof_failed = isinstance(crossproof_evidence, dict) and crossproof_evidence.get("ok") is False

    incomplete = (type(total_files) is not int or type(reviewed_files) is not int
                  or total_files <= 0 or reviewed_files != total_files)
    if any("rebuttal_ruling" in f for f in findings):
        decision = "ARBITRATION_REQUIRED"
    elif incomplete or ci_cat == "INFRA_FLAKY":
        decision = "BLOCKED"
    elif oscillation_detected or escalated:
        decision = "ARBITRATION_REQUIRED"
    elif (
        crossproof_failed
        or ci_cat in {"BASELINE_BROKEN", "UNKNOWN", "CANCELLED", "SUPERSEDED"}
        or ci_status in {"UNKNOWN", "CANCELLED", "SUPERSEDED"}
    ):
        decision = "BLOCKED"
    elif ci_cat == "PRODUCT_DEFECT" or ci_status == "FAILED" or unresolved_blocking:
        decision = "CHANGES_REQUESTED"
    else:
        decision = "UPHELD"

    verdict: dict[str, Any] = {
        "schema_version": "verification_verdict.v1",
        "verdict_id": verdict_id,
        "run_id": run_id,
        "created_at": utc_now_iso(),
        "round": round_num,
        "bound_candidate_id": bound_candidate_id,
        "ci_triage": ci_triage,
        "review_coverage": {
            "total_files": total_files,
            "reviewed_files": reviewed_files,
            "batched": batched,
        },
        "findings": findings,
        "oscillation_detected": oscillation_detected,
        "tribunal_decision": decision,
    }
    if crossproof_evidence is not None:
        verdict["crossproof_evidence"] = redact_obj(crossproof_evidence)
    return validate_verification_verdict(verdict)
