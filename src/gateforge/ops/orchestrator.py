"""End-to-end delivery orchestrator: isolated worktree, coder adapter, pre-handoff, resume."""

from __future__ import annotations

import inspect
import json
import os
import tempfile
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.local_git import check_local_git, local_git_env
from gateforge.adapters.codex_cli import CodexCliAdapter
from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.adapters.go_runtime import GoRuntime
from gateforge.routing.quota import check_capacity
from gateforge.adapters.orca_host import OrcaHostAdapter
from gateforge.contracts.schemas import ContractValidationError, make_task_contract
from gateforge.core import model_invocation as models
from gateforge.core.metering import diagnostic, tokens
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import RunStateMachine, TransitionError, determine_initial_track
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops import execution
from gateforge.ops.issue_sync import claim_github_issue
from gateforge.routing.config import (
    default_config_root,
    default_state_root,
    load_models_config,
    load_project_profile,
)
from gateforge.routing.identity import resolve_adapter, verify_invocation
from gateforge.routing.policy import (
    FORBIDDEN_SWITCH_REASONS,
    UNSUPPORTED_POLICIES,
    PoolSwitchDeniedError,
    RoutingPolicyError,
    build_frozen_routing_snapshot,
    evaluate_and_record_pool_switch,
    select_fallback,
)
from gateforge.verification.pre_handoff import (
    check_repro_options, prepare_repro, finish_repro, validate_scope,
    LocalCheckResult,
    build_control_plane_handoff,
    run_local_checks,
    validate_local_checks,
)


class OrchestratorGitError(TransitionError):
    """Raised when an isolated git worktree or diff operation fails."""


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    if any(arg in {"diff", "status", "add", "commit", "ls-files", "worktree"} for arg in args):
        check_local_git(cwd)
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], env=local_git_env(), stdin=subprocess.DEVNULL,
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
    check_local_git(repo)
    base_sha = _git_text(repo, ["rev-parse", "--verify", base_branch]).strip()
    if not base_sha:
        raise OrchestratorGitError(f"Could not resolve base branch {base_branch!r} in {repo}")
    target.parent.mkdir(parents=True, exist_ok=True)
    _run_git(repo, ["worktree", "add", "-b", branch_name, str(target), base_sha])
    return base_sha


def select_adapter_for_slot(slot_cfg: dict[str, Any]) -> Any:
    """Select an execution adapter from a frozen slot config (engine / pool / provider)."""
    adapter = resolve_adapter(slot_cfg)
    if slot_cfg.get("model", "").startswith("opencode-go/"):
        raise RoutingPolicyError("GO_BINDING_REQUIRED")
    if any(k in slot_cfg for k in UNSUPPORTED_POLICIES):
        raise RoutingPolicyError("UNSUPPORTED: runtime policy enforcement is not available")
    return {"codex_cli": CodexCliAdapter, "opencode_cli": OpenCodeCliAdapter, "orca_host": OrcaHostAdapter}[adapter]()


def delivery_adapter(slot, cfg_root, state_root, project, role, override=None):
    if slot.get("subscription_policy"):
        if override is not None:
            raise RoutingPolicyError("Cannot override a subscription-bound adapter")
        adapter = GoRuntime(slot, cfg_root, project, role, state_root=state_root)
        check_capacity(state_root, slot["subscription_policy"])
        adapter.preflight()
        check_capacity(state_root, slot["subscription_policy"])
        return adapter
    adapter = _unbound_adapter(slot, override)
    if override is None:
        from gateforge.routing.readiness import check_codex_route
        check_codex_route({"frozen_slots": {role: slot}})
    return adapter


def _unbound_adapter(slot, override):
    if (slot.get("adapter") == "opencode_cli" or slot.get("engine") == "opencode_cli"
            or slot.get("provider") in ("opencode", "opencode-go", "deepseek", "opencode_cli")
            or str(slot.get("model", "")).startswith(("opencode/", "opencode-go/"))):
        if str(slot.get("model", "")).startswith("opencode-go/"):
            raise RoutingPolicyError("GO_BINDING_REQUIRED")
        raise RoutingPolicyError("OPENCODE_ISOLATION_REQUIRED")
    if override is not None:
        if isinstance(override, (CodexCliAdapter, OrcaHostAdapter, OpenCodeCliAdapter, GoRuntime)):
            raise RoutingPolicyError("Native adapters cannot be used as rehearsal fixtures")
        return override
    return select_adapter_for_slot(slot)


def runtime_evidence(adapter):
    return adapter.report if isinstance(adapter, GoRuntime) else {}


DEFAULT_TRACK_TIMEOUT_SECONDS: dict[str, float] = {
    "fast": 600.0,
    "standard": 1200.0,
    "heavy": 1800.0,
}


