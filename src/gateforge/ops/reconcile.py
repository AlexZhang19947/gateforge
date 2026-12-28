"""Read-only orphan run reconciliation for `gateforge status --reconcile`.

Never mutates SQLite state.db, never aborts runs automatically, and never deletes worktrees.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Callable


def is_pid_alive(pid: int | None) -> bool | None:
    """Return unknown when zero-signal probing is not safe on this host."""
    if os.name != "posix":
        return None
    if pid is None or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def inspect_worktree_readonly(worktree_path: str | None) -> dict[str, Any]:
    """Inspect a worktree path without modifying git state or files."""
    if not worktree_path:
        return {
            "path": None,
            "exists": False,
            "dirty": False,
            "changed_files": [],
            "changed_files_count": 0,
            "head_sha": None,
            "branch": None,
        }
    wt = Path(worktree_path)
    if not wt.exists():
        return {
            "path": str(wt),
            "exists": False,
            "dirty": False,
            "changed_files": [],
            "changed_files_count": 0,
            "head_sha": None,
            "branch": None,
        }

    from gateforge.adapters.local_git import check_local_git, local_git_env
    try:
        check_local_git(wt)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return {"path": str(wt), "exists": True, "git_status_ok": False, "dirty": None,
                "changed_files": [], "changed_files_count": 0, "head_sha": None, "branch": None}
    changed_files: list[str] = []
    status_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(wt), "status", "--porcelain"],
        capture_output=True, env=local_git_env(), stdin=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    git_status_ok = status_proc.returncode == 0
    if git_status_ok:
        seen: set[str] = set()
        for raw_line in status_proc.stdout.splitlines():
            if len(raw_line) < 4:
                continue
            entry = raw_line[3:].strip()
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1].strip()
            entry = entry.strip('"')
            if entry and entry not in seen:
                seen.add(entry)
                changed_files.append(entry)

    head_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(wt), "rev-parse", "HEAD"],
        capture_output=True, env=local_git_env(), stdin=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    branch_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, env=local_git_env(), stdin=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return {
        "path": str(wt),
        "exists": True,
        "git_status_ok": git_status_ok,
        "dirty": bool(changed_files) if git_status_ok else None,
        "changed_files": changed_files,
        "changed_files_count": len(changed_files),
        "head_sha": head_proc.stdout.strip() if head_proc.returncode == 0 else None,
        "branch": branch_proc.stdout.strip() if branch_proc.returncode == 0 else None,
    }


def _classify_running_run(
    *,
    run: dict[str, Any],
    pid_alive: bool,
    worktree: dict[str, Any],
    pending_wal: list[dict[str, Any]],
    manual_wal: list[dict[str, Any]],
    last_exit_code: int | None,
    external_state: dict[str, Any] | None,
) -> tuple[str, str]:
    ext = external_state or {}
    if ext.get("delivered") or ext.get("pr_merged") or ext.get("issue_closed"):
        return (
            "EXTERNAL_DELIVERY_CANDIDATE",
            "External state indicates delivery/merge/closure occurred outside GateForge. "
            "Verify external PR/commit history and close out as externally delivered while "
            "preserving audit evidence; do NOT auto-abort or delete worktree.",
        )

    if manual_wal:
        return (
            "MANUAL_WAL_BLOCKED",
            "Run has WAL operation(s) in MANUAL_REQUIRED state. Reconcile remote side effects "
            "manually before resuming or closing out.",
        )

    if pending_wal:
        return (
            "PENDING_WAL_RECONCILE",
            f"Run has {len(pending_wal)} unconfirmed WAL operation(s). Run `gateforge resume {run['run_id']}` "
            "with remote truth probe before taking any further action.",
        )

    if pid_alive:
        return (
            "ACTIVE_EXECUTOR",
            f"Executor PID {run.get('active_executor_pid')} is alive; do not interrupt or clean up.",
        )

    # No live executor PID while status is RUNNING -> suspected orphan.
    if worktree.get("exists") and worktree.get("dirty"):
        return (
            "STALE_EXECUTOR",
            f"No active executor process (pid={run.get('active_executor_pid')}, last_exit_code={last_exit_code}), "
            f"but worktree has {worktree['changed_files_count']} uncommitted/untracked file(s). "
            "Check whether work was completed externally (EXTERNAL_DELIVERY_CANDIDATE) or resume in-place; "
            "do NOT auto-abort or delete worktree.",
        )

    if run.get("external_pr_number") is not None:
        return (
            "EXTERNAL_DELIVERY_CANDIDATE",
            f"No active executor process, and external PR #{run.get('external_pr_number')} is linked. "
            "Verify PR merge/close status externally before reconciling.",
        )

    return (
        "STALE_EXECUTOR",
        f"No active executor process in phase {run['phase']} (pid={run.get('active_executor_pid')}, "
        f"last_exit_code={last_exit_code}). Inspect worktree/external PRs and explicitly resume, "
        "supersede, or abort; never auto-abort.",
    )


def reconcile_runs_readonly(
    *,
    state_root: Path,
    project_id: str | None = None,
    pid_alive_fn: Callable[[int | None], bool] = is_pid_alive,
    worktree_inspector: Callable[[str | None], dict[str, Any]] = inspect_worktree_readonly,
    external_probe_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Perform pure read-only reconciliation of RUNNING runs in state.db."""
    from gateforge.core.fsm import TransitionError
    from gateforge.routing.quota import check_unscoped_preview
    if project_id is not None and not project_id.strip():
        raise TransitionError("PROJECT_REQUIRED")
    db_path = Path(state_root) / "state.db"
    if not db_path.exists():
        return {
            "read_only": True,
            "side_effects": "none",
            "db_path": str(db_path),
            "db_exists": False,
            "total_runs": 0,
            "running_runs": 0,
            "orphan_candidates": [],
            "runs": [],
        }

    from gateforge.ops.inspection import inventory
    try:
        initial = db_path.stat()
    except OSError:
        raise TransitionError("EVIDENCE_UNSTABLE") from None

    def before_callback():
        check_unscoped_preview(db_path.parent)
        try:
            current = db_path.stat()
        except OSError:
            raise TransitionError("EVIDENCE_UNSTABLE") from None
        if (not os.path.samestat(initial, current) or initial.st_ctime_ns != current.st_ctime_ns
                or initial.st_mtime_ns != current.st_mtime_ns):
            raise TransitionError("EVIDENCE_UNSTABLE")

    probes, runs, facts = inventory(Path(state_root), project_id=project_id, details=True)
    count = len(runs)
    if probes:
        manual = [r for r in probes.values() if r["action"] == "MANUAL_REQUIRED"]
        return {"read_only": True, "side_effects": "none", "db_exists": True, "total_runs": count,
                "running_runs": sum(r["status"] == "RUNNING" for r in probes.values()),
                "sealed_runs": [r for r in probes.values() if r["action"] == "SEALED"],
                "scope": "STATIC_ONLY", "orphan_candidates": manual, "runs": list(probes.values())}
    for run in runs:
        model = facts.get(run["run_id"], (None,))[-1]
        if model:
            run["model_invocation"] = model
    if os.name != "posix":
        return {"read_only":True, "side_effects":"none", "db_exists":True, "total_runs":count,
                "running_runs":sum(r["status"] == "RUNNING" for r in runs),
                "scope":"STATIC_ONLY", "pid_state":"UNKNOWN", "orphan_candidates":[], "runs":runs}
    orphan_candidates: list[dict[str, Any]] = []
    running_count = 0

    for run in runs:
        if run.get("status") != "RUNNING":
            continue
        running_count += 1
        run_id = str(run["run_id"])
        # Recheck at callback boundaries. Never read another inventory or
        # hand a newly protected scope to a Git/PID/remote callback.
        try:
            before_callback()
        except TransitionError:
            return {"read_only": True, "side_effects":"none", "db_exists":True, "total_runs":count,
                    "running_runs":sum(r["status"] == "RUNNING" for r in runs),
                    "scope":"STATIC_ONLY", "orphan_candidates":[], "runs":runs}
        pid = run.get("active_executor_pid")
        pid_alive = bool(pid_alive_fn(pid))
        before_callback()
        worktree = worktree_inspector(run.get("worktree_path"))
        pending_wal, manual_wal, receipts, model = facts[run_id]

        last_exit_code: int | None = None
        last_timed_out: bool | None = None
        for r in reversed(receipts):
            if r.get("receipt_type") == "executor_invocation" and isinstance(r.get("payload"), dict):
                payload = r["payload"]
                if "exit_code" in payload:
                    last_exit_code = payload.get("exit_code")
                if "timed_out" in payload:
                    last_timed_out = payload.get("timed_out")
                break

        if external_probe_fn is not None:
            before_callback()
        external_state = external_probe_fn(run, receipts) if external_probe_fn is not None else None
        classification, recommendation = _classify_running_run(
            run=run,
            pid_alive=pid_alive,
            worktree=worktree,
            pending_wal=pending_wal,
            manual_wal=manual_wal,
            last_exit_code=last_exit_code,
            external_state=external_state,
        )
        if model:
            classification = "MODEL_" + model["state"]
            recommendation = model["action"]
        entry = {
            "model_invocation": model,
            "run_id": run_id,
            "project_id": run.get("project_id"),
            "repo_id": run.get("repo_id"),
            "phase": run.get("phase"),
            "status": run.get("status"),
            "track": run.get("track"),
            "updated_at": run.get("updated_at"),
            "classification": classification,
            "is_suspected_orphan": classification != "ACTIVE_EXECUTOR",
            "active_executor_pid": pid,
            "pid_alive": pid_alive,
            "pre_handoff_retries": int(run.get("pre_handoff_retries") or 0),
            "last_executor_exit_code": last_exit_code,
            "last_executor_timed_out": last_timed_out,
            "external_pr_number": run.get("external_pr_number"),
            "pending_wal_count": len(pending_wal),
            "manual_required_wal_count": len(manual_wal),
            "worktree": worktree,
            "external_state": external_state,
            "recommendation": recommendation,
        }
        orphan_candidates.append(entry)

    return {
        "read_only": True,
        "side_effects": "none",
        "db_path": str(db_path),
        "db_exists": True,
        "total_runs": len(runs),
        "running_runs": running_count,
        "orphan_candidates": orphan_candidates,
        "runs": runs,
    }
