"""3 versioned core contracts with strict fail-closed validation.

Core contracts:
  1. task_contract.v1       (no candidate_id; SCOUT stage has no code candidate yet)
  2. execution_handoff.v1   (separates control_plane_facts from executor_claims)
  3. verification_verdict.v1
"""

from __future__ import annotations

import hashlib
import re
import json
from dataclasses import dataclass, field
from typing import Any

from gateforge.core.store import utc_now_iso

VALID_TIERS = frozenset({"S", "M", "L"})
VALID_RISKS = frozenset({"normal", "high"})
VALID_TRACKS = frozenset({"fast", "standard", "heavy"})
VALID_TASK_KINDS = frozenset({"feature", "bugfix", "refactor", "chore", "hotfix"})
VALID_VERIFY_TYPES = frozenset({"automated", "staging_verify", "manual"})
VALID_VERIFICATION_MODES = frozenset({"local_unit", "bind_mount", "immutable_image"})
VALID_TRIAGE_CATEGORIES = frozenset(
    {"NONE", "INFRA_FLAKY", "BASELINE_BROKEN", "PRODUCT_DEFECT", "UNKNOWN", "CANCELLED", "SUPERSEDED"}
)
VALID_CI_STATUSES = frozenset({"PASSED", "FAILED", "CANCELLED", "SUPERSEDED", "UNKNOWN"})
VALID_GROUNDING_STATUSES = frozenset({"grounded", "ungrounded", "needs_evidence", "escalated_human"})
VALID_SEVERITIES = frozenset({"blocking", "warning", "info"})
VALID_REBUTTAL_RULINGS = frozenset({"DISMISSED", "UPHELD"})
VALID_TRIBUNAL_DECISIONS = frozenset({"UPHELD", "CHANGES_REQUESTED", "ARBITRATION_REQUIRED", "BLOCKED"})


class ContractValidationError(ValueError):
    """Raised when a contract is malformed or contains unknown security/gate enum values."""


def compute_candidate_id(
    *,
    base_sha: str,
    head_sha: str,
    merge_tree_sha: str,
    canonical_diff_sha256: str,
) -> str:
    """Compute a deterministic unified candidate_id binding base, head, merge tree, and canonical diff."""
    for name, val in (
        ("base_sha", base_sha),
        ("head_sha", head_sha),
        ("merge_tree_sha", merge_tree_sha),
        ("canonical_diff_sha256", canonical_diff_sha256),
    ):
        if not val or not isinstance(val, str):
            raise ContractValidationError(f"{name} must be a non-empty string")
    payload = f"{base_sha}:{head_sha}:{merge_tree_sha}:{canonical_diff_sha256}".encode("utf-8")
    return "cand_" + hashlib.sha256(payload).hexdigest()[:24]