def resolve_executor_timeout_seconds(track: str, timeout_override: float | None = None) -> float:
    """Resolve executor timeout in seconds by track, with optional explicit override."""
    if timeout_override is not None:
        import math
        if type(timeout_override) not in (float, int) or not math.isfinite(timeout_override) or timeout_override <= 0:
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


def _list_worktree_partial_changes(worktree_path: Path) -> list[str] | None:
    """Return modified or untracked file paths in the worktree, or None if inspection fails."""
    try:
        status = _git_text(worktree_path, ["status", "--porcelain"])
    except Exception:
        return None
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


def _check_tree(path: Path, branch: str, head: str) -> None:
    if (_git_text(path, ["rev-parse", "HEAD"]).strip() != head
            or _git_text(path, ["branch", "--show-current"]).strip() != branch
            or _git_text(path, ["status", "--porcelain"])):
        raise OrchestratorGitError("Candidate worktree drift or unowned changes")


def _freeze_output(path: Path, head: str) -> tuple[str, list[str]]:
    """Snapshot the exact content without mutating the worktree index."""
    if (_git_text(path, ["rev-parse", "HEAD"]).strip() != head
            or _git_text(path, ["diff", "--cached", "--name-only"])):
        raise OrchestratorGitError("Executor changed HEAD or index")
    names = _run_git(path, ["ls-files", "-z", "-m", "-d", "-o", "--exclude-standard"]).stdout
    paths = sorted({os.fsdecode(x) for x in names.split(b"\0") if x})
    with tempfile.TemporaryDirectory(prefix="gf-index-") as tmp:
        def git(*args: str) -> str:
            return subprocess.run(["git", "--literal-pathspecs", *args], cwd=path, capture_output=True,
                                  check=True, env={**local_git_env(), "GIT_INDEX_FILE": str(Path(tmp) / "index")}
                                  ).stdout.decode().strip()
        git("read-tree", head)
        if paths:
            git("add", "--", *paths)
        return git("write-tree"), paths


def _commit_worktree_changes(worktree_path, run_id, *, frozen, input_head, branch, check, attempt):
    check()
    if (_git_text(worktree_path, ["branch", "--show-current"]).strip() != branch
            or _freeze_output(worktree_path, input_head) != frozen):
        raise OrchestratorGitError("Output drift before staging")
    tree, paths = frozen
    if not paths:
        return
    with attempt.store.transaction(run_id=attempt.run_id) as conn:
        attempt.guard(conn)
        _run_git(worktree_path, ["--literal-pathspecs", "add", "--", *paths])
    if (_git_text(worktree_path, ["write-tree"]).strip() != tree
            or _git_text(worktree_path, ["diff", "--name-only"])
            or _git_text(worktree_path, ["ls-files", "-o", "--exclude-standard"])
            or _git_text(worktree_path, ["rev-parse", "HEAD"]).strip() != input_head):
        raise OrchestratorGitError("Staged tree differs from frozen output")
    check()
    with attempt.store.transaction(run_id=attempt.run_id) as conn:
        attempt.guard(conn)
        _run_git(worktree_path, ["-c", "user.name=gateforge", "-c", "user.email=gateforge@localhost",
                                 "commit", "-m", f"gateforge: deliver {run_id}", "-m",
                                 f"GateForge-Attempt: {attempt.attempt_id}"])
    if (_git_text(worktree_path, ["rev-parse", "HEAD^{tree}"]).strip() != tree
            or _git_text(worktree_path, ["rev-parse", "HEAD^"]).strip() != input_head):
        raise OrchestratorGitError("Commit differs from frozen output")


def _collect_git_facts(worktree_path: Path, base_sha: str) -> dict[str, Any]:
    head_sha = _git_text(worktree_path, ["rev-parse", "HEAD"]).strip()
    merge_tree_sha = _git_text(worktree_path, ["rev-parse", "HEAD^{tree}"]).strip()
    diff_range = f"{base_sha}..{head_sha}"
    diff_text = _git_text(worktree_path, ["diff", "--no-ext-diff", "--no-textconv", diff_range])
    names_out = _git_text(worktree_path, ["diff", "--no-renames", "-z", "--name-only", diff_range])
    changed_files = [name for name in names_out.split("\0") if name]
    return {
        "head_sha": head_sha,
        "merge_tree_sha": merge_tree_sha,
        "diff_text": diff_text,
        "changed_files": changed_files,
    }


def _coder_prompt(run, goal, contract=None):
    if contract:
        goal += "\nAcceptance criteria: " + json.dumps(contract["acceptance_criteria"], sort_keys=True)
        goal += "\nExpected paths: " + json.dumps(contract.get("expected_paths", []))
    return (f"Task contract {run['run_id']}: {goal}\n"
            f"Repository: {run['repo_id']} on branch {run['branch_name']}\n"
            "Modify files only inside the current working directory. Do NOT push, open PRs, or call external APIs.")


