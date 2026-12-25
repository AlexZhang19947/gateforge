"""Batch-3 autonomous drive loop (`gateforge drive <run_id> --until verify`).

Drives an existing run continuously across local, side-effect-free phases
(SCOUT -> ROUTE_PRE_REVIEW -> IMPLEMENT -> VERIFY) with strict safety invariants:
- `--until` is restricted to `scout|route_pre_review|implement|verify` (default: `verify`);
  external PR / merge / staging / closeout writes are strictly forbidden.
- Single effective driver enforced via `owner_epoch + expected_phase` CAS.
- Immediately halts on WAITING_HUMAN / BLOCKED / UNKNOWN / TAKEN_OVER / HIGH_RISK_GATE /
  pending or manual WAL / concurrent epoch or phase conflict / no-progress / max_steps.
- `--until` can only shorten execution scope and can never bypass any gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import RunStateMachine, TransitionError
from gateforge.core.store import (
    ControlPlaneStore,
    EpochConflictError,
    PhaseConflictError,
)
from gateforge.core.wal import ExternalWAL
from gateforge.ops.orchestrator import (
    _collect_git_facts,
    _commit_worktree_changes,
    _git_text,
    _invoke_adapter,
    _list_worktree_partial_changes,
    create_isolated_worktree,
    resolve_executor_timeout_seconds,
    select_adapter_for_slot,
)
from gateforge.ops.verify_and_pr import run_independent_verify
from gateforge.routing.config import (
    ConfigError,
    default_config_root,
    default_state_root,
    load_project_profile,
)
from gateforge.routing.policy import RoutingPolicyError, verify_actual_model
from gateforge.verification.pre_handoff import (
    LocalCheckResult,
    build_control_plane_handoff,
    run_local_checks,
)

ALLOWED_DRIVE_UNTIL: tuple[str, ...] = ("scout", "route_pre_review", "implement", "verify")
_UNTIL_TO_PHASE: dict[str, str] = {
    "scout": "SCOUT",
    "route_pre_review": "ROUTE_PRE_REVIEW",
    "implement": "IMPLEMENT",
    "verify": "VERIFY",
}
_PHASE_ORDER: dict[str, int] = {
    "SCOUT": 0,
    "ROUTE_PRE_REVIEW": 1,
    "IMPLEMENT": 2,
    "VERIFY": 3,
    "MERGE": 4,
    "STAGING_VERIFY": 5,
    "GATE_DONE": 6,
    "CLOSED": 7,
}

DRIVE_STOP_STATUSES: frozenset[str] = frozenset(
    {
        "WAITING_HUMAN",
        "BLOCKED",
        "UNKNOWN",
        "TAKEN_OVER",
        "WAITING_LOCK",
        "FAILED",
        "CANCELLED",
        "SUPERSEDED",
        "COMPLETED",
        "PENDING_DONE",
    }
)

DEFAULT_MAX_STEPS = 12
HARD_MAX_STEPS = 50


def normalize_drive_until(until: str | None) -> str:
    """Validate and normalize `--until`; strictly forbids merge/staging/done/closed."""
    value = str(until if until is not None else "verify").strip().lower()
    if value not in _UNTIL_TO_PHASE:
        raise ValueError(
            f"Unsupported --until target {until!r}; allowed in batch-3 drive: {list(ALLOWED_DRIVE_UNTIL)}"
        )
    return value


def _state_fingerprint(run: dict[str, Any]) -> tuple[Any, ...]:
    phase_results = run.get("phase_results") or {}
    return (
        str(run.get("phase") or ""),
        str(run.get("status") or ""),
        int(run.get("round") or 0),
        run.get("active_candidate_id"),
        int(run.get("pre_handoff_retries") or 0),
        int(run.get("owner_epoch") or 0),
        phase_results.get("HIGH_RISK_GATE"),
    )


def _check_halt_reason(
    *,
    run: dict[str, Any],
    owner_epoch: int,
    wal: ExternalWAL,
) -> str | None:
    if int(run["owner_epoch"]) != owner_epoch:
        return "EPOCH_CONFLICT"
    status = str(run["status"])
    if status in DRIVE_STOP_STATUSES:
        return status
    if (run.get("phase_results") or {}).get("HIGH_RISK_GATE") == "WAITING_HUMAN":
        return "WAITING_HUMAN"
    if wal.list_manual_required(run["run_id"]):
        return "BLOCKED_BY_MANUAL_WAL"
    if wal.list_pending_reconcile(run["run_id"]):
        return "PENDING_WAL_RECONCILE"
    return None


def _load_profile_optional(project_id: str, config_root: Path) -> dict[str, Any] | None:
    try:
        return load_project_profile(project_id, config_root=config_root)
    except (ConfigError, FileNotFoundError, ValueError):
        return None


def _resolve_repo_cfg(profile: dict[str, Any] | None, repo_id: str) -> dict[str, Any] | None:
    if not profile:
        return None
    repos = profile.get("repos") or {}
    if not isinstance(repos, dict):
        return None
    for cfg in repos.values():
        if isinstance(cfg, dict) and cfg.get("repo_id") == repo_id:
            return cfg
    if len(repos) == 1:
        only = next(iter(repos.values()))
        if isinstance(only, dict):
            return only
    return None


def _resolve_repo_path_for_drive(
    *,
    run: dict[str, Any],
    profile: dict[str, Any] | None,
    repo_path_override: Path | None,
) -> Path | None:
    if repo_path_override is not None:
        return Path(repo_path_override)
    wt = run.get("worktree_path")
    if wt and Path(str(wt)).exists():
        return Path(str(wt))
    repo_cfg = _resolve_repo_cfg(profile, str(run.get("repo_id") or ""))
    if repo_cfg and repo_cfg.get("local_path"):
        return Path(str(repo_cfg["local_path"]))
    return None


def _execute_implement_step(
    *,
    run: dict[str, Any],
    store: ControlPlaneStore,
    fsm: RunStateMachine,
    owner_epoch: int,
    state_root: Path,
    profile: dict[str, Any] | None,
    repo_path_override: Path | None,
    coder_adapter_override: Any,
    local_check_commands: list[str] | None,
    timeout_seconds: float | None,
    causal_repro: dict[str, Any] | None,
    waiver_reason: str | None,
) -> dict[str, Any]:
    """Execute one IMPLEMENT step inside an isolated worktree and submit a handoff."""
    run_id = str(run["run_id"])
    contracts = store.get_contracts(run_id, "task_contract.v1")
    if not contracts:
        reason = f"Run {run_id} is missing task_contract.v1"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}
    task_contract = contracts[-1]

    repo_cfg = _resolve_repo_cfg(profile, str(run["repo_id"])) or {}
    base_branch = str(repo_cfg.get("default_base_branch") or "main")
    high_risk_paths = list((profile or {}).get("high_risk_paths") or [])
    expected_paths = list(task_contract.get("expected_paths") or [])
    goal = str(task_contract.get("objective") or run_id)
    task_kind = str(run.get("task_kind") or task_contract.get("task_kind") or "feature")

    branch_name = str(run.get("branch_name") or f"gateforge/{run_id}")
    wt_raw = run.get("worktree_path")
    if wt_raw and Path(str(wt_raw)).exists():
        worktree_path = Path(str(wt_raw))
        base_sha = _git_text(worktree_path, ["rev-parse", "HEAD"]).strip()
        # Preserve original base_sha if a prior handoff exists.
        prior_handoffs = store.get_contracts(run_id, "execution_handoff.v1")
        if prior_handoffs:
            prior_base = (prior_handoffs[-1].get("candidate") or {}).get("base_sha")
            if prior_base:
                base_sha = str(prior_base)
        run = store.update_run_cas(
            run_id,
            owner_epoch,
            expected_phase="IMPLEMENT",
            status="RUNNING",
            event_type="DRIVE_IMPLEMENT_STARTED",
            event_payload={"worktree_path": str(worktree_path), "branch_name": branch_name},
        )
    else:
        source_repo = repo_path_override or (Path(repo_cfg["local_path"]) if repo_cfg.get("local_path") else None)
        if source_repo is None or not Path(source_repo).exists():
            reason = f"Cannot resolve repository path for run {run_id}; pass --repo or configure profile"
            updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
            return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}
        worktree_path = Path(state_root) / "worktrees" / run_id
        base_sha = create_isolated_worktree(
            repo_path=Path(source_repo),
            base_branch=base_branch,
            branch_name=branch_name,
            worktree_path=worktree_path,
        )
        run = store.update_run_cas(
            run_id,
            owner_epoch,
            expected_phase="IMPLEMENT",
            status="RUNNING",
            branch_name=branch_name,
            worktree_path=str(worktree_path),
            event_type="DRIVE_IMPLEMENT_STARTED",
            event_payload={"worktree_path": str(worktree_path), "branch_name": branch_name, "base_sha": base_sha},
        )

    routing = run.get("routing_snapshot") or {}
    coder_slot = (routing.get("frozen_slots") or {}).get("slot:coder")
    if not isinstance(coder_slot, dict):
        reason = "routing snapshot is missing slot:coder"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    adapter = coder_adapter_override if coder_adapter_override is not None else select_adapter_for_slot(coder_slot)
    declared_model = str(coder_slot.get("model") or "")
    effort = str(coder_slot.get("effort") or "medium")
    effective_timeout = resolve_executor_timeout_seconds(str(run["track"]), timeout_seconds)
    prompt = (
        f"Task contract {run_id}: {goal}\n"
        f"Repository: {run['repo_id']} on branch {branch_name}\n"
        "Modify files only inside the current working directory."
    )

    try:
        invocation = _invoke_adapter(
            adapter,
            prompt=prompt,
            cwd=worktree_path,
            model=declared_model,
            effort=effort,
            timeout_seconds=effective_timeout,
        )
    except Exception as exc:
        reason = f"executor_error: {exc}"
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason="executor_error"
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    model_verification_blocked = False
    verification_reason = ""
    try:
        verification = verify_actual_model(
            declared_model=declared_model,
            actual_model=invocation.actual_model,
            track=str(run["track"]),
        )
        model_verified = bool(verification.verified)
        verification_reason = verification.reason
    except RoutingPolicyError as exc:
        model_verified = False
        model_verification_blocked = True
        verification_reason = str(exc)

    store.add_receipt(
        run_id,
        owner_epoch,
        "model_verification",
        {
            "slot": "slot:coder",
            "declared_model": declared_model,
            "actual_model": invocation.actual_model,
            "verified": model_verified,
            "reason": verification_reason,
            "track": run["track"],
        },
    )

    if invocation.exit_code != 0 or getattr(invocation, "timed_out", False):
        partial_files = _list_worktree_partial_changes(worktree_path)
        reason = f"executor exit_code={invocation.exit_code}: {invocation.stderr.strip()[:200]}"
        updated = fsm.record_pre_handoff_failure(
            run_id,
            owner_epoch,
            reason,
            has_continuing_executor=False,
            timed_out=bool(getattr(invocation, "timed_out", False)),
            exit_reason=str(getattr(invocation, "exit_reason", None) or "nonzero_exit"),
            cleanup_receipt=getattr(invocation, "cleanup_receipt", None),
        )
        return {
            "ok": False,
            "phase": updated["phase"],
            "status": updated["status"],
            "reason": reason,
            "partial_changed_files": partial_files,
        }

    if model_verification_blocked:
        reason = f"model verification failed: {verification_reason}"
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason="model_mismatch"
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    _commit_worktree_changes(worktree_path, run_id)
    facts = _collect_git_facts(worktree_path, base_sha)
    cas = RedactedCAS(Path(state_root) / "cas")
    if local_check_commands is not None:
        commands = list(local_check_commands)
    else:
        profile_ver = (profile or {}).get("verification") or {}
        repo_ver = repo_cfg.get("verification") or {}
        commands = list(repo_ver.get("l1_commands") or profile_ver.get("l1_commands") or [])
    local_checks: list[LocalCheckResult] = run_local_checks(commands=commands, cwd=worktree_path, cas=cas)

    round_num = max(1, int(run.get("round") or 0) + 1)
    protected_test_paths = list((profile or {}).get("protected_test_paths") or [])
    for item in (repo_cfg.get("verification") or {}).get("protected_test_paths") or []:
        if item not in protected_test_paths:
            protected_test_paths.append(item)

    effective_causal_repro = causal_repro
    if task_kind == "bugfix" and effective_causal_repro is None:
        effective_causal_repro = {
            "waiver_reason": (waiver_reason or "no external base-red/head-green reproduction pair supplied")
        }

    handoff = build_control_plane_handoff(
        run_id=run_id,
        round_num=round_num,
        owner_epoch=owner_epoch,
        base_sha=base_sha,
        head_sha=facts["head_sha"],
        merge_tree_sha=facts["merge_tree_sha"],
        diff_text=facts["diff_text"],
        changed_files=facts["changed_files"],
        expected_paths=expected_paths,
        high_risk_paths=high_risk_paths,
        local_checks=local_checks,
        verification_mode="local_unit",
        protected_test_paths=protected_test_paths,
        causal_repro=effective_causal_repro,
    )

    failed_checks = [c for c in local_checks if c.returncode != 0]
    scan_clean = bool(handoff["control_plane_facts"].get("secret_scan_ok"))
    if failed_checks or not scan_clean:
        reason = "local_checks_failed" if failed_checks else "secret_scan_failed"
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason=reason
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    updated = fsm.submit_handoff(run_id, owner_epoch, handoff, high_risk_paths=high_risk_paths)
    return {
        "ok": True,
        "phase": updated["phase"],
        "status": updated["status"],
        "candidate_id": handoff["candidate"]["candidate_id"],
        "high_risk_hits": list(handoff["control_plane_facts"].get("high_risk_paths_hit") or []),
    }


def drive_run_pipeline(
    *,
    run_id: str,
    until: str = "verify",
    state_root: Path | None = None,
    config_root: Path | None = None,
    repo_path: Path | None = None,
    ci_exit_code: int | None = None,
    ci_log_text: str = "",
    ci_runner: Callable[[Path], tuple[int, str]] | None = None,
    max_steps: int = DEFAULT_MAX_STEPS,
    dry_run: bool = False,
    timeout_seconds: float | None = None,
    local_check_commands: list[str] | None = None,
    causal_repro: dict[str, Any] | None = None,
    waiver_reason: str | None = None,
    coder_adapter_override: Any = None,
    reviewer_adapter_override: Any = None,
    scout_fn: Callable[..., dict[str, Any] | None] | None = None,
    pre_review_fn: Callable[..., dict[str, Any] | None] | None = None,
    implement_fn: Callable[..., dict[str, Any] | None] | None = None,
    verify_fn: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Continuously drive an existing run up to `--until` (max: `verify`), with zero external PR/merge writes."""
    norm_until = normalize_drive_until(until)
    target_phase = _UNTIL_TO_PHASE[norm_until]
    target_order = _PHASE_ORDER[target_phase]

    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1 or max_steps > HARD_MAX_STEPS:
        raise ValueError(f"max_steps must be an integer between 1 and {HARD_MAX_STEPS}")

    cfg_root = Path(config_root) if config_root is not None else default_config_root()
    st_root = Path(state_root) if state_root is not None else default_state_root()

    if dry_run:
        db_path = st_root / "state.db"
        if not db_path.exists():
            return {
                "ok": True,
                "dry_run": True,
                "side_effects": "none",
                "run_id": run_id,
                "run_found": False,
                "until": norm_until,
                "target_phase": target_phase,
            }
        ro_store = ControlPlaneStore(db_path, read_only=True)
        run = ro_store.get_run(run_id)
        wal = ExternalWAL(ro_store)
        halt_reason = _check_halt_reason(run=run, owner_epoch=int(run["owner_epoch"]), wal=wal)
        cur_order = _PHASE_ORDER.get(str(run["phase"]), 99)
        planned = [
            p
            for p in ("SCOUT", "ROUTE_PRE_REVIEW", "IMPLEMENT", "VERIFY")
            if _PHASE_ORDER[p] >= cur_order and _PHASE_ORDER[p] <= target_order
        ]
        return {
            "ok": True,
            "dry_run": True,
            "side_effects": "none",
            "run_id": run_id,
            "run_found": True,
            "until": norm_until,
            "target_phase": target_phase,
            "current_phase": run["phase"],
            "current_status": run["status"],
            "owner_epoch": int(run["owner_epoch"]),
            "halt_reason": halt_reason,
            "planned_phases": [] if (halt_reason or cur_order > target_order) else planned,
            "max_steps": max_steps,
        }

    store = ControlPlaneStore(st_root / "state.db")
    fsm = RunStateMachine(store)
    wal = ExternalWAL(store)

    initial_run = store.get_run(run_id)
    owner_epoch = int(initial_run["owner_epoch"])
    profile = _load_profile_optional(str(initial_run.get("project_id") or ""), cfg_root)

    steps: list[dict[str, Any]] = []
    stop_reason = "UNTIL_REACHED"
    error_message: str | None = None

    while len(steps) < max_steps:
        run = store.get_run(run_id)
        halt = _check_halt_reason(run=run, owner_epoch=owner_epoch, wal=wal)
        if halt is not None:
            stop_reason = halt
            break

        current_phase = str(run["phase"])
        cur_order = _PHASE_ORDER.get(current_phase, 99)
        if cur_order > target_order:
            stop_reason = "UNTIL_REACHED" if steps else "ALREADY_PAST_UNTIL"
            break

        before_fp = _state_fingerprint(run)
        step_index = len(steps) + 1
        step_record: dict[str, Any] = {
            "step": step_index,
            "phase_before": current_phase,
            "status_before": run["status"],
            "owner_epoch": owner_epoch,
        }

        try:
            if current_phase == "SCOUT":
                if scout_fn is not None:
                    res = scout_fn(run=run, store=store, fsm=fsm, owner_epoch=owner_epoch)
                    if isinstance(res, dict) and str(res.get("status") or "").upper() in DRIVE_STOP_STATUSES:
                        halt_status = str(res["status"]).upper()
                        fsm.transition(
                            run_id,
                            owner_epoch,
                            phase="SCOUT",
                            status=halt_status,
                            event_type="DRIVE_SCOUT_HALTED",
                            event_payload={"reason": str(res.get("reason") or halt_status)},
                        )
                        after_run = store.get_run(run_id)
                        step_record.update(
                            {"action": "scout_halt", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                        )
                        steps.append(step_record)
                        stop_reason = halt_status
                        break

                if target_phase == "SCOUT":
                    store.update_run_cas(
                        run_id,
                        owner_epoch,
                        expected_phase="SCOUT",
                        event_type="DRIVE_SCOUT_COMPLETED",
                        event_payload={"until": norm_until},
                    )
                    after_run = store.get_run(run_id)
                    step_record.update(
                        {"action": "scout_ready", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                    )
                    steps.append(step_record)
                    stop_reason = "UNTIL_REACHED"
                    break

                fsm.transition(
                    run_id,
                    owner_epoch,
                    phase="ROUTE_PRE_REVIEW",
                    status="READY",
                    event_type="DRIVE_PHASE_ADVANCED",
                    event_payload={"from_phase": "SCOUT", "to_phase": "ROUTE_PRE_REVIEW"},
                )
                step_record["action"] = "advance_to_route_pre_review"

            elif current_phase == "ROUTE_PRE_REVIEW":
                routing = run.get("routing_snapshot") or {}
                if not isinstance(routing.get("frozen_slots"), dict) or not routing["frozen_slots"]:
                    fsm.transition(
                        run_id,
                        owner_epoch,
                        phase="ROUTE_PRE_REVIEW",
                        status="BLOCKED",
                        event_type="DRIVE_PRE_REVIEW_BLOCKED",
                        event_payload={"reason": "routing_snapshot is missing frozen_slots"},
                    )
                    after_run = store.get_run(run_id)
                    step_record.update(
                        {"action": "pre_review_blocked", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                    )
                    steps.append(step_record)
                    stop_reason = "BLOCKED"
                    break

                if pre_review_fn is not None:
                    pr_res = pre_review_fn(run=run, store=store, fsm=fsm, owner_epoch=owner_epoch)
                    if isinstance(pr_res, dict):
                        pr_status = str(pr_res.get("status") or "").upper()
                        if pr_status in DRIVE_STOP_STATUSES:
                            fsm.transition(
                                run_id,
                                owner_epoch,
                                phase="ROUTE_PRE_REVIEW",
                                status=pr_status,
                                event_type="DRIVE_PRE_REVIEW_GATE",
                                event_payload={"reason": str(pr_res.get("reason") or pr_status)},
                            )
                            after_run = store.get_run(run_id)
                            step_record.update(
                                {"action": "pre_review_gate", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                            )
                            steps.append(step_record)
                            stop_reason = pr_status
                            break

                if target_phase == "ROUTE_PRE_REVIEW":
                    store.update_run_cas(
                        run_id,
                        owner_epoch,
                        expected_phase="ROUTE_PRE_REVIEW",
                        event_type="DRIVE_PRE_REVIEW_COMPLETED",
                        event_payload={"until": norm_until},
                    )
                    after_run = store.get_run(run_id)
                    step_record.update(
                        {"action": "pre_review_ready", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                    )
                    steps.append(step_record)
                    stop_reason = "UNTIL_REACHED"
                    break

                fsm.transition(
                    run_id,
                    owner_epoch,
                    phase="IMPLEMENT",
                    status="READY",
                    event_type="DRIVE_PHASE_ADVANCED",
                    event_payload={"from_phase": "ROUTE_PRE_REVIEW", "to_phase": "IMPLEMENT"},
                )
                step_record["action"] = "advance_to_implement"

            elif current_phase == "IMPLEMENT":
                if implement_fn is not None:
                    impl_res = implement_fn(run=run, store=store, fsm=fsm, owner_epoch=owner_epoch)
                else:
                    impl_res = _execute_implement_step(
                        run=run,
                        store=store,
                        fsm=fsm,
                        owner_epoch=owner_epoch,
                        state_root=st_root,
                        profile=profile,
                        repo_path_override=repo_path,
                        coder_adapter_override=coder_adapter_override,
                        local_check_commands=local_check_commands,
                        timeout_seconds=timeout_seconds,
                        causal_repro=causal_repro,
                        waiver_reason=waiver_reason,
                    )
                step_record["action"] = "implement"
                if isinstance(impl_res, dict):
                    step_record["detail"] = impl_res

            elif current_phase == "VERIFY":
                if verify_fn is not None:
                    ver_res = verify_fn(run=run, store=store, fsm=fsm, owner_epoch=owner_epoch)
                    step_record["action"] = "verify"
                    if isinstance(ver_res, dict):
                        step_record["detail"] = ver_res
                else:
                    eff_repo = _resolve_repo_path_for_drive(
                        run=run, profile=profile, repo_path_override=repo_path
                    )
                    if eff_repo is None:
                        stop_reason = "REPO_PATH_REQUIRED"
                        error_message = f"Could not resolve repository path for run {run_id}; pass --repo"
                        break
                    eff_ci_code = ci_exit_code
                    eff_ci_log = ci_log_text
                    if eff_ci_code is None and ci_runner is not None:
                        eff_ci_code, eff_ci_log = ci_runner(eff_repo)
                    if eff_ci_code is None:
                        stop_reason = "CI_EXIT_CODE_REQUIRED"
                        error_message = (
                            "Observed ci_exit_code is required for VERIFY; optimistic default=0 is forbidden"
                        )
                        break
                    ver_res = run_independent_verify(
                        run_id=run_id,
                        state_root=st_root,
                        repo_path=eff_repo,
                        ci_exit_code=eff_ci_code,
                        ci_log_text=eff_ci_log,
                        reviewer_adapter_override=reviewer_adapter_override,
                    )
                    step_record["action"] = "verify"
                    step_record["detail"] = {
                        "tribunal_decision": ver_res.get("tribunal_decision"),
                        "verdict_id": ver_res.get("verdict_id"),
                        "bound_candidate_id": ver_res.get("bound_candidate_id"),
                    }
            else:
                stop_reason = "ALREADY_PAST_UNTIL"
                break

        except (EpochConflictError, PhaseConflictError) as exc:
            stop_reason = "CONCURRENT_MODIFICATION"
            error_message = str(exc)
            break
        except TransitionError as exc:
            stop_reason = "TRANSITION_ERROR"
            error_message = str(exc)
            break

        after_run = store.get_run(run_id)
        step_record["phase_after"] = after_run["phase"]
        step_record["status_after"] = after_run["status"]
        steps.append(step_record)

        after_fp = _state_fingerprint(after_run)
        if after_fp == before_fp:
            stop_reason = "NO_PROGRESS_DETECTED"
            break

        # If we just completed the target phase and moved past it, stop cleanly at boundary.
        after_order = _PHASE_ORDER.get(str(after_run["phase"]), 99)
        if after_order > target_order:
            stop_reason = "UNTIL_REACHED"
            break
    else:
        final_check = store.get_run(run_id)
        halt = _check_halt_reason(run=final_check, owner_epoch=owner_epoch, wal=wal)
        if halt is not None:
            stop_reason = halt
        elif _PHASE_ORDER.get(str(final_check["phase"]), 99) > target_order:
            stop_reason = "UNTIL_REACHED"
        else:
            stop_reason = "MAX_STEPS_EXCEEDED"

    final_run = store.get_run(run_id)
    ok = stop_reason in {"UNTIL_REACHED", "ALREADY_PAST_UNTIL"}
    return {
        "ok": ok,
        "run_id": run_id,
        "until": norm_until,
        "target_phase": target_phase,
        "phase": final_run["phase"],
        "status": final_run["status"],
        "track": final_run["track"],
        "owner_epoch": int(final_run["owner_epoch"]),
        "round": int(final_run.get("round") or 0),
        "active_candidate_id": final_run.get("active_candidate_id"),
        "stop_reason": stop_reason,
        "steps_executed": len(steps),
        "max_steps": max_steps,
        "steps": steps,
        **({"error": error_message} if error_message else {}),
    }
