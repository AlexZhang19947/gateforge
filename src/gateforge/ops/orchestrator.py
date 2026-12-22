"""End-to-end delivery orchestrator: isolated worktree, coder adapter, pre-handoff, resume."""

from __future__ import annotations

import inspect
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.codex_cli import CodexCliAdapter
from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.adapters.orca_host import OrcaHostAdapter
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import RunStateMachine, determine_initial_track
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops.issue_sync import claim_github_issue
from gateforge.routing.config import (
    default_config_root,
    default_state_root,
    load_models_config,
    load_project_profile,
)
from gateforge.routing.policy import (
    ModelVerificationResult,
    RoutingPolicyError,
    build_frozen_routing_snapshot,
    verify_actual_model,
)
from gateforge.verification.pre_handoff import (
    LocalCheckResult,
    build_control_plane_handoff,
    run_local_checks,
)


class OrchestratorGitError(RuntimeError):
    """Raised when an isolated git worktree or diff operation fails."""


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise OrchestratorGitError(f"git {' '.join(args)} failed: {stderr}")
    return proc


def _git_text(cwd: Path, args: list[str]) -> str:
    return _run_git(cwd, args).stdout.decode("utf-8", errors="replace")


def create_isolated_worktree(
    *,
    repo_path: Path,
    base_branch: str,
    branch_name: str,
    worktree_path: Path,
) -> str:
    """Create an isolated git worktree under state_root without touching the main worktree."""
    repo = Path(repo_path)
    target = Path(worktree_path)
    if not repo.exists():
        raise OrchestratorGitError(f"Repository path does not exist: {repo}")
    if target.exists():
        raise OrchestratorGitError(f"Worktree path already exists: {target}")
    base_sha = _git_text(repo, ["rev-parse", "--verify", base_branch]).strip()
    if not base_sha:
        raise OrchestratorGitError(f"Could not resolve base branch {base_branch!r} in {repo}")
    target.parent.mkdir(parents=True, exist_ok=True)
    _run_git(repo, ["worktree", "add", "-b", branch_name, str(target), base_branch])
    return base_sha


def select_adapter_for_slot(slot_cfg: dict[str, Any]) -> Any:
    """Select an execution adapter from a frozen slot config (engine / pool / provider)."""
    override = slot_cfg.get("adapter_override")
    if override is not None:
        return override
    engine = str(slot_cfg.get("engine", "")).strip().lower()
    pool = str(slot_cfg.get("pool", "")).strip().lower()
    provider = str(slot_cfg.get("provider", "")).strip().lower()

    if engine in {"host", "orca", "orca_host"} or "host" in pool or provider in {"host_runtime", "orca"}:
        return OrcaHostAdapter()
    if (
        engine in {"opencode", "opencode_cli"}
        or provider in {"opencode", "deepseek"}
        or "opencode" in pool
        or "secondary" in pool
    ):
        return OpenCodeCliAdapter()
    if (
        engine in {"cli", "codex", "codex_cli", ""}
        or provider in {"openai", "codex"}
        or "codex" in pool
        or "primary" in pool
    ):
        return CodexCliAdapter()
    raise ValueError(f"Unsupported adapter slot configuration: engine={engine!r}, pool={pool!r}, provider={provider!r}")


DEFAULT_TRACK_TIMEOUT_SECONDS: dict[str, float] = {
    "fast": 600.0,
    "standard": 1200.0,
    "heavy": 1800.0,
}


def resolve_executor_timeout_seconds(track: str, timeout_override: float | None = None) -> float:
    """Resolve executor timeout in seconds by track, with optional explicit override."""
    if timeout_override is not None:
        if timeout_override <= 0:
            raise ValueError("timeout_seconds must be positive")
        return float(timeout_override)
    return float(DEFAULT_TRACK_TIMEOUT_SECONDS.get(str(track).strip().lower(), 1200.0))


