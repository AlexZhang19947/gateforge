"""Regression tests for Batch 3: `gateforge drive --until verify` and optional Crossproof `discuss` adapter."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.crossproof import (
    CrossproofExecutionError,
    CrossproofParseError,
    CrossproofTimeoutError,
    CrossproofUnavailableError,
    build_crossproof_decide_command,
    detect_crossproof,
    parse_crossproof_decide_output,
    run_crossproof_decide,
)
from gateforge.adapters.process_utils import ProcessResult
from gateforge.cli import main
from gateforge.contracts.schemas import make_task_contract, validate_task_contract
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.discuss import (
    build_rfc_with_verifier,
    promote_rfc_to_task_contracts,
    run_discuss,
    write_rfc_artifact,
)
from gateforge.ops.drive import drive_run_pipeline, normalize_drive_until
from gateforge.routing.policy import build_frozen_routing_snapshot


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"], check=True, capture_output=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


def _setup_workspace(tmp_path: Path, *, high_risk_paths: list[str] | None = None) -> tuple[Path, Path, Path, dict[str, Any], dict[str, Any]]:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    config_root = tmp_path / "config"
    state_root = tmp_path / "state"
    (config_root / "profiles").mkdir(parents=True, exist_ok=True)

    models_cfg = {
        "schema_version": "models.v1",
        "pools": {
            "primary_coder": {"provider": "openai", "engine": "codex_cli", "models": ["gpt-coder"], "allowed_data_tiers": ["public", "private"]},
            "primary_auditor": {"provider": "openai", "engine": "codex_cli", "models": ["gpt-auditor"], "allowed_data_tiers": ["public", "private"]},
        },
        "slots": {
            "slot:coder": {"pool": "primary_coder", "model": "gpt-coder", "effort": "high"},
            "slot:auditor": {"pool": "primary_auditor", "model": "gpt-auditor", "effort": "high"},
        },
    }
    profile = {
        "schema_version": "profile.v1",
        "project_id": "proj-drive",
        "allowed_providers": ["openai", "anthropic"],
        "high_risk_paths": list(high_risk_paths or []),
        "repos": {
            "main": {
                "repo_id": "github:demo/proj-drive",
                "local_path": str(repo_dir),
                "default_base_branch": "main",
                "verification": {"l1_commands": []},
            }
        },
        "release_topology": {
            "mode": "trunk_based",
            "production_branch": "main",
            "production_gate": "mandatory_human",
        },
    }
    (config_root / "models.json").write_text(json.dumps(models_cfg), encoding="utf-8")
    (config_root / "profiles" / "proj-drive.json").write_text(json.dumps(profile), encoding="utf-8")
    return repo_dir, config_root, state_root, models_cfg, profile


def _seed_scout_run(
    *,
    state_root: Path,
    models_cfg: dict[str, Any],
    profile: dict[str, Any],
    run_id: str = "run_drive_01",
    tier: str = "M",
    risk: str = "normal",
    track: str = "standard",
) -> dict[str, Any]:
    store = ControlPlaneStore(state_root / "state.db")
    fsm = RunStateMachine(store)
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track=track)
    contract = make_task_contract(
        run_id=run_id,
        project_id="proj-drive",
        repo_id="github:demo/proj-drive",
        tier=tier,
        risk=risk,
        track=track,
        objective="Update app value safely",
        root_cause="Need updated value",
        acceptance_criteria=[{"id": "AC-1", "desc": "VALUE updated in app.py", "verify_type": "automated"}],
        expected_paths=["app.py"],
    )
    return fsm.start_run(task_contract=contract, routing_snapshot=routing)


class _StubCoderAdapter:
    def __init__(self, *, filename: str = "app.py", content: str = "VALUE = 2\n") -> None:
        self.filename = filename
        self.content = content
        self.calls = 0

    def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = False, timeout_seconds: float = 600.0) -> EngineInvocationResult:
        self.calls += 1
        if self.filename == ".github/workflows/ci.yml":
            (Path(cwd) / "app.py").write_text("VALUE = 2\n")
        self.last_prompt = prompt
        target = Path(cwd) / self.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.content.replace("{n}", str(self.calls)), encoding="utf-8")
        return EngineInvocationResult(
            exit_code=0,
            stdout="implemented",
            stderr="",
            declared_model=model,
            actual_model=model,
            session_id=f"coder-{self.calls}",
        )


class _StubReviewerAdapter:
    def __init__(self, findings_per_call: list[list[dict[str, Any]]] | None = None) -> None:
        self.findings_per_call = list(findings_per_call or [[]])
        self.calls = 0

    def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = True) -> EngineInvocationResult:
        idx = min(self.calls, len(self.findings_per_call) - 1)
        self.calls += 1
        findings = self.findings_per_call[idx]
        return EngineInvocationResult(
            exit_code=0,
            stdout=json.dumps({"findings": findings}),
            stderr="",
            declared_model=model,
            actual_model=model,
            session_id=f"auditor-{self.calls}",
        )


class TestBatch3Drive(unittest.TestCase):
    def test_ac39_drive_rejects_unverified_implementation(self):
        from dataclasses import replace

        class Wrong(_StubCoderAdapter):
            def invoke(self, **kwargs):
                return replace(super().invoke(**kwargs), actual_model="other")

        with tempfile.TemporaryDirectory() as folder:
            _, cfg, state, models, profile = _setup_workspace(Path(folder))
            _seed_scout_run(state_root=state, models_cfg=models, profile=profile, run_id="wrong")
            result = drive_run_pipeline(run_id="wrong", until="implement", state_root=state,
                                        config_root=cfg, coder_adapter_override=Wrong())
            self.assertFalse(result["ok"])
            store = ControlPlaneStore(state / "state.db")
            self.assertFalse(store.get_contracts("wrong", "execution_handoff.v1"))
            self.assertFalse(store.list_receipts("wrong", "model_verification")[0]["payload"]["verified"])

    def test_drive_until_verify_advances_continuously_and_stops_before_merge_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_full")
            coder = _StubCoderAdapter()
            reviewer = _StubReviewerAdapter([[]])

            result = drive_run_pipeline(
                run_id="run_full",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["stop_reason"], "UNTIL_REACHED")
            self.assertEqual(result["phase"], "MERGE")
            self.assertEqual(result["status"], "READY")
            self.assertEqual(result["steps_executed"], 4)
            self.assertEqual(coder.calls, 1)
            self.assertEqual(reviewer.calls, 1)
            # Zero external WAL writes occurred.
            store = ControlPlaneStore(state_root / "state.db")
            with store._connect() as conn:
                wal_count = conn.execute("SELECT COUNT(*) FROM wal_ops WHERE run_id = ?", ("run_full",)).fetchone()[0]
            self.assertEqual(wal_count, 0)

    def test_drive_until_shortens_scope_and_rejects_closed_or_unknown_phases(self) -> None:
        self.assertEqual(normalize_drive_until("merge"), "merge")
        self.assertEqual(normalize_drive_until("pr"), "pr")
        self.assertEqual(normalize_drive_until("staging"), "staging")
        self.assertEqual(normalize_drive_until("done"), "done")
        with self.assertRaises(ValueError):
            normalize_drive_until("staging_verify")
        with self.assertRaises(ValueError):
            normalize_drive_until("closed")

        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_short")
            coder = _StubCoderAdapter()
            reviewer = _StubReviewerAdapter([[]])

            res_impl = drive_run_pipeline(
                run_id="run_short",
                until="implement",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
            )
            self.assertTrue(res_impl["ok"])
            self.assertEqual(res_impl["stop_reason"], "UNTIL_REACHED")
            self.assertEqual(res_impl["phase"], "VERIFY")
            self.assertEqual(coder.calls, 1)
            self.assertEqual(reviewer.calls, 0)

    def test_drive_halts_immediately_on_stop_statuses(self) -> None:
        for halt_status in ("WAITING_HUMAN", "BLOCKED", "UNKNOWN", "TAKEN_OVER"):
            with self.subTest(status=halt_status):
                with tempfile.TemporaryDirectory() as tmp:
                    _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
                    run = _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id=f"run_{halt_status.lower()}")
                    store = ControlPlaneStore(state_root / "state.db")
                    store.update_run_cas(run["run_id"], run["owner_epoch"], status=halt_status)

                    result = drive_run_pipeline(
                        run_id=run["run_id"],
                        until="verify",
                        state_root=state_root,
                        config_root=config_root,
                        ci_exit_code=0,
                    )
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["stop_reason"], halt_status)
                    self.assertEqual(result["steps_executed"], 0)

    def test_drive_until_verify_never_bypasses_high_risk_human_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(
                Path(tmp), high_risk_paths=[".github/"]
            )
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_hr")
            coder = _StubCoderAdapter(filename=".github/workflows/ci.yml", content="name: ci\n")
            reviewer = _StubReviewerAdapter([[]])

            result = drive_run_pipeline(
                run_id="run_hr",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["stop_reason"], "WAITING_HUMAN")
            self.assertEqual(result["phase"], "VERIFY")
            self.assertEqual(result["status"], "WAITING_HUMAN")
            self.assertEqual(reviewer.calls, 0)

    def test_drive_anti_infinite_loop_no_progress_and_max_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_noop")

            # A misbehaving implement_fn that makes zero state progress must halt on step 1.
            res_noop = drive_run_pipeline(
                run_id="run_noop",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                implement_fn=lambda **_: {"ok": False},
            )
            self.assertFalse(res_noop["ok"])
            self.assertEqual(res_noop["stop_reason"], "NO_PROGRESS_DETECTED")
            self.assertEqual(res_noop["phase"], "IMPLEMENT")

            # A run oscillating between IMPLEMENT and VERIFY must stop at max_steps.
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_cap")
            res_cap = drive_run_pipeline(
                run_id="run_cap",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                max_steps=3,
                implement_fn=lambda *, run, fsm, owner_epoch, **_: fsm.transition(
                    run["run_id"], owner_epoch, phase="VERIFY", status="RUNNING", round=int(run.get("round") or 0) + 1
                ),
                verify_fn=lambda *, run, fsm, owner_epoch, **_: fsm.transition(
                    run["run_id"], owner_epoch, phase="IMPLEMENT", status="READY"
                ),
            )
            self.assertFalse(res_cap["ok"])
            self.assertEqual(res_cap["stop_reason"], "MAX_STEPS_EXCEEDED")
            self.assertEqual(res_cap["steps_executed"], 3)

    def test_drive_detects_concurrent_epoch_takeover_via_cas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_cas")

            def _hijack_epoch(*, run: dict[str, Any], store: ControlPlaneStore, owner_epoch: int, **_: Any) -> dict[str, Any]:
                store.update_run_cas(run["run_id"], owner_epoch, increment_epoch=True, status="TAKEN_OVER")
                return {}

            result = drive_run_pipeline(
                run_id="run_cas",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=_StubCoderAdapter(),
                pre_review_fn=_hijack_epoch,
            )
            self.assertFalse(result["ok"])
            self.assertIn(result["stop_reason"], {"CONCURRENT_MODIFICATION", "EPOCH_CONFLICT"})

    def test_drive_verify_requires_explicit_ci_exit_code_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_noci")
            coder = _StubCoderAdapter()
            reviewer = _StubReviewerAdapter([[]])

            result = drive_run_pipeline(
                run_id="run_noci",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=None,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["stop_reason"], "CI_EXIT_CODE_REQUIRED")
            self.assertEqual(result["phase"], "VERIFY")
            self.assertEqual(reviewer.calls, 0)

    def test_cli_drive_dry_run_and_forbid_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_cli")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = main([
                    "--config-root", str(config_root),
                    "--state-root", str(state_root),
                    "drive", "run_cli", "--until", "verify", "--dry-run",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["planned_phases"], ["SCOUT", "ROUTE_PRE_REVIEW", "IMPLEMENT", "VERIFY"])

            # Passing --until closed must fail at CLI argparse boundary.
            err = io.StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                main(["--state-root", str(state_root), "drive", "run_cli", "--until", "closed"])
            self.assertEqual(cm.exception.code, 2)

    def test_drive_rejects_same_epoch_concurrent_driver_and_single_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_reent")
            nested_results: list[dict[str, Any]] = []

            class _ReentrantCoder(_StubCoderAdapter):
                def invoke(self, **kwargs: Any) -> EngineInvocationResult:
                    if not nested_results:
                        nested_results.append(
                            drive_run_pipeline(
                                run_id="run_reent",
                                until="implement",
                                state_root=state_root,
                                config_root=config_root,
                                coder_adapter_override=_StubCoderAdapter(content="VALUE = 999\n"),
                            )
                        )
                    return super().invoke(**kwargs)

            res = drive_run_pipeline(
                run_id="run_reent",
                until="implement",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=_ReentrantCoder(),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(nested_results), 1)
            self.assertFalse(nested_results[0]["ok"])
            self.assertEqual(nested_results[0]["stop_reason"], "CONCURRENT_DRIVER")
            store = ControlPlaneStore(state_root / "state.db")
            self.assertEqual(len(store.get_contracts("run_reent", "execution_handoff.v1")), 1)

    def test_drive_halts_when_human_takeover_occurs_during_ci_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_takeover")
            coder = _StubCoderAdapter()
            reviewer = _StubReviewerAdapter([[]])

            def _takeover_ci(_repo: Path) -> tuple[int, str]:
                store = ControlPlaneStore(state_root / "state.db")
                live = store.get_run("run_takeover")
                store.update_run_cas("run_takeover", live["owner_epoch"], increment_epoch=True, status="TAKEN_OVER")
                return 0, ""

            res = drive_run_pipeline(
                run_id="run_takeover",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_runner=_takeover_ci,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "EPOCH_CONFLICT")
            self.assertEqual(res["phase"], "VERIFY")
            self.assertEqual(res["status"], "TAKEN_OVER")
            self.assertEqual(reviewer.calls, 0)

    def test_drive_fails_closed_when_profile_missing_for_implement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _, config_root, state_root, models_cfg, profile = _setup_workspace(tmp_path, high_risk_paths=[".github/"])
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_noprof")
            res = drive_run_pipeline(
                run_id="run_noprof",
                until="verify",
                state_root=state_root,
                config_root=tmp_path / "missing-config",
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(filename=".github/workflows/ci.yml", content="name: ci\n"),
                reviewer_adapter_override=_StubReviewerAdapter([[]]),
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "BLOCKED")
            self.assertEqual(res["phase"], "IMPLEMENT")

    def test_drive_until_implement_reports_waiting_human_on_high_risk_and_same_epoch_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp), high_risk_paths=[".github/"])
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_hr_impl")
            res = drive_run_pipeline(
                run_id="run_hr_impl",
                until="implement",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=_StubCoderAdapter(filename=".github/workflows/ci.yml", content="name: ci\n"),
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "WAITING_HUMAN")

            # Same-epoch external WAITING_HUMAN during pre_review must not be overwritten.
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_same_ep")

            def _external_wait(*, run: dict[str, Any], store: ControlPlaneStore, owner_epoch: int, **_: Any) -> dict[str, Any]:
                store.update_run_cas(run["run_id"], owner_epoch, status="WAITING_HUMAN")
                return {}

            res2 = drive_run_pipeline(
                run_id="run_same_ep",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=_StubCoderAdapter(),
                pre_review_fn=_external_wait,
            )
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["stop_reason"], "WAITING_HUMAN")
            self.assertEqual(res2["phase"], "ROUTE_PRE_REVIEW")

    def test_drive_refuses_reusing_static_ci_across_different_candidates_and_blocks_external_cmds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_stale_ci")
            coder = _StubCoderAdapter(content="VALUE = 1{n}\n")

            class _GroundedBlockingThenCleanReviewer:
                def __init__(self) -> None:
                    self.calls = 0

                def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = True) -> EngineInvocationResult:
                    self.calls += 1
                    if self.calls == 1:
                        import hashlib

                        line = (Path(cwd) / "app.py").read_text(encoding="utf-8").splitlines()[0]
                        sha = hashlib.sha256(line.encode("utf-8")).hexdigest()
                        findings = [{
                            "finding_id": "F-1",
                            "severity": "blocking",
                            "summary": "Need second iteration",
                            "evidence_refs": [{"path": "app.py", "lines": "1-1", "snippet_sha256": sha}],
                        }]
                    else:
                        findings = []
                    return EngineInvocationResult(
                        exit_code=0,
                        stdout=json.dumps({"findings": findings}),
                        stderr="",
                        declared_model=model,
                        actual_model=model,
                    )

            reviewer = _GroundedBlockingThenCleanReviewer()
            res = drive_run_pipeline(
                run_id="run_stale_ci",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "REWORK_APPROVAL_REQUIRED")
            self.assertEqual(coder.calls, 1)
            store = ControlPlaneStore(state_root / "state.db")
            verdict = store.get_contracts("run_stale_ci", "verification_verdict.v1")[-1]
            for _ in range(2):
                res = drive_run_pipeline(
                    run_id="run_stale_ci", until="verify", state_root=state_root, config_root=config_root,
                    ci_exit_code=0, coder_adapter_override=coder, reviewer_adapter_override=reviewer,
                    approve_rework=verdict["verdict_id"])
                self.assertEqual(res["stop_reason"], "CI_EVIDENCE_STALE", res)
            self.assertEqual(coder.calls, 2)
            self.assertIn("Need second iteration", coder.last_prompt)
            self.assertEqual(reviewer.calls, 1)

            # Forbidden external write command in local checks must be blocked before execution.
            for bad_cmd in (
                "gh pr create --fill",
                "gh -R owner/repo pr create",
                "gh api repos/o/r/issues --method=POST",
                "gh api repos/o/r/issues -f title=hi",
                "git -C . push origin main",
            ):
                rid = f"run_forb_{abs(hash(bad_cmd)) % 10000}"
                _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id=rid)
                res_cmd = drive_run_pipeline(
                    run_id=rid,
                    until="implement",
                    state_root=state_root,
                    config_root=config_root,
                    local_check_commands=[bad_cmd],
                    coder_adapter_override=_StubCoderAdapter(),
                )
                self.assertFalse(res_cmd["ok"])
                self.assertEqual(res_cmd["stop_reason"], "BLOCKED")

    def test_drive_verdict_atomic_rollback_on_waiting_lock_and_expired_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_wlock")
            store = ControlPlaneStore(state_root / "state.db")

            class _SetWaitingLockReviewer(_StubReviewerAdapter):
                def invoke(self, **kwargs: Any) -> EngineInvocationResult:
                    live = store.get_run("run_wlock")
                    store.update_run_cas("run_wlock", live["owner_epoch"], status="WAITING_LOCK")
                    return super().invoke(**kwargs)

            res = drive_run_pipeline(
                run_id="run_wlock",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_SetWaitingLockReviewer([[]]),
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "WAITING_LOCK")
            self.assertEqual(res["phase"], "VERIFY")
            self.assertEqual(store.get_contracts("run_wlock", "verification_verdict.v1"), [])

            # Expired/stolen driver lease during reviewer must refuse verdict commit.
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_lease")

            class _StealLeaseReviewer(_StubReviewerAdapter):
                def invoke(self, **kwargs: Any) -> EngineInvocationResult:
                    with store.transaction() as conn:
                        conn.execute(
                            "UPDATE locks SET owner_run_id = 'other-driver' WHERE lock_key = ?",
                            ("drive:run_lease",),
                        )
                    return super().invoke(**kwargs)

            res_lease = drive_run_pipeline(
                run_id="run_lease",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StealLeaseReviewer([[]]),
            )
            self.assertFalse(res_lease["ok"])
            self.assertEqual(res_lease["stop_reason"], "CONCURRENT_DRIVER")
            self.assertEqual(res_lease["phase"], "VERIFY")
            self.assertEqual(store.get_contracts("run_lease", "verification_verdict.v1"), [])

    def test_drive_rejects_corrupt_high_risk_policy_and_unwaived_bugfix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            # Corrupt high_risk_paths = None must fail closed.
            bad_profile = dict(profile, high_risk_paths=None)
            (config_root / "profiles" / "proj-drive.json").write_text(json.dumps(bad_profile), encoding="utf-8")
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_corrupt_hr")
            res_hr = drive_run_pipeline(
                run_id="run_corrupt_hr",
                until="implement",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=_StubCoderAdapter(),
            )
            self.assertFalse(res_hr["ok"])
            self.assertEqual(res_hr["stop_reason"], "BLOCKED")

            # Restore valid profile and verify bugfix without causal_repro/waiver_reason is blocked.
            (config_root / "profiles" / "proj-drive.json").write_text(json.dumps(profile), encoding="utf-8")
            store = ControlPlaneStore(state_root / "state.db")
            fsm = RunStateMachine(store)
            routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track="standard")
            bug_contract = make_task_contract(
                run_id="run_bugfix_nowaiver",
                project_id="proj-drive",
                repo_id="github:demo/proj-drive",
                tier="M",
                risk="normal",
                track="standard",
                task_kind="bugfix",
                objective="Fix bug",
                root_cause="Root cause",
                acceptance_criteria=[{"id": "AC-1", "desc": "Fixed", "verify_type": "automated"}],
            )
            fsm.start_run(task_contract=bug_contract, routing_snapshot=routing)
            res_bug = drive_run_pipeline(
                run_id="run_bugfix_nowaiver",
                until="implement",
                state_root=state_root,
                config_root=config_root,
                coder_adapter_override=_StubCoderAdapter(),
            )
            self.assertFalse(res_bug["ok"])
            self.assertEqual(res_bug["stop_reason"], "BLOCKED")


def _sample_crossproof_payload(trace_dir: Path, *, ok: bool = True) -> dict[str, Any]:
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    (trace_dir / "manifest.json").write_text(
        json.dumps({
            "kind": "decide",
            "status": "VERIFIED" if ok else "NO_SAFE_CANDIDATE",
            "disposition": "ADOPT" if ok else "NO_SAFE_CANDIDATE",
            "winner_cid": "C-1" if ok else "",
            "obligation_set_sha256": "a" * 64,
        }),
        encoding="utf-8",
    )
    (trace_dir / "events.jsonl").write_text('{"seq":1,"kind":"dc_obligations_pinned"}\n{"seq":2,"kind":"decide_summary"}\n', encoding="utf-8")
    (trace_dir / "artifacts" / "decision_memo.md").write_text("# Decision Memo\n", encoding="utf-8")

    return {
        "ok": ok,
        "status": "VERIFIED" if ok else "NO_SAFE_CANDIDATE",
        "disposition": "ADOPT" if ok else "NO_SAFE_CANDIDATE",
        "completed": True,
        "run_id": "dec-20261225T060000Z-deadbeef",
        "trace_dir": str(trace_dir),
        "question": "Choose idempotent WAL reconciliation design",
        "diversity_tier": "cross_family",
        "obligation_set_sha256": "a" * 64,
        "memo_cas_sha256": "b" * 64,
        "obligations": [
            {"oid": "MUST-1", "kind": "MUST_ADDRESS", "statement": "Prevent duplicate external PR creation", "anchor_refs": ["src/gateforge/core/wal.py"], "witness_cmd": ""},
            {"oid": "FORBID-1", "kind": "MUST_NOT_SUBSTITUTE", "statement": "Never skip WAL crash reconciliation", "anchor_refs": [], "witness_cmd": ""},
        ],
        "candidates": [
            {
                "cid": "C-1",
                "title": "Idempotency-key WAL with probe reconciliation",
                "proposal": "Persist PENDING_RECONCILE before external dispatch and reconcile by idempotency key",
                "baseline_residual_targeted": "Crash between remote API call and local DB commit",
                "fragile_assumption": "Remote API supports lookup by branch/key",
                "falsification_probe": "Kill process after dispatch and verify zero duplicate PRs on resume",
                "scope_refs": ["src/gateforge/core/wal.py", "src/gateforge/ops/verify_and_pr.py"],
                "witnesses": {
                    "MUST-1": {"oid": "MUST-1", "mechanism": "Unique idempotency_key in wal_ops", "falsifier": "test_duplicate_pr_blocked"},
                    "FORBID-1": {"oid": "FORBID-1", "mechanism": "Require reconcile before resume", "uses_forbidden_shortcut": False},
                },
            },
            {
                "cid": "C-2",
                "title": "Best-effort retry without WAL",
                "proposal": "Retry HTTP POST directly on error",
                "baseline_residual_targeted": "Transient network error",
                "fragile_assumption": "Server deduplicates arbitrary POST retries",
                "falsification_probe": "Simulate timeout after server commit",
                "scope_refs": ["src/gateforge/ops/verify_and_pr.py"],
                "witnesses": {},
            },
        ],
        "decisions": [
            {
                "cid": "C-1",
                "decision": "ADOPT" if ok else "DROP",
                "effective_verdict": "ADOPT" if ok else "DROP",
                "upside_rank": 1,
                "prior_art_verdict": "DISJOINT",
                "obligation_verdicts": {"MUST-1": "SATISFIED" if ok else "VIOLATED", "FORBID-1": "SATISFIED"},
                "flaw": "" if ok else "Lacks empirical probe receipt",
                "repair_instruction": "",
                "veto_codes": [] if ok else ["UNPROBED_DISTRIBUTION"],
                "judge_seat": "claude-judge",
                "judge_family": "anthropic",
            },
            {
                "cid": "C-2",
                "decision": "DROP",
                "effective_verdict": "DROP",
                "upside_rank": 2,
                "prior_art_verdict": "UNKNOWN",
                "obligation_verdicts": {"MUST-1": "VIOLATED", "FORBID-1": "VIOLATED"},
                "flaw": "Creates duplicate PRs when timeout occurs after remote commit",
                "repair_instruction": "Introduce durable WAL before external dispatch",
                "veto_codes": ["SUBSTITUTION_FORBID_1"],
                "judge_seat": "claude-judge",
                "judge_family": "anthropic",
            },
        ],
        "winner_cid": "C-1" if ok else "",
        "dissent_cid": "",
        "reserve_queue": [],
        "repaired": False,
        "repair_rounds": 0,
    }


class TestBatch3CrossproofAdapter(unittest.TestCase):
    def setUp(self):
        from offline_adapters import allow_recorded_crossproof
        allow_recorded_crossproof(self)
        from unittest.mock import patch
        sentinel = patch("gateforge.routing.config.default_state_root",
                         side_effect=AssertionError("test must supply a private state root"))
        sentinel.start()
        self.addCleanup(sentinel.stop)

    def test_command_builder_and_unavailable_detection(self) -> None:
        cmd = build_crossproof_decide_command(
            executable="/usr/local/bin/crossproof",
            question="Pick cache eviction strategy",
            must=["Bound p99 latency"],
            forbid=["No unbounded memory"],
            anchors=["src/cache.py"],
            candidates=3,
            model_timeout_seconds=120,
        )
        self.assertEqual(cmd[:3], ["/usr/local/bin/crossproof", "decide", "Pick cache eviction strategy"])
        self.assertIn("--must", cmd)
        self.assertIn("--forbid", cmd)
        self.assertIn("--anchor", cmd)
        self.assertEqual(cmd[-1], "--json")

        avail = detect_crossproof("/nonexistent/path/to/crossproof-bin")
        self.assertFalse(avail.available)

    def test_crossproof_decide_maps_winner_counterexamples_and_obligations_to_rfc_and_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_root = tmp_path / "state"
            trace_dir = tmp_path / ".trace" / "dec-01"
            payload = _sample_crossproof_payload(trace_dir, ok=True)

            captured_cmd: list[str] = []

            def _mock_runner(cmd: list[str], *, cwd: str | None = None, timeout_seconds: float = 300.0) -> ProcessResult:
                captured_cmd.extend(cmd)
                return ProcessResult(exit_code=0, stdout=json.dumps(payload), stderr="")

            artifact = build_rfc_with_verifier(
                state_root=Path(tmp) / "state",
                external_authorization="offline-fixture",
                topic="Choose idempotent WAL reconciliation design",
                verifier="crossproof",
                must=["Prevent duplicate external PR creation"],
                forbid=["Never skip WAL crash reconciliation"],
                crossproof_runner=_mock_runner,
            )
            self.assertEqual(artifact["verifier"]["billing_scope"], "external")
            self.assertIsNone(artifact["verifier"]["cash_increment"])
            self.assertNotIn("offline-fixture", json.dumps(artifact))
            self.assertIn("decide", captured_cmd)
            self.assertIn("--json", captured_cmd)
            self.assertEqual(artifact["verifier"]["used"], "crossproof")
            self.assertTrue(artifact["verifier"]["ok"])
            self.assertEqual(artifact["verifier"]["winner_cid"], "C-1")
            self.assertTrue(artifact["verifier"]["trace_summary"]["manifest_present"])
            self.assertEqual(artifact["verifier"]["trace_summary"]["events_count"], 2)
            self.assertTrue(artifact["verifier"]["trace_summary"]["decision_memo_present"])

            # Rejected counterexample C-2 must be captured in RFC.
            self.assertEqual(len(artifact["rejected_counterexamples"]), 1)
            self.assertEqual(artifact["rejected_counterexamples"][0]["cid"], "C-2")
            self.assertIn("SUBSTITUTION_FORBID_1", artifact["rejected_counterexamples"][0]["veto_codes"])
            self.assertTrue(any("C-2" in d for d in artifact["disagreements"]))

            # Persist and promote -> task_contract.v1 carries mapped ACs, expected_paths, and decision_evidence.
            write_rfc_artifact(artifact=artifact, state_root=state_root)
            (tmp_path / "profiles").mkdir()
            (tmp_path / "profiles/proj-1.json").write_text(json.dumps({
                "schema_version": "profile.v1", "project_id": "proj-1",
                "crossproof": {"discuss_verifier": "crossproof"},
                "repos": {"main": {"repo_id": "github:demo/repo"}},
            }))
            contracts = promote_rfc_to_task_contracts(
                config_root=tmp_path,
                approve_draft=True,
                rfc_id=artifact["rfc_id"],
                state_root=state_root,
                project_id="proj-1",
                repo_id="github:demo/repo",
            )
            self.assertEqual(len(contracts), 1)
            contract = validate_task_contract(contracts[0])
            ac_ids = [ac["id"] for ac in contract["acceptance_criteria"]]
            self.assertIn("MUST-1", ac_ids)
            self.assertIn("FORBID-1", ac_ids)
            self.assertIn("src/gateforge/core/wal.py", contract["expected_paths"])
            self.assertEqual(contract["decision_evidence"]["engine"], "crossproof")
            self.assertEqual(contract["decision_evidence"]["winner_cid"], "C-1")
            self.assertEqual(contract["decision_evidence"]["rejected_counterexamples"][0]["cid"], "C-2")

    def test_crossproof_exit_code_2_no_winner_prevents_silent_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_root = tmp_path / "state"
            trace_dir = tmp_path / ".trace" / "dec-02"
            payload = _sample_crossproof_payload(trace_dir, ok=False)

            def _mock_runner(cmd: list[str], *, cwd: str | None = None, timeout_seconds: float = 300.0) -> ProcessResult:
                return ProcessResult(exit_code=2, stdout=json.dumps(payload), stderr="")

            artifact = build_rfc_with_verifier(
                state_root=Path(tmp) / "state",
                external_authorization="offline-fixture",
                topic="Choose idempotent WAL reconciliation design",
                verifier="crossproof",
                crossproof_runner=_mock_runner,
            )
            self.assertFalse(artifact["verifier"]["ok"])
            self.assertEqual(artifact["verifier"]["status"], "NO_SAFE_CANDIDATE")
            self.assertEqual(len(artifact["rejected_counterexamples"]), 2)
            write_rfc_artifact(artifact=artifact, state_root=state_root)

            # None of the rejected candidates should be promoted automatically.
            contracts = promote_rfc_to_task_contracts(
                rfc_id=artifact["rfc_id"],
                state_root=state_root,
                project_id="proj-1",
                repo_id="github:demo/repo",
            )
            self.assertEqual(contracts, [])

    def test_explicit_crossproof_fail_closed_on_unavailable_timeout_error_and_bad_json(self) -> None:
        # 1. Unavailable executable -> fail-closed.
        with self.assertRaises(CrossproofUnavailableError):
            run_crossproof_decide(
                external_authorization="offline-fixture",
                question="Test question",
                executable="/nonexistent/crossproof-cli",
            )

        # 2. Timeout -> fail-closed.
        with self.assertRaises(CrossproofTimeoutError):
            run_crossproof_decide(
                external_authorization="offline-fixture",
                question="Test question",
                runner=lambda cmd, **_: ProcessResult(exit_code=-9, stdout="", stderr="", timed_out=True),
            )

        # 3. Abnormal exit code -> fail-closed.
        with self.assertRaises(CrossproofExecutionError):
            run_crossproof_decide(
                external_authorization="offline-fixture",
                question="Test question",
                runner=lambda cmd, **_: ProcessResult(exit_code=1, stdout="", stderr="boom"),
            )

        # 4. Malformed / incomplete JSON -> fail-closed.
        for bad_stdout in ("", "not json", "[]", '{"ok": true}', '{"ok": true, "status": "VERIFIED", "candidates": [], "decisions": []}'):
            with self.subTest(bad_stdout=bad_stdout):
                with self.assertRaises(CrossproofParseError):
                    parse_crossproof_decide_output(bad_stdout, exit_code=0)

    def test_auto_verifier_degrades_gracefully_when_missing_or_tier_s(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            # Missing binary under --verifier auto -> GateForge stays 100% standalone.
            artifact_auto = build_rfc_with_verifier(
                state_root=Path(tmp) / "state",
                external_authorization="offline-fixture",
                topic="Refactor helper module",
                verifier="auto",
                tier="M",
                crossproof_bin="/nonexistent/crossproof-cli",
            )
            self.assertEqual(artifact_auto["verifier"]["mode"], "auto")
            self.assertEqual(artifact_auto["verifier"]["used"], "none")
            self.assertEqual(len(artifact_auto["proposed_items"]), 1)

            # Tier S under --verifier auto -> skipped without invoking runner.
            called = []
            artifact_s = run_discuss(
                external_authorization="offline-fixture",
                topic="Fix typo in log message",
                state_root=state_root,
                participants=[],
                verifier="auto",
                tier="S",
                crossproof_runner=lambda *a, **kw: called.append(1),
            )
            self.assertEqual(called, [])
            self.assertEqual(artifact_s["verifier"]["reason"], "skipped_for_tier_s")

    def test_cli_discuss_explicit_crossproof_unavailable_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with redirect_stderr(err):
                rc = main([
                    "--state-root", tmp,
                    "discuss",
                    "--topic", "Design state machine",
                    "--verifier", "crossproof",
                    "--crossproof-bin", "/nonexistent/crossproof-cli",
                ])
            self.assertEqual(rc, 1)
            payload = json.loads(err.getvalue())
            self.assertFalse(payload["ok"])
            self.assertIn("Crossproof CLI is unavailable", payload["error"])

    def test_crossproof_rejects_contradictory_exit_code_and_non_adopt_winner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace_dir = Path(tmp) / ".trace" / "dec-bad"
            base = _sample_crossproof_payload(trace_dir, ok=True)

            # 1. rc=2 with ok=True -> CrossproofParseError
            with self.assertRaises(CrossproofParseError):
                parse_crossproof_decide_output(json.dumps(base), exit_code=2)

            # 2. rc=0 with ok=False -> CrossproofParseError
            bad_rc0 = dict(base, ok=False, winner_cid="", status="NO_SAFE_CANDIDATE", disposition="NO_SAFE_CANDIDATE")
            with self.assertRaises(CrossproofParseError):
                parse_crossproof_decide_output(json.dumps(bad_rc0), exit_code=0)

            # 3. winner_cid points to DROP candidate C-2 -> CrossproofParseError
            bad_winner = dict(base, winner_cid="C-2")
            with self.assertRaises(CrossproofParseError):
                parse_crossproof_decide_output(json.dumps(bad_winner), exit_code=0)

            # 4. ok=True with empty decisions -> CrossproofParseError
            bad_empty_dec = dict(base, decisions=[])
            with self.assertRaises(CrossproofParseError):
                parse_crossproof_decide_output(json.dumps(bad_empty_dec), exit_code=0)

    def test_crossproof_redacts_secrets_preserves_tier_and_obligations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            trace_dir = tmp_path / ".trace" / "dec-sec"
            payload = _sample_crossproof_payload(trace_dir, ok=False)
            secret = "API_" + "KEY=" + "leakCanary123456"
            seen_cmds: list[list[str]] = []

            def _mock_runner(cmd: list[str], *, cwd: str | None = None, timeout_seconds: float = 300.0) -> ProcessResult:
                seen_cmds.append(list(cmd))
                return ProcessResult(exit_code=2, stdout=json.dumps(payload), stderr="")

            artifact = build_rfc_with_verifier(
                state_root=Path(tmp) / "state",
                external_authorization="offline-fixture",
                topic=f"Rotate credentials {secret}",
                verifier="crossproof",
                tier="L",
                crossproof_runner=_mock_runner,
            )
            self.assertNotIn("leakCanary123456", " ".join(seen_cmds[0]))
            self.assertEqual(len(artifact["obligations"]), 2)
            self.assertEqual(artifact["verifier"]["exit_code"], 2)

            # Auto verifier fallback preserves caller tier L -> heavy.
            artifact_l = build_rfc_with_verifier(
                state_root=Path(tmp) / "state",
                external_authorization="offline-fixture",
                topic="Large migration",
                verifier="auto",
                tier="L",
                crossproof_bin="/nonexistent/crossproof-cli",
            )
            self.assertEqual(artifact_l["proposed_items"][0]["tier"], "L")
            self.assertEqual(artifact_l["proposed_items"][0]["track"], "heavy")

            # Error output redacts secrets from stderr.
            with self.assertRaises(CrossproofExecutionError) as cm:
                run_crossproof_decide(
                    external_authorization="offline-fixture",
                    question="Test",
                    runner=lambda cmd, **_: ProcessResult(exit_code=1, stdout="", stderr=f"failed with {secret}"),
                )
            self.assertNotIn("leakCanary123456", str(cm.exception))

            # Missing explicit disposition on ok=True -> CrossproofParseError.
            no_disp = _sample_crossproof_payload(trace_dir, ok=True)
            no_disp.pop("disposition")
            no_disp["status"] = "ADOPT"
            with self.assertRaises(CrossproofParseError):
                parse_crossproof_decide_output(json.dumps(no_disp), exit_code=0)

            # Tampering an item to status='approved' with decision_evidence={} on a no-winner RFC cannot bypass promote.
            state_root = tmp_path / "state_tamper"
            tampered = dict(artifact)
            tampered["proposed_items"] = [{"item_id": "x", "title": "Bypass", "status": "approved", "decision_evidence": {}}]
            write_rfc_artifact(artifact=tampered, state_root=state_root)
            with self.assertRaises(ValueError):
                promote_rfc_to_task_contracts(
                    rfc_id=tampered["rfc_id"],
                    state_root=state_root,
                    project_id="proj-1",
                    repo_id="github:demo/repo",
                )

            # On a winner RFC, tampering a non-winner item to status='approved' + decision_evidence={} must also fail.
            win_payload = _sample_crossproof_payload(trace_dir, ok=True)
            win_artifact = build_rfc_with_verifier(
                state_root=Path(tmp) / "state",
                external_authorization="offline-fixture",
                topic="Winner RFC",
                verifier="crossproof",
                crossproof_runner=lambda *a, **kw: ProcessResult(exit_code=0, stdout=json.dumps(win_payload), stderr=""),
            )
            win_artifact["proposed_items"].append({"item_id": "c-2", "title": "Reserve bypass", "status": "approved", "decision_evidence": {}})
            write_rfc_artifact(artifact=win_artifact, state_root=state_root)
            with self.assertRaises(ValueError):
                promote_rfc_to_task_contracts(
                    rfc_id=win_artifact["rfc_id"],
                    state_root=state_root,
                    project_id="proj-1",
                    repo_id="github:demo/repo",
                )

            # Dict key secret is redacted by redact_obj.
            tok = "gh" + "p_" + "z" * 32
            from gateforge.core.redactor import redact_obj

            redacted_dict = redact_obj({tok: "value"})
            self.assertNotIn(tok, json.dumps(redacted_dict))


if __name__ == "__main__":
    unittest.main()
