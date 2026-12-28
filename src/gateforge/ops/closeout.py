"""Decoupled explicit closeout operations: confirm-done, archive, and cleanup."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from gateforge.core.redactor import redact_obj
from gateforge.core.store import BlockingWALError, ControlPlaneStore, PhaseConflictError, utc_now_iso
from gateforge.core.wal import ExternalWAL, same_record, validate_external_result


class CleanupSafetyError(RuntimeError):
    """Raised when cleanup preconditions are not satisfied (e.g. dirty worktree, protected resource)."""


class CloseoutPreconditionError(RuntimeError):
    """Raised when confirm-done is invoked before required phases, receipts, or WAL reconciliation complete."""


@dataclass(frozen=True)
class CleanupCheckResult:
    safe: bool
    reasons: list[str]


def _validate_closeout_in_tx(conn: Any, run_id: str) -> None:
    """Re-verify all closeout preconditions atomically inside the final CLOSED SQLite transaction."""
    row = conn.execute(
        "SELECT * FROM runs WHERE run_id = ?",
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

    from gateforge.ops.merge_gate import confirmed_merge, validate_deployment
    run = ControlPlaneStore.decode_runs([row])[0]
    try:
        merge = confirmed_merge(conn, run)
        staging_result = run["phase_results"].get("STAGING_VERIFY")
        if staging_result == "NOT_APPLICABLE" and not merge["payload"]["staging_required"]:
            return
        if staging_result != "PASSED":
            raise CloseoutPreconditionError("Missing staging verification")
        latest = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND candidate_id=? "
                              "AND receipt_type='staging_verify_receipt' ORDER BY receipt_id DESC LIMIT 1",
                              (run_id, run["active_candidate_id"])).fetchone()
        evidence = json.loads(latest[0]) if latest else {}
        if evidence.get("status") != "PASSED":
            raise CloseoutPreconditionError("Missing successful staging receipt")
        validate_deployment(evidence, merge)
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise CloseoutPreconditionError(f"Unverified delivery: {exc}") from exc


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

    from contextlib import closing
    with closing(store._connect()) as conn:
        conn.execute("BEGIN")
        _validate_closeout_in_tx(conn, run_id)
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

    run = _validate_closeout_preconditions(store=store, wal=wal, run_id=run_id)
    if (type(closes_issue) is not bool
            or (github_issue is not None and (type(github_issue) is not int or github_issue < 1))
            or (linear_id is not None and (not isinstance(linear_id, str) or not linear_id.strip()
                                           or linear_id != linear_id.strip()))
            or (closes_issue and github_issue is None and linear_id is None)):
        raise CloseoutPreconditionError("Invalid closeout scope")
    expected = {"closes": closes_issue}
    for name, target, callback in (("github_issue", github_issue, github_dispatch_fn),
                                   ("linear_id", linear_id, linear_dispatch_fn)):
        if (target is None and callback is not None) or (target is not None and not callable(callback)):
            raise CloseoutPreconditionError("Missing or unexpected callback for " + name)
        if target is not None:
            expected[name] = target

    def check_targets(conn):
        _validate_closeout_in_tx(conn, run_id)
        tasks = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? "
                             "AND schema_version='task_contract.v1'", (run_id,)).fetchall()
        current = conn.execute("SELECT active_candidate_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not tasks or current[0] != run["active_candidate_id"]:
            raise CloseoutPreconditionError("Missing task or changed delivery")
        for row in tasks:
            task = json.loads(row[0])
            if (task.get("repo_id") != run["repo_id"] or task.get("run_id") != run_id
                    or not same_record(task.get("issue_refs"), expected)):
                raise CloseoutPreconditionError("Issue targets do not match task authorization")

    with store.transaction(run_id=run_id) as conn:
        check_targets(conn)
    binding = {"run_id": run_id, "repo_id": run["repo_id"], "candidate_id": run["active_candidate_id"]}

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
            request={**binding, "issue_number": github_issue, "action": action},
            dispatch_fn=github_dispatch_fn,
            pre_dispatch_tx_check=check_targets,
        )

    if linear_id is not None and linear_dispatch_fn is not None:
        action = "mark_done" if closes_issue else "comment_progress"
        results["linear"] = wal.execute_with_wal(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type="linear_issue_sync",
            idempotency_key=f"linear_done:{run_id}:{linear_id}:{action}",
            request={**binding, "linear_id": linear_id, "action": action},
            dispatch_fn=linear_dispatch_fn,
            pre_dispatch_tx_check=check_targets,
        )

    def commit_closeout(conn):
        check_targets(conn)
        for service in ("github", "linear"):
            op = results[service]
            if op is None:
                continue
            prior = conn.execute("SELECT * FROM wal_ops WHERE op_id=? AND run_id=? AND state='CONFIRMED'",
                                 (op["op_id"], run_id)).fetchone()
            if not prior or not same_record(ExternalWAL._row_to_dict(prior), op):
                raise CloseoutPreconditionError("Issue operation drift")
            validate_external_result(op["op_type"], op["result"], op["request"])
        conn.execute("INSERT INTO receipts(run_id,receipt_type,candidate_id,payload_json,created_at) "
                     "VALUES(?,'confirm_done_receipt',?,?,?)",
                     (run_id, run["active_candidate_id"], json.dumps(redact_obj(results)), utc_now_iso()))


    try:
        store.update_run_cas(
            run_id,
            owner_epoch,
            expected_phase="GATE_DONE",
            require_no_blocking_wal=True,
            pre_commit_check=commit_closeout,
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
    from gateforge.ops.reconcile import inspect_worktree_readonly
    report = inspect_worktree_readonly(str(worktree_path))
    return report.get("git_status_ok") is True and report["dirty"] is False


def validate_cleanup_preconditions(
    *,
    worktree_path: Path | None,
    branch_absorbed: bool,
    active_references: list[str] | None = None,
    docker_targets: list[dict[str, Any]] | None = None,
    protected_names: set[str] | None = None,
    owner_run_id: str | None = None,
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
    seen_ids_by_name: dict[str, set[str]] = {}
    for target in docker_targets or []:
        name = str(target.get("name", "")).strip()
        target_id = target.get("id")
        target_label = name or str(target_id or "<unnamed>")
        if not name and not (isinstance(target_id, str) and target_id.strip()):
            reasons.append("docker resource lacks name and id")
            continue
        if name in protected or (isinstance(target_id, str) and target_id.strip() in protected):
            reasons.append(f"docker resource is in protected whitelist: {target_label}")
        if "id" in target and (not isinstance(target_id, str) or not target_id.strip()):
            reasons.append(f"docker resource has invalid id: {target_label}")
        if name and isinstance(target_id, str) and target_id.strip():
            ids = seen_ids_by_name.setdefault(name, set())
            ids.add(target_id.strip())
            if len(ids) > 1:
                reasons.append(f"docker resource name maps to conflicting ids: {name}")
        state = str(target.get("state") or "").lower()
        if state not in {"stopped", "exited", "created", "dead"}:
            reasons.append(f"docker resource is running or in unknown state: {target_label}")
        if target.get("auto_remove") is True:
            reasons.append(f"docker resource auto-removes on stop: {target_label}")
        if target.get("active_references"):
            reasons.append(
                f"docker resource still referenced: {target_label} ({target['active_references']})"
            )
        target_owner = target.get("owner_run_id")
        if not isinstance(target_owner, str) or not target_owner.strip():
            reasons.append(f"docker resource lacks explicit owner_run_id attribution: {target_label}")
        elif owner_run_id is not None and target_owner.strip() != owner_run_id.strip():
            reasons.append(
                f"docker resource owner_run_id mismatch: {target_label} "
                f"(expected {owner_run_id!r}, got {target_owner!r})"
            )

    return CleanupCheckResult(safe=len(reasons) == 0, reasons=reasons)


def _is_delete_confirmed(result: Any) -> bool:
    if result is True:
        return True
    if isinstance(result, dict):
        if any(result.get(k, True) is not True for k in ("ok", "success")):
            return False
        if result.get("error"):
            return False
        return result.get("deleted") is True
    return False


def cleanup_run(
    *,
    worktree_path: Path | None,
    branch_absorbed: bool,
    active_references: list[str] | None = None,
    docker_targets: list[dict[str, Any]] | None = None,
    protected_names: set[str] | None = None,
    owner_run_id: str | None = None,
    authorized_scopes: set[str] | None = None,
    is_worktree_clean_fn: Callable[[Path], bool] = check_worktree_clean,
    execute_delete_fn: Callable[[str], Any] | None = None,
    verify_deleted_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Perform explicitly authorized cleanup only after passing all safety preconditions.

    Never reports a resource as cleaned without an executor callback and positive
    deletion confirmation (via callback return value and/or verify_deleted_fn).
    """
    scopes = authorized_scopes or set()
    if "docker" in scopes and docker_targets and not (isinstance(owner_run_id, str) and owner_run_id.strip()):
        raise CleanupSafetyError(
            "CLEANUP_REFUSED: docker cleanup requires explicit owner_run_id matching target ownership"
        )
    check = validate_cleanup_preconditions(
        worktree_path=worktree_path,
        branch_absorbed=branch_absorbed,
        active_references=active_references,
        docker_targets=docker_targets,
        protected_names=protected_names,
        owner_run_id=owner_run_id,
        is_worktree_clean_fn=is_worktree_clean_fn,
    )
    if not check.safe:
        raise CleanupSafetyError("CLEANUP_REFUSED: " + "; ".join(check.reasons))

    targets_to_clean: list[str] = []
    if "worktree" in scopes and worktree_path is not None:
        targets_to_clean.append(f"worktree:{worktree_path}")
    if "docker" in scopes:
        for target in docker_targets or []:
            ident = str(target.get("id") or target["name"]).strip()
            targets_to_clean.append(f"docker:{ident}")

    cleaned: list[str] = []
    pending: list[str] = []
    failed: list[str] = []
    unverified: list[str] = []

    for resource_key in targets_to_clean:
        if execute_delete_fn is None:
            pending.append(resource_key)
            continue
        try:
            outcome = execute_delete_fn(resource_key)
        except Exception:
            failed.append(resource_key)
            continue
        if verify_deleted_fn is not None:
            try:
                verified = verify_deleted_fn(resource_key) is True
            except Exception:
                verified = False
            if verified:
                cleaned.append(resource_key)
            else:
                unverified.append(resource_key)
        elif _is_delete_confirmed(outcome):
            cleaned.append(resource_key)
        elif outcome is False or (
            isinstance(outcome, dict)
            and (
                any(outcome.get(k, True) is not True for k in ("ok", "success"))
                or bool(outcome.get("error"))
                or outcome.get("deleted") is False
            )
        ):
            failed.append(resource_key)
        else:
            unverified.append(resource_key)

    return {
        "cleaned": cleaned,
        "pending": pending,
        "failed": failed,
        "unverified": unverified,
        "preconditions_passed": True,
    }