def canonical_diff_hash(diff_text: str) -> str:
    """Normalize line endings and compute SHA-256 of canonical diff text."""
    normalized = "\n".join(line.rstrip() for line in diff_text.replace("\r\n", "\n").splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _require_non_empty_str(data: dict[str, Any], key: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ContractValidationError(f"Missing or empty required string field: {key}")
    return val


def _require_enum(data: dict[str, Any], key: str, allowed: frozenset[str]) -> str:
    val = _require_non_empty_str(data, key)
    if val not in allowed:
        raise ContractValidationError(f"Unknown or forbidden enum value for {key}: {val!r} (allowed: {sorted(allowed)})")
    return val


@dataclass(frozen=True)
class CandidateIdentity:
    candidate_id: str
    base_sha: str
    head_sha: str
    merge_tree_sha: str
    canonical_diff_sha256: str

    def to_dict(self) -> dict[str, str]:
        return {
            "candidate_id": self.candidate_id,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "merge_tree_sha": self.merge_tree_sha,
            "canonical_diff_sha256": self.canonical_diff_sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CandidateIdentity:
        if not isinstance(data, dict):
            raise ContractValidationError("candidate must be an object")
        base_sha = _require_non_empty_str(data, "base_sha")
        head_sha = _require_non_empty_str(data, "head_sha")
        merge_tree_sha = _require_non_empty_str(data, "merge_tree_sha")
        diff_hash = _require_non_empty_str(data, "canonical_diff_sha256")
        expected = compute_candidate_id(
            base_sha=base_sha,
            head_sha=head_sha,
            merge_tree_sha=merge_tree_sha,
            canonical_diff_sha256=diff_hash,
        )
        cid = _require_non_empty_str(data, "candidate_id")
        if cid != expected:
            raise ContractValidationError(f"candidate_id mismatch: got {cid}, expected {expected}")
        return cls(
            candidate_id=cid,
            base_sha=base_sha,
            head_sha=head_sha,
            merge_tree_sha=merge_tree_sha,
            canonical_diff_sha256=diff_hash,
        )


def validate_task_contract(data: dict[str, Any]) -> dict[str, Any]:
    """Validate task_contract.v1 (strict fail-closed, no candidate_id)."""
    if not isinstance(data, dict):
        raise ContractValidationError("task_contract must be an object")
    if data.get("schema_version") != "task_contract.v1":
        raise ContractValidationError(f"Unsupported schema_version: {data.get('schema_version')!r}")
    if "candidate_id" in data:
        raise ContractValidationError("task_contract.v1 must not contain candidate_id (SCOUT precedes code candidates)")

    _require_non_empty_str(data, "run_id")
    _require_non_empty_str(data, "created_at")
    _require_non_empty_str(data, "project_id")
    _require_non_empty_str(data, "repo_id")
    _require_enum(data, "tier", VALID_TIERS)
    _require_enum(data, "risk", VALID_RISKS)
    _require_enum(data, "track", VALID_TRACKS)
    _require_enum(data, "task_kind", VALID_TASK_KINDS)
    _require_non_empty_str(data, "objective")
    _require_non_empty_str(data, "root_cause")

    acs = data.get("acceptance_criteria")
    if not isinstance(acs, list) or len(acs) == 0:
        raise ContractValidationError("task_contract.v1 requires at least one acceptance_criteria item")
    for idx, ac in enumerate(acs):
        if not isinstance(ac, dict):
            raise ContractValidationError(f"acceptance_criteria[{idx}] must be an object")
        _require_non_empty_str(ac, "id")
        _require_non_empty_str(ac, "desc")
        _require_enum(ac, "verify_type", VALID_VERIFY_TYPES)

    for key in ("expected_paths", "must_change_paths"):
        paths = data.get(key, [])
        if not isinstance(paths, list) or any(
            not isinstance(path, str) or not path.strip() or "\0" in path
            or any(part in {"", ".", ".."} for part in path.removesuffix("/").split("/"))
            for path in paths
        ):
            raise ContractValidationError(f"Invalid {key}")
    if not set(data.get("must_change_paths", [])).issubset(data.get("expected_paths", [])):
        raise ContractValidationError("Required paths must be included in expected scope")
    issue_refs = data.get("issue_refs", {})
    if not isinstance(issue_refs, dict):
        raise ContractValidationError("issue_refs must be an object")
    if "closes" in issue_refs and not isinstance(issue_refs["closes"], bool):
        raise ContractValidationError("issue_refs.closes must be boolean")

    return data


def validate_execution_handoff(
    data: dict[str, Any],
    *,
    task_kind: str = "feature",
    control_plane_verified: bool = True,
) -> dict[str, Any]:
    """Validate execution_handoff.v1 with strict separation of control_plane_facts vs executor_claims."""
    if not isinstance(data, dict):
        raise ContractValidationError("execution_handoff must be an object")
    if data.get("schema_version") != "execution_handoff.v1":
        raise ContractValidationError(f"Unsupported schema_version: {data.get('schema_version')!r}")
    if not control_plane_verified:
        raise ContractValidationError("control_plane_facts must be populated by the control plane, not self-reported by executor")

    _require_non_empty_str(data, "run_id")
    _require_non_empty_str(data, "created_at")
    if not isinstance(data.get("round"), int) or data["round"] < 1:
        raise ContractValidationError("round must be an integer >= 1")
    if not isinstance(data.get("owner_epoch"), int) or data["owner_epoch"] < 1:
        raise ContractValidationError("owner_epoch must be an integer >= 1")
    if not isinstance(data.get("human_authored"), bool):
        raise ContractValidationError("human_authored must be boolean")

    CandidateIdentity.from_dict(data.get("candidate", {}))

    facts = data.get("control_plane_facts")
    if not isinstance(facts, dict):
        raise ContractValidationError("control_plane_facts must be an object")
    if (not isinstance(facts.get("changed_files"), list) or not facts["changed_files"]
            or any(not isinstance(f, str) or not f.strip() for f in facts["changed_files"])
            or data["candidate"]["head_sha"] == data["candidate"]["base_sha"]
            or data["candidate"]["canonical_diff_sha256"] == canonical_diff_hash("")):
        raise ContractValidationError("Empty candidate")
    if not isinstance(facts.get("secret_scan_ok"), bool):
        raise ContractValidationError("control_plane_facts.secret_scan_ok must be boolean")
    _require_enum(facts, "verification_mode", VALID_VERIFICATION_MODES)

    # Bugfix causal reproduction: mandatory unless explicit waiver_reason is provided for audit.
    if task_kind == "bugfix":
        causal = facts.get("causal_repro")
        if not isinstance(causal, dict):
            raise ContractValidationError("bugfix handoff requires control_plane_facts.causal_repro")
        if "waiver_reason" in causal:
            if set(causal) != {"waiver_reason", "actor", "approved_at", "base_sha"}:
                raise ContractValidationError("Invalid bugfix waiver")
            for key in causal:
                _require_non_empty_str(causal, key)
            if causal["base_sha"] != data["candidate"]["base_sha"]:
                raise ContractValidationError("Waiver baseline mismatch")
        else:
            _require_non_empty_str(causal, "command")
            for key in ("base_red_cas_sha256", "head_green_cas_sha256"):
                if not re.fullmatch("[0-9a-f]{64}", _require_non_empty_str(causal, key)):
                    raise ContractValidationError("Invalid reproduction evidence digest")
            if causal["base_red_cas_sha256"] == causal["head_green_cas_sha256"]:
                raise ContractValidationError("Reused reproduction evidence")

    claims = data.get("executor_claims")
    if not isinstance(claims, dict):
        raise ContractValidationError("executor_claims must be an object")
    rebuttals = claims.get("rebuttal_requests", [])
    if not isinstance(rebuttals, list):
        raise ContractValidationError("executor_claims.rebuttal_requests must be a list")
    for idx, reb in enumerate(rebuttals):
        if not isinstance(reb, dict):
            raise ContractValidationError(f"rebuttal_requests[{idx}] must be an object")
        _require_non_empty_str(reb, "finding_id")
        _require_non_empty_str(reb, "bound_verdict_id")
        _require_non_empty_str(reb, "rationale")
        # Executor may never self-set final dismissal rulings.
        if "rebuttal_ruling" in reb or reb.get("action") == "DISMISSED":
            raise ContractValidationError("Executor cannot self-dismiss findings; submit a rebuttal_request for reviewer/human ruling")

    return data


def validate_verification_verdict(data: dict[str, Any]) -> dict[str, Any]:
    """Validate verification_verdict.v1 with fail-closed enum enforcement."""
    if not isinstance(data, dict):
        raise ContractValidationError("verification_verdict must be an object")
    if data.get("schema_version") != "verification_verdict.v1":
        raise ContractValidationError(f"Unsupported schema_version: {data.get('schema_version')!r}")

    _require_non_empty_str(data, "verdict_id")
    _require_non_empty_str(data, "run_id")
    _require_non_empty_str(data, "created_at")
    _require_non_empty_str(data, "bound_candidate_id")
    if not isinstance(data.get("round"), int) or data["round"] < 1:
        raise ContractValidationError("round must be an integer >= 1")

    triage = data.get("ci_triage")
    if not isinstance(triage, dict):
        raise ContractValidationError("ci_triage must be an object")
    _require_enum(triage, "status", VALID_CI_STATUSES)
    _require_enum(triage, "category", VALID_TRIAGE_CATEGORIES)
    if triage.get("source") != "control_plane":
        raise ContractValidationError("ci_triage.source must be 'control_plane'")

    findings = data.get("findings")
    if not isinstance(findings, list):
        raise ContractValidationError("findings must be a list")
    for idx, f in enumerate(findings):
        if not isinstance(f, dict):
            raise ContractValidationError(f"findings[{idx}] must be an object")
        _require_non_empty_str(f, "finding_id")
        _require_enum(f, "severity", VALID_SEVERITIES)
        _require_non_empty_str(f, "summary")
        _require_enum(f, "grounding_status", VALID_GROUNDING_STATUSES)
        if f.get("rebuttal_ruling") is not None:
            _require_enum(f, "rebuttal_ruling", VALID_REBUTTAL_RULINGS)

    if not isinstance(data.get("oscillation_detected"), bool):
        raise ContractValidationError("oscillation_detected must be boolean")
    decision = _require_enum(data, "tribunal_decision", VALID_TRIBUNAL_DECISIONS)

    if decision == "UPHELD":
        coverage = data.get("review_coverage")
        if (triage["status"] != "PASSED" or triage["category"] != "NONE"
                or not isinstance(coverage, dict)
                or type(coverage.get("total_files")) is not int
                or type(coverage.get("reviewed_files")) is not int
                or coverage["total_files"] <= 0
                or coverage["total_files"] != coverage["reviewed_files"]
                or any(f["severity"] == "blocking" or "rebuttal_ruling" in f for f in findings)):
            raise ContractValidationError("UPHELD requires complete review, no blockers and successful CI")

    # UNKNOWN CI triage can never yield UPHELD.
    if triage["category"] == "UNKNOWN" and decision == "UPHELD":
        raise ContractValidationError("ci_triage.category == UNKNOWN cannot produce tribunal_decision == UPHELD")

    # Failed or unconfirmed explicit Crossproof post-verification evidence can never yield UPHELD (fail-closed).
    cp_ev = data.get("crossproof_evidence")
    if cp_ev is not None:
        if not isinstance(cp_ev, dict):
            raise ContractValidationError("crossproof_evidence must be an object when present")
        cp_failed = (
            cp_ev.get("ok") is False
            or str(cp_ev.get("status") or "").strip().lower() == "failed"
            or (str(cp_ev.get("mode") or "").strip().lower() == "crossproof" and cp_ev.get("ok") is not True)
        )
        if cp_failed and decision == "UPHELD":
            raise ContractValidationError("Failed or unconfirmed crossproof_evidence cannot produce tribunal_decision == UPHELD")

    return data


def make_task_contract(
    *,
    run_id: str,
    project_id: str,
    repo_id: str,
    tier: str,
    risk: str,
    track: str,
    objective: str,
    root_cause: str,
    acceptance_criteria: list[dict[str, Any]],
    task_kind: str = "feature",
    expected_paths: list[str] | None = None,
    must_change_paths: list[str] | None = None,
    shared_domains: list[str] | None = None,
    depends_on: list[str] | None = None,
    issue_refs: dict[str, Any] | None = None,
    api_contract_diff: dict[str, Any] | None = None,
    decision_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": "task_contract.v1",
        "run_id": run_id,
        "created_at": utc_now_iso(),
        "project_id": project_id,
        "repo_id": repo_id,
        "tier": tier,
        "risk": risk,
        "track": track,
        "task_kind": task_kind,
        "objective": objective,
        "root_cause": root_cause,
        "expected_paths": expected_paths or [],
        "shared_domains": shared_domains or [],
        "depends_on": depends_on or [],
        "acceptance_criteria": acceptance_criteria,
        "issue_refs": issue_refs or {"closes": False},
        "api_contract_diff": api_contract_diff,
    }
    if must_change_paths:
        doc["must_change_paths"] = must_change_paths
    if decision_evidence is not None:
        doc["decision_evidence"] = decision_evidence
    return validate_task_contract(doc)
