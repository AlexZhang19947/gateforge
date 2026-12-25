"""Batch-3 autonomous drive loop (`gateforge drive <run_id> --until verify`).

Drives an existing run continuously across local, side-effect-free phases
(SCOUT -> ROUTE_PRE_REVIEW -> IMPLEMENT -> VERIFY) with strict safety invariants:
- `--until` is restricted to `scout|route_pre_review|implement|verify` (default: `verify`);
  external PR / merge / staging / closeout writes are strictly forbidden.
- Single effective driver enforced via exclusive SQLite driver lease (`drive:<run_id>`)
  plus `owner_epoch + expected_phase` CAS with in-transaction gate & WAL preconditions.
- Immediately halts on WAITING_HUMAN / BLOCKED / UNKNOWN / TAKEN_OVER / HIGH_RISK_GATE /
  pending or manual WAL / concurrent driver or epoch conflict / no-progress / max_steps.
- `--until` can only shorten execution scope and can never bypass any gate.
- CI evidence is strictly bound per candidate_id; stale CI results are never reused across
  different candidates.
- Local checks strip external-write credentials and block external write commands.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from gateforge.contracts.schemas import ContractValidationError
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import RunStateMachine, TransitionError
from gateforge.core.locks import LEVEL_LOCAL_DB, LockContentionError
from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.store import (
    BlockingWALError,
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
DEFAULT_DRIVER_LEASE_TTL_SECONDS = 3600.0

_EXTERNAL_CREDENTIAL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GH_CONFIG_DIR",
        "GITLAB_TOKEN",
        "LINEAR_API_KEY",
        "SLACK_BOT_TOKEN",
        "SLACK_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "NPM_TOKEN",
        "PYPI_API_TOKEN",
        "TWINE_PASSWORD",
        "DOCKER_PASSWORD",
        "DOCKER_CONFIG",
        "KUBECONFIG",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "NETRC",
    }
)

_CREDENTIAL_KEY_RE = re.compile(r"(?i)(TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY|CREDENTIAL)")

_FORBIDDEN_EXTERNAL_WRITE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bgh\b[^;&|]*\b(pr|issue|release)\s+(create|merge|close|edit|comment)\b"),
    re.compile(r"(?i)\bgh\b[^;&|]*\bapi\b[^;&|]*(-X|--method)\s*(POST|PUT|PATCH|DELETE)\b"),
    re.compile(r"(?i)\bgit\b[^;&|]*\bpush\b"),
    re.compile(r"(?i)\bgit\b[^;&|]*\bremote\s+set-url\b"),
)


def normalize_drive_until(until: str | None) -> str:
    """Validate and normalize `--until`; strictly forbids merge/staging/done/closed."""
    value = str(until if until is not None else "verify").strip().lower()
    if value not in _UNTIL_TO_PHASE:
        raise ValueError(
            f"Unsupported --until target {until!r}; allowed in batch-3 drive: {list(ALLOWED_DRIVE_UNTIL)}"
        )
    return value


def _build_isolated_check_env(isolated_home: Path) -> dict[str, str]:
    """Strip external-write credentials, redirect HOME/XDG, and disable auth prompts for local checks."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _EXTERNAL_CREDENTIAL_ENV_KEYS and not _CREDENTIAL_KEY_RE.search(k)
    }
    env["HOME"] = str(isolated_home)
    env["XDG_CONFIG_HOME"] = str(isolated_home / ".config")
    env["GH_CONFIG_DIR"] = str(isolated_home / ".config" / "gh")
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GH_PROMPT_DISABLED"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _validate_string_list_policy(profile: dict[str, Any], key: str) -> tuple[list[str] | None, str | None]:
    """Strictly validate a security path list field in profile (reject None, str, or non-str elements)."""
    if key not in profile:
        return [], None
    val = profile[key]
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        return None, f"INVALID_PROFILE_POLICY: {key!r} must be a list of strings, got {type(val).__name__}"
    return list(val), None


