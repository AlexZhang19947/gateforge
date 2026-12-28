"""Decoupled explicit closeout operations: confirm-done, archive, and cleanup."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from gateforge.core.redactor import redact_obj
from gateforge.core.store import BlockingWALError, ControlPlaneStore, PhaseConflictError, utc_now_iso
from gateforge.core.wal import ExternalWAL


class CleanupSafetyError(RuntimeError):
    """Raised when cleanup preconditions are not satisfied (e.g. dirty worktree, protected resource)."""


class CloseoutPreconditionError(RuntimeError):
    """Raised when confirm-done is invoked before required phases, receipts, or WAL reconciliation complete."""


@dataclass(frozen=True)
class CleanupCheckResult:
    safe: bool
    reasons: list[str]


_VALID_MERGE_STATUSES = frozenset({"MERGED", "PASSED", "SUCCESS", "COMPLETED", "OK"})


def _is_valid_merge_receipt(receipt: dict[str, Any], active_candidate_id: str | None) -> bool:
    if not active_candidate_id:
        return False
    if receipt.get("candidate_id") != active_candidate_id:
        return False
    payload = receipt.get("payload")
    if not isinstance(payload, dict):
        return False
    if payload.get("merged") is False or payload.get("ok") is False:
        return False
    raw_status = payload.get("status")
    if raw_status is not None and str(raw_status).strip().upper() not in _VALID_MERGE_STATUSES:
        return False
    revision = payload.get("merge_sha") or payload.get("sha") or payload.get("merge_commit_sha")
    return payload.get("merged") is True and isinstance(revision, str) and bool(revision.strip())


def _has_deployment(staging, merge):
    if not staging or not isinstance(staging.get("payload"), dict):
        return False
    evidence = staging["payload"]
    target = merge["payload"]
    revision = target.get("merge_sha") or target.get("sha") or target.get("merge_commit_sha")
    return (evidence.get("status") == "PASSED" and evidence.get("merge_sha") == revision
            and evidence.get("smoke_passed") is True)


def _validate_closeout_in_tx(conn: Any, run_id: str) -> None:
    """Re-verify all closeout preconditions atomically inside the final CLOSED SQLite transaction."""
    row = conn.execute(
        "SELECT phase, status, active_candidate_id, phase_results_json FROM runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        raise CloseoutPreconditionError(f"Run not found: {run_id}")
    if row["phase"] != "GATE_DONE":
        raise CloseoutPreconditionError(
            f"confirm-done requires phase='GATE_DONE', got phase={row['phase']!r}"
        )
    if row["status"] not in {"WAITING_HUMAN", "PENDING_DONE", "READY"}:
        raise CloseoutPreconditionError(
            f"confirm-done requires status in WAITING_HUMAN/PENDING_DONE/READY, got {row['status']!r}"
        )

    active_candidate_id = row["active_candidate_id"]
    merge_rows = conn.execute(
        "SELECT candidate_id, payload_json FROM receipts WHERE run_id = ? AND receipt_type = 'merge_receipt' ORDER BY receipt_id ASC",
        (run_id,),
    ).fetchall()
    merge_receipts = [
        {"candidate_id": r["candidate_id"], "payload": json.loads(r["payload_json"])}
        for r in merge_rows
    ]
    merge = next((r for r in reversed(merge_receipts) if r["candidate_id"] == active_candidate_id), {})
    if not _is_valid_merge_receipt(merge, active_candidate_id):
        raise CloseoutPreconditionError(
            "confirm-done requires a valid successful merge_receipt bound to the active candidate"
        )

    phase_results = json.loads(row["phase_results_json"] or "{}")
    staging_result = phase_results.get("STAGING_VERIFY")
    if staging_result not in (None, "PASSED"):
        if staging_result != "NOT_APPLICABLE":
            raise CloseoutPreconditionError(
                f"confirm-done blocked: STAGING_VERIFY phase result is {staging_result!r}, not PASSED/NOT_APPLICABLE"
            )
    else:
        staging_rows = conn.execute(
            "SELECT candidate_id, payload_json FROM receipts WHERE run_id = ? AND receipt_type = 'staging_verify_receipt' ORDER BY receipt_id ASC",
            (run_id,),
        ).fetchall()
        candidate_receipts = [
            {"candidate_id": r["candidate_id"], "payload": json.loads(r["payload_json"])}
            for r in staging_rows
            if r["candidate_id"] == active_candidate_id
        ]
        latest_staging = candidate_receipts[-1] if candidate_receipts else None
        latest_passed = _has_deployment(latest_staging, merge)
        if not latest_passed:
            raise CloseoutPreconditionError(
                "confirm-done requires STAGING_VERIFY to be PASSED or NOT_APPLICABLE (or latest candidate staging_verify_receipt PASSED)"
            )


def _validate_closeout_preconditions(
    *,
    store: ControlPlaneStore,
    wal: ExternalWAL,
    run_id: str,
) -> dict[str, Any]:
    run = store.get_run(run_id)
    if run["phase"] != "GATE_DONE":
        raise CloseoutPreconditionError(
            f"confirm-done requires phase='GATE_DONE', got phase={run['phase']!r}"
        )
    if run["status"] not in {"WAITING_HUMAN", "PENDING_DONE", "READY"}:
        raise CloseoutPreconditionError(
            f"confirm-done requires status in WAITING_HUMAN/PENDING_DONE/READY, got {run['status']!r}"
        )
    pending_wal = wal.list_pending_reconcile(run_id)
    if pending_wal:
        raise CloseoutPreconditionError(
            f"confirm-done blocked: {len(pending_wal)} pending WAL op(s) require reconciliation"
        )
    manual_wal = wal.list_manual_required(run_id)
    if manual_wal:
        raise CloseoutPreconditionError(
            f"confirm-done blocked: {len(manual_wal)} WAL op(s) in MANUAL_REQUIRED state"
        )

    active_candidate_id = run.get("active_candidate_id")
    merge_receipts = store.list_receipts(run_id, "merge_receipt")
    merge = next((r for r in reversed(merge_receipts) if r["candidate_id"] == active_candidate_id), {})
    if not _is_valid_merge_receipt(merge, active_candidate_id):
        raise CloseoutPreconditionError(
            "confirm-done requires a valid successful merge_receipt bound to the active candidate"
        )

    phase_results = run.get("phase_results") or {}
    staging_result = phase_results.get("STAGING_VERIFY")
    if staging_result not in (None, "PASSED"):
        if staging_result != "NOT_APPLICABLE":
            raise CloseoutPreconditionError(
                f"confirm-done blocked: STAGING_VERIFY phase result is {staging_result!r}, not PASSED/NOT_APPLICABLE"
            )
    else:
        staging_receipts = store.list_receipts(run_id, "staging_verify_receipt")
        if active_candidate_id:
            candidate_receipts = [
                r for r in staging_receipts if r.get("candidate_id") == active_candidate_id
            ]
        else:
            candidate_receipts = staging_receipts
        latest_staging = candidate_receipts[-1] if candidate_receipts else None
        latest_passed = _has_deployment(latest_staging, merge)
        if not latest_passed:
            raise CloseoutPreconditionError(
                "confirm-done requires STAGING_VERIFY to be PASSED or NOT_APPLICABLE (or latest candidate staging_verify_receipt PASSED)"
            )
    return run


def is_ready_for_human_done(
    *,
    store: ControlPlaneStore,
    wal: ExternalWAL,
    run_id: str,
) -> tuple[bool, str]:
    """Read-only check whether a run in GATE_DONE satisfies all closeout preconditions for human confirmation."""
    try:
        _validate_closeout_preconditions(store=store, wal=wal, run_id=run_id)
    except CloseoutPreconditionError as exc:
        return False, str(exc)
    return True, "ready_for_human_confirmation"


def confirm_done(
    *,
    store: ControlPlaneStore,
    wal: ExternalWAL,
    run_id: str,
    owner_epoch: int,
    closes_issue: bool,
    human_confirmed: bool = False,
    github_dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    linear_dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    github_issue: int | None = None,
    linear_id: str | None = None,
) -> dict[str, Any]:
    """Explicit confirm-done: requires explicit human_confirmed=True and complete prerequisite receipts.

    Partial deliveries (closes_issue=False) post progress only and never close parent issues.
    """
    if human_confirmed is not True:
        raise PermissionError("confirm-done requires explicit human_confirmed=True")

    _validate_closeout_preconditions(store=store, wal=wal, run_id=run_id)

    results: dict[str, Any] = {
        "run_id": run_id,
        "closes_issue": closes_issue,
        "confirmed_at": utc_now_iso(),
        "github": None,
        "linear": None,
    }

    if github_issue is not None and github_dispatch_fn is not None:
        action = "close_issue" if closes_issue else "comment_progress"
        results["github"] = wal.execute_with_wal(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type="github_issue_sync",
            idempotency_key=f"gh_done:{run_id}:{github_issue}:{action}",
            request={"issue_number": github_issue, "action": action},
            dispatch_fn=github_dispatch_fn,
        )

    if linear_id is not None and linear_dispatch_fn is not None:
        action = "mark_done" if closes_issue else "comment_progress"
        results["linear"] = wal.execute_with_wal(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type="linear_issue_sync",
            idempotency_key=f"linear_done:{run_id}:{linear_id}:{action}",
            request={"linear_id": linear_id, "action": action},
            dispatch_fn=linear_dispatch_fn,
        )

    store.add_receipt(run_id, owner_epoch, "confirm_done_receipt", results)
    try:
        store.update_run_cas(
            run_id,
            owner_epoch,
            expected_phase="GATE_DONE",
            require_no_blocking_wal=True,
            pre_commit_check=lambda conn: _validate_closeout_in_tx(conn, run_id),
            phase="CLOSED",
            status="COMPLETED",
            event_type="CONFIRMED_DONE",
            event_payload={"closes_issue": closes_issue},
        )
    except (BlockingWALError, PhaseConflictError) as exc:
        raise CloseoutPreconditionError(f"confirm-done blocked atomically: {exc}") from exc
    return results


def archive_run(
    *,
    store: ControlPlaneStore,
    run_id: str,
    archive_dir: Path,
) -> Path:
    """Export redacted run state, contracts, WAL ops, events, and receipts to an archive JSON file."""
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    bundle = {
        "schema_version": "run_archive.v1",
        "archived_at": utc_now_iso(),
        "run": store.get_run(run_id),
        "contracts": store.get_contracts(run_id),
        "events": store.list_events(run_id),
        "receipts": store.list_receipts(run_id),
    }
    sanitized = redact_obj(bundle)
    out_path = archive_dir / f"{run_id}.archive.json"
    out_path.write_text(json.dumps(sanitized, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out_path


def check_worktree_clean(worktree_path: Path) -> bool:
    """Return True only if git worktree has zero staged, unstaged, or untracked files."""
    proc = subprocess.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return False
    return proc.stdout.strip() == ""


def validate_cleanup_preconditions(
    *,
    worktree_path: Path | None,
    branch_absorbed: bool,
    active_references: list[str] | None = None,
    docker_targets: list[dict[str, Any]] | None = None,
    protected_names: set[str] | None = None,
    is_worktree_clean_fn: Callable[[Path], bool] = check_worktree_clean,
) -> CleanupCheckResult:
    """Verify every safety precondition before allowing any destructive cleanup."""
    reasons: list[str] = []
    if worktree_path is not None and worktree_path.exists():
        if not is_worktree_clean_fn(worktree_path):
            reasons.append(f"worktree has uncommitted or untracked changes: {worktree_path}")
    if not branch_absorbed:
        reasons.append("branch commits are not confirmed absorbed into target branch")
    if active_references:
        reasons.append(f"resource still referenced by active runs/processes: {active_references}")

    protected = protected_names or set()
    for target in docker_targets or []:
        name = str(target.get("name", ""))
        if name in protected:
            reasons.append(f"docker resource is in protected whitelist: {name}")
        if target.get("state") in {"running", "unknown"}:
            reasons.append(f"docker resource is running or in unknown state: {name}")
        if not target.get("owner_run_id"):
            reasons.append(f"docker resource lacks explicit owner_run_id attribution: {name}")

    return CleanupCheckResult(safe=len(reasons) == 0, reasons=reasons)


def cleanup_run(
    *,
    worktree_path: Path | None,
    branch_absorbed: bool,
    active_references: list[str] | None = None,
    docker_targets: list[dict[str, Any]] | None = None,
    protected_names: set[str] | None = None,
    authorized_scopes: set[str] | None = None,
    is_worktree_clean_fn: Callable[[Path], bool] = check_worktree_clean,
    execute_delete_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Perform explicitly authorized cleanup only after passing all safety preconditions."""
    check = validate_cleanup_preconditions(
        worktree_path=worktree_path,
        branch_absorbed=branch_absorbed,
        active_references=active_references,
        docker_targets=docker_targets,
        protected_names=protected_names,
        is_worktree_clean_fn=is_worktree_clean_fn,
    )
    if not check.safe:
        raise CleanupSafetyError("CLEANUP_REFUSED: " + "; ".join(check.reasons))

    scopes = authorized_scopes or set()
    deleted: list[str] = []
    if "worktree" in scopes and worktree_path is not None:
        if execute_delete_fn:
            execute_delete_fn(f"worktree:{worktree_path}")
        deleted.append(f"worktree:{worktree_path}")
    if "docker" in scopes:
        for target in docker_targets or []:
            if execute_delete_fn:
                execute_delete_fn(f"docker:{target['name']}")
            deleted.append(f"docker:{target['name']}")

    return {"cleaned": deleted, "preconditions_passed": True}
