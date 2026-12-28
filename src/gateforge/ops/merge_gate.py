"""Merge critical section, candidate-bound approval check, and staging deployment verification."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from gateforge.core.fsm import HALTING_STATUSES, PolicyGateError, check_branch_and_production_gate
from gateforge.core.locks import DomainClaimRegistry, OrderedLockManager
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops.execution import guard_tx, require_release


class ApprovalStaleError(RuntimeError):
    """Raised when an approval does not match the current candidate_id or head_sha."""


class MergeGateError(RuntimeError):
    """Raised when in-lock remote state, approval policy, or required CI verification fails."""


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


def _is_bot_actor(actor: str, actor_type: str | None = None) -> bool:
    norm_type = str(actor_type or "").strip().lower()
    if norm_type == "bot":
        return True
    norm_actor = actor.strip().lower()
    return norm_actor.endswith("[bot]") or norm_actor.endswith("-bot")


def _validate_approval_policy(
    *,
    profile: dict[str, Any],
    approval_receipt: dict[str, Any],
    remote_state: dict[str, Any],
    is_high_risk: bool,
) -> None:
    policy_cfg = profile.get("approval_policy") or {}
    effective_policy = str(
        policy_cfg.get("high_risk" if is_high_risk else "default")
        or policy_cfg.get("default")
        or "human_peer_review"
    ).strip().lower()

    if remote_state.get("approved") is False:
        raise MergeGateError("In-lock remote state reports PR is not currently approved")
    approval_state = remote_state.get("approval_state")
    if approval_state is not None and str(approval_state).strip().upper() != "APPROVED":
        raise MergeGateError(
            f"In-lock remote approval_state is {approval_state!r}, expected 'APPROVED'"
        )

    # Strictly require live remote approver identity; never fall back to local historical receipt.
    approver = str(remote_state.get("approver") or "").strip()
    approver_type = remote_state.get("approver_type")
    if not approver:
        raise MergeGateError("Missing live approver identity in remote state")

    if effective_policy in {"human_peer_review", "mandatory_human"}:
        if _is_bot_actor(approver, approver_type):
            raise PolicyGateError(
                f"APPROVAL_POLICY_VIOLATION: policy={effective_policy!r} requires human approval, got bot {approver!r}"
            )
        pr_author = str(remote_state.get("pr_author") or "").strip()
        if not pr_author:
            raise MergeGateError(
                f"Missing live pr_author in remote state; cannot verify non-self-approval under {effective_policy!r}"
            )
        if pr_author.lower() == approver.lower():
            raise PolicyGateError(
                f"APPROVAL_POLICY_VIOLATION: PR author {pr_author!r} cannot self-approve under {effective_policy!r}"
            )

    allowed_approvers = policy_cfg.get("allowed_approvers")
    if isinstance(allowed_approvers, list) and allowed_approvers:
        if approver not in allowed_approvers:
            raise PolicyGateError(
                f"APPROVAL_POLICY_VIOLATION: approver {approver!r} is not in allowed_approvers"
            )


@dataclass(frozen=True)
class RemoteMergeReadiness:
    ready: bool
    stop_reason: str  # READY | WAITING_CI | WAITING_HUMAN | POLICY_GATE_BLOCKED | REMOTE_STATE_DRIFT
    reason: str
    remote_state: dict[str, Any]


def evaluate_remote_merge_readiness(
    *,
    profile: dict[str, Any],
    base_branch: str,
    head_branch: str,
    task_kind: str,
    expected_head_sha: str,
    remote_state: dict[str, Any],
    is_high_risk: bool,
    human_prod_approved: bool = False,
    human_hotfix_approved: bool = False,
) -> RemoteMergeReadiness:
    """Lock-free remote PR reconciliation before entering the merge lock.

    Ensures callers never hold merge locks while waiting on CI or human approval.
    """
    if not isinstance(remote_state, dict):
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="REMOTE_STATE_DRIFT",
            reason="remote_state_fn must return a dict of live remote PR facts",
            remote_state={},
        )

    try:
        check_branch_and_production_gate(
            profile=profile,
            base_branch=base_branch,
            head_branch=head_branch,
            task_kind=task_kind,
            human_prod_approved=human_prod_approved,
            human_hotfix_approved=human_hotfix_approved,
        )
    except PolicyGateError as exc:
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="WAITING_HUMAN",
            reason=str(exc),
            remote_state=dict(remote_state),
        )

    remote_head = str(remote_state.get("head_sha") or "")
    if remote_head != expected_head_sha:
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="REMOTE_STATE_DRIFT",
            reason=f"Remote head_sha {remote_head!r} != candidate head_sha {expected_head_sha!r}",
            remote_state=dict(remote_state),
        )

    remote_base = str(remote_state.get("base_branch") or "")
    if remote_base != base_branch:
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="REMOTE_STATE_DRIFT",
            reason=f"Remote base_branch {remote_base!r} != expected base_branch {base_branch!r}",
            remote_state=dict(remote_state),
        )

    if remote_state.get("required_ci_passed") is not True:
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="WAITING_CI",
            reason=f"Required CI not passing (required_ci_passed={remote_state.get('required_ci_passed')!r})",
            remote_state=dict(remote_state),
        )

    try:
        _validate_approval_policy(
            profile=profile,
            approval_receipt={},
            remote_state=remote_state,
            is_high_risk=is_high_risk,
        )
    except PolicyGateError as exc:
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="WAITING_HUMAN",
            reason=str(exc),
            remote_state=dict(remote_state),
        )
    except MergeGateError as exc:
        return RemoteMergeReadiness(
            ready=False,
            stop_reason="WAITING_HUMAN",
            reason=str(exc),
            remote_state=dict(remote_state),
        )

    return RemoteMergeReadiness(
        ready=True,
        stop_reason="READY",
        reason="remote CI and approval policy satisfied",
        remote_state=dict(remote_state),
    )


def check_revision_evidence(remote, candidate):
    """The remote reader must supply evidence for the protected, tested revision."""
    if remote.get("base_sha") != candidate["base_sha"] or remote.get("head_sha") != candidate["head_sha"]:
        raise MergeGateError("Remote base or head revision changed")
    required = remote.get("required_checks")
    reported = remote.get("check_runs")
    if (not isinstance(required, list) or not required or not isinstance(reported, list)
            or not isinstance(remote.get("required_apps"), dict)):
        raise MergeGateError("Missing required check evidence")
    if (any(not isinstance(name, str) or not name.strip() for name in required)
            or len(required) != len(set(required))):
        raise MergeGateError("Ambiguous required checks")
    accepted = set()
    for row in reported:
        if (not isinstance(row, dict) or row.get("name") not in required
                or row["name"] in accepted or row.get("head_sha") != candidate["head_sha"]
                or row.get("conclusion") != "success" or row.get("status") != "completed"
                or type(row.get("id")) is not int or row["id"] < 1
                or type(row.get("app_id")) is not int or row["app_id"] < 1
                or row.get("app_id") != (remote.get("required_apps") or {}).get(row["name"])):
            raise MergeGateError("Stale or untrusted check evidence")
        accepted.add(row["name"])
    if accepted != set(required):
        raise MergeGateError("Incomplete required checks")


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
    remote_state_fn: Callable[[], dict[str, Any]] | None = None,
    is_high_risk: bool | None = None,
    human_prod_approved: bool = False,
    human_hotfix_approved: bool = False,
    lock_ttl_seconds: float = 30.0,
    extra_pre_dispatch_check: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Perform pre-checks outside lock, then acquire short lock bundle and re-verify live remote truth inside lock."""
    from gateforge.routing.quota import check_store_launch
    check_store_launch(store)
    if remote_state_fn is None:
        raise MergeGateError(
            "remote_state_fn is required to re-verify remote head, base, approvals, and required CI inside the merge lock"
        )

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

    run = store.business_run(run_id)
    if run.get("phase") != "MERGE":
        raise MergeGateError(
            f"Merge requires run phase='MERGE', got phase={run.get('phase')!r}"
        )
    if run.get("status") == "WAITING_HUMAN":
        raise PolicyGateError("HIGH_RISK_GATE_REQUIRED: cannot merge while run status is WAITING_HUMAN")
    if run.get("status") in HALTING_STATUSES:
        raise MergeGateError(
            f"Cannot merge while run status is halting ({run.get('status')!r})"
        )
    db_candidate_id = run.get("active_candidate_id")
    if db_candidate_id != active_candidate_id:
        raise ApprovalStaleError(
            f"Requested candidate_id {active_candidate_id!r} != DB active_candidate_id {db_candidate_id!r}"
        )
    phase_results = run.get("phase_results") or {}
    if phase_results.get("HIGH_RISK_GATE") == "WAITING_HUMAN":
        raise PolicyGateError("HIGH_RISK_GATE_REQUIRED: cannot merge while HIGH_RISK_GATE is WAITING_HUMAN")
    db_high_risk = (run.get("track") == "heavy") or (phase_results.get("HIGH_RISK_GATE") is not None)
    # Caller may only escalate high-risk enforcement, never downgrade DB high-risk state.
    effective_high_risk = db_high_risk or bool(is_high_risk)

    acquired = locks.acquire_merge_bundle(
        repo_id=repo_id,
        domain_ids=domain_ids,
        run_id=run_id,
        owner_epoch=owner_epoch,
        ttl_seconds=lock_ttl_seconds,
    )
    try:
        # In-lock re-verification of lock validity, remote head/base, approval policy, and required CI.
        locks.assert_locks_valid(lock_keys=acquired, run_id=run_id, owner_epoch=owner_epoch)
        check_store_launch(store)
        remote = remote_state_fn()
        if not isinstance(remote, dict):
            raise MergeGateError("remote_state_fn must return a dict of live remote PR/branch facts")

        remote_head = str(remote.get("head_sha") or "")
        if remote_head != head_sha:
            raise ApprovalStaleError(
                f"In-lock remote head_sha {remote_head!r} != approved head_sha {head_sha!r}"
            )
        remote_base = str(remote.get("base_branch") or "")
        if remote_base != base_branch:
            raise MergeGateError(
                f"In-lock remote base_branch {remote_base!r} != expected base_branch {base_branch!r}"
            )

        check_branch_and_production_gate(
            profile=profile,
            base_branch=remote_base,
            head_branch=head_branch,
            task_kind=task_kind,
            human_prod_approved=human_prod_approved,
            human_hotfix_approved=human_hotfix_approved,
        )
        assert_approval_matches_candidate(
            approval_receipt=approval_receipt,
            active_candidate_id=active_candidate_id,
            head_sha=remote_head,
        )
        _validate_approval_policy(
            profile=profile,
            approval_receipt=approval_receipt,
            remote_state=remote,
            is_high_risk=effective_high_risk,
        )
        if remote.get("required_ci_passed") is not True:
            raise MergeGateError(
                f"In-lock Required CI check not passing (required_ci_passed={remote.get('required_ci_passed')!r})"
            )

        if (remote.get("approved_commit_id") != head_sha or remote.get("approved") is not True
                or remote.get("approver") != approval_receipt.get("approver")):
            raise ApprovalStaleError("Approval is missing, withdrawn or bound to another revision")

        def _verify_merge_invariants_in_tx(conn: Any) -> None:
            locks.assert_locks_valid_in_tx(
                conn,
                lock_keys=acquired,
                run_id=run_id,
                owner_epoch=owner_epoch,
            )
            row = conn.execute(
                "SELECT phase, status, track, active_candidate_id, phase_results_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise MergeGateError(f"Run not found during merge dispatch: {run_id}")
            if row["phase"] != "MERGE":
                raise MergeGateError(
                    f"In-tx merge gate rejected: phase={row['phase']!r}, expected 'MERGE'"
                )
            if row["status"] == "WAITING_HUMAN":
                raise PolicyGateError("HIGH_RISK_GATE_REQUIRED: run entered WAITING_HUMAN before merge dispatch")
            if row["status"] in HALTING_STATUSES:
                raise MergeGateError(
                    f"In-tx merge gate rejected: run entered halting status {row['status']!r}"
                )
            if row["active_candidate_id"] != active_candidate_id:
                raise ApprovalStaleError(
                    f"In-tx candidate drift: requested {active_candidate_id!r} != live {row['active_candidate_id']!r}"
                )
            live_results = json.loads(row["phase_results_json"] or "{}")
            if live_results.get("HIGH_RISK_GATE") == "WAITING_HUMAN":
                raise PolicyGateError("HIGH_RISK_GATE_REQUIRED: HIGH_RISK_GATE is WAITING_HUMAN")
            live_high_risk = (
                (row["track"] == "heavy")
                or (live_results.get("HIGH_RISK_GATE") is not None)
                or bool(is_high_risk)
            )
            _validate_approval_policy(
                profile=profile,
                approval_receipt=approval_receipt,
                remote_state=remote,
                is_high_risk=live_high_risk,
            )
            guard_tx(conn, run, "MERGE", own_operation=f"merge:{repo_id}:{run_id}:{active_candidate_id}")
            from gateforge.routing.readiness import check_frozen_policy
            check_frozen_policy(run, profile)
            candidate = require_release(conn, run, head=head_sha)
            check_revision_evidence(remote, candidate)
            if extra_pre_dispatch_check is not None:
                extra_pre_dispatch_check(conn)

        # Refuse an expired lease or stale remote baseline before binding the
        # operation key. Repeat the same checks at the actual dispatch boundary.
        with store.transaction(run_id=run_id) as conn:
            _verify_merge_invariants_in_tx(conn)

        # Atomically verify lock validity, live candidate, phase, and high-risk policy
        # inside the WAL INTENT_RECORDED -> DISPATCHED transaction.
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
                "base_sha": remote.get("base_sha"),
                "candidate_id": active_candidate_id,
            },
            dispatch_fn=merge_dispatch_fn,
            pre_dispatch_tx_check=_verify_merge_invariants_in_tx,
        )
        store.add_receipt(run_id, owner_epoch, "merge_receipt", op["result"] or {}, candidate_id=active_candidate_id)
        claims.release_all(run_id, owner_epoch=owner_epoch)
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
