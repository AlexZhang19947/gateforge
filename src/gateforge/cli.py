"""Headless CLI entrypoint (`gateforge ...`) using Python stdlib argparse only."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from gateforge import __version__
from gateforge.core.fsm import RunStateMachine, TransitionError, determine_initial_track
from gateforge.core.redactor import redact_text
from gateforge.core.store import ControlPlaneStore
from gateforge.routing.config import (
    ConfigError,
    default_config_root,
    default_state_root,
    detect_local_models_config,
    explain_model_assignments,
    init_project_files,
    load_models_config,
    load_project_profile,
)

DEFAULT_TRACK_TIMEOUT_SECONDS: dict[str, float] = {
    "fast": 600.0,
    "standard": 1200.0,
    "heavy": 1800.0,
}


def resolve_executor_timeout_seconds(track: str, timeout_override: float | None = None) -> float:
    """Resolve executor timeout in seconds by track, with optional explicit override."""
    if timeout_override is not None:
        if type(timeout_override) not in (float, int) or not math.isfinite(timeout_override) or timeout_override <= 0:
            raise ValueError("timeout_seconds must be positive")
        return float(timeout_override)
    return float(DEFAULT_TRACK_TIMEOUT_SECONDS.get(str(track).strip().lower(), 1200.0))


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
    assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Plan locally unless an explicit, separately guarded remote read was requested."""
    from gateforge.routing.obligations import require_assignment_policy
    from gateforge.routing.policy import build_frozen_routing_snapshot
    from gateforge.routing.readiness import route_readiness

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gateforge",
        description="GateForge 3.0 passive local coordination and pluggable native agent CLI",
    )
    parser.add_argument("--version", action="version", version=f"gateforge {__version__}")
    parser.add_argument("--config-root", type=Path, default=None, help="Override ~/.config/gateforge")
    parser.add_argument("--state-root", type=Path, default=None, help="Override ~/.local/state/gateforge")
    sub = parser.add_subparsers(dest="command", required=True)

    from gateforge.local import add_commands

    add_commands(sub)

    p_init = sub.add_parser("init", help="Initialize external project config without overwriting models.json")
    p_init.add_argument("--project", required=True)
    p_init.add_argument(
        "--original-route",
        action="store_true",
        help="Use the bundled Orca/Go/Codex template for NEW configurations only",
    )

    invocation = sub.add_parser("invocation", help="Read legacy invocation evidence offline")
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
    usage.add_argument(
        "--billing",
        type=Path,
        help="Private billing.v1 (0600, up to 1 MiB). Probe amounts remain unverified.",
    )

    p_doc = sub.add_parser("doctor", help="Run static environment and configuration self-check")
    p_doc.add_argument("--project", default=None)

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
    parser = build_parser()
    args = parser.parse_args(argv)
    from gateforge.local import route

    local = route(args, args.state_root or default_state_root())
    if local is not None:
        return local
    config_root = args.config_root or default_config_root()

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
                f"3. List pluggable agents: gateforge agents list",
                f"4. Read-only audit: gateforge shadow-eval --project {args.project} --repo main --base HEAD~1 --head HEAD",
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "invocation":
        if args.operation == "resolve":
            from gateforge.ops.resolution import preview

            result = preview(
                args.state_root or default_state_root(),
                args.attempt,
                native_snapshot=args.native_snapshot,
                evidence_file=args.evidence,
                decision=args.decision,
                apply=args.apply,
                approval_supplied=args.approval is not None or args.risk_approval is not None,
            )
        else:
            from gateforge.ops.inspection import inspect_invocation

            result = inspect_invocation(
                args.state_root or default_state_root(),
                args.attempt,
                native_snapshot=args.native_snapshot,
            )
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1

    if args.command == "usage":
        from gateforge.ops.usage import usage_report

        report = usage_report(
            args.state_root or default_state_root(),
            args.run_id,
            rates=args.rates,
            billing=args.billing,
        )
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "doctor":
        from gateforge.ops.doctor import run_doctor

        report = run_doctor(project_id=args.project, config_root=config_root)
        report.update(mode="static", inference="NOT_STARTED")
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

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

    if args.command in ("abort", "supersede") and args.run_id.startswith("probe_"):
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
            raise ValueError(f"Unknown repo key {args.repo!r}; available: {sorted(repos.keys())}")
        repo_cfg = repos[args.repo]
        local_path = Path(repo_cfg["local_path"])
        base_ref = args.base or repo_cfg.get("default_base_branch") or "main"
        report = evaluate_git_diff_shadow(
            repo_path=local_path,
            state_root=args.state_root or default_state_root(),
            base_ref=base_ref,
            head_ref=args.head,
            initial_track=args.track,
            high_risk_paths=profile.get("high_risk_paths", []),
            protected_test_paths=(profile.get("verification") or {}).get("protected_test_paths", []),
            expected_paths=[],
        )
        if args.write_report:
            out_path = write_shadow_report(report, args.state_root or default_state_root())
            report = {**report, "report_path": str(out_path)}
        print(json.dumps(report, indent=2, sort_keys=True))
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
            payload: dict[str, Any] = {
                "ok": ok,
                "agent": adapter.capability.name,
                "reason": reason,
                "capability": adapter.capability.to_dict(),
            }
            advisories_fn = getattr(adapter, "advisories", None)
            if callable(advisories_fn):
                advisories = advisories_fn()
                if advisories:
                    payload["advisories"] = advisories
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0 if ok else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