def _coder_attempt(store, run, prompt, input_head, base_sha, commands, profile, adapter, check=None, *, saved_binding=None, repro=None, origin):
    def guard(conn):
        execution.guard_tx(conn, run, "IMPLEMENT")
        if check:
            check(conn)
    inputs = {"format_version": 2, "origin": origin, "runtime_binding": saved_binding if adapter is None else runtime_evidence(adapter).get("binding"), "prompt": execution.digest(prompt), "input_head": input_head, "base_sha": base_sha,
              "checks": execution.digest(commands), "profile": execution.digest(profile)}
    if repro is not None:
        inputs["repro"] = repro
    return models.Attempt.prepare(store, run, "slot:coder", inputs, guard)


def _save_result(attempt, evidence, invocation, wt, input_head):
    if models.uncertain(invocation):
        state = "UNKNOWN"
        evidence["completed"] = False
    elif invocation.exit_code:
        state = "FAILED_CONFIRMED" if _is_executor_confirmed_stopped(invocation) else "UNKNOWN"
    elif not evidence["verified"]:
        state = "REJECTED"
    else:
        state = "RESULT"
    fields = {}
    if state == "RESULT":
        tree, paths = attempt.check_return(invocation, lambda: _freeze_output(wt, input_head))
        fields = {"tree": tree, "paths_digest": execution.digest(paths), "changed": bool(paths)}
    evidence["request_id"] = attempt.request_id
    attempt.advance("DISPATCHED", state, verification=evidence, **fields)
    attempt.receipt(evidence)
    return state


def _commit_once(attempt, run, wt, check, *, restricted_paths=()):
    """Never replay git commit. Reconcile a completed commit using its tree, parent and unique trailer."""
    state, data = attempt.read()
    parent = data["input"]["input_head"]
    branch = run["branch_name"]
    if state == "RESULT":
        frozen = _freeze_output(wt, parent)
        if frozen[0] != data["tree"] or execution.digest(frozen[1]) != data["paths_digest"]:
            raise OrchestratorGitError("Frozen output changed")
        from gateforge.core.fsm import match_high_risk_paths
        if match_high_risk_paths(frozen[1], list(restricted_paths)):
            with attempt.store.transaction(run_id=attempt.run_id) as conn:
                attempt.guard(conn)
                changed = conn.execute("UPDATE model_invocations SET checkpoint=? WHERE attempt_id=? "
                                       "AND state='RESULT' AND owner_epoch=?",
                                       (json.dumps({**data, "protected_output": True}, sort_keys=True),
                                        attempt.attempt_id, attempt.epoch))
                if changed.rowcount != 1:
                    raise TransitionError("Protected output checkpoint changed")
            raise TransitionError("PROTECTED_OUTPUT_REQUIRES_REVIEW")
        attempt.advance("RESULT", "COMMITTING")
        _commit_worktree_changes(wt, run["run_id"], frozen=frozen, input_head=parent, branch=branch,
                                 check=check, attempt=attempt)
    head = _git_text(wt, ["rev-parse", "HEAD"]).strip()
    _check_tree(wt, branch, head)
    if _git_text(wt, ["rev-parse", "HEAD^{tree}"]).strip() != data["tree"]:
        raise OrchestratorGitError("Commit not confirmed or output tree changed")
    if data["changed"]:
        if (_git_text(wt, ["show", "-s", "--format=%P", "HEAD"]).strip() != parent
                or _git_text(wt, ["show", "-s", "--format=%B", "HEAD"]).strip().splitlines()[-1]
                != "GateForge-Attempt: " + attempt.attempt_id):
            raise OrchestratorGitError("Cannot prove original commit")
    elif head != parent:
        raise OrchestratorGitError("Unexpected commit")
    if state in {"RESULT", "COMMITTING"}:
        attempt.advance("COMMITTING", "COMMITTED", head=head)
    elif data["head"] != head:
        raise OrchestratorGitError("Candidate HEAD changed")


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
    timed_out: bool = False,
    exit_reason: str | None = None,
    cleanup_receipt: dict[str, Any] | None = None,
    recovery_suggestion: str | None = None,
    pool_switch: dict[str, Any] | None = None,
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
        "timed_out": bool(timed_out),
    }
    if exit_reason is not None:
        out["exit_reason"] = exit_reason
    if cleanup_receipt is not None:
        out["cleanup_receipt"] = cleanup_receipt
    if recovery_suggestion is not None:
        out["recovery_suggestion"] = recovery_suggestion
    if pool_switch is not None:
        out["pool_switch"] = pool_switch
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


