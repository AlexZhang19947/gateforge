"""Offline end-to-end tests for the v1.8.2 orchestrator and CLI integration."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.codex_cli import CodexCliAdapter
from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.adapters.orca_host import OrcaHostAdapter
from gateforge.cli import main as cli_main
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL, ReconcileOutcome
from gateforge.ops.orchestrator import (
    resume_run_pipeline,
    run_delivery_pipeline,
    select_adapter_for_slot,
)
from gateforge.routing.config import (
    init_project_files,
    load_models_config,
    load_project_profile,
)
from gateforge.routing.policy import build_frozen_routing_snapshot


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


class MockCoderAdapter:
    engine_name = "mock_cli"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def invoke(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str,
        effort: str,
        read_only: bool = False,
        timeout_seconds: float = 600.0,
    ) -> EngineInvocationResult:
        del read_only, timeout_seconds
        self.calls.append({"prompt": prompt, "cwd": cwd, "model": model, "effort": effort})
        root = Path(cwd)
        service = root / "app" / "service.py"
        service.write_text("def service():\n    return 'v2'\n", encoding="utf-8")
        migration = root / "alembic" / "versions" / "002.py"
        migration.parent.mkdir(parents=True, exist_ok=True)
        migration.write_text('revision = "002"\n', encoding="utf-8")
        return EngineInvocationResult(
            exit_code=0,
            stdout="implementation complete",
            stderr="",
            declared_model=model,
            actual_model=model,
            session_id="mock-session-1",
            cleanup_receipt={"reaped": True, "process_group_terminated": True},
            evidence_source="native_assistant_message",
            native_steps=({"message_id": "msg_1", "provider": "opencode-go",
                           "model": "deepseek-v4.1-flash", "variant": "high", "finish": "stop"},),
            usage={"input_tokens": 10, "output_tokens": 5},
        )


class TestOrchestratorE2E(unittest.TestCase):
    def setUp(self) -> None:
        from offline_adapters import allow_recorded_opencode
        allow_recorded_opencode(self)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo_path = self.tmp / "repo"
        self.repo_path.mkdir()
        _git(self.repo_path, "init")
        _git(self.repo_path, "checkout", "-b", "develop")
        _git(self.repo_path, "config", "user.name", "Test User")
        _git(self.repo_path, "config", "user.email", "test@example.invalid")
        (self.repo_path / "app").mkdir()
        (self.repo_path / "app" / "service.py").write_text(
            "def service():\n    return 'v1'\n", encoding="utf-8"
        )
        (self.repo_path / "tests").mkdir()
        (self.repo_path / "tests" / "test_service.py").write_text(
            "import unittest\n\n\nclass TestService(unittest.TestCase):\n"
            "    def test_ok(self) -> None:\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        _git(self.repo_path, "add", "-A")
        _git(self.repo_path, "commit", "-m", "initial commit")
        self.base_sha = _git(self.repo_path, "rev-parse", "HEAD")

        self.cfg_root = self.tmp / "config"
        self.state_root = self.tmp / "state"
        self.models_cfg = {
            "schema_version": "models.v1",
            "pools": {
                "primary_coder": {
                    "engine": "cli",
                    "provider": "openai",
                    "family": "openai",
                    "allowed_data_tiers": ["public", "private"],
                },
                "secondary_coder": {
                    "engine": "cli",
                    "provider": "opencode",
                    "family": "deepseek",
                    "allowed_data_tiers": ["public", "private"],
                },
                "host_coordinator": {
                    "engine": "host",
                    "provider": "host_runtime",
                    "family": "google",
                    "allowed_data_tiers": ["public", "private"],
                },
            },
            "slots": {
                "slot:coordinator": {"pool": "host_coordinator", "model": "gemini-4-neon", "effort": "medium"},
                "slot:coder": {"pool": "secondary_coder", "model": "opencode-go/deepseek-v4.1-flash", "effort": "high"},
                "slot:auditor": {"pool": "primary_coder", "model": "gpt-6.3-astra", "effort": "high"},
            },
        }
        self.profile = {
            "schema_version": "profile.v1",
            "project_id": "demo-app",
            "data_tier": "private",
            "allowed_providers": ["openai", "opencode", "host_runtime"],
            "repos": {
                "backend": {
                    "repo_id": "github:example/backend",
                    "local_path": str(self.repo_path),
                    "default_base_branch": "develop",
                }
            },
            "release_topology": {
                "mode": "two_stage_promotion",
                "integration_branch": "develop",
                "production_branch": "main",
                "production_gate": "mandatory_human",
            },
            "environments": [],
            "high_risk_paths": ["alembic/", ".github/"],
            "approval_policy": {"default": "human_peer_review", "high_risk": "human_peer_review"},
            "verification": {
                "l1_commands": [
                    'python3 -c "import pathlib; assert \'v2\' in pathlib.Path(\'app/service.py\').read_text()"'
                ],
                "protected_test_paths": ["tests/"],
            },
        }
        init_project_files(
            project_id="demo-app",
            config_root=self.cfg_root,
            models_template=self.models_cfg,
            profile_template=self.profile,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_delivery_pipeline_creates_isolated_worktree_and_upgrades_track(self) -> None:
        adapter = MockCoderAdapter()
        summary = run_delivery_pipeline(
            project_id="demo-app",
            repo_key="backend",
            goal="Update service to v2",
            tier="S",
            risk="normal",
            task_kind="feature",
            config_root=self.cfg_root,
            state_root=self.state_root,
            run_id="run_e2e_ok",
            expected_paths=["app/service.py"],
            adapter_override=adapter,
        )

        self.assertEqual(summary["run_id"], "run_e2e_ok")
        self.assertEqual(summary["phase"], "VERIFY")
        self.assertEqual(summary["status"], "WAITING_HUMAN")
        self.assertEqual(summary["track"], "heavy")
        self.assertTrue(summary["candidate_id"].startswith("cand_"))
        self.assertTrue(summary["model_verified"])
        self.assertTrue(summary["handoff_accepted"])
        self.assertEqual(summary["worktree_path"], str(self.state_root / "worktrees" / "run_e2e_ok"))
        self.assertEqual(summary["branch_name"], "gateforge/run_e2e_ok")
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(Path(adapter.calls[0]["cwd"]), self.state_root / "worktrees" / "run_e2e_ok")

        # Main working tree and develop branch remain untouched.
        self.assertEqual(_git(self.repo_path, "status", "--porcelain"), "")
        self.assertEqual(_git(self.repo_path, "rev-parse", "develop"), self.base_sha)
        self.assertEqual(_git(self.repo_path, "rev-parse", "--abbrev-ref", "HEAD"), "develop")

        # Isolated worktree exists on its own branch with a real commit and both files.
        worktree = self.state_root / "worktrees" / "run_e2e_ok"
        self.assertTrue(worktree.is_dir())
        self.assertEqual(_git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "gateforge/run_e2e_ok")
        head_sha = _git(worktree, "rev-parse", "HEAD")
        self.assertNotEqual(head_sha, self.base_sha)
        self.assertEqual(_git(worktree, "rev-parse", "HEAD^{tree}"), summary["merge_tree_sha"])
        self.assertIn("v2", (worktree / "app" / "service.py").read_text(encoding="utf-8"))
        self.assertTrue((worktree / "alembic" / "versions" / "002.py").is_file())
        self.assertIn("app/service.py", summary["changed_files"])
        self.assertIn("alembic/versions/002.py", summary["changed_files"])

        # Control-plane SQLite holds the task contract, handoff, and model verification receipt.
        store = ControlPlaneStore(self.state_root / "state.db")
        contracts = store.get_contracts("run_e2e_ok")
        versions = [c["schema_version"] for c in contracts]
        self.assertIn("task_contract.v1", versions)
        self.assertIn("execution_handoff.v1", versions)
        task_contract = store.get_contracts("run_e2e_ok", "task_contract.v1")[0]
        self.assertEqual(task_contract["track"], "fast")
        handoff = store.get_contracts("run_e2e_ok", "execution_handoff.v1")[0]
        self.assertEqual(handoff["candidate"]["candidate_id"], summary["candidate_id"])
        self.assertEqual(handoff["candidate"]["head_sha"], head_sha)

        run = store.get_run("run_e2e_ok")
        self.assertEqual(run["phase"], "VERIFY")
        self.assertEqual(run["status"], "WAITING_HUMAN")
        self.assertEqual(run["track"], "heavy")
        self.assertEqual(run["active_candidate_id"], summary["candidate_id"])

        receipts = store.list_receipts("run_e2e_ok", "model_verification")
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["payload"]["verified"])
        self.assertEqual(receipts[0]["payload"]["actual_model"], adapter.calls[0]["model"])

        events = store.list_events("run_e2e_ok")
        handoff_event = [e for e in events if e["event_type"] == "HANDOFF_ACCEPTED"][0]
        self.assertTrue(handoff_event["payload"]["track_upgraded"])
        self.assertEqual(handoff_event["payload"]["high_risk_hits"], ["alembic/versions/002.py"])

    def test_local_check_failure_increments_retry_without_verify(self) -> None:
        adapter = MockCoderAdapter()
        summary = run_delivery_pipeline(
            project_id="demo-app",
            repo_key="backend",
            goal="Update service but fail local check",
            tier="S",
            risk="normal",
            task_kind="feature",
            config_root=self.cfg_root,
            state_root=self.state_root,
            run_id="run_e2e_fail",
            adapter_override=adapter,
            local_check_commands=['python3 -c "import sys; sys.exit(1)"'],
        )

        self.assertEqual(summary["phase"], "IMPLEMENT")
        self.assertEqual(summary["status"], "BLOCKED")
        self.assertFalse(summary["handoff_accepted"])
        self.assertEqual(summary["pre_handoff_retries"], 1)
        self.assertTrue(summary["model_verified"])
        self.assertNotEqual(summary["phase"], "VERIFY")

        store = ControlPlaneStore(self.state_root / "state.db")
        run = store.get_run("run_e2e_fail")
        self.assertEqual(run["phase"], "IMPLEMENT")
        self.assertEqual(run["status"], "BLOCKED")
        self.assertEqual(run["pre_handoff_retries"], 1)
        self.assertEqual(run["track"], "fast")
        self.assertIsNone(run["active_candidate_id"])
        self.assertEqual(store.get_contracts("run_e2e_fail", "execution_handoff.v1"), [])
        events = store.list_events("run_e2e_fail")
        self.assertIn("PRE_HANDOFF_BLOCKED", [e["event_type"] for e in events])

        # Main repo still clean despite the isolated worktree commit.
        self.assertEqual(_git(self.repo_path, "status", "--porcelain"), "")
        self.assertEqual(_git(self.repo_path, "rev-parse", "develop"), self.base_sha)

    def test_resume_run_pipeline_reconciles_unknown_wal_via_probe(self) -> None:
        store = ControlPlaneStore(self.state_root / "state.db")
        models_cfg = load_models_config(self.cfg_root)
        profile = load_project_profile("demo-app", config_root=self.cfg_root)
        task_contract = make_task_contract(
            run_id="run_resume",
            project_id="demo-app",
            repo_id="github:example/backend",
            tier="S",
            risk="normal",
            track="fast",
            task_kind="feature",
            objective="Resume reconciliation test",
            root_cause="Resume reconciliation test",
            acceptance_criteria=[{"id": "AC-1", "desc": "Reconcile WAL", "verify_type": "automated"}],
        )
        snapshot = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track="fast")
        fsm = RunStateMachine(store)
        run = fsm.start_run(
            task_contract=task_contract,
            routing_snapshot=snapshot,
            branch_name="gateforge/run_resume",
        )
        wal = ExternalWAL(store)

        def _crash_after_dispatch(_: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("timeout after remote dispatch")

        with self.assertRaises(RuntimeError):
            wal.execute_with_wal(
                run_id="run_resume",
                owner_epoch=run["owner_epoch"],
                op_type="pr_create",
                idempotency_key="pr_create:run_resume",
                request={"repo_id": run["repo_id"], "head_branch": "gateforge/run_resume",
                         "base_branch": "develop", "head_sha": "a"*40, "base_sha": "b"*40,
                         "merge_tree_sha": "c"*40, "candidate_id": "fixture"},
                dispatch_fn=_crash_after_dispatch,
            )
        ops = wal.list_ops("run_resume")
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["state"], "UNKNOWN")

        # Without a probe, resume reports pending WAL and does not mutate it.
        pre = resume_run_pipeline(run_id="run_resume", state_root=self.state_root)
        self.assertTrue(pre["needs_probe"])
        self.assertEqual(pre["reconciled"], [])
        self.assertEqual(len(pre["pending_wal"]), 1)
        self.assertEqual(pre["pending_wal"][0]["state"], "UNKNOWN")
        self.assertEqual(pre["phase"], "SCOUT")
        self.assertEqual(pre["status"], "READY")

        seen: list[dict[str, Any]] = []

        def probe(op: dict[str, Any]) -> ReconcileOutcome:
            seen.append(op)
            return ReconcileOutcome("CONFIRMED", {**op["request"], "pr_number": 12, "state": "open", "merged": False})

        post = resume_run_pipeline(run_id="run_resume", state_root=self.state_root, probe_fn=probe)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["op_type"], "pr_create")
        self.assertFalse(post["needs_probe"])
        self.assertEqual(post["pending_wal"], [])
        self.assertEqual(len(post["reconciled"]), 1)
        self.assertEqual(post["reconciled"][0]["state"], "CONFIRMED")
        self.assertEqual(post["reconciled"][0]["result"]["pr_number"], 12)
        self.assertEqual(post["run_id"], "run_resume")
        self.assertEqual(post["phase"], "SCOUT")
        self.assertEqual(post["status"], "READY")
        self.assertEqual(wal.list_ops("run_resume")[0]["state"], "CONFIRMED")

    def test_select_adapter_for_slot_maps_engine_and_pool(self) -> None:
        self.assertIsInstance(
            select_adapter_for_slot({"engine": "host", "pool": "host_coordinator", "provider": "host_runtime"}),
            OrcaHostAdapter,
        )
        self.assertIsInstance(
            select_adapter_for_slot({"engine": "cli", "pool": "secondary_coder", "provider": "opencode"}),
            OpenCodeCliAdapter,
        )
        self.assertIsInstance(
            select_adapter_for_slot({"engine": "cli", "pool": "primary_coder", "provider": "openai"}),
            CodexCliAdapter,
        )

    def test_staged_output_cannot_discard_attributed_usage(self):
        from gateforge.ops.orchestrator import OrchestratorGitError
        from gateforge.ops.usage import usage_report
        adapter = MockCoderAdapter()
        original = adapter.invoke
        def stage(**kwargs):
            result = original(**kwargs)
            _git(Path(kwargs["cwd"]), "add", "app/service.py")
            return result
        adapter.invoke = stage
        with self.assertRaisesRegex(OrchestratorGitError,"changed HEAD or index"):
            run_delivery_pipeline(project_id="demo-app",repo_key="backend",goal="test",tier="S",
                config_root=self.cfg_root,state_root=self.state_root,run_id="staged",adapter_override=adapter)
        row, = usage_report(self.state_root,"staged")["attempts"]
        self.assertEqual((row["state"],row["tokens"]["input"]),("UNKNOWN",10))
        self.assertEqual(len(adapter.calls),1)

    def test_cli_run_requires_dry_run_or_execute(self) -> None:
        stderr = StringIO()
        with redirect_stderr(stderr):
            code = cli_main(["--state-root",str(self.state_root),"run", "--project", "demo-app", "--goal", "preview check"])
        self.assertEqual(code, 2)
        payload = json.loads(stderr.getvalue())
        self.assertIn("--dry-run", payload["error"])
        self.assertIn("--execute", payload["error"])

    def test_ac36_38_42_untrusted_output_stays_uncommitted(self):
        from dataclasses import replace

        class WrongModel(MockCoderAdapter):
            def invoke(self, **kwargs):
                response = super().invoke(**kwargs)
                return replace(response, native_steps=())

        for tier in ("S", "M", "L"):
            rid = "wrong_" + tier
            with self.subTest(tier=tier):
                result = run_delivery_pipeline(
                    project_id="demo-app", repo_key="backend", config_root=self.cfg_root, state_root=self.state_root,
                    run_id=rid, goal="verify identity", tier=tier, adapter_override=WrongModel())
                self.assertFalse(result["ok"])
                self.assertFalse(result["model_verified"])
                self.assertEqual(result["status"], "BLOCKED")
                wt = Path(result["worktree_path"])
                self.assertEqual(_git(wt, "rev-parse", "HEAD"), self.base_sha)
                self.assertTrue(_git(wt, "status", "--porcelain"))
                store = ControlPlaneStore(self.state_root / "state.db")
                self.assertFalse(store.get_contracts(rid, "execution_handoff.v1"))

    def test_ac62_63_64_execution_drift(self):
        from unittest.mock import patch
        from gateforge.ops import orchestrator
        from gateforge.core.fsm import TransitionError

        for stage in ("freeze", "checks", "pause"):
            with self.subTest(stage=stage):
                original = orchestrator._commit_worktree_changes
                wt = self.state_root / "worktrees" / stage

                def interrupt(*args, **kwargs):
                    if stage == "freeze":
                        (wt / "foreign.txt").write_text("unowned")
                    if stage == "pause":
                        store = ControlPlaneStore(self.state_root / "state.db")
                        store.update_run_cas(stage, 1, status="WAITING_HUMAN")
                    original(*args, **kwargs)

                def simulate_dirty_check(**kw):
                    (kw["cwd"] / "app/service.py").write_text("changed after commit")
                    return []

                with patch.object(orchestrator, "_commit_worktree_changes", interrupt), \
                     patch.object(orchestrator, "run_local_checks", simulate_dirty_check):
                    with self.assertRaises((orchestrator.OrchestratorGitError, TransitionError)):
                        run_delivery_pipeline(
                            project_id="demo-app", repo_key="backend", state_root=self.state_root, config_root=self.cfg_root,
                            goal="drift check", run_id=stage, adapter_override=MockCoderAdapter(),
                            local_check_commands=[])
                store = ControlPlaneStore(self.state_root / "state.db")
                self.assertFalse(store.get_contracts(stage, "execution_handoff.v1"))
                self.assertTrue(_git(wt, "status", "--porcelain"))
                if stage != "checks":
                    self.assertEqual(_git(wt, "rev-parse", "HEAD"), self.base_sha)

    def test_ac43_65_66_67_binding_is_invocation_and_candidate_specific(self):
        import copy
        from gateforge.core.fsm import TransitionError
        from gateforge.ops.execution import check_binding
        from gateforge.contracts.schemas import compute_candidate_id

        rid = "bound"
        run_delivery_pipeline(project_id="demo-app", repo_key="backend", config_root=self.cfg_root, state_root=self.state_root,
                              run_id=rid, goal="bind", adapter_override=MockCoderAdapter())
        store = ControlPlaneStore(self.state_root / "state.db")
        run = store.get_run(rid)
        handoff, = store.get_contracts(rid, "execution_handoff.v1")
        binding, = store.list_receipts(rid, "execution_binding")
        verified, = store.list_receipts(rid, "model_verification")
        self.assertEqual(binding["payload"]["invocation_id"], verified["payload"]["invocation_id"])
        self.assertEqual(binding["candidate_id"], run["active_candidate_id"])
        with store.transaction() as conn:
            check_binding(conn, run, handoff)
            for field in ("base_sha", "head_sha"):
                other = copy.deepcopy(handoff)
                c = other["candidate"]
                del c["candidate_id"]
                c[field] = "9"*40
                c["candidate_id"] = compute_candidate_id(**c)
                with self.assertRaises(TransitionError):
                    check_binding(conn, dict(run, active_candidate_id=c["candidate_id"]), other)
            with self.assertRaises(TransitionError):
                check_binding(conn, dict(run, round=2), dict(handoff, round=2))
            with self.assertRaises(TransitionError):
                check_binding(conn, run, dict(handoff, execution_binding="0"*64))


if __name__ == "__main__":
    unittest.main()