def _accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def _invoke_adapter(
    adapter: Any,
    *,
    prompt: str,
    cwd: Path,
    model: str,
    effort: str,
    timeout_seconds: float | None = None,
) -> EngineInvocationResult:
    if hasattr(adapter, "invoke"):
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "cwd": str(cwd),
            "model": model,
            "effort": effort,
            "read_only": False,
        }
        if timeout_seconds is not None and _accepts_kwarg(adapter.invoke, "timeout_seconds"):
            kwargs["timeout_seconds"] = timeout_seconds
        return adapter.invoke(**kwargs)
    if hasattr(adapter, "launch_agent"):
        kwargs = {
            "agent_id": "slot:coder",
            "model": model,
            "prompt": prompt,
            "workspace": str(cwd),
            "effort": effort,
        }
        if timeout_seconds is not None and _accepts_kwarg(adapter.launch_agent, "timeout_seconds"):
            kwargs["timeout_seconds"] = timeout_seconds
        return adapter.launch_agent(**kwargs)
    raise TypeError(f"Adapter {type(adapter).__name__} exposes neither invoke() nor launch_agent()")


def _list_worktree_partial_changes(worktree_path: Path) -> list[str]:
    """Return modified or untracked file paths in the worktree (best-effort)."""
    try:
        status = _git_text(worktree_path, ["status", "--porcelain"])
    except Exception:
        return []
    files: list[str] = []
    seen: set[str] = set()
    for raw_line in status.splitlines():
        if len(raw_line) < 4:
            continue
        entry = raw_line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        entry = entry.strip('"')
        if entry and entry not in seen:
            seen.add(entry)
            files.append(entry)
    return files


def _commit_worktree_changes(worktree_path: Path, run_id: str) -> None:
    status = _git_text(worktree_path, ["status", "--porcelain"])
    if not status.strip():
        return
    _run_git(worktree_path, ["add", "-A"])
    _run_git(
        worktree_path,
        [
            "-c",
            "user.name=gateforge",
            "-c",
            "user.email=gateforge@localhost",
            "commit",
            "-m",
            f"gateforge: deliver {run_id}",
        ],
    )


def _collect_git_facts(worktree_path: Path, base_sha: str) -> dict[str, Any]:
    head_sha = _git_text(worktree_path, ["rev-parse", "HEAD"]).strip()
    merge_tree_sha = _git_text(worktree_path, ["rev-parse", "HEAD^{tree}"]).strip()
    diff_range = f"{base_sha}..{head_sha}"
    diff_text = _git_text(worktree_path, ["diff", diff_range])
    names_out = _git_text(worktree_path, ["diff", "--name-only", diff_range])
    changed_files = [line.strip() for line in names_out.splitlines() if line.strip()]
    return {
        "head_sha": head_sha,
        "merge_tree_sha": merge_tree_sha,
        "diff_text": diff_text,
        "changed_files": changed_files,
    }


def _summary(
    *,
    run: dict[str, Any],
    worktree_path: Path,
    branch_name: str,
    candidate_id: str | None,
    model_verified: bool,
    handoff_accepted: bool,
    failure_reason: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    merge_tree_sha: str | None = None,
    changed_files: list[str] | None = None,
    issue_claim: dict[str, Any] | None = None,
    executor_timeout_seconds: float | None = None,
    partial_changed_files: list[str] | None = None,
) -> dict[str, Any]:
    out = {
        "ok": bool(handoff_accepted),
        "run_id": run["run_id"],
        "phase": run["phase"],
        "status": run["status"],
        "track": run["track"],
        "candidate_id": candidate_id,
        "worktree_path": str(worktree_path),
        "branch_name": branch_name,
        "model_verified": bool(model_verified),
        "handoff_accepted": bool(handoff_accepted),
        "pre_handoff_retries": int(run.get("pre_handoff_retries") or 0),
        "task_kind": run.get("task_kind"),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "merge_tree_sha": merge_tree_sha,
        "changed_files": list(changed_files or []),
        "failure_reason": failure_reason,
    }
    if executor_timeout_seconds is not None:
        out["executor_timeout_seconds"] = executor_timeout_seconds
    if partial_changed_files:
        out["partial_changed_files"] = list(partial_changed_files)
        out["resume_hint"] = (
            f"Worktree {worktree_path} already has {len(partial_changed_files)} "
            "modified/untracked file(s); resume in-place instead of discarding."
        )
    if issue_claim is not None:
        out["issue_claim"] = issue_claim
    return out