def _classify_switch_failure_reason(
    invocation: EngineInvocationResult,
    *,
    model_verification_blocked: bool = False,
    model_verified: bool = True,
) -> str:
    """Classify failure reason for pool switching; forbidden reasons ALWAYS take precedence."""
    if model_verification_blocked or not model_verified:
        return "model_mismatch"
    structured_reason = str(getattr(invocation, "exit_reason", "") or "").strip().lower()
    if structured_reason in FORBIDDEN_SWITCH_REASONS:
        return structured_reason

    combined = f"{invocation.stderr}\n{invocation.stdout}".lower()
    if any(
        tok in combined
        for tok in ("auth_failed", "401", "unauthorized", "invalid api key", "authentication failed", "auth failed")
    ):
        return "auth_failed"
    if any(
        tok in combined
        for tok in ("permission_denied", "403", "permission denied", "forbidden", "access denied")
    ):
        return "permission_denied"
    if any(tok in combined for tok in ("model_mismatch", "model mismatch", "actual_model mismatch")):
        return "model_mismatch"
    if any(tok in combined for tok in ("secret_scan_failed", "secret detected")):
        return "secret_scan_failed"
    if any(tok in combined for tok in ("unknown_external_side_effect", "unknown external side effect")):
        return "unknown_external_side_effect"
    if any(tok in combined for tok in ("test_failed", "assertionerror", "failed (failures=", "failed (errors=")):
        return "test_failed"

    if getattr(invocation, "timed_out", False) or structured_reason == "timeout":
        return "timeout"
    if any(tok in combined for tok in ("quota_exhausted", "quota exceeded", "insufficient_quota")):
        return "quota_exhausted"
    if any(tok in combined for tok in ("429", "rate limit", "too many requests")):
        return "rate_limit"
    return "nonzero_exit"


def _is_executor_confirmed_stopped(invocation: EngineInvocationResult) -> bool:
    receipt = getattr(invocation, "cleanup_receipt", None)
    if isinstance(receipt, dict):
        if receipt.get("reaped") is True and receipt.get("process_group_terminated") is True:
            return True
        return False
    return False


def validate_assignment(contract, project_id, repo_id):
    import re
    from gateforge.contracts.schemas import validate_task_contract
    validate_task_contract(contract)
    if (contract["project_id"] != project_id or contract["repo_id"] != repo_id
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", contract["run_id"])
            or contract["run_id"].startswith("probe_")):
        raise ValueError("Contract identity mismatch")
    for key in ("expected_paths", "shared_domains", "depends_on"):
        values = contract.get(key, [])
        if not isinstance(values, list) or any(not isinstance(x, str) or not x.strip() for x in values):
            raise ValueError("Invalid task scope")
    criteria = contract["acceptance_criteria"]
    if len({item["id"] for item in criteria}) != len(criteria):
        raise ValueError("Duplicate acceptance condition")
    if contract.get("depends_on"):
        raise ValueError("Unverified task dependencies")


def _check_new_route(options):
    """No run row exists yet. Select the coder before creating a lock file."""
    from gateforge.adapters.go_runtime import require_route_custody
    from gateforge.core.probe_guard import reserved, refuse
    check_repro_options(options.get("task_kind", "feature"), options.get("causal_repro"), options.get("waiver_reason"))
    if options.get("fallback_adapter_override") is not None and options.get("adapter_override") is None:
        raise RoutingPolicyError("REHEARSAL_ORIGIN_CHANGED")
    config = options.get("config_root") or default_config_root()
    profile = load_project_profile(options["project_id"], config_root=config)
    repos = profile.get("repos") or {}
    repo = repos.get(options.get("repo_key") or next(iter(repos), None)) or {}
    if options.get("assignment") is not None:
        from gateforge.ops.discuss import require_approved_assignment
        validate_assignment(options["assignment"], options["project_id"], repo.get("repo_id"))
        require_approved_assignment(options["assignment"], options.get("state_root") or default_state_root())
    if reserved(options["run_id"], repo.get("repo_id")):
        refuse()
    track = determine_initial_track(tier=options.get("tier","M"), risk=options.get("risk","normal"),
                                    expected_paths=list(options.get("expected_paths") or []),
                                    high_risk_paths=list(profile.get("high_risk_paths") or []))
    if options.get("assignment"):
        track = max((track, options["assignment"]["track"]), key=("fast", "standard", "heavy").index)
    models_cfg = load_models_config(config_root=config)
    options["_config_digest"] = execution.digest([profile, models_cfg])
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg,
                                            profile=profile, track=track)
    require_route_custody({"routing_snapshot":routing}, "slot:coder")
    require_route_custody({"routing_snapshot":routing}, "slot:auditor")
    auditor = routing["frozen_slots"].get("slot:auditor") or {}
    if auditor.get("adapter") == "opencode_cli" and not auditor.get("subscription_policy"):
        raise RoutingPolicyError("OPENCODE_ISOLATION_REQUIRED")
    from gateforge.routing.obligations import require_assignment_policy
    from gateforge.adapters.crossproof import check_verifier
    # Offline adapters have their own protocol. Never inspect an unrelated
    # installed CLI for a recorded execution.
    from gateforge.routing.readiness import require_roles
    resolve_executor_timeout_seconds(track, options.get("timeout_seconds"))
    require_roles(routing, rehearsal=options.get("adapter_override") is not None)
    context = options.get("assignment") or {"tier": options.get("tier", "M"), "risk": options.get("risk", "normal")}
    selected = require_assignment_policy(context, profile, heavy=track == "heavy")
    check_verifier(selected["verifier"], selected["bin"])
    simulated = any(options.get(k) is not None for k in ("adapter_override", "fallback_adapter_override"))
    if simulated and options.get("gh_issue") is not None and (profile.get("integrations") or {}).get("github", {}).get("enabled"):
        raise RoutingPolicyError("REHEARSAL_EXTERNAL_WRITE_DENIED")
    if repo.get("local_path") and Path(repo["local_path"]).is_dir():
        check_local_git(Path(repo["local_path"]))


