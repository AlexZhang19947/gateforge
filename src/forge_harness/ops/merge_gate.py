"""Merge critical section, candidate-bound approval check, and staging deployment verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from forge_harness.core.fsm import PolicyGateError, check_branch_and_production_gate
from forge_harness.core.locks import DomainClaimRegistry, OrderedLockManager
from forge_harness.core.store import ControlPlaneStore
from forge_harness.core.wal import ExternalWAL


class ApprovalStaleError(RuntimeError):
    """Raised when an approval does not match the current candidate_id or head_sha."""


class DeploymentMismatchError(RuntimeError):
    """Raised when runtime artifact digest or ancestry check fails."""


@dataclass(frozen=True)
class StagingVerifyOutcome:
    status: str  # PASSED | SUPERSEDED | FAILED
    reason: str
    deployment_receipt: dict[str, Any]


def assert_approval_matches_candidate(
    *,
    approval_receipt: dict[str, Any],
    active_candidate_id: str,
    head_sha: str,
) -> None:
    if approval_receipt.get("candidate_id") != active_candidate_id:
        raise ApprovalStaleError(
            f"Approval candidate_id {approval_receipt.get('candidate_id')!r} != active {active_candidate_id!r}"
        )
    if approval_receipt.get("commit_id") != head_sha:
        raise ApprovalStaleError(
            f"Approval commit_id {approval_receipt.get('commit_id')!r} != current head_sha {head_sha!r}"
        )


def execute_serial_merge(
    *,
    store: ControlPlaneStore,
    wal: ExternalWAL,
    locks: OrderedLockManager,
    claims: DomainClaimRegistry,
    profile: dict[str, Any],
    run_id: str,
    owner_epoch: int,
    repo_id: str,
    domain_ids: list[str],
    base_branch: str,
    head_branch: str,
    task_kind: str,
    active_candidate_id: str,
    head_sha: str,
    approval_receipt: dict[str, Any],
    merge_dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]],
    human_prod_approved: bool = False,
    human_hotfix_approved: bool = False,
    lock_ttl_seconds: float = 30.0,
) -> dict[str, Any]:
    """Perform branch/production & approval checks outside lock, then acquire short critical-section bundle."""
    check_branch_and_production_gate(
        profile=profile,
        base_branch=base_branch,
        head_branch=head_branch,
        task_kind=task_kind,
        human_prod_approved=human_prod_approved,
        human_hotfix_approved=human_hotfix_approved,
    )
    assert_approval_matches_candidate(
        approval_receipt=approval_receipt,
        active_candidate_id=active_candidate_id,
        head_sha=head_sha,
    )

    acquired = locks.acquire_merge_bundle(
        repo_id=repo_id,
        domain_ids=domain_ids,
        run_id=run_id,
        owner_epoch=owner_epoch,
        ttl_seconds=lock_ttl_seconds,
    )
    try:
        op = wal.execute_with_wal(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type="pr_merge",
            idempotency_key=f"merge:{repo_id}:{run_id}:{active_candidate_id}",
            request={
                "repo_id": repo_id,
                "base_branch": base_branch,
                "head_branch": head_branch,
                "head_sha": head_sha,
                "candidate_id": active_candidate_id,
            },
            dispatch_fn=merge_dispatch_fn,
        )
        store.add_receipt(run_id, owner_epoch, "merge_receipt", op["result"] or {}, candidate_id=active_candidate_id)
        claims.release_all(run_id)
        return op
    finally:
        for key in reversed(acquired):
            locks.release(lock_key=key, run_id=run_id, owner_epoch=owner_epoch)


def verify_staging_deployment(
    *,
    merge_sha: str,
    expected_artifact_digest: str,
    probe_before: dict[str, Any],
    probe_after: dict[str, Any],
    is_ancestor_fn: Callable[[str, str], bool],
    smoke_passed: bool,
) -> StagingVerifyOutcome:
    """Verify staging deployment via ancestry + immutable artifact digest + pre/post double probe."""
    before_sha = str(probe_before.get("deployed_sha", ""))
    after_sha = str(probe_after.get("deployed_sha", ""))
    before_digest = str(probe_before.get("runtime_artifact_digest", ""))
    after_digest = str(probe_after.get("runtime_artifact_digest", ""))

    if before_digest != expected_artifact_digest:
        raise DeploymentMismatchError(
            f"Runtime artifact digest mismatch: expected {expected_artifact_digest!r}, got {before_digest!r}"
        )
    if not is_ancestor_fn(merge_sha, before_sha):
        raise DeploymentMismatchError(
            f"merge_sha {merge_sha!r} is not an ancestor of deployed_sha {before_sha!r}"
        )

    receipt = {
        "merge_sha": merge_sha,
        "expected_artifact_digest": expected_artifact_digest,
        "probe_before": probe_before,
        "probe_after": probe_after,
        "smoke_passed": smoke_passed,
    }

    # If another deployment landed mid-verification, mark SUPERSEDED rather than product failure.
    if after_sha != before_sha or after_digest != before_digest:
        return StagingVerifyOutcome("SUPERSEDED", "staging overwritten by newer deployment mid-verification", receipt)

    if not smoke_passed:
        return StagingVerifyOutcome("FAILED", "staging smoke verification failed", receipt)
    return StagingVerifyOutcome("PASSED", "staging ancestry, digest, and smoke verified", receipt)