def _validate_local_check_commands(commands: list[str]) -> str | None:
    """Reject local check commands that attempt forbidden external writes during batch-3 drive."""
    for cmd in commands:
        for pat in _FORBIDDEN_EXTERNAL_WRITE_PATTERNS:
            if pat.search(cmd):
                return f"FORBIDDEN_EXTERNAL_WRITE_COMMAND: {redact_text(cmd)}"
    return None


def _acquire_driver_lease(
    store: ControlPlaneStore,
    *,
    run_id: str,
    owner_epoch: int,
    driver_id: str,
    ttl_seconds: float = DEFAULT_DRIVER_LEASE_TTL_SECONDS,
) -> str:
    """Acquire an exclusive SQLite driver lease per run_id (rejects even same-epoch concurrent drivers)."""
    lock_key = f"drive:{run_id}"
    now = time.monotonic()
    expires = now + ttl_seconds
    with store.transaction() as conn:
        row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        if int(row["owner_epoch"]) != owner_epoch:
            raise EpochConflictError(f"Stale owner_epoch={owner_epoch} for run {run_id}")
        conn.execute("DELETE FROM locks WHERE expires_mono <= ?", (now,))
        existing = conn.execute("SELECT owner_run_id, owner_epoch FROM locks WHERE lock_key = ?", (lock_key,)).fetchone()
        if existing is not None and str(existing["owner_run_id"]) != driver_id:
            raise LockContentionError(
                f"Concurrent driver already active for {run_id} (holder={existing['owner_run_id']})"
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO locks (lock_key, lock_level, owner_run_id, owner_epoch, acquired_mono, expires_mono)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (lock_key, LEVEL_LOCAL_DB, driver_id, owner_epoch, now, expires),
        )
    return lock_key


def _release_driver_lease(store: ControlPlaneStore, *, lock_key: str, driver_id: str) -> None:
    with store.transaction() as conn:
        conn.execute("DELETE FROM locks WHERE lock_key = ? AND owner_run_id = ?", (lock_key, driver_id))