def run_delivery_pipeline(
    *,
    project_id: str,
    repo_key: str | None,
    goal: str,
    tier: str = "M",
    risk: str = "normal",
    task_kind: str = "feature",
    gh_issue: int | None = None,
    timeout_seconds: float | None = None,
    config_root: Path | None = None,
    state_root: Path | None = None,
    run_id: str | None = None,
    expected_paths: list[str] | None = None,
    adapter_override: Any = None,
    github_client_override: Any = None,
    local_check_commands: list[str] | None = None,
    causal_repro: dict[str, Any] | None = None,
    waiver_reason: str | None = None,
) -> dict[str, Any]:
    """Run the full single-slot delivery loop from isolated worktree to VERIFY handoff."""
    cfg_root = Path(config_root) if config_root is not None else default_config_root()
    st_root = Path(state_root) if state_root is not None else default_state_root()

    models_cfg = load_models_config(config_root=cfg_root)
    profile = load_project_profile(project_id, config_root=cfg_root)
    repos = profile.get("repos", {})
    if not repos:
        raise ValueError(f"Profile {project_id!r} defines no repos")
    chosen_key = repo_key or next(iter(repos.keys()))
    if chosen_key not in repos:
        raise ValueError(f"Unknown repo key {chosen_key!r}; available: {sorted(repos.keys())}")
    repo_cfg = repos[chosen_key]
    repo_path = Path(repo_cfg["local_path"])
    base_branch = repo_cfg.get("default_base_branch", "main")
    expected = list(expected_paths or [])
    high_risk_paths = list(profile.get("high_risk_paths") or [])

    track = determine_initial_track(
        tier=tier,
        risk=risk,
        expected_paths=expected,
        high_risk_paths=high_risk_paths,
    )
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track=track)

    resolved_run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    branch_name = f"gateforge/{resolved_run_id}"
    worktree_path = st_root / "worktrees" / resolved_run_id
    base_sha = create_isolated_worktree(
        repo_path=repo_path,
        base_branch=base_branch,
        branch_name=branch_name,
        worktree_path=worktree_path,
    )

    task_contract = make_task_contract(
        run_id=resolved_run_id,
        project_id=project_id,
        repo_id=repo_cfg["repo_id"],
        tier=tier,
        risk=risk,
        track=track,
        task_kind=task_kind,
        objective=goal,
        root_cause=goal,
        acceptance_criteria=[
            {"id": "AC-1", "desc": f"Deliver requested goal: {goal}", "verify_type": "automated"}
        ],
        expected_paths=expected,
    )

    store = ControlPlaneStore(st_root / "state.db")
    fsm = RunStateMachine(store)
    run = fsm.start_run(
        task_contract=task_contract,
        routing_snapshot=routing,
        branch_name=branch_name,
        worktree_path=str(worktree_path),
    )
    epoch = int(run["owner_epoch"])
    run = fsm.transition(
        resolved_run_id,
        epoch,
        phase="IMPLEMENT",
        status="RUNNING",
        event_type="IMPLEMENT_STARTED",
        event_payload={
            "branch_name": branch_name,
            "worktree_path": str(worktree_path),
            **({"gh_issue": gh_issue} if gh_issue is not None else {}),
        },
    )
    epoch = int(run["owner_epoch"])

    issue_claim_receipt: dict[str, Any] | None = None
    if gh_issue is not None:
        issue_claim_receipt = claim_github_issue(
            store=store,
            run_id=resolved_run_id,
            owner_epoch=epoch,
            repo_id=repo_cfg["repo_id"],
            issue_number=gh_issue,
            branch_name=branch_name,
            base_branch=base_branch,
            profile=profile,
            client=github_client_override,
        )

    slots = routing.get("frozen_slots", {})
    coder_slot = slots.get("slot:coder")
    if coder_slot is None:
        reason = "routing snapshot is missing slot:coder"
        run = fsm.record_pre_handoff_failure(resolved_run_id, epoch, reason)
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=None,
            model_verified=False,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
        )

    slot_cfg = dict(coder_slot)
    adapter = adapter_override if adapter_override is not None else select_adapter_for_slot(slot_cfg)
    declared_model = str(slot_cfg.get("model", ""))
    effort = str(slot_cfg.get("effort", "medium"))
    prompt = (
        f"Task contract {resolved_run_id}: {goal}\n"
        f"Repository: {repo_cfg['repo_id']} on branch {branch_name}\n"
        "Modify files only inside the current working directory."
    )

    effective_timeout = resolve_executor_timeout_seconds(track, timeout_seconds)
    invocation_error: str | None = None
    try:
        invocation = _invoke_adapter(
            adapter,
            prompt=prompt,
            cwd=worktree_path,
            model=declared_model,
            effort=effort,
            timeout_seconds=effective_timeout,
        )
    except Exception as exc:  # pragma: no cover - defensive path for adapter failures
        invocation = None
        invocation_error = f"executor_error: {exc}"

    model_verified = False
    model_verification_blocked = False
    verification_payload: dict[str, Any]
    verification_reason = ""
    if invocation is not None:
        try:
            verification: ModelVerificationResult = verify_actual_model(
                declared_model=declared_model,
                actual_model=invocation.actual_model,
                track=str(run["track"]),
            )
            model_verified = bool(verification.verified)
            verification_reason = verification.reason
            verification_payload = {
                "declared_model": verification.declared_model,
                "actual_model": verification.actual_model,
                "verified": model_verified,
                "reason": verification_reason,
                "track": run["track"],
            }
        except RoutingPolicyError as exc:
            model_verified = False
            model_verification_blocked = True
            verification_reason = str(exc)
            verification_payload = {
                "declared_model": declared_model,
                "actual_model": invocation.actual_model,
                "verified": False,
                "reason": verification_reason,
                "track": run["track"],
            }
    else:
        verification_reason = invocation_error or "executor invocation failed"
        verification_payload = {
            "declared_model": declared_model,
            "actual_model": None,
            "verified": False,
            "reason": verification_reason,
            "track": run["track"],
        }

    store.add_receipt(resolved_run_id, epoch, "model_verification", verification_payload)

    if invocation is None:
        reason = invocation_error or "executor invocation failed"
        partial_files = _list_worktree_partial_changes(worktree_path)
        run = fsm.record_pre_handoff_failure(resolved_run_id, epoch, reason)
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=None,
            model_verified=False,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
            issue_claim=issue_claim_receipt,
            executor_timeout_seconds=effective_timeout,
            partial_changed_files=partial_files,
        )

    if isinstance(invocation.usage, dict):
        store.add_receipt(
            resolved_run_id,
            epoch,
            "executor_invocation",
            {
                "engine": getattr(adapter, "engine_name", type(adapter).__name__),
                "exit_code": invocation.exit_code,
                "session_id": invocation.session_id,
                "declared_model": invocation.declared_model,
                "actual_model": invocation.actual_model,
                "timeout_seconds": effective_timeout,
                "usage": invocation.usage,
            },
        )

    if invocation.exit_code != 0:
        reason = f"executor exit_code={invocation.exit_code}: {invocation.stderr.strip()[:200]}"
        partial_files = _list_worktree_partial_changes(worktree_path)
        run = fsm.record_pre_handoff_failure(resolved_run_id, epoch, reason)
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=None,
            model_verified=model_verified,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
            issue_claim=issue_claim_receipt,
            executor_timeout_seconds=effective_timeout,
            partial_changed_files=partial_files,
        )

    if model_verification_blocked:
        reason = f"model verification failed: {verification_reason}"
        run = fsm.record_pre_handoff_failure(resolved_run_id, epoch, reason)
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=None,
            model_verified=False,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
        )
    if not model_verified:
        store.append_event(
            resolved_run_id,
            epoch,
            "MODEL_UNVERIFIED_WARNING",
            {"declared_model": declared_model, "reason": verification_reason, "track": run["track"]},
        )

    _commit_worktree_changes(worktree_path, resolved_run_id)
    facts = _collect_git_facts(worktree_path, base_sha)
    head_sha = facts["head_sha"]
    merge_tree_sha = facts["merge_tree_sha"]
    diff_text = facts["diff_text"]
    changed_files = facts["changed_files"]

    cas = RedactedCAS(st_root / "cas")
    if local_check_commands is not None:
        commands = list(local_check_commands)
    else:
        profile_verification = profile.get("verification") or {}
        repo_verification = repo_cfg.get("verification") or {}
        commands = list(repo_verification.get("l1_commands") or profile_verification.get("l1_commands") or [])

    local_checks: list[LocalCheckResult] = run_local_checks(
        commands=commands,
        cwd=worktree_path,
        cas=cas,
    )

    round_num = max(1, int(run.get("round") or 0) + 1)
    protected_test_paths = list(profile.get("protected_test_paths") or [])
    repo_protected = (repo_cfg.get("verification") or {}).get("protected_test_paths") or []
    for item in repo_protected:
        if item not in protected_test_paths:
            protected_test_paths.append(item)

    effective_causal_repro = causal_repro
    if task_kind == "bugfix" and effective_causal_repro is None:
        effective_causal_repro = {
            "waiver_reason": (waiver_reason or "no external base-red/head-green reproduction pair supplied")
        }

    handoff = build_control_plane_handoff(
        run_id=resolved_run_id,
        round_num=round_num,
        owner_epoch=epoch,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_tree_sha=merge_tree_sha,
        diff_text=diff_text,
        changed_files=changed_files,
        expected_paths=expected,
        high_risk_paths=high_risk_paths,
        local_checks=local_checks,
        verification_mode="local_unit",
        protected_test_paths=protected_test_paths,
        causal_repro=effective_causal_repro,
    )
    candidate_id = handoff["candidate"]["candidate_id"]

    failed_checks = [c for c in local_checks if c.returncode != 0]
    scan_clean = bool(handoff["control_plane_facts"].get("secret_scan_ok"))
    if failed_checks or not scan_clean:
        reasons: list[str] = []
        if failed_checks:
            reasons.append(
                "local_checks_failed: "
                + "; ".join(f"{c.cmd!r} exit={c.returncode}" for c in failed_checks)
            )
        if not scan_clean:
            reasons.append("secret_scan_failed")
        reason = " | ".join(reasons)
        run = fsm.record_pre_handoff_failure(resolved_run_id, epoch, reason)
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=candidate_id,
            model_verified=model_verified,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
            head_sha=head_sha,
            merge_tree_sha=merge_tree_sha,
            changed_files=changed_files,
        )

    run = fsm.submit_handoff(
        resolved_run_id,
        epoch,
        handoff,
        high_risk_paths=high_risk_paths,
    )
    return _summary(
        run=run,
        worktree_path=worktree_path,
        branch_name=branch_name,
        candidate_id=candidate_id,
        model_verified=model_verified,
        handoff_accepted=True,
        failure_reason=None,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_tree_sha=merge_tree_sha,
        changed_files=changed_files,
        issue_claim=issue_claim_receipt,
        executor_timeout_seconds=effective_timeout,
    )