@models.serialize_run(role="slot:coder", before_lock=_check_new_route)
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
    fallback_adapter_override: Any = None,
    assignment: dict | None = None,
    _config_digest: str | None = None,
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
    if execution.digest([profile, models_cfg]) != _config_digest:
        raise TransitionError("Configuration changed before registration")
    repos = profile.get("repos", {})
    if not repos:
        raise ValueError(f"Profile {project_id!r} defines no repos")
    chosen_key = repo_key or next(iter(repos.keys()))
    if chosen_key not in repos:
        raise ValueError(f"Unknown repo key {chosen_key!r}; available: {sorted(repos.keys())}")
    repo_cfg = repos[chosen_key]
    from gateforge.core.probe_guard import reserved, refuse
    if reserved(run_id or "", repo_cfg["repo_id"]):
        refuse()
    if run_id and (st_root / "state.db").exists():
        from contextlib import closing
        with closing(ControlPlaneStore(st_root / "state.db", read_only=True)._connect()) as db:
            if db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
                raise TransitionError("RUN_ID_ALREADY_REGISTERED")
    repo_path = Path(repo_cfg["local_path"])
    base_branch = repo_cfg.get("default_base_branch", "main")
    expected = list(expected_paths or [])
    high_risk_paths = list(profile.get("high_risk_paths") or [])

    profile_verification = profile.get("verification") or {}
    repo_verification = repo_cfg.get("verification") or {}
    protected_test_paths = []
    for layer in (profile, profile_verification, repo_verification):
        paths = layer.get("protected_test_paths", [])
        if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
            raise TransitionError("INVALID_PROTECTED_PATHS")
        protected_test_paths.extend(paths)
    commands = (list(local_check_commands) if local_check_commands is not None else
                list(repo_verification.get("l1_commands") or profile_verification.get("l1_commands") or []))

    error = validate_local_checks(commands)
    if error:
        raise ValueError(error)
    track = determine_initial_track(
        tier=tier,
        risk=risk,
        expected_paths=expected,
        high_risk_paths=high_risk_paths,
    )
    if assignment is not None:
        validate_assignment(assignment, project_id, repo_cfg["repo_id"])
        if (assignment["run_id"], assignment["task_kind"], assignment["tier"], assignment["risk"],
                assignment["objective"], assignment.get("expected_paths", [])) != (
                run_id, task_kind, tier, risk, goal, expected):
            raise ValueError("Task metadata conflicts with input contract")
        track = max((track, assignment["track"]), key=("fast", "standard", "heavy").index)
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track=track)

    origin = "rehearsal" if adapter_override is not None else "native"
    if origin == "rehearsal":
        routing["rehearsal"] = True
    adapter = delivery_adapter(routing["frozen_slots"].get("slot:coder", {}), cfg_root, st_root,
                               project_id, "slot:coder", adapter_override)

    resolved_run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    branch_name = f"gateforge/{resolved_run_id}"
    worktree_path = st_root / "worktrees" / resolved_run_id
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
        issue_refs={"closes": False, "github_issue": gh_issue} if gh_issue is not None else None,
    )

    if assignment is not None:
        task_contract = {**assignment, "track": track}
        if gh_issue is not None and (assignment.get("issue_refs") or {}).get("github_issue") != gh_issue:
            raise ValueError("GitHub issue differs from approved contract")
    store = ControlPlaneStore(st_root / "state.db")
    fsm = RunStateMachine(store)
    run = fsm.start_run(
        task_contract=task_contract,
        routing_snapshot=routing,
        branch_name=branch_name,
        worktree_path=str(worktree_path),
        pending_worktree=True,
    )
    reservation = run

    def check_reservation(conn):
        current = store.decode_runs(conn.execute("SELECT * FROM runs WHERE run_id=?", (resolved_run_id,)))
        if (reservation["phase"] != "SCOUT" or reservation["status"] != "BLOCKED"
                or reservation["owner_epoch"] != 1 or current != [reservation]):
            raise TransitionError("WORKTREE_RESERVATION_CHANGED")

    with store.transaction(run_id=resolved_run_id) as conn:
        check_reservation(conn)
        from gateforge.routing.quota import require_capacity
        require_capacity(conn, None)
    # The primary key reserves the ID across every creator before touching Git.
    # Failed or interrupted setup stays BLOCKED for manual inspection.
    base_sha = create_isolated_worktree(
        repo_path=repo_path,
        base_branch=base_branch,
        branch_name=branch_name,
        worktree_path=worktree_path,
    )
    epoch = int(run["owner_epoch"])
    run = fsm.transition(
        resolved_run_id,
        epoch,
        phase="IMPLEMENT",
        status="RUNNING",
        event_type="IMPLEMENT_STARTED",
        pre_commit_check=check_reservation,
        event_payload={
            "branch_name": branch_name,
            "worktree_path": str(worktree_path),
            **({"gh_issue": gh_issue} if gh_issue is not None else {}),
        },
    )
    epoch = int(run["owner_epoch"])

    repro = None
    if task_kind == "bugfix":
        _check_tree(worktree_path, branch_name, base_sha)
        try:
            repro = prepare_repro(causal_repro=causal_repro, waiver_reason=waiver_reason,
                                  cwd=worktree_path, state_root=st_root, run_id=resolved_run_id, base_sha=base_sha,
                                  guard=lambda: execution.guard(store, run, "IMPLEMENT"))
        except ContractValidationError as exc:
            fsm.record_pre_handoff_failure(resolved_run_id, epoch, str(exc), has_continuing_executor=False)
            raise
    issue_claim_receipt: dict[str, Any] | None = None
    if gh_issue is not None and origin == "native":
        execution.guard(store, run, "IMPLEMENT")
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
        suggestion = "Configure slot:coder in models.json and start a new run."
        run = fsm.record_pre_handoff_failure(
            resolved_run_id,
            epoch,
            reason,
            has_continuing_executor=False,
            recovery_suggestion=suggestion,
        )
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=None,
            model_verified=False,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
            recovery_suggestion=suggestion,
        )

    slot_cfg = dict(coder_slot)
    declared_model = str(slot_cfg.get("model", ""))
    effort = str(slot_cfg.get("effort", "medium"))
    prompt = _coder_prompt(run, task_contract["objective"], task_contract)
    effective_timeout = resolve_executor_timeout_seconds(track, timeout_seconds)
    pool_switch_record: dict[str, Any] | None = None

    while True:
        _check_tree(worktree_path, branch_name, base_sha)
        attempt = _coder_attempt(store, run, prompt, base_sha, base_sha, commands, profile, adapter, repro=repro, origin=origin)
        invocation_id = attempt.attempt_id
        execution.guard(store, run, "IMPLEMENT")
        failure_code = None
        invocation_error: str | None = None
        attempt.advance("PREPARED", "DISPATCHED")
        try:
            with attempt.dispatch_scope() as observed:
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
            failure_code = diagnostic(exc)
            invocation_error = "executor_error: " + failure_code

        attempt.check_return(invocation, lambda: execution.guard(store, run, "IMPLEMENT", returning=attempt),
                             observed=observed)
        model_verified = False
        model_verification_blocked = False
        verification_payload: dict[str, Any]
        verification_reason = ""
        if invocation is not None:
            verification_payload = verify_invocation(slot_cfg, invocation, role="slot:coder", track=track)
            model_verified = verification_payload["verified"]
            model_verification_blocked = not model_verified
            verification_reason = verification_payload["reason"]
        else:
            verification_reason = invocation_error or "executor invocation failed"
            verification_payload = {
                **observed.get("verification", {}),
                "declared_model": declared_model,
                "actual_model": None,
                "verified": False,
                "reason": verification_reason,
                "diagnostic": failure_code,
                "track": run["track"],
            }

        verification_payload.update(
            origin=origin,
            runtime=runtime_evidence(adapter), invocation_id=invocation_id, request_digest=execution.digest(prompt),
            owner_epoch=run["owner_epoch"], routing_digest=execution.digest(run["routing_snapshot"]),
            input_head=base_sha, round=int(run["round"]) + 1,
        )
        outcome = _save_result(attempt, verification_payload, invocation, worktree_path, base_sha)

        if invocation is None:
            reason = invocation_error or "executor invocation failed"
            partial_files = _list_worktree_partial_changes(worktree_path)
            suggestion = (
                f"Executor outcome unknown. Preserve {worktree_path} and reconcile before further action."
            )
            run = fsm.record_pre_handoff_failure(
                resolved_run_id,
                epoch,
                reason,
                has_continuing_executor=False,
                recovery_suggestion=suggestion,
                exit_reason="executor_error",
            )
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
                exit_reason="executor_error",
                recovery_suggestion=suggestion,
                pool_switch=pool_switch_record,
            )

        inv_timed_out = bool(getattr(invocation, "timed_out", False))
        inv_exit_reason = str(
            getattr(invocation, "exit_reason", None)
            or ("timeout" if inv_timed_out else ("completed" if invocation.exit_code == 0 else "nonzero_exit"))
        )
        inv_cleanup_receipt = getattr(invocation, "cleanup_receipt", None)

        store.add_receipt(
            resolved_run_id,
            epoch,
            "executor_invocation",
            {
                "engine": getattr(adapter, "engine_name", type(adapter).__name__),
                "pool": slot_cfg.get("pool"),
                "exit_code": invocation.exit_code,
                "timed_out": inv_timed_out,
                "exit_reason": inv_exit_reason,
                "cleanup_receipt": inv_cleanup_receipt,
                "session_id": invocation.session_id,
                "declared_model": invocation.declared_model,
                "actual_model": invocation.actual_model,
                "timeout_seconds": effective_timeout,
                "usage": tokens(invocation.usage) or None,
            },
        )

        if invocation.exit_code != 0 or outcome == "UNKNOWN":
            partial_files = _list_worktree_partial_changes(worktree_path)
            switch_reason = _classify_switch_failure_reason(
                invocation,
                model_verification_blocked=model_verification_blocked,
                model_verified=model_verified,
            )
            stopped = _is_executor_confirmed_stopped(invocation)
            if (outcome == "FAILED_CONFIRMED" and slot_cfg.get("fallback_pools")
                    and not declared_model.startswith("opencode-go/")
                    and partial_files == [] and not inv_timed_out and stopped):
                try:
                    proposed = select_fallback(run["routing_snapshot"], "slot:coder")
                    if (adapter_override is None) != (fallback_adapter_override is None):
                        raise RoutingPolicyError("REHEARSAL_ORIGIN_CHANGED")
                    alternative = _unbound_adapter(proposed, fallback_adapter_override)
                    run, new_slot_cfg, switch_rec = evaluate_and_record_pool_switch(
                        expected_slot=proposed, prepared_adapter=alternative,
                        store=store,
                        run_id=resolved_run_id,
                        owner_epoch=epoch,
                        slot_name="slot:coder",
                        phase=str(run["phase"]),
                        candidate_id=run.get("active_candidate_id"),
                        failure_reason=switch_reason,
                        original_executor_stopped=stopped,
                        partial_changed_files=partial_files,
                    )
                    pool_switch_record = switch_rec
                    slot_cfg = dict(new_slot_cfg)
                    declared_model = str(slot_cfg.get("model", ""))
                    effort = str(slot_cfg.get("effort", "medium"))
                    adapter = alternative
                    continue
                except PoolSwitchDeniedError:
                    pass

            reason = (
                f"executor exit_code={invocation.exit_code} ({inv_exit_reason}): "
                f"{invocation.stderr.strip()[:200]}"
            )
            suggestion = (
                f"Executor stopped with {inv_exit_reason}. Inspect worktree {worktree_path} "
                f"({len(partial_files or [])} partial file(s)) and resume in-place or raise --timeout."
            )
            if outcome == "UNKNOWN":
                suggestion = "Reconcile this attempt manually. Do not repeat the model request."
            run = fsm.record_pre_handoff_failure(
                resolved_run_id,
                epoch,
                reason,
                has_continuing_executor=False,
                recovery_suggestion=suggestion,
                timed_out=inv_timed_out,
                exit_reason=inv_exit_reason,
                cleanup_receipt=inv_cleanup_receipt,
            )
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
                timed_out=inv_timed_out,
                exit_reason=inv_exit_reason,
                cleanup_receipt=inv_cleanup_receipt,
                recovery_suggestion=suggestion,
                pool_switch=pool_switch_record,
            )
        break

    if model_verification_blocked:
        reason = f"model verification failed: {verification_reason}"
        suggestion = "Verify provider/model routing configuration; silent model substitution is blocked."
        run = fsm.record_pre_handoff_failure(
            resolved_run_id,
            epoch,
            reason,
            has_continuing_executor=False,
            recovery_suggestion=suggestion,
            exit_reason="model_mismatch",
        )
        return _summary(
            run=run,
            worktree_path=worktree_path,
            branch_name=branch_name,
            candidate_id=None,
            model_verified=False,
            handoff_accepted=False,
            failure_reason=reason,
            base_sha=base_sha,
            exit_reason="model_mismatch",
            recovery_suggestion=suggestion,
            pool_switch=pool_switch_record,
        )
    restricted = list(protected_test_paths)
    if slot_cfg.get("subscription_policy"):
        restricted.extend(high_risk_paths)
    _commit_once(attempt, run, worktree_path, lambda: execution.guard(store, run, "IMPLEMENT"),
                 restricted_paths=restricted)
    facts = _collect_git_facts(worktree_path, base_sha)
    head_sha = facts["head_sha"]
    merge_tree_sha = facts["merge_tree_sha"]
    diff_text = facts["diff_text"]
    changed_files = facts["changed_files"]

    cas = RedactedCAS(st_root / "cas")
    attempt.advance("COMMITTED", "CHECKING")
    try:
        validate_scope(changed_files, expected, task_contract.get("must_change_paths", []))
        if not diff_text.strip() or base_sha == head_sha:
            raise ContractValidationError("EMPTY_CANDIDATE")
        effective_causal_repro = finish_repro(repro, cwd=worktree_path, cas=cas, run_id=resolved_run_id,
                                              head_sha=head_sha, guard=lambda: execution.guard(store, run, "IMPLEMENT"))
    except ContractValidationError as exc:
        attempt.advance("CHECKING", "REJECTED")
        run = fsm.record_pre_handoff_failure(resolved_run_id, epoch, str(exc), has_continuing_executor=False)
        return _summary(run=run, worktree_path=worktree_path, branch_name=branch_name,
                        candidate_id=None, model_verified=model_verified, handoff_accepted=False,
                        failure_reason=str(exc), base_sha=base_sha, head_sha=head_sha, changed_files=changed_files)
    local_checks: list[LocalCheckResult] = run_local_checks(
        commands=commands,
        cwd=worktree_path,
        cas=cas,
        require_isolation=bool(slot_cfg.get("subscription_policy")),
        before_launch=lambda: execution.guard(store,run,"IMPLEMENT"),
    )

    round_num = max(1, int(run.get("round") or 0) + 1)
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
        attempt.advance("CHECKING", "REJECTED")
        reasons: list[str] = []
        if failed_checks:
            reasons.append(
                "local_checks_failed: "
                + "; ".join(f"{c.cmd!r} exit={c.returncode}" for c in failed_checks)
            )
        if not scan_clean:
            reasons.append("secret_scan_failed")
        reason = " | ".join(reasons)
        suggestion = (
            f"Fix local check / secret scan failures in worktree {worktree_path} before retrying handoff."
        )
        run = fsm.record_pre_handoff_failure(
            resolved_run_id,
            epoch,
            reason,
            has_continuing_executor=False,
            recovery_suggestion=suggestion,
            exit_reason="local_checks_failed" if failed_checks else "secret_scan_failed",
        )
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
            recovery_suggestion=suggestion,
            pool_switch=pool_switch_record,
        )

    _check_tree(worktree_path, branch_name, head_sha)
    attempt.advance("CHECKING", "CHECKED", handoff=handoff)
    execution.bind_execution(store, run, handoff, verification_payload, base_sha, invocation_id)
    run = fsm.submit_handoff(
        resolved_run_id,
        epoch,
        handoff,
        high_risk_paths=high_risk_paths,
        extra_pre_commit_check=lambda conn: attempt.advance_tx(conn, "CHECKED", "APPLIED", candidate=candidate_id),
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
        pool_switch=pool_switch_record,
    )


