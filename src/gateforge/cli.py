"""Headless CLI entrypoint (`forge ...`) using Python stdlib argparse only."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from gateforge import __version__
from gateforge.core.fsm import RunStateMachine, TransitionError, determine_initial_track
from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.store import ControlPlaneStore
from gateforge.contracts.targets import ALLOWED_DRIVE_UNTIL, DEFAULT_MAX_STEPS
from gateforge.routing.config import (
    ConfigError,
    default_config_root,
    default_state_root,
    detect_local_models_config,
    explain_model_assignments,
    init_project_files,
    load_models_config,
    load_project_profile,
    resolve_crossproof_policy,
)

# Preserve the legacy Python dispatch seams without importing launchers
# (and their optional integrations) into local commands or help.
def run_delivery_pipeline(**kwargs):
    from gateforge.ops.orchestrator import run_delivery_pipeline
    return run_delivery_pipeline(**kwargs)


def drive_run_pipeline(**kwargs):
    from gateforge.ops.drive import drive_run_pipeline
    return drive_run_pipeline(**kwargs)


def run_independent_verify(**kwargs):
    from gateforge.ops.verify_and_pr import run_independent_verify
    return run_independent_verify(**kwargs)


def open_pr_with_wal(**kwargs):
    from gateforge.ops.verify_and_pr import open_pr_with_wal
    return open_pr_with_wal(**kwargs)


def build_rfc_with_verifier(**kwargs):
    from gateforge.ops.discuss import build_rfc_with_verifier
    return build_rfc_with_verifier(**kwargs)


def compute_dry_run_plan(
    *,
    project_id: str,
    goal: str,
    tier: str = "M",
    risk: str = "normal",
    repo_key: str | None = None,
    gh_issue: int | None = None,
    timeout_seconds: float | None = None,
    expected_paths: list[str] | None = None,
    config_root: Path | None = None,
    repo_root: Path | None = None,
    github_client: Any = None,
    lookup_issue: bool = False,
    state_root: Path | None = None,
    minimum_track: str | None = None,
    assignment: dict | None = None,
) -> dict[str, Any]:
    """Plan locally unless an explicit, separately guarded remote read was requested."""
    from gateforge.ops.orchestrator import resolve_executor_timeout_seconds
    from gateforge.routing.policy import build_frozen_routing_snapshot
    from gateforge.routing.obligations import require_assignment_policy
    if lookup_issue and (type(gh_issue) is not int or gh_issue < 1):
        raise ValueError("Issue lookup requires a positive issue number")
    models_cfg = load_models_config(config_root=config_root)
    profile = load_project_profile(project_id, repo_root=repo_root, config_root=config_root)
    repos = profile.get("repos", {})
    if not repos:
        raise ValueError(f"Profile {project_id!r} defines no repos")
    chosen_key = repo_key or next(iter(repos.keys()))
    if chosen_key not in repos:
        raise ValueError(f"Unknown repo key {chosen_key!r}; available: {sorted(repos.keys())}")
    repo_cfg = repos[chosen_key]

    track = determine_initial_track(
        tier=tier,
        risk=risk,
        expected_paths=expected_paths or [],
        high_risk_paths=profile.get("high_risk_paths", []),
    )
    if minimum_track:
        track = max((track, minimum_track), key=("fast", "standard", "heavy").index)
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track=track)
    from gateforge.routing.readiness import route_readiness
    readiness = route_readiness(routing, profile, tier, risk, heavy=track == "heavy")
    if assignment is not None:
        import shutil
        selected = require_assignment_policy(assignment, profile, heavy=track == "heavy")
        if selected["verifier"] == "crossproof" or (selected["verifier"] == "auto" and shutil.which(selected["bin"])):
            if "CROSSPROOF_ISOLATION_REQUIRED" not in readiness["blockers"]:
                readiness["blockers"].append("CROSSPROOF_ISOLATION_REQUIRED")
            readiness["status"] = "BLOCKED"
    staging_applicable = len(profile.get("environments", [])) > 0
    resolved_base_branch = str(repo_cfg.get("default_base_branch") or "main")
    release_topology = profile.get("release_topology", {})
    plan: dict[str, Any] = {
        "dry_run": True,
        "delivery_readiness": readiness,
        "side_effects": "none",
        "project_id": project_id,
        "repo_id": repo_cfg["repo_id"],
        "base_branch": resolved_base_branch,
        "target_base_branch": resolved_base_branch,
        "release_topology_mode": release_topology.get("mode", "trunk_based"),
        "goal": goal,
        "track": track,
        "executor_timeout_seconds": resolve_executor_timeout_seconds(track, timeout_seconds),
        "staging_verify_phase": "APPLICABLE" if staging_applicable else "NOT_APPLICABLE",
        "approval_policy": profile.get("approval_policy", {}),
        "release_topology": release_topology,
        "routing_snapshot": routing,
    }
    if gh_issue is not None:
        plan["gh_issue"] = gh_issue
        gh_enabled = bool((profile.get("integrations") or {}).get("github", {}).get("enabled", False))
        if lookup_issue is True and gh_enabled and not readiness["blockers"]:
            from gateforge.ops.issue_sync import check_issue_claim_status
            plan["external_read"] = "github_issue"
            plan["issue_claim_check"] = check_issue_claim_status(
                repo_id=repo_cfg["repo_id"],
                issue_number=gh_issue,
                client=github_client,
                state_root=state_root,
            )
    return plan


def _store(state_root: Path | None) -> ControlPlaneStore:
    root = state_root or default_state_root()
    return ControlPlaneStore(root / "state.db")


def _peek_run(state_root: Path, run_id: str):
    """Keep run and handoff reads on one quiescent snapshot."""
    db_path = Path(state_root) / "state.db"
    if not db_path.exists():
        return None, None
    store = ControlPlaneStore.preview(db_path)
    try:
        return store.business_run(run_id), store
    except KeyError:
        return None, store


def _load_profile_best_effort(project_id: str | None, config_root: Path) -> dict[str, Any] | None:
    if not project_id:
        return None
    try:
        return load_project_profile(project_id, config_root=config_root)
    except (ConfigError, FileNotFoundError, ValueError, json.JSONDecodeError):
        return None


def _resolve_repo_path(
    *,
    run: dict[str, Any] | None,
    profile: dict[str, Any] | None,
    override: Path | None,
) -> Path | None:
    if override is not None:
        return Path(override)
    if run:
        worktree_path = run.get("worktree_path")
        if worktree_path and Path(str(worktree_path)).exists():
            return Path(str(worktree_path))
    if profile and run:
        repos = profile.get("repos") or {}
        if isinstance(repos, dict):
            for repo_cfg in repos.values():
                if isinstance(repo_cfg, dict) and repo_cfg.get("repo_id") == run.get("repo_id"):
                    local_path = repo_cfg.get("local_path")
                    if local_path:
                        return Path(str(local_path))
            if len(repos) == 1:
                only = next(iter(repos.values()))
                if isinstance(only, dict) and only.get("local_path"):
                    return Path(str(only["local_path"]))
    return None


def _resolve_open_pr_base_branch(
    *,
    profile: dict[str, Any],
    run: dict[str, Any] | None,
    base_branch: str | None,
) -> str | None:
    if base_branch is not None:
        return base_branch
    if run:
        repos = profile.get("repos") or {}
        if isinstance(repos, dict):
            for repo_cfg in repos.values():
                if isinstance(repo_cfg, dict) and repo_cfg.get("repo_id") == run.get("repo_id"):
                    return str(repo_cfg.get("default_base_branch") or "main")
            if len(repos) == 1:
                only = next(iter(repos.values()))
                if isinstance(only, dict) and only.get("default_base_branch"):
                    return str(only["default_base_branch"])
    topo = profile.get("release_topology") or {}
    return str(topo.get("integration_branch") or topo.get("production_branch") or "main")


def _build_pr_dispatch_fn(
    *,
    state_root: Path,
    run_id: str,
    title: str | None = None,
    body: str | None = None,
    gh_issue: int | None = None,
):
    """Build a stdlib-only GitHub PR dispatcher; credentials are read lazily at dispatch time."""

    def dispatch(request: dict[str, Any]) -> dict[str, Any]:
        from gateforge.core.fsm import TransitionError
        from gateforge.routing.quota import check_store_launch
        store = ControlPlaneStore(state_root / "state.db", read_only=True)

        def require_current():
            check_store_launch(store)
            current = store.business_run(run_id)
            if (request.get("run_id") != run_id or current["owner_epoch"] != request.get("owner_epoch")
                    or current["phase"] != "MERGE" or current["status"] not in ("READY", "RUNNING")
                    or current["active_candidate_id"] != request.get("candidate_id")
                    or current["repo_id"] != request.get("repo_id")
                    or current["branch_name"] != request.get("branch_name")):
                raise TransitionError("PR_AUTHORITY_CHANGED")

        require_current()
        from gateforge.adapters.integrations.github import GitHubClient, resolve_github_token
        token = resolve_github_token()
        if not token:
            raise RuntimeError("open-pr --execute requires GITHUB_TOKEN, GH_TOKEN, or `gh auth login`")
        repo_id = str(request.get("repo_id") or "")
        if not repo_id.startswith("github:"):
            raise ValueError(f"Unsupported repo_id {repo_id!r}; expected github:<owner>/<repo>")
        slug = repo_id[len("github:"):]
        owner, sep, repo = slug.partition("/")
        if not sep or not owner.strip() or not repo.strip():
            raise ValueError(f"Malformed GitHub repo_id {repo_id!r}")
        owner = owner.strip()
        repo = repo.strip()
        branch = str(request.get("branch_name") or request.get("branch") or "")
        base = str(request.get("base_branch") or "main")
        require_current()
        client = GitHubClient(token=token)
        expected = request.get("head_sha")
        require_current()
        if not expected or client.branch_sha(owner, repo, branch) != expected:
            raise RuntimeError("Remote head differs from verified candidate")

        require_current()
        if not request.get("base_sha") or client.branch_sha(owner, repo, base) != request["base_sha"]:
            raise RuntimeError("Remote base differs from verified candidate")

        def validate_pr(pr):
            from gateforge.core.wal import pr_number
            require_current()
            if (pr.get("state") != "open" or pr.get("merged", False) is not False
                    or pr.get("merged_at") is not None or pr.get("closed_at") is not None):
                raise RuntimeError("PR is not open")
            for side, branch_name in (("head", branch), ("base", base)):
                ref = pr.get(side) or {}
                if (ref.get("sha") != request[side + "_sha"] or ref.get("ref") != branch_name
                        or (ref.get("repo") or {}).get("full_name") != slug):
                    raise RuntimeError("PR repository, head or base drift")
            return {**request, "pr_number": pr_number(pr), "state": "open", "merged": False, "url": pr.get("html_url")}

        require_current()
        existing = client.find_pr_by_head(owner, repo, branch)
        if existing is not None:
            return validate_pr(existing)
        pr_title = title or f"GateForge: {branch or run_id}"
        default_body = f"Created by GateForge run `{run_id}`."
        if gh_issue is not None:
            default_body = f"Refs #{gh_issue}\n\n{default_body}"
        pr_body = body or default_body
        require_current()
        return validate_pr(client.create_pull_request(
            owner,
            repo,
            head=branch,
            base=base,
            title=pr_title,
            body=pr_body,
        ))

    return dispatch


def _preview_open_pr_request(
    *,
    run: dict[str, Any] | None,
    profile: dict[str, Any] | None,
    base_branch: str | None,
    ro_store,
) -> dict[str, Any]:
    request: dict[str, Any] = {}
    if run is not None:
        branch_name = run.get("branch_name")
        resolved_base = (
            _resolve_open_pr_base_branch(profile=profile, run=run, base_branch=base_branch)
            if profile is not None
            else (base_branch or "main")
        )
        request = {
            "run_id": run.get("run_id"),
            "repo_id": run.get("repo_id"),
            "branch": branch_name,
            "branch_name": branch_name,
            "head_branch": branch_name,
            "base_branch": resolved_base,
            "task_kind": run.get("task_kind"),
            "candidate_id": run.get("active_candidate_id"),
        }
        handoffs = ro_store.get_contracts(run["run_id"], "execution_handoff.v1")
        if handoffs:
            candidate = handoffs[-1].get("candidate") or {}
            if candidate.get("candidate_id") != run.get("active_candidate_id"):
                raise ValueError("Candidate changed. Manual review required")
            for key in ("base_sha", "head_sha", "merge_tree_sha"):
                if candidate.get(key):
                    request[key] = candidate[key]
    return request


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gateforge", description="gateforge multi-model delivery orchestrator")
    parser.add_argument("--version", action="version", version=f"gateforge {__version__}")
    parser.add_argument("--config-root", type=Path, default=None, help="Override ~/.config/gateforge")
    parser.add_argument("--state-root", type=Path, default=None, help="Override ~/.local/state/gateforge")
    sub = parser.add_subparsers(dest="command", required=True)

    from gateforge.local import add_commands
    add_commands(sub)
    p_init = sub.add_parser("init", help="Initialize without overwriting models.json. Live OpenCode is blocked in this build.")
    p_init.add_argument("--project", required=True)
    p_init.add_argument("--original-route", action="store_true",
                        help="Use the bundled Orca/Go/Codex template for NEW configurations only")

    invocation = sub.add_parser("invocation", help="Read invocation evidence offline")
    operations = invocation.add_subparsers(dest="operation", required=True)
    inspect = operations.add_parser("inspect")
    inspect.add_argument("attempt", help="Attempt ID or redacted attempt_ref from usage")
    inspect.add_argument("--native-snapshot", type=Path, help="Quiescent, private OpenCode snapshot")

    resolve = operations.add_parser("resolve", help="Preview an UNKNOWN probe without changing state")
    resolve.add_argument("attempt", help="Attempt ID or redacted attempt_ref")
    resolve.add_argument("--native-snapshot", type=Path)
    resolve.add_argument("--evidence", type=Path, help="Optional private, untrusted evidence manifest")
    resolve.add_argument("--decision", help="Requested historical decision for comparison only")
    resolve.add_argument("--apply", action="store_true", help="Unavailable in this build")
    resolve.add_argument("--approval", type=Path, help=argparse.SUPPRESS)
    resolve.add_argument("--risk-approval", type=Path, help=argparse.SUPPRESS)

    usage = sub.add_parser("usage", help="Read redacted model accounting for one run")
    usage.add_argument("run_id")
    usage.add_argument("--rates", type=Path, help="USD rates.v1, regular file up to 1 MiB")
    usage.add_argument("--billing", type=Path, help="Private billing.v1 (0600, up to 1 MiB). Probe amounts remain unverified.")

    p_doc = sub.add_parser("doctor", help="Run environment and configuration self-check")
    p_doc.add_argument("--project", default=None)
    levels = p_doc.add_mutually_exclusive_group()
    levels.add_argument("--runtime", action="store_true", help="Check metadata eligibility (live Go requires independent host custody)")
    levels.add_argument("--probe", action="store_true", help="Check probe eligibility (live Go requires independent host custody)")
    p_doc.add_argument("--slot", choices=("coder", "auditor"), default="coder")

    p_run = sub.add_parser("run", help="Plan or start a delivery run")
    p_run.add_argument("--project", required=True)
    assignment = p_run.add_mutually_exclusive_group(required=True)
    assignment.add_argument("--goal")
    assignment.add_argument("--task", help="Preview a registered local task with --dry-run")
    assignment.add_argument("--contract", type=Path, help="One promoted task_contract.v1 JSON object or single-item array")
    p_run.add_argument("--tier", default=None, choices=["S", "M", "L"])
    p_run.add_argument("--risk", default=None, choices=["normal", "high"])
    p_run.add_argument("--repo", default=None)
    p_run.add_argument("--lookup-issue", action="store_true", help="Explicitly query GitHub during a dry run")
    p_run.add_argument("--gh-issue", type=int, default=None, help="Linked GitHub issue number for pre-check and WAL claim/linkback")
    p_run.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Override executor timeout in seconds (defaults: fast=600, standard=1200, heavy=1800)",
    )
    p_run.add_argument(
        "--task-kind",
        default=None,
        choices=["feature", "bugfix", "refactor", "chore", "hotfix"],
    )
    run_mode = p_run.add_mutually_exclusive_group()
    run_mode.add_argument("--dry-run", action="store_true", help="Preview plan with zero side effects")
    run_mode.add_argument("--execute", action="store_true", help="Start a real delivery pipeline run")

    p_resume = sub.add_parser("resume", help="Reload a run and reconcile pending external WAL operations")
    p_resume.add_argument("run_id")

    p_status = sub.add_parser("status", help="Show runs in control-plane SQLite store")
    p_status.add_argument("--task", help="Show a registered local task")
    p_status.add_argument("--project", default=None)
    p_status.add_argument(
        "--reconcile",
        action="store_true",
        help="Read-only orphan reconciliation (inspects PIDs, worktrees, and WAL without modifying DB or worktrees)",
    )

    p_abort = sub.add_parser("abort", help="Abort an active run and release locks/claims")
    p_abort.add_argument("run_id")
    p_abort.add_argument("--reason", default="manual_abort")

    p_sup = sub.add_parser("supersede", help="Mark an active run as superseded by another run")
    p_sup.add_argument("run_id")
    p_sup.add_argument("--by", required=True, dest="replaced_by")

    p_shadow = sub.add_parser("shadow-eval", help="Run read-only shadow evaluation on a repository git diff")
    p_shadow.add_argument("--project", required=True)
    p_shadow.add_argument("--repo", required=True)
    p_shadow.add_argument("--base", default=None)
    p_shadow.add_argument("--head", default="HEAD")
    p_shadow.add_argument("--track", default="standard", choices=["fast", "standard", "heavy"])
    p_shadow.add_argument("--write-report", action="store_true")

    p_discuss = sub.add_parser("discuss", help="Stage 0 blind multi-family RFC discussion")
    p_discuss.add_argument("--external-authorization", help="Reference for separately authorized Crossproof spend")
    p_discuss.add_argument("--topic", required=True)
    p_discuss.add_argument("--project", default=None, help="Optional project profile ID for layered default Crossproof policy")
    p_discuss.add_argument("--write-rfc", action="store_true", help="Persist RFC artifact under <state_root>/rfcs")
    p_discuss.add_argument(
        "--verifier",
        default=None,
        choices=["none", "auto", "crossproof"],
        help="Optional pre-implementation decision verifier (overrides profile crossproof policy; default: none)",
    )
    p_discuss.add_argument("--tier", default="M", choices=["S", "M", "L"])
    p_discuss.add_argument("--risk", default="normal", choices=["normal", "high"])
    p_discuss.add_argument("--must", action="append", default=[], help="Hard MUST requirement for verifier (repeatable)")
    p_discuss.add_argument("--forbid", action="append", default=[], help="Hard FORBID boundary for verifier (repeatable)")
    p_discuss.add_argument("--must-change", action="append", default=[], help="Required changed file or directory ending in /")
    p_discuss.add_argument("--anchor", action="append", default=[], help="Workspace path anchor for verifier (repeatable)")
    p_discuss.add_argument("--repo-path", type=Path, default=None, help="Optional read-only repository path for verifier")
    p_discuss.add_argument("--crossproof-bin", default=None, help="Path or name of crossproof executable (default: profile or 'crossproof')")
    p_discuss.add_argument("--crossproof-timeout", type=float, default=300.0, help="Crossproof decide timeout in seconds")

    p_drive = sub.add_parser(
        "drive",
        help="Continuously drive an existing run across local and external phases up to --until (halts before human Done)",
    )
    for command_parser in (p_run, p_drive):
        repro = command_parser.add_mutually_exclusive_group()
        repro.add_argument("--repro-command", help="Sandboxed bugfix check, exit 1 on base and 0 on head")
        repro.add_argument("--waiver-reason", help="Explicit audited bugfix reproduction waiver")
    p_drive.add_argument("run_id")
    p_drive.add_argument(
        "--until",
        default="verify",
        choices=list(ALLOWED_DRIVE_UNTIL),
        help="Target stop phase (default: verify; done halts at GATE_DONE awaiting explicit human confirmation)",
    )
    p_drive.add_argument("--repo", type=Path, default=None, help="Override repository or worktree path")
    p_drive.add_argument(
        "--ci-exit-code",
        type=int,
        default=None,
        help="Observed CI command exit code for VERIFY triage (required when driving through VERIFY)",
    )
    p_drive.add_argument("--approve-rework", metavar="VERDICT_ID", help="Approve rework for one exact verdict")
    p_drive.add_argument("--ci-evidence", type=json.loads, help="Candidate-bound CI observation (JSON)")
    p_drive.add_argument("--ci-log-text", default="", help="CI log text for failure triage")
    p_drive.add_argument("--ci-log-file", type=Path, default=None, help="Read CI log text from file")
    p_drive.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="Safety cap on drive loop steps")
    p_drive.add_argument("--timeout", type=float, default=None, help="Override executor timeout in seconds")
    p_drive.add_argument(
        "--verifier",
        default=None,
        choices=["none", "auto", "crossproof"],
        help="Optional post-verification Crossproof verifier for VERIFY phase (overrides profile policy; default: none)",
    )
    p_drive.add_argument("--crossproof-trace-dir", type=Path, default=None, help="Explicit .trace/<run_id> directory for Crossproof verify --offline")
    p_drive.add_argument("--crossproof-xray-target", action="append", default=[], help="Table path/glob for Crossproof xray (repeatable)")
    p_drive.add_argument("--crossproof-xray-invariant", action="append", default=[], help="Invariant expression for Crossproof xray (repeatable)")
    p_drive.add_argument("--crossproof-bin", default=None, help="Path or name of crossproof executable (default: profile or 'crossproof')")
    p_drive.add_argument("--crossproof-timeout", type=float, default=120.0, help="Crossproof verify/xray timeout in seconds")
    p_drive.add_argument("--base-branch", default=None, help="Override target base branch for PR/merge stages")
    p_drive.add_argument("--human-prod-approved", action="store_true")
    p_drive.add_argument("--human-hotfix-approved", action="store_true")
    p_drive.add_argument("--dry-run", action="store_true", help="Preview drive plan with zero side effects")

    p_promote = sub.add_parser("promote", help="Promote approved RFC items into task_contract.v1 JSON")
    p_promote.add_argument("rfc_id")
    p_promote.add_argument("--approve-draft", action="store_true", help="Explicitly accept a local draft for planning only")
    p_promote.add_argument("--project", required=True)
    p_promote.add_argument("--repo", required=True)
    p_promote.add_argument("--gh-issue", type=int)
    p_promote.add_argument("--linear-id")
    p_promote.add_argument("--closes-issue", action="store_true")

    p_verify = sub.add_parser("verify", help="Run the independent VERIFY reviewer loop for a run")
    p_verify.add_argument("run_id")
    p_verify.add_argument("--repo", type=Path, default=None, help="Override repository or worktree path")
    p_verify.add_argument(
        "--ci-exit-code",
        type=int,
        default=None,
        help="Observed CI command exit code for triage (required for live verify; no optimistic default)",
    )
    p_verify.add_argument("--ci-evidence", type=json.loads, help="Candidate-bound CI observation (JSON)")
    p_verify.add_argument("--ci-log-text", default="", help="CI log text for failure triage")
    p_verify.add_argument("--ci-log-file", type=Path, default=None, help="Read CI log text from file")
    p_verify.add_argument(
        "--verifier",
        default=None,
        choices=["none", "auto", "crossproof"],
        help="Optional post-verification Crossproof verifier (overrides profile policy; default: none; crossproof fails closed)",
    )
    p_verify.add_argument("--crossproof-trace-dir", type=Path, default=None, help="Explicit .trace/<run_id> directory for Crossproof verify --offline")
    p_verify.add_argument("--crossproof-xray-target", action="append", default=[], help="Table path/glob for Crossproof xray (repeatable)")
    p_verify.add_argument("--crossproof-xray-invariant", action="append", default=[], help="Invariant expression for Crossproof xray (repeatable)")
    p_verify.add_argument("--crossproof-bin", default=None, help="Path or name of crossproof executable (default: profile or 'crossproof')")
    p_verify.add_argument("--crossproof-timeout", type=float, default=120.0, help="Crossproof verify/xray timeout in seconds")
    p_verify.add_argument("--dry-run", action="store_true", help="Preview verification with no model or state side effects")

    p_open_pr = sub.add_parser("open-pr", help="Create a WAL-protected pull request for a run")
    p_open_pr.add_argument("run_id")
    open_pr_mode = p_open_pr.add_mutually_exclusive_group()
    open_pr_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview PR creation without remote writes or WAL mutations (default)",
    )
    open_pr_mode.add_argument(
        "--execute",
        action="store_true",
        help="Dispatch the real PR creation through the WAL",
    )
    p_open_pr.add_argument("--base-branch", default=None, help="Override target base branch")
    p_open_pr.add_argument("--title", default=None, help="Pull request title")
    p_open_pr.add_argument("--body", default=None, help="Pull request body")
    p_open_pr.add_argument("--human-prod-approved", action="store_true")
    p_open_pr.add_argument("--human-hotfix-approved", action="store_true")

    p_quota = sub.add_parser("quota", help="Manage pool quota cooldowns and hints")
    q_sub = p_quota.add_subparsers(dest="quota_cmd", required=True)
    q_reset = q_sub.add_parser("reset")
    q_reset.add_argument("pool")
    q_hint = q_sub.add_parser("hint")
    q_hint.add_argument("spec", help="pool=pct, e.g. primary_coder=25")

    p_agents = sub.add_parser("agents", help="Inspect pluggable native agent adapters (no dispatch)")
    ag_sub = p_agents.add_subparsers(dest="agents_cmd", required=True)
    ag_sub.add_parser("list", help="List registered agents and capabilities")
    ag_check = ag_sub.add_parser("check", help="Check availability of a registered agent")
    ag_check.add_argument("--agent", required=True, help="Registered agent name (no fixed enum)")

    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except (RuntimeError, ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": redact_text(str(exc))}), file=sys.stderr)
        return 1


def _main(argv: list[str] | None = None) -> int:
    from gateforge.core.fsm import TransitionError
    parser = build_parser()
    args = parser.parse_args(argv)
    from gateforge.local import route
    local = route(args, args.state_root or default_state_root())
    if local is not None:
        return local
    config_root = args.config_root or default_config_root()

    if args.command in ("drive", "verify", "run", "open-pr") and not args.dry_run and (
            args.command != "run" or args.execute):
        from gateforge.routing.quota import check_unscoped_launch
        check_unscoped_launch(args.state_root or default_state_root())

    if args.command == "init":
        from importlib.resources import files
        examples_dir = files("gateforge").joinpath("templates")
        fallback_models = json.loads((examples_dir / "models.example.json").read_text(encoding="utf-8"))
        models_tpl, detected_tools = detect_local_models_config(fallback_template=fallback_models)
        if args.original_route:
            models_tpl = fallback_models
        prof_tpl = json.loads((examples_dir / "open-source-lib.json").read_text(encoding="utf-8"))
        prof_tpl["allowed_providers"] = sorted(
            {str(p.get("provider")) for p in models_tpl.get("pools", {}).values() if p.get("provider")}
        )
        actions = init_project_files(
            project_id=args.project,
            config_root=config_root,
            models_template=models_tpl,
            profile_template=prof_tpl,
        )
        effective_models = load_models_config(config_root=config_root)
        explanation = explain_model_assignments(
            models_cfg=effective_models,
            detected_tools=detected_tools,
            config_root=config_root,
            state_root=args.state_root or default_state_root(),
        )
        payload = {
            "ok": True,
            "actions": actions,
            "detected_tools": detected_tools,
            "config_paths": {
                "models": str(config_root / "models.json"),
                "profile": str(config_root / "profiles" / f"{args.project}.json"),
            },
            "assigned_slots": effective_models.get("slots", {}),
            "assignment_explanation": explanation,
            "next_steps": [
                f"1. Edit {config_root / 'profiles' / (args.project + '.json')} to set your repo local_path and l1_commands.",
                f"2. Run: gateforge doctor --project {args.project}",
                f"3. Preview plan: gateforge run --project {args.project} --goal \"Your task\" --dry-run",
                f"4. Read-only audit: gateforge shadow-eval --project {args.project} --repo main --base HEAD~1 --head HEAD",
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "invocation":
        if args.operation == "resolve":
            from gateforge.ops.resolution import preview
            result = preview(args.state_root or default_state_root(), args.attempt,
                             native_snapshot=args.native_snapshot, evidence_file=args.evidence,
                             decision=args.decision, apply=args.apply,
                             approval_supplied=args.approval is not None or args.risk_approval is not None)
        else:
            from gateforge.ops.inspection import inspect_invocation
            result = inspect_invocation(args.state_root or default_state_root(), args.attempt,
                                        native_snapshot=args.native_snapshot)
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1

    if args.command == "usage":
        from gateforge.ops.usage import usage_report
        report = usage_report(args.state_root or default_state_root(), args.run_id,
                              rates=args.rates, billing=args.billing)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "doctor":
        from gateforge.ops.doctor import run_doctor, runtime_report
        if args.runtime or args.probe:
            report = runtime_report(project_id=args.project, config_root=config_root,
                                    state_root=args.state_root or default_state_root(),
                                    slot_name="slot:" + args.slot, probe=args.probe)
        else:
            report = run_doctor(project_id=args.project, config_root=config_root)
            report.update(mode="static", inference="NOT_STARTED")
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "run":
        if args.lookup_issue and not args.dry_run:
            raise ValueError("--lookup-issue requires --dry-run")
        contract = None
        if args.contract:
            from gateforge.contracts.schemas import validate_task_contract
            from gateforge.core.metering import unique_fields
            from gateforge.ops.orchestrator import validate_assignment
            if args.tier or args.risk or args.task_kind:
                raise ValueError("Task metadata cannot override a promoted contract")
            if args.contract.is_symlink() or not args.contract.is_file() or args.contract.stat().st_size > 1048576:
                raise ValueError("Invalid contract input")
            raw = json.loads(args.contract.read_bytes(), object_pairs_hook=unique_fields)
            if isinstance(raw, list) and len(raw) == 1:
                raw = raw[0]
            contract = validate_task_contract(raw)
            profile = load_project_profile(args.project, config_root=config_root)
            repos = profile["repos"]
            repo_key = args.repo or next(iter(repos), None)
            validate_assignment(contract, args.project, repos.get(repo_key, {}).get("repo_id"))
            from gateforge.ops.discuss import require_approved_assignment
            require_approved_assignment(contract, args.state_root or default_state_root())
            if args.gh_issue is not None and args.gh_issue != contract["issue_refs"].get("github_issue"):
                raise ValueError("GitHub issue differs from approved contract")
            args.goal = contract["objective"]
            args.tier, args.risk = contract["tier"], contract["risk"]
            args.task_kind = contract["task_kind"]
        args.tier = args.tier or "M"
        args.risk = args.risk or "normal"
        args.task_kind = args.task_kind or "feature"
        from gateforge.verification.pre_handoff import check_repro_options
        repro = {"command": args.repro_command} if args.repro_command is not None else None
        check_repro_options(args.task_kind, repro, args.waiver_reason)
        paths = contract.get("expected_paths", []) if contract else []
        if args.dry_run:
            plan = compute_dry_run_plan(
                minimum_track=contract["track"] if contract else None,
                lookup_issue=args.lookup_issue,
                assignment=contract,
                project_id=args.project,
                goal=args.goal,
                expected_paths=paths,
                tier=args.tier,
                risk=args.risk,
                repo_key=args.repo,
                gh_issue=args.gh_issue,
                timeout_seconds=args.timeout,
                config_root=config_root,
                state_root=args.state_root,
            )
            if contract:
                from gateforge.core.model_invocation import digest
                plan["contract_digest"] = digest(contract)
                plan["acceptance_count"] = len(contract["acceptance_criteria"])
            print(json.dumps(plan, indent=2))
            return 0
        if args.execute:
            state_root = args.state_root or default_state_root()
            summary = run_delivery_pipeline(
                assignment=contract,
                causal_repro=repro, waiver_reason=args.waiver_reason,
                expected_paths=paths,
                run_id=contract["run_id"] if contract else None,
                project_id=args.project,
                repo_key=args.repo,
                goal=args.goal,
                tier=args.tier,
                risk=args.risk,
                task_kind=args.task_kind,
                gh_issue=args.gh_issue,
                timeout_seconds=args.timeout,
                config_root=config_root,
                state_root=state_root,
            )
            print(json.dumps(summary, indent=2))
            return 0 if summary.get("ok") else 1
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "No run mode selected: pass --dry-run to preview or --execute to start a live run",
                }
            ),
            file=sys.stderr,
        )
        return 2

    if args.command == "resume":
        from gateforge.ops.orchestrator import resume_run_pipeline
        state_root = args.state_root or default_state_root()
        try:
            result = resume_run_pipeline(run_id=args.run_id, state_root=state_root)
        except KeyError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 1 if result["needs_probe"] or result["blocked_by_manual_wal"] else 0

    if args.command == "status":
        state_root = args.state_root or default_state_root()
        if args.reconcile:
            from gateforge.ops.reconcile import reconcile_runs_readonly
            report = reconcile_runs_readonly(state_root=state_root, project_id=args.project)
            print(json.dumps(report, indent=2))
            return 0
        from gateforge.ops.inspection import inventory
        _, runs, facts = inventory(state_root, project_id=args.project, details=True)
        for run in runs:
            model = facts.get(run.get("run_id"), (None,))[-1]
            if model:
                run["model_invocation"] = model
        print(json.dumps({"runs": runs}, indent=2))
        return 0

    if args.command in ("abort", "supersede", "open-pr", "drive", "verify") and args.run_id.startswith("probe_") \
            and not (args.command == "drive" and args.dry_run):
        raise TransitionError("PROBE_RUN_RESERVED")

    if args.command == "abort":
        store = _store(args.state_root)
        run = store.get_run(args.run_id)
        updated = RunStateMachine(store).abort(args.run_id, run["owner_epoch"], reason=args.reason)
        print(json.dumps(updated, indent=2))
        return 0

    if args.command == "supersede":
        store = _store(args.state_root)
        run = store.get_run(args.run_id)
        updated = RunStateMachine(store).supersede(args.run_id, run["owner_epoch"], replaced_by=args.replaced_by)
        print(json.dumps(updated, indent=2))
        return 0

    if args.command == "shadow-eval":
        from gateforge.ops.shadow_eval import evaluate_git_diff_shadow, write_shadow_report
        profile = load_project_profile(args.project, config_root=config_root)
        repos = profile.get("repos", {})
        if args.repo not in repos:
            print(
                json.dumps(
                    {"ok": False, "error": f"Unknown repo key {args.repo!r}; available: {sorted(repos.keys())}"}
                ),
                file=sys.stderr,
            )
            return 2
        repo_cfg = repos[args.repo]
        repo_path = Path(repo_cfg["local_path"])
        base_ref = args.base or repo_cfg.get("default_base_branch", "main")
        protected_paths: list[str] = list(profile.get("protected_test_paths") or [])
        verification = repo_cfg.get("verification") or {}
        for item in verification.get("protected_test_paths") or []:
            if item not in protected_paths:
                protected_paths.append(item)
        report = evaluate_git_diff_shadow(
            state_root=args.state_root or default_state_root(),
            repo_path=repo_path,
            base_ref=base_ref,
            head_ref=args.head,
            high_risk_paths=profile.get("high_risk_paths", []),
            protected_test_paths=protected_paths,
            initial_track=args.track,
        )
        if args.write_report:
            out_path = write_shadow_report(report, args.state_root or default_state_root())
            report = {**report, "report_path": str(out_path)}
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    if args.command == "discuss":
        from gateforge.adapters.crossproof import CrossproofAdapterError
        from gateforge.ops.discuss import write_rfc_artifact
        from gateforge.routing.obligations import high_risk_scope
        state_root = args.state_root or default_state_root()
        profile: dict[str, Any] | None = None
        if args.project:
            try:
                profile = load_project_profile(args.project, config_root=config_root)
            except (ConfigError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
                print(json.dumps({"ok": False, "error": redact_text(str(exc))}), file=sys.stderr)
                return 2
        try:
            cp_policy = resolve_crossproof_policy(
                profile=profile,
                stage="discuss",
                heavy=high_risk_scope(profile, args.must_change),
                tier=args.tier,
                risk=args.risk,
                cli_verifier=args.verifier,
                cli_bin=args.crossproof_bin,
            )
            artifact = build_rfc_with_verifier(
                profile=profile,
                state_root=state_root,
                external_authorization=args.external_authorization,
                topic=args.topic,
                risk=args.risk,
                verifier=cp_policy["verifier"],
                tier=args.tier,
                repo_path=args.repo_path,
                must=tuple(args.must or ()),
                forbid=tuple(args.forbid or ()),
                anchors=tuple(args.anchor or ()),
                must_change=tuple(args.must_change),
                crossproof_bin=cp_policy["bin"],
                crossproof_timeout=args.crossproof_timeout,
            )
        except (ValueError, CrossproofAdapterError) as exc:
            print(json.dumps({"ok": False, "error": redact_text(str(exc))}), file=sys.stderr)
            return 2 if isinstance(exc, ValueError) else 1
        if args.write_rfc:
            path = write_rfc_artifact(artifact=artifact, state_root=state_root)
            artifact = {**artifact, "rfc_path": str(path)}
        print(json.dumps(redact_obj(artifact), indent=2, sort_keys=True))
        return 0

    if args.command == "drive":
        state_root = args.state_root or default_state_root()
        ci_log_text = args.ci_log_text or ""
        if args.ci_log_file is not None:
            try:
                ci_log_text = Path(args.ci_log_file).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(json.dumps({"ok": False, "error": redact_text(f"Cannot read CI log file: {exc}")}), file=sys.stderr)
                return 1
        try:
            if not args.dry_run and args.until in {"merge", "staging", "done"}:
                raise ValueError("EXTERNAL_CONTROLLER_REQUIRED: CLI stops at --until pr. "
                                 "Merge and deployment require trusted callback providers.")
            pr_dispatch = (
                _build_pr_dispatch_fn(state_root=state_root, run_id=args.run_id)
                if not args.dry_run and args.until == "pr"
                else None
            )
            result = drive_run_pipeline(
                approve_rework=args.approve_rework,
                causal_repro={"command": args.repro_command} if args.repro_command is not None else None,
                waiver_reason=args.waiver_reason,
                run_id=args.run_id,
                until=args.until,
                state_root=state_root,
                config_root=config_root,
                repo_path=args.repo,
                ci_exit_code=args.ci_exit_code, ci_evidence=args.ci_evidence,
                ci_log_text=ci_log_text,
                max_steps=args.max_steps,
                dry_run=bool(args.dry_run),
                timeout_seconds=args.timeout,
                verifier=args.verifier,
                crossproof_trace_dir=args.crossproof_trace_dir,
                crossproof_xray_targets=tuple(args.crossproof_xray_target or ()),
                crossproof_xray_invariants=tuple(args.crossproof_xray_invariant or ()),
                crossproof_bin=args.crossproof_bin,
                crossproof_timeout=args.crossproof_timeout,
                base_branch=args.base_branch,
                pr_dispatch_fn=pr_dispatch,
                human_prod_approved=bool(args.human_prod_approved),
                human_hotfix_approved=bool(args.human_hotfix_approved),
            )
            if args.dry_run:
                result["cli_last_target"] = "pr"
                result["external_controller_required"] = args.until in {"merge", "staging", "done"}
        except Exception as exc:
            print(json.dumps({"ok": False, "error": redact_text(str(exc))}), file=sys.stderr)
            return 1
        print(json.dumps(redact_obj(result), indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1

    if args.command == "promote":
        from gateforge.ops.discuss import promote_rfc_to_task_contracts
        state_root = args.state_root or default_state_root()
        try:
            contracts = promote_rfc_to_task_contracts(
                rfc_id=args.rfc_id,
                approve_draft=args.approve_draft, github_issue=args.gh_issue,
                linear_id=args.linear_id, closes_issue=args.closes_issue,
                config_root=config_root,
                state_root=state_root,
                project_id=args.project,
                repo_id=args.repo,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 1
        print(json.dumps(contracts, indent=2, sort_keys=True))
        return 0

    if args.command == "verify":
        from gateforge.adapters.crossproof import resolve_latest_trace_dir
        from gateforge.routing.obligations import require_assignment_policy
        state_root = args.state_root or default_state_root()
        ci_log_text = args.ci_log_text or ""
        if args.ci_log_file is not None:
            try:
                ci_log_text = Path(args.ci_log_file).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(json.dumps({"ok": False, "error": f"Cannot read CI log file: {exc}"}), file=sys.stderr)
                return 1

        if args.dry_run:
            run, ro_store = _peek_run(state_root, args.run_id)
            profile = _load_profile_best_effort(run.get("project_id") if run else None, config_root)
            repo_path = _resolve_repo_path(run=run, profile=profile, override=args.repo)
            handoff_info: dict[str, Any] = {}
            task_contracts = []
            run_tier: str | None = None
            run_risk: str | None = None
            if run is not None:
                try:
                    handoffs = ro_store.get_contracts(args.run_id, "execution_handoff.v1")
                    if handoffs:
                        candidate = handoffs[-1].get("candidate") or {}
                        handoff_info = {
                            "round": handoffs[-1].get("round"),
                            "base_sha": candidate.get("base_sha"),
                            "head_sha": candidate.get("head_sha"),
                            "candidate_id": candidate.get("candidate_id"),
                        }
                    task_contracts = ro_store.get_contracts(args.run_id, "task_contract.v1")
                    if task_contracts:
                        run_tier = str(task_contracts[-1].get("tier") or "")
                        run_risk = str(task_contracts[-1].get("risk") or "")
                except Exception:
                    handoff_info = {}
            if not run_tier and run is not None:
                track = str(run.get("track") or "standard").strip().lower()
                run_tier = "S" if track == "fast" else ("L" if track == "heavy" else "M")
                run_risk = "high" if track == "heavy" else "normal"
            cp_policy = require_assignment_policy(
                task_contracts[-1] if task_contracts else {"tier": run_tier, "risk": run_risk},
                profile, heavy=(run or {}).get("track") == "heavy",
                cli_verifier=args.verifier,
                cli_bin=args.crossproof_bin,
            )
            preview_trace: Path | None = args.crossproof_trace_dir
            if (
                preview_trace is None
                and cp_policy["verifier"] != "none"
                and cp_policy["auto_trace_dir"]
                and repo_path is not None
            ):
                run_trace_cand = repo_path / ".trace" / args.run_id
                if run_trace_cand.is_dir():
                    preview_trace = run_trace_cand.resolve()
                else:
                    preview_trace = resolve_latest_trace_dir(repo_path)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "side_effects": "none",
                        "command": "verify",
                        "run_id": args.run_id,
                        "run_found": run is not None,
                        "repo_path": str(repo_path) if repo_path is not None else None,
                        "ci_exit_code": args.ci_exit_code,
                        "ci_log_chars": len(ci_log_text),
                        "verifier": cp_policy["verifier"],
                        "verifier_source": cp_policy["source"],
                        "crossproof_bin": cp_policy["bin"],
                        "auto_trace_dir": cp_policy["auto_trace_dir"],
                        "crossproof_trace_dir": str(preview_trace) if preview_trace is not None else None,
                        "crossproof_xray_targets": list(args.crossproof_xray_target or ()),
                        "handoff": handoff_info,
                        "would_call": "run_independent_verify",
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        try:
            store = _store(state_root)
            run = store.get_run(args.run_id)
            profile = _load_profile_best_effort(run.get("project_id"), config_root)
            repo_path = _resolve_repo_path(run=run, profile=profile, override=args.repo)
            if repo_path is None:
                raise ValueError(
                    f"Could not resolve repository path for run {args.run_id}; pass --repo or configure profile"
                )
            result = run_independent_verify(
                run_id=args.run_id,
                state_root=state_root,
                repo_path=repo_path,
                ci_exit_code=args.ci_exit_code, ci_evidence=args.ci_evidence,
                ci_log_text=ci_log_text,
                verifier=args.verifier,
                crossproof_trace_dir=args.crossproof_trace_dir,
                crossproof_xray_targets=tuple(args.crossproof_xray_target or ()),
                crossproof_xray_invariants=tuple(args.crossproof_xray_invariant or ()),
                crossproof_bin=args.crossproof_bin,
                crossproof_timeout=args.crossproof_timeout,
                config_root=config_root,
                profile=profile,
            )
        except Exception as exc:
            print(json.dumps({"ok": False, "error": redact_text(str(exc))}), file=sys.stderr)
            return 1
        print(json.dumps(redact_obj(result), indent=2, sort_keys=True))
        return 0 if result.get("passed") else 1

    if args.command == "open-pr":
        state_root = args.state_root or default_state_root()
        execute = bool(args.execute) and not bool(args.dry_run)
        if not execute:
            run, ro_store = _peek_run(state_root, args.run_id)
            profile = _load_profile_best_effort(run.get("project_id") if run else None, config_root)
            request = _preview_open_pr_request(
                run=run,
                profile=profile,
                base_branch=args.base_branch,
                ro_store=ro_store,
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "side_effects": "none",
                        "command": "open-pr",
                        "run_id": args.run_id,
                        "run_found": run is not None,
                        "request": request,
                        "would_call": "open_pr_with_wal",
                        "execute_hint": "Pass --execute to create a real pull request via the WAL",
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        try:
            store = _store(state_root)
            run = store.get_run(args.run_id)
            profile = _load_profile_best_effort(run.get("project_id"), config_root)
            if profile is None:
                raise ValueError("Cannot verify PR policy without project profile")
            claim_receipts = store.list_receipts(args.run_id, "issue_claim")
            linked_issue: int | None = None
            if claim_receipts:
                last_payload = claim_receipts[-1].get("payload") or {}
                if isinstance(last_payload, dict) and last_payload.get("issue_number"):
                    linked_issue = int(last_payload["issue_number"])
            dispatch = _build_pr_dispatch_fn(
                state_root=state_root,
                run_id=args.run_id,
                title=args.title,
                body=args.body,
                gh_issue=linked_issue,
            )
            result = open_pr_with_wal(
                run_id=args.run_id,
                state_root=state_root,
                profile=profile,
                pr_dispatch_fn=dispatch,
                base_branch=args.base_branch,
                human_prod_approved=bool(args.human_prod_approved),
                human_hotfix_approved=bool(args.human_hotfix_approved),
            )
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    if args.command == "quota":
        from gateforge.routing.quota import QuotaManager
        store = _store(args.state_root)
        qm = QuotaManager(store)
        if args.quota_cmd == "reset":
            print(json.dumps(qm.reset_pool(args.pool), indent=2))
            return 0
        if args.quota_cmd == "hint":
            pool, pct_str = args.spec.split("=", 1)
            print(json.dumps(qm.set_hint(pool.strip(), float(pct_str.strip())), indent=2))
            return 0

    if args.command == "agents":
        from gateforge.agents.registry import AgentNotFoundError, default_registry
        registry = default_registry()
        if args.agents_cmd == "list":
            items = [cap.to_dict() for cap in registry.capabilities()]
            print(json.dumps({"agents": items}, indent=2, sort_keys=True))
            return 0
        if args.agents_cmd == "check":
            try:
                adapter = registry.get(args.agent)
            except AgentNotFoundError as exc:
                print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
                return 1
            ok, reason = adapter.available()
            print(
                json.dumps(
                    {
                        "ok": ok,
                        "agent": adapter.capability.name,
                        "reason": reason,
                        "capability": adapter.capability.to_dict(),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0 if ok else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
