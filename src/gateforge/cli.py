"""Headless CLI entrypoint (`forge ...`) using Python stdlib argparse only."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from gateforge import __version__
from gateforge.core.fsm import RunStateMachine, determine_initial_track
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.discuss import (
    make_rfc_skeleton,
    promote_rfc_to_task_contracts,
    write_rfc_artifact,
)
from gateforge.ops.doctor import run_doctor
from gateforge.ops.orchestrator import resume_run_pipeline, run_delivery_pipeline
from gateforge.ops.shadow_eval import evaluate_git_diff_shadow, write_shadow_report
from gateforge.routing.config import (
    default_config_root,
    default_state_root,
    init_project_files,
    load_models_config,
    load_project_profile,
)
from gateforge.routing.policy import build_frozen_routing_snapshot
from gateforge.routing.quota import QuotaManager


def compute_dry_run_plan(
    *,
    project_id: str,
    goal: str,
    tier: str = "M",
    risk: str = "normal",
    repo_key: str | None = None,
    expected_paths: list[str] | None = None,
    config_root: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Pure plan computation: performs zero file writes, zero external calls, zero model invocations."""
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
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track=track)
    staging_applicable = len(profile.get("environments", [])) > 0
    return {
        "dry_run": True,
        "side_effects": "none",
        "project_id": project_id,
        "repo_id": repo_cfg["repo_id"],
        "base_branch": repo_cfg.get("default_base_branch", "main"),
        "goal": goal,
        "track": track,
        "staging_verify_phase": "APPLICABLE" if staging_applicable else "NOT_APPLICABLE",
        "approval_policy": profile.get("approval_policy", {}),
        "release_topology": profile.get("release_topology", {}),
        "routing_snapshot": routing,
    }


def _store(state_root: Path | None) -> ControlPlaneStore:
    root = state_root or default_state_root()
    return ControlPlaneStore(root / "state.db")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gateforge", description="gateforge multi-model delivery orchestrator")
    parser.add_argument("--version", action="version", version=f"gateforge {__version__}")
    parser.add_argument("--config-root", type=Path, default=None, help="Override ~/.config/gateforge")
    parser.add_argument("--state-root", type=Path, default=None, help="Override ~/.local/state/gateforge")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Incrementally initialize project config without overwriting models.json")
    p_init.add_argument("--project", required=True)

    p_doc = sub.add_parser("doctor", help="Run environment and configuration self-check")
    p_doc.add_argument("--project", default=None)

    p_run = sub.add_parser("run", help="Plan or start a delivery run")
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--goal", required=True)
    p_run.add_argument("--tier", default="M", choices=["S", "M", "L"])
    p_run.add_argument("--risk", default="normal", choices=["normal", "high"])
    p_run.add_argument("--repo", default=None)
    p_run.add_argument(
        "--task-kind",
        default="feature",
        choices=["feature", "bugfix", "refactor", "chore", "hotfix"],
    )
    run_mode = p_run.add_mutually_exclusive_group()
    run_mode.add_argument("--dry-run", action="store_true", help="Preview plan with zero side effects")
    run_mode.add_argument("--execute", action="store_true", help="Start a real delivery pipeline run")

    p_resume = sub.add_parser("resume", help="Reload a run and reconcile pending external WAL operations")
    p_resume.add_argument("run_id")

    p_status = sub.add_parser("status", help="Show runs in control-plane SQLite store")
    p_status.add_argument("--project", default=None)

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
    p_discuss.add_argument("--topic", required=True)
    p_discuss.add_argument("--write-rfc", action="store_true", help="Persist RFC artifact under <state_root>/rfcs")

    p_promote = sub.add_parser("promote", help="Promote approved RFC items into task_contract.v1 JSON")
    p_promote.add_argument("rfc_id")
    p_promote.add_argument("--project", required=True)
    p_promote.add_argument("--repo", required=True)

    p_quota = sub.add_parser("quota", help="Manage pool quota cooldowns and hints")
    q_sub = p_quota.add_subparsers(dest="quota_cmd", required=True)
    q_reset = q_sub.add_parser("reset")
    q_reset.add_argument("pool")
    q_hint = q_sub.add_parser("hint")
    q_hint.add_argument("spec", help="pool=pct, e.g. primary_coder=25")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_root = args.config_root or default_config_root()

    if args.command == "init":
        examples_dir = Path(__file__).resolve().parents[2] / "profiles.example"
        models_tpl = json.loads((examples_dir / "models.example.json").read_text(encoding="utf-8"))
        prof_tpl = json.loads((examples_dir / "open-source-lib.json").read_text(encoding="utf-8"))
        actions = init_project_files(
            project_id=args.project,
            config_root=config_root,
            models_template=models_tpl,
            profile_template=prof_tpl,
        )
        print(json.dumps({"ok": True, "actions": actions}, indent=2))
        return 0

    if args.command == "doctor":
        report = run_doctor(project_id=args.project, config_root=config_root)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "run":
        if args.dry_run:
            plan = compute_dry_run_plan(
                project_id=args.project,
                goal=args.goal,
                tier=args.tier,
                risk=args.risk,
                repo_key=args.repo,
                config_root=config_root,
            )
            print(json.dumps(plan, indent=2))
            return 0
        if args.execute:
            state_root = args.state_root or default_state_root()
            summary = run_delivery_pipeline(
                project_id=args.project,
                repo_key=args.repo,
                goal=args.goal,
                tier=args.tier,
                risk=args.risk,
                task_kind=args.task_kind,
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
        state_root = args.state_root or default_state_root()
        try:
            result = resume_run_pipeline(run_id=args.run_id, state_root=state_root)
        except KeyError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "status":
        store = _store(args.state_root)
        print(json.dumps({"runs": store.list_runs(project_id=args.project)}, indent=2))
        return 0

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
        state_root = args.state_root or default_state_root()
        try:
            artifact = make_rfc_skeleton(topic=args.topic)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 2
        if args.write_rfc:
            path = write_rfc_artifact(artifact=artifact, state_root=state_root)
            artifact = {**artifact, "rfc_path": str(path)}
        print(json.dumps(artifact, indent=2, sort_keys=True))
        return 0

    if args.command == "promote":
        state_root = args.state_root or default_state_root()
        try:
            contracts = promote_rfc_to_task_contracts(
                rfc_id=args.rfc_id,
                state_root=state_root,
                project_id=args.project,
                repo_id=args.repo,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 1
        print(json.dumps(contracts, indent=2, sort_keys=True))
        return 0

    if args.command == "quota":
        store = _store(args.state_root)
        qm = QuotaManager(store)
        if args.quota_cmd == "reset":
            print(json.dumps(qm.reset_pool(args.pool), indent=2))
            return 0
        if args.quota_cmd == "hint":
            pool, pct_str = args.spec.split("=", 1)
            print(json.dumps(qm.set_hint(pool.strip(), float(pct_str.strip())), indent=2))
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