def resume_run_pipeline(
    *,
    run_id: str,
    state_root: Path,
    probe_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Reload a run and reconcile all non-terminal WAL ops before continuing."""
    st_root = Path(state_root)
    if run_id.startswith("probe_"):
        from gateforge.ops.inspection import probe_index
        probes, _ = probe_index(st_root, run_id=run_id)
        if run_id not in probes:
            raise TransitionError("PROBE_NOT_FOUND")
        entry = probes[run_id]
        return {"model_invocation": entry, "needs_probe": False,
                "blocked_by_manual_wal": entry["action"] != "CLOSED", "read_only": True}
    if probe_fn is not None:
        from gateforge.routing.quota import check_unscoped_launch
        check_unscoped_launch(st_root)
    store = ControlPlaneStore(st_root / "state.db", read_only=probe_fn is None)
    wal = ExternalWAL(store)
    run = store.business_run(run_id)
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

    model = models.summary(store, run)
    if model is not None:
        needs_probe = needs_probe or model["action"] == "MANUAL_REQUIRED"
        message = "Model invocation: " + model["action"]
    manual_required_wal = [op for op in wal.list_manual_required(run_id) if op["op_type"] != models.FENCE]
    blocked_by_manual_wal = bool(manual_required_wal)
    if blocked_by_manual_wal:
        message = "WAL operation(s) in MANUAL_REQUIRED state block automatic progression"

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
        "model_invocation": model,
        "blocked_by_manual_wal": blocked_by_manual_wal,
        "manual_required_wal": manual_required_wal,
        "message": message,
        "reconciled": reconciled,
        "pending_wal": pending_wal,
    }