def resume_run_pipeline(
    *,
    run_id: str,
    state_root: Path,
    probe_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Reload a run and reconcile all non-terminal WAL ops before continuing."""
    st_root = Path(state_root)
    store = ControlPlaneStore(st_root / "state.db")
    wal = ExternalWAL(store)
    run = store.get_run(run_id)
    pending_before = wal.list_pending_reconcile(run_id)

    reconciled: list[dict[str, Any]] = []
    needs_probe = False
    if pending_before and probe_fn is None:
        needs_probe = True
        message = "pending WAL reconciliation requires probe_fn before resuming"
        pending_wal = pending_before
    elif pending_before:
        reconciled = wal.reconcile_pending(
            run_id=run_id,
            owner_epoch=int(run["owner_epoch"]),
            probe_fn=probe_fn,
        )
        pending_wal = wal.list_pending_reconcile(run_id)
        needs_probe = bool(pending_wal)
        message = "reconciled pending WAL operations" if not needs_probe else "some WAL operations remain pending"
        run = store.get_run(run_id)
    else:
        pending_wal = []
        message = "no pending WAL operations"

    return {
        "run_id": run["run_id"],
        "phase": run["phase"],
        "status": run["status"],
        "track": run["track"],
        "task_kind": run.get("task_kind"),
        "owner_epoch": int(run["owner_epoch"]),
        "round": int(run.get("round") or 0),
        "pre_handoff_retries": int(run.get("pre_handoff_retries") or 0),
        "active_candidate_id": run.get("active_candidate_id"),
        "worktree_path": run.get("worktree_path"),
        "branch_name": run.get("branch_name"),
        "needs_probe": needs_probe,
        "message": message,
        "reconciled": reconciled,
        "pending_wal": pending_wal,
    }