def _make_pre_commit_guard(
    run_id: str,
    *,
    require_ready: bool = False,
    lease_key: str | None = None,
    driver_id: str | None = None,
) -> Callable[[Any], None]:
    """In-transaction guard verifying driver lease ownership and refusing halting statuses or HIGH_RISK_GATE."""

    def _guard(conn: Any) -> None:
        if lease_key is not None and driver_id is not None:
            now = time.monotonic()
            lock_row = conn.execute(
                "SELECT owner_run_id, expires_mono FROM locks WHERE lock_key = ?",
                (lease_key,),
            ).fetchone()
            if (
                lock_row is None
                or str(lock_row["owner_run_id"]) != driver_id
                or float(lock_row["expires_mono"]) <= now
            ):
                raise LockContentionError(
                    f"Driver lease {lease_key} lost or expired for {driver_id}"
                )
        row = conn.execute(
            "SELECT status, phase_results_json FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise TransitionError(f"Run not found: {run_id}")
        live_status = str(row["status"])
        if live_status in DRIVE_STOP_STATUSES:
            raise TransitionError(f"Run {run_id} entered halting status {live_status!r}; refusing drive progression")
        live_results = json.loads(row["phase_results_json"] or "{}")
        if live_results.get("HIGH_RISK_GATE") == "WAITING_HUMAN":
            raise TransitionError(f"HIGH_RISK_GATE_REQUIRED: run {run_id} is WAITING_HUMAN")
        if require_ready and live_status != "READY":
            raise TransitionError(
                f"Run {run_id} must be READY to enter IMPLEMENT, got {live_status!r} (possible concurrent driver)"
            )

    return _guard


def _make_lease_only_guard(*, lease_key: str, driver_id: str) -> Callable[[Any], None]:
    """In-transaction guard ensuring the driver lease is still held and unexpired."""

    def _guard(conn: Any) -> None:
        now = time.monotonic()
        lock_row = conn.execute(
            "SELECT owner_run_id, expires_mono FROM locks WHERE lock_key = ?",
            (lease_key,),
        ).fetchone()
        if (
            lock_row is None
            or str(lock_row["owner_run_id"]) != driver_id
            or float(lock_row["expires_mono"]) <= now
        ):
            raise LockContentionError(f"Driver lease {lease_key} lost or expired for {driver_id}")

    return _guard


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


def _load_profile_strict(project_id: str, config_root: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load and validate project profile; return (profile, None) or (None, error_reason)."""
    if not project_id:
        return None, "missing project_id on run"
    try:
        return load_project_profile(project_id, config_root=config_root), None
    except (ConfigError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        return None, redact_text(str(exc))


def _resolve_repo_cfg_strict(profile: dict[str, Any], repo_id: str) -> dict[str, Any] | None:
    repos = profile.get("repos") or {}
    if not isinstance(repos, dict):
        return None
    for cfg in repos.values():
        if isinstance(cfg, dict) and cfg.get("repo_id") == repo_id:
            return cfg
    return None


def _resolve_repo_path_for_drive(
    *,
    run: dict[str, Any],
    profile: dict[str, Any] | None,
    repo_path_override: Path | None,
) -> Path | None:
    # Always prefer the run's isolated worktree so CI and VERIFY inspect the exact candidate tree.
    wt = run.get("worktree_path")
    if wt and Path(str(wt)).exists():
        return Path(str(wt))
    if repo_path_override is not None:
        return Path(repo_path_override)
    if profile is not None:
        repo_cfg = _resolve_repo_cfg_strict(profile, str(run.get("repo_id") or ""))
        if repo_cfg and repo_cfg.get("local_path"):
            return Path(str(repo_cfg["local_path"]))
    return None


def _execute_implement_step(
    *,
    run: dict[str, Any],
    store: ControlPlaneStore,
    fsm: RunStateMachine,
    owner_epoch: int,
    lease_key: str,
    driver_id: str,
    state_root: Path,
    profile: dict[str, Any] | None,
    profile_error: str | None,
    repo_path_override: Path | None,
    coder_adapter_override: Any,
    local_check_commands: list[str] | None,
    timeout_seconds: float | None,
    causal_repro: dict[str, Any] | None,
    waiver_reason: str | None,
) -> dict[str, Any]:
    """Execute one IMPLEMENT step inside an isolated worktree and submit a handoff."""
    run_id = str(run["run_id"])
    # Fail closed if project security policy (high_risk_paths, protected_test_paths, l1_commands) cannot be verified.
    if profile is None:
        reason = f"PROFILE_REQUIRED: cannot verify high_risk_paths policy ({profile_error or 'profile unavailable'})"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": redact_text(reason)}

    high_risk_paths, hr_err = _validate_string_list_policy(profile, "high_risk_paths")
    if hr_err is not None or high_risk_paths is None:
        reason = hr_err or "INVALID_PROFILE_POLICY: high_risk_paths"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": redact_text(reason)}

    protected_test_paths, pt_err = _validate_string_list_policy(profile, "protected_test_paths")
    if pt_err is not None or protected_test_paths is None:
        reason = pt_err or "INVALID_PROFILE_POLICY: protected_test_paths"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": redact_text(reason)}

    repo_cfg = _resolve_repo_cfg_strict(profile, str(run["repo_id"]))
    if repo_cfg is None:
        reason = f"REPO_MISMATCH: repo_id {run['repo_id']!r} is not declared in profile {profile.get('project_id')!r}"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": redact_text(reason)}

    contracts = store.get_contracts(run_id, "task_contract.v1")
    if not contracts:
        reason = f"Run {run_id} is missing task_contract.v1"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": redact_text(reason)}
    task_contract = contracts[-1]

    # Validate slot and timeout BEFORE transitioning to RUNNING so invalid inputs never wedge the run.
    routing = run.get("routing_snapshot") or {}
    coder_slot = (routing.get("frozen_slots") or {}).get("slot:coder")
    if not isinstance(coder_slot, dict):
        reason = "routing snapshot is missing slot:coder"
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    try:
        effective_timeout = resolve_executor_timeout_seconds(str(run["track"]), timeout_seconds)
    except ValueError as exc:
        reason = redact_text(f"invalid_timeout: {exc}")
        updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    base_branch = str(repo_cfg.get("default_base_branch") or "main")
    expected_paths = list(task_contract.get("expected_paths") or [])
    goal = str(task_contract.get("objective") or run_id)
    task_kind = str(run.get("task_kind") or task_contract.get("task_kind") or "feature")

    if local_check_commands is not None:
        commands = list(local_check_commands)
    else:
        profile_ver = profile.get("verification") or {}
        repo_ver = repo_cfg.get("verification") or {}
        commands = list(repo_ver.get("l1_commands") or profile_ver.get("l1_commands") or [])
    forbidden_cmd_err = _validate_local_check_commands(commands)
    if forbidden_cmd_err is not None:
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, forbidden_cmd_err, has_continuing_executor=False, exit_reason="forbidden_command"
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": forbidden_cmd_err}

    branch_name = str(run.get("branch_name") or f"gateforge/{run_id}")
    wt_raw = run.get("worktree_path")
    if wt_raw and Path(str(wt_raw)).exists():
        worktree_path = Path(str(wt_raw))
        base_sha = _git_text(worktree_path, ["rev-parse", "HEAD"]).strip()
        prior_handoffs = store.get_contracts(run_id, "execution_handoff.v1")
        if prior_handoffs:
            prior_base = (prior_handoffs[-1].get("candidate") or {}).get("base_sha")
            if prior_base:
                base_sha = str(prior_base)
        run = store.update_run_cas(
            run_id,
            owner_epoch,
            expected_phase="IMPLEMENT",
            require_no_blocking_wal=True,
            pre_commit_check=_make_pre_commit_guard(
                run_id, require_ready=True, lease_key=lease_key, driver_id=driver_id
            ),
            status="RUNNING",
            event_type="DRIVE_IMPLEMENT_STARTED",
            event_payload={"worktree_path": str(worktree_path), "branch_name": branch_name},
        )
    else:
        source_repo = repo_path_override or (Path(repo_cfg["local_path"]) if repo_cfg.get("local_path") else None)
        if source_repo is None or not Path(source_repo).exists():
            reason = f"Cannot resolve repository path for run {run_id}; pass --repo or configure profile"
            updated = fsm.record_pre_handoff_failure(run_id, owner_epoch, reason, has_continuing_executor=False)
            return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": redact_text(reason)}
        worktree_path = Path(state_root) / "worktrees" / run_id
        run = store.update_run_cas(
            run_id,
            owner_epoch,
            expected_phase="IMPLEMENT",
            require_no_blocking_wal=True,
            pre_commit_check=_make_pre_commit_guard(
                run_id, require_ready=True, lease_key=lease_key, driver_id=driver_id
            ),
            status="RUNNING",
            branch_name=branch_name,
            worktree_path=str(worktree_path),
            event_type="DRIVE_IMPLEMENT_STARTED",
            event_payload={"worktree_path": str(worktree_path), "branch_name": branch_name},
        )
        try:
            base_sha = create_isolated_worktree(
                repo_path=Path(source_repo),
                base_branch=base_branch,
                branch_name=branch_name,
                worktree_path=worktree_path,
            )
        except Exception as exc:
            reason = redact_text(f"worktree_creation_failed: {exc}")
            updated = fsm.record_pre_handoff_failure(
                run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason="worktree_error"
            )
            return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    adapter = coder_adapter_override if coder_adapter_override is not None else select_adapter_for_slot(coder_slot)
    declared_model = str(coder_slot.get("model") or "")
    effort = str(coder_slot.get("effort") or "medium")
    prompt = (
        f"Task contract {run_id}: {redact_text(goal)}\n"
        f"Repository: {run['repo_id']} on branch {branch_name}\n"
        "Modify files only inside the current working directory. Do NOT push, open PRs, or call external APIs."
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
        reason = redact_text(f"executor_error: {exc}")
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
        verification_reason = redact_text(str(exc))

    store.add_receipt(
        run_id,
        owner_epoch,
        "model_verification",
        {
            "slot": "slot:coder",
            "declared_model": declared_model,
            "actual_model": invocation.actual_model,
            "verified": model_verified,
            "reason": redact_text(verification_reason),
            "track": run["track"],
        },
    )

    if invocation.exit_code != 0 or getattr(invocation, "timed_out", False):
        partial_files = _list_worktree_partial_changes(worktree_path)
        redacted_err = redact_text(invocation.stderr.strip())[:200]
        reason = f"executor exit_code={invocation.exit_code}: {redacted_err}"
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
        reason = redact_text(f"model verification failed: {verification_reason}")
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason="model_mismatch"
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    _commit_worktree_changes(worktree_path, run_id)
    facts = _collect_git_facts(worktree_path, base_sha)
    cas = RedactedCAS(Path(state_root) / "cas")
    try:
        with tempfile.TemporaryDirectory(prefix="gf-check-home-") as iso_home:
            local_checks: list[LocalCheckResult] = run_local_checks(
                commands=commands,
                cwd=worktree_path,
                cas=cas,
                env=_build_isolated_check_env(Path(iso_home)),
            )
    except Exception as exc:
        reason = redact_text(f"local_checks_error: {exc}")
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason="local_checks_error"
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}

    round_num = max(1, int(run.get("round") or 0) + 1)
    for item in (repo_cfg.get("verification") or {}).get("protected_test_paths") or []:
        if isinstance(item, str) and item not in protected_test_paths:
            protected_test_paths.append(item)

    # Never synthesize an automatic waiver for bugfix tasks; require explicit causal_repro or explicit waiver_reason.
    effective_causal_repro = causal_repro
    if task_kind == "bugfix" and effective_causal_repro is None and waiver_reason is not None and str(waiver_reason).strip():
        effective_causal_repro = {"waiver_reason": str(waiver_reason).strip()}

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

    try:
        updated = fsm.submit_handoff(
            run_id,
            owner_epoch,
            handoff,
            high_risk_paths=high_risk_paths,
            extra_pre_commit_check=_make_lease_only_guard(lease_key=lease_key, driver_id=driver_id),
        )
    except ContractValidationError as exc:
        reason = redact_text(f"handoff_contract_invalid: {exc}")
        updated = fsm.record_pre_handoff_failure(
            run_id, owner_epoch, reason, has_continuing_executor=False, exit_reason="contract_validation_failed"
        )
        return {"ok": False, "phase": updated["phase"], "status": updated["status"], "reason": reason}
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
    profile, profile_error = _load_profile_strict(str(initial_run.get("project_id") or ""), cfg_root)

    driver_id = f"{run_id}:drv:{uuid.uuid4().hex[:12]}"
    try:
        lease_key = _acquire_driver_lease(
            store, run_id=run_id, owner_epoch=owner_epoch, driver_id=driver_id
        )
    except LockContentionError as exc:
        return redact_obj(
            {
                "ok": False,
                "run_id": run_id,
                "until": norm_until,
                "target_phase": target_phase,
                "phase": initial_run["phase"],
                "status": initial_run["status"],
                "track": initial_run["track"],
                "owner_epoch": owner_epoch,
                "round": int(initial_run.get("round") or 0),
                "active_candidate_id": initial_run.get("active_candidate_id"),
                "stop_reason": "CONCURRENT_DRIVER",
                "steps_executed": 0,
                "max_steps": max_steps,
                "steps": [],
                "error": redact_text(str(exc)),
            }
        )

    steps: list[dict[str, Any]] = []
    stop_reason = "UNTIL_REACHED"
    error_message: str | None = None
    consumed_static_ci_candidate_id: str | None = None

    try:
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
                                require_no_blocking_wal=True,
                                pre_commit_check=_make_pre_commit_guard(run_id, lease_key=lease_key, driver_id=driver_id),
                                event_type="DRIVE_SCOUT_HALTED",
                                event_payload={"reason": redact_text(str(res.get("reason") or halt_status))},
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
                            require_no_blocking_wal=True,
                            pre_commit_check=_make_pre_commit_guard(run_id, lease_key=lease_key, driver_id=driver_id),
                            event_type="DRIVE_SCOUT_COMPLETED",
                            event_payload={"until": norm_until},
                        )
                        after_run = store.get_run(run_id)
                        step_record.update(
                            {"action": "scout_ready", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                        )
                        steps.append(step_record)
                        post_halt = _check_halt_reason(run=after_run, owner_epoch=owner_epoch, wal=wal)
                        stop_reason = post_halt if post_halt is not None else "UNTIL_REACHED"
                        break

                    fsm.transition(
                        run_id,
                        owner_epoch,
                        phase="ROUTE_PRE_REVIEW",
                        status="READY",
                        require_no_blocking_wal=True,
                        pre_commit_check=_make_pre_commit_guard(run_id, lease_key=lease_key, driver_id=driver_id),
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
                                    require_no_blocking_wal=True,
                                    pre_commit_check=_make_pre_commit_guard(run_id, lease_key=lease_key, driver_id=driver_id),
                                    event_type="DRIVE_PRE_REVIEW_GATE",
                                    event_payload={"reason": redact_text(str(pr_res.get("reason") or pr_status))},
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
                            require_no_blocking_wal=True,
                            pre_commit_check=_make_pre_commit_guard(run_id, lease_key=lease_key, driver_id=driver_id),
                            event_type="DRIVE_PRE_REVIEW_COMPLETED",
                            event_payload={"until": norm_until},
                        )
                        after_run = store.get_run(run_id)
                        step_record.update(
                            {"action": "pre_review_ready", "phase_after": after_run["phase"], "status_after": after_run["status"]}
                        )
                        steps.append(step_record)
                        post_halt = _check_halt_reason(run=after_run, owner_epoch=owner_epoch, wal=wal)
                        stop_reason = post_halt if post_halt is not None else "UNTIL_REACHED"
                        break

                    fsm.transition(
                        run_id,
                        owner_epoch,
                        phase="IMPLEMENT",
                        status="READY",
                        require_no_blocking_wal=True,
                        pre_commit_check=_make_pre_commit_guard(run_id, lease_key=lease_key, driver_id=driver_id),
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
                            lease_key=lease_key,
                            driver_id=driver_id,
                            state_root=st_root,
                            profile=profile,
                            profile_error=profile_error,
                            repo_path_override=repo_path,
                            coder_adapter_override=coder_adapter_override,
                            local_check_commands=local_check_commands,
                            timeout_seconds=timeout_seconds,
                            causal_repro=causal_repro,
                            waiver_reason=waiver_reason,
                        )
                    step_record["action"] = "implement"
                    if isinstance(impl_res, dict):
                        step_record["detail"] = redact_obj(impl_res)

                elif current_phase == "VERIFY":
                    active_cid = run.get("active_candidate_id")
                    if verify_fn is not None:
                        ver_res = verify_fn(run=run, store=store, fsm=fsm, owner_epoch=owner_epoch)
                        step_record["action"] = "verify"
                        if isinstance(ver_res, dict):
                            step_record["detail"] = redact_obj(ver_res)
                    else:
                        eff_repo = _resolve_repo_path_for_drive(
                            run=run, profile=profile, repo_path_override=repo_path
                        )
                        if eff_repo is None:
                            stop_reason = "REPO_PATH_REQUIRED"
                            error_message = f"Could not resolve repository path for run {run_id}; pass --repo"
                            break
                        eff_ci_code: int | None
                        eff_ci_log: str
                        if ci_runner is not None:
                            eff_ci_code, eff_ci_log = ci_runner(eff_repo)
                        elif ci_exit_code is not None:
                            # Bind static ci_exit_code strictly to one candidate_id (never reuse across candidates).
                            if (
                                consumed_static_ci_candidate_id is not None
                                and active_cid is not None
                                and active_cid != consumed_static_ci_candidate_id
                            ):
                                stop_reason = "CI_EVIDENCE_STALE"
                                error_message = (
                                    f"Static ci_exit_code was already consumed for candidate "
                                    f"{consumed_static_ci_candidate_id}; fresh CI evidence is required for {active_cid}"
                                )
                                break
                            eff_ci_code = ci_exit_code
                            eff_ci_log = ci_log_text
                            consumed_static_ci_candidate_id = str(active_cid) if active_cid is not None else None
                        else:
                            stop_reason = "CI_EXIT_CODE_REQUIRED"
                            error_message = (
                                "Observed ci_exit_code is required for VERIFY; optimistic default=0 is forbidden"
                            )
                            break

                        # Re-check halt/epoch right after ci_runner before invoking reviewer.
                        live_before_verify = store.get_run(run_id)
                        pre_v_halt = _check_halt_reason(run=live_before_verify, owner_epoch=owner_epoch, wal=wal)
                        if pre_v_halt is not None:
                            stop_reason = pre_v_halt
                            break

                        ver_res = run_independent_verify(
                            run_id=run_id,
                            state_root=st_root,
                            repo_path=eff_repo,
                            ci_exit_code=eff_ci_code,
                            ci_log_text=eff_ci_log,
                            reviewer_adapter_override=reviewer_adapter_override,
                            expected_owner_epoch=owner_epoch,
                            expected_candidate_id=str(active_cid) if active_cid is not None else None,
                            extra_pre_commit_check=_make_lease_only_guard(lease_key=lease_key, driver_id=driver_id),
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

            except LockContentionError as exc:
                stop_reason = "CONCURRENT_DRIVER"
                error_message = redact_text(str(exc))
                break
            except (EpochConflictError, PhaseConflictError) as exc:
                stop_reason = "CONCURRENT_MODIFICATION"
                error_message = redact_text(str(exc))
                break
            except BlockingWALError as exc:
                stop_reason = "BLOCKED_BY_WAL"
                error_message = redact_text(str(exc))
                break
            except TransitionError as exc:
                # Re-read live run to surface halting status cleanly if another process set WAITING_HUMAN/TAKEN_OVER.
                live_after_err = store.get_run(run_id)
                err_halt = _check_halt_reason(run=live_after_err, owner_epoch=owner_epoch, wal=wal)
                stop_reason = err_halt if err_halt is not None else "TRANSITION_ERROR"
                error_message = redact_text(str(exc))
                break

            after_run = store.get_run(run_id)
            step_record["phase_after"] = after_run["phase"]
            step_record["status_after"] = after_run["status"]
            steps.append(step_record)

            # Always check halting gates & WAL BEFORE checking --until completion!
            post_step_halt = _check_halt_reason(run=after_run, owner_epoch=owner_epoch, wal=wal)
            if post_step_halt is not None:
                stop_reason = post_step_halt
                break

            after_fp = _state_fingerprint(after_run)
            if after_fp == before_fp:
                stop_reason = "NO_PROGRESS_DETECTED"
                break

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
    finally:
        _release_driver_lease(store, lock_key=lease_key, driver_id=driver_id)

    final_run = store.get_run(run_id)
    # Final gate check before declaring ok=True.
    final_halt = _check_halt_reason(run=final_run, owner_epoch=owner_epoch, wal=wal)
    if final_halt is not None and stop_reason in {"UNTIL_REACHED", "ALREADY_PAST_UNTIL"}:
        stop_reason = final_halt

    ok = stop_reason in {"UNTIL_REACHED", "ALREADY_PAST_UNTIL"}
    return redact_obj(
        {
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
            **({"error": redact_text(error_message)} if error_message else {}),
        }
    )
