"""Regression tests for GateForge safety foundation hardening (Batch 1 + Batch 2)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.process_utils import run_in_process_group
from gateforge.cli import main as cli_main
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import (
    ALLOWED_PHASE_TRANSITIONS,
    PolicyGateError,
    RunStateMachine,
    TransitionError,
)
from gateforge.core.locks import (
    DomainClaimRegistry,
    LockExpiredError,
    OrderedLockManager,
)
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import (
    ExternalWAL,
    ReconcileOutcome,
    WALIdempotencyConflictError,
    WALManualRequiredError,
    WALReconcileRequiredError,
    WALStateConflictError,
)
from gateforge.ops.closeout import CloseoutPreconditionError, confirm_done
from gateforge.ops.merge_gate import (
    ApprovalStaleError,
    MergeGateError,
    execute_serial_merge,
)
from gateforge.ops.orchestrator import resume_run_pipeline, run_delivery_pipeline
from gateforge.ops.reconcile import reconcile_runs_readonly
from gateforge.ops.verify_and_pr import (
    ReviewerOutputParseError,
    _parse_findings_from_stdout,
    run_independent_verify,
)
from gateforge.routing.policy import (
    PoolSwitchDeniedError,
    build_frozen_routing_snapshot,
    evaluate_and_record_pool_switch,
)
from gateforge.verification.pre_handoff import LocalCheckResult, build_control_plane_handoff
from gateforge.verification.triage import classify_ci_failure
from gateforge.verification.tribunal import build_verdict


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "develop"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"], check=True, capture_output=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


class TestBatch1TimeoutReconcileAndPoolSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = ControlPlaneStore(self.tmp / "state.db")
        self.fsm = RunStateMachine(self.store)
        self.models_cfg = {
            "schema_version": "models.v1",
            "pools": {
                "p_primary": {
                    "engine": "codex_cli",
                    "provider": "openai",
                    "family": "openai",
                    "allowed_data_tiers": ["public", "private"],
                },
                "p_fallback": {
                    "engine": "opencode_cli",
                    "provider": "opencode",
                    "family": "deepseek",
                    "allowed_data_tiers": ["public", "private"],
                },
                "p_fallback2": {
                    "engine": "codex_cli",
                    "provider": "openai",
                    "family": "openai",
                    "allowed_data_tiers": ["public", "private"],
                },
            },
            "slots": {
                "slot:coordinator": {"pool": "p_primary", "model": "gpt-6.2-sol", "effort": "medium"},
                "slot:coder": {
                    "pool": "p_primary",
                    "model": "gpt-6.2-sol",
                    "effort": "high",
                    "fallback_pools": [
                        {"pool": "p_fallback", "model": "deepseek-v4.1-flash", "effort": "high"},
                        {"pool": "p_fallback2", "model": "gpt-6.2-sol", "effort": "high"},
                    ],
                },
                "slot:auditor": {"pool": "p_primary", "model": "gpt-6.3-astra", "effort": "high"},
            },
        }
        self.profile = {
            "schema_version": "profile.v1",
            "project_id": "demo",
            "data_tier": "private",
            "allowed_providers": ["openai", "opencode"],
            "repos": {
                "backend": {
                    "repo_id": "github:org/demo",
                    "local_path": str(self.tmp / "repo"),
                    "default_base_branch": "develop",
                }
            },
            "high_risk_paths": ["alembic/", ".github/"],
            "approval_policy": {"default": "human_peer_review", "high_risk": "human_peer_review"},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_implement_run(self, run_id: str) -> dict[str, Any]:
        tc = make_task_contract(
            run_id=run_id,
            project_id="demo",
            repo_id="github:org/demo",
            tier="M",
            risk="normal",
            track="standard",
            objective="Test hardening",
            root_cause="Test hardening",
            acceptance_criteria=[{"id": "AC-1", "desc": "pass", "verify_type": "automated"}],
        )
        snap = build_frozen_routing_snapshot(models_cfg=self.models_cfg, profile=self.profile, track="standard")
        run = self.fsm.start_run(task_contract=tc, routing_snapshot=snap, branch_name=f"gateforge/{run_id}")
        return self.fsm.transition(run_id, run["owner_epoch"], phase="IMPLEMENT", status="RUNNING")

    def test_process_utils_allows_silent_run_and_enforces_hard_wall_timeout(self) -> None:
        # Silent execution completes normally without false hang kill.
        silent = run_in_process_group(
            [sys.executable, "-c", "import time; time.sleep(0.15)"],
            timeout_seconds=5.0,
        )
        self.assertEqual(silent.exit_code, 0)
        self.assertFalse(silent.timed_out)
        self.assertEqual(silent.exit_reason, "completed")
        self.assertIsNotNone(silent.cleanup_receipt)
        self.assertTrue(silent.cleanup_receipt["reaped"])
        self.assertTrue(silent.cleanup_receipt["process_group_terminated"])

        # Noisy output cannot extend wall-clock timeout indefinitely.
        noisy = run_in_process_group(
            [
                sys.executable,
                "-c",
                "import sys, time\nwhile True:\n print('still alive', flush=True)\n time.sleep(0.05)",
            ],
            timeout_seconds=0.3,
        )
        self.assertTrue(noisy.timed_out)
        self.assertEqual(noisy.exit_reason, "timeout")
        self.assertIsNotNone(noisy.cleanup_receipt)
        self.assertTrue(noisy.cleanup_receipt["reaped"])
        self.assertTrue(noisy.cleanup_receipt["process_group_terminated"])
        self.assertTrue(len(noisy.cleanup_receipt["signals_sent"]) >= 1)

    def test_pre_handoff_failure_without_continuing_executor_persists_blocked(self) -> None:
        run = self._start_implement_run("run_blocked_no_cont")
        updated = self.fsm.record_pre_handoff_failure(
            run["run_id"],
            run["owner_epoch"],
            "executor timed out",
            has_continuing_executor=False,
            timed_out=True,
            exit_reason="timeout",
            cleanup_receipt={"reaped": True, "process_group_terminated": True},
        )
        self.assertEqual(updated["status"], "BLOCKED")
        self.assertIsNone(updated["active_executor_pid"])
        events = self.store.list_events(run["run_id"])
        blocked_evt = events[-1]
        self.assertEqual(blocked_evt["event_type"], "PRE_HANDOFF_BLOCKED")
        self.assertTrue(blocked_evt["payload"]["timed_out"])
        self.assertEqual(blocked_evt["payload"]["exit_reason"], "timeout")
        self.assertIn("recovery_suggestion", blocked_evt["payload"])

    def test_readonly_reconcile_classifies_orphans_without_mutating_db_or_worktree(self) -> None:
        state_root = self.tmp / "reconcile_state"
        db_path = state_root / "state.db"
        store = ControlPlaneStore(db_path)
        fsm = RunStateMachine(store)
        wal = ExternalWAL(store)

        wt = state_root / "worktrees" / "run_stale"
        _init_git_repo(wt)
        (wt / "uncommitted.py").write_text("dirty = True\n", encoding="utf-8")

        def _make_run(rid: str, *, pid: int | None = None, worktree: str | None = None, pr: int | None = None) -> dict[str, Any]:
            tc = make_task_contract(
                run_id=rid,
                project_id="demo",
                repo_id="github:org/demo",
                tier="M",
                risk="normal",
                track="standard",
                objective="test",
                root_cause="test",
                acceptance_criteria=[{"id": "AC-1", "desc": "ok", "verify_type": "automated"}],
            )
            snap = build_frozen_routing_snapshot(models_cfg=self.models_cfg, profile=self.profile, track="standard")
            r = fsm.start_run(task_contract=tc, routing_snapshot=snap, worktree_path=worktree, branch_name=f"gateforge/{rid}")
            return fsm.transition(
                rid,
                r["owner_epoch"],
                phase="IMPLEMENT",
                status="RUNNING",
                active_executor_pid=pid,
                external_pr_number=pr,
            )

        _make_run("run_stale", pid=None, worktree=str(wt))
        _make_run("run_alive", pid=os.getpid())
        _make_run("run_ext_pr", pid=None, pr=525)
        r_wal = _make_run("run_wal_pending", pid=None)
        wal.plan_and_record_intent(
            run_id=r_wal["run_id"],
            owner_epoch=r_wal["owner_epoch"],
            op_type="pr_create",
            idempotency_key="pr_create:run_wal_pending",
            request={"branch": "gateforge/run_wal_pending"},
        )

        before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["--state-root", str(state_root), "status", "--reconcile"])
        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["read_only"])
        self.assertEqual(report["side_effects"], "none")
        by_id = {item["run_id"]: item for item in report["orphan_candidates"]}
        self.assertEqual(by_id["run_stale"]["classification"], "STALE_EXECUTOR")
        self.assertTrue(by_id["run_stale"]["worktree"]["dirty"])
        self.assertEqual(by_id["run_alive"]["classification"], "ACTIVE_EXECUTOR")
        self.assertEqual(by_id["run_ext_pr"]["classification"], "EXTERNAL_DELIVERY_CANDIDATE")
        self.assertEqual(by_id["run_wal_pending"]["classification"], "PENDING_WAL_RECONCILE")

        # External probe can classify a stale run as EXTERNAL_DELIVERY_CANDIDATE.
        probed = reconcile_runs_readonly(
            state_root=state_root,
            external_probe_fn=lambda run, _: {"delivered": True} if run["run_id"] == "run_stale" else None,
        )
        probed_by_id = {item["run_id"]: item for item in probed["orphan_candidates"]}
        self.assertEqual(probed_by_id["run_stale"]["classification"], "EXTERNAL_DELIVERY_CANDIDATE")

        # DB bytes and worktree must be completely untouched.
        after_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
        self.assertEqual(before_sha, after_sha)
        self.assertTrue((wt / "uncommitted.py").is_file())

    def test_pool_switch_is_persistent_bounded_to_one_and_forbids_unsafe_reasons(self) -> None:
        run = self._start_implement_run("run_switch_policy")
        ep = run["owner_epoch"]

        # Forbidden reasons must never switch.
        for bad_reason in ("auth_failed", "permission_denied", "test_failed", "unknown_external_side_effect"):
            with self.assertRaises(PoolSwitchDeniedError):
                evaluate_and_record_pool_switch(
                    store=self.store,
                    run_id=run["run_id"],
                    owner_epoch=ep,
                    slot_name="slot:coder",
                    phase="IMPLEMENT",
                    candidate_id=None,
                    failure_reason=bad_reason,
                    original_executor_stopped=True,
                    partial_changed_files=[],
                )

        # Unstopped executor or un-inventoried partial changes must never switch.
        with self.assertRaises(PoolSwitchDeniedError):
            evaluate_and_record_pool_switch(
                store=self.store,
                run_id=run["run_id"],
                owner_epoch=ep,
                slot_name="slot:coder",
                phase="IMPLEMENT",
                candidate_id=None,
                failure_reason="timeout",
                original_executor_stopped=False,
                partial_changed_files=[],
            )
        with self.assertRaises(PoolSwitchDeniedError):
            evaluate_and_record_pool_switch(
                store=self.store,
                run_id=run["run_id"],
                owner_epoch=ep,
                slot_name="slot:coder",
                phase="IMPLEMENT",
                candidate_id=None,
                failure_reason="timeout",
                original_executor_stopped=True,
                partial_changed_files=None,
            )

        # First valid switch succeeds and persists in SQLite routing_snapshot.
        updated, new_slot, rec = evaluate_and_record_pool_switch(
            store=self.store,
            run_id=run["run_id"],
            owner_epoch=ep,
            slot_name="slot:coder",
            phase="IMPLEMENT",
            candidate_id=None,
            failure_reason="timeout",
            original_executor_stopped=True,
            partial_changed_files=["app.py"],
        )
        self.assertEqual(new_slot["pool"], "p_fallback")
        self.assertEqual(rec["to_pool"], "p_fallback")
        self.assertEqual(len(updated["routing_snapshot"]["switch_history"]), 1)

        # Simulate process restart + resume + takeover: switch count must NOT reset!
        fresh_store = ControlPlaneStore(self.tmp / "state.db")
        resume_run_pipeline(run_id=run["run_id"], state_root=self.tmp)
        taken = RunStateMachine(fresh_store).takeover(
            run["run_id"], ep, is_executor_stopped_fn=lambda _: True
        )
        with self.assertRaises(PoolSwitchDeniedError):
            evaluate_and_record_pool_switch(
                store=fresh_store,
                run_id=run["run_id"],
                owner_epoch=taken["owner_epoch"],
                slot_name="slot:coder",
                phase="IMPLEMENT",
                candidate_id=None,
                failure_reason="timeout",
                original_executor_stopped=True,
                partial_changed_files=["app.py"],
            )

    def test_orchestrator_switches_once_on_timeout_and_never_on_auth_failure(self) -> None:
        repo = self.tmp / "repo"
        cfg = self.tmp / "cfg"
        state = self.tmp / "state"
        _init_git_repo(repo)
        (cfg / "profiles").mkdir(parents=True)
        (cfg / "models.json").write_text(json.dumps(self.models_cfg), encoding="utf-8")
        (cfg / "profiles" / "demo.json").write_text(json.dumps(self.profile), encoding="utf-8")

        class _TimeoutAdapter:
            engine_name = "primary_timeout"

            def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = False, timeout_seconds: float = 600.0) -> EngineInvocationResult:
                del prompt, effort, read_only, timeout_seconds
                (Path(cwd) / "app.py").write_text("x = 2\n", encoding="utf-8")
                return EngineInvocationResult(
                    exit_code=143,
                    stdout="",
                    stderr="timed out",
                    declared_model=model,
                    actual_model=model,
                    timed_out=True,
                    exit_reason="timeout",
                    cleanup_receipt={"reaped": True, "process_group_terminated": True, "signals_sent": ["SIGTERM"]},
                )

        class _OkFallbackAdapter:
            engine_name = "fallback_ok"

            def __init__(self) -> None:
                self.calls = 0

            def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = False, timeout_seconds: float = 600.0) -> EngineInvocationResult:
                del prompt, effort, read_only, timeout_seconds
                self.calls += 1
                (Path(cwd) / "app.py").write_text("x = 3\n", encoding="utf-8")
                return EngineInvocationResult(
                    exit_code=0,
                    stdout="done",
                    stderr="",
                    declared_model=model,
                    actual_model=model,
                    timed_out=False,
                    exit_reason="completed",
                    cleanup_receipt={"reaped": True, "process_group_terminated": True, "signals_sent": []},
                )

        fb = _OkFallbackAdapter()
        summary = run_delivery_pipeline(
            project_id="demo",
            repo_key="backend",
            goal="timeout then fallback",
            config_root=cfg,
            state_root=state,
            run_id="run_timeout_fb",
            adapter_override=_TimeoutAdapter(),
            fallback_adapter_override=fb,
            local_check_commands=[],
        )
        self.assertTrue(summary["ok"])
        self.assertEqual(fb.calls, 1)
        self.assertEqual(summary["pool_switch"]["to_pool"], "p_fallback")

        # Auth failure must NEVER switch to fallback and must persist BLOCKED.
        class _AuthFailAdapter:
            engine_name = "auth_fail"

            def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = False, timeout_seconds: float = 600.0) -> EngineInvocationResult:
                del prompt, cwd, effort, read_only, timeout_seconds
                return EngineInvocationResult(
                    exit_code=1,
                    stdout="",
                    stderr="401 Unauthorized: invalid api key",
                    declared_model=model,
                    actual_model=model,
                    timed_out=False,
                    exit_reason="nonzero_exit",
                    cleanup_receipt={"reaped": True, "process_group_terminated": True, "signals_sent": []},
                )

        fb2 = _OkFallbackAdapter()
        auth_summary = run_delivery_pipeline(
            project_id="demo",
            repo_key="backend",
            goal="auth fail no switch",
            config_root=cfg,
            state_root=state,
            run_id="run_auth_fail",
            adapter_override=_AuthFailAdapter(),
            fallback_adapter_override=fb2,
            local_check_commands=[],
        )
        self.assertFalse(auth_summary["ok"])
        self.assertEqual(fb2.calls, 0)
        self.assertEqual(auth_summary["status"], "BLOCKED")
        self.assertNotIn("pool_switch", auth_summary)


class TestBatch2WALGatesAndFSM(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = ControlPlaneStore(self.tmp / "state.db")
        self.clock = _FakeClock()
        self.locks = OrderedLockManager(self.store, clock_fn=self.clock)
        self.claims = DomainClaimRegistry(self.store)
        self.wal = ExternalWAL(self.store)
        self.fsm = RunStateMachine(self.store, locks=self.locks, claims=self.claims)
        self.cas = RedactedCAS(self.tmp / "cas")
        self.models_cfg = {
            "schema_version": "models.v1",
            "pools": {
                "p_cli": {"engine": "cli", "provider": "openai", "family": "openai", "allowed_data_tiers": ["public", "private"]},
            },
            "slots": {
                "slot:coder": {"pool": "p_cli", "model": "gpt-6.2-sol", "effort": "high"},
                "slot:auditor": {"pool": "p_cli", "model": "gpt-6.3-astra", "effort": "high"},
            },
        }
        self.profile = {
            "schema_version": "profile.v1",
            "project_id": "demo",
            "data_tier": "private",
            "allowed_providers": ["openai"],
            "repos": {
                "backend": {"repo_id": "github:org/demo", "local_path": str(self.tmp / "repo"), "default_base_branch": "develop"}
            },
            "release_topology": {
                "mode": "two_stage_promotion",
                "integration_branch": "develop",
                "production_branch": "main",
                "production_gate": "mandatory_human",
            },
            "high_risk_paths": ["alembic/", ".github/"],
            "approval_policy": {"default": "human_peer_review", "high_risk": "human_peer_review"},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_run(self, run_id: str, *, track: str = "standard") -> dict[str, Any]:
        tc = make_task_contract(
            run_id=run_id,
            project_id="demo",
            repo_id="github:org/demo",
            tier="L" if track == "heavy" else "M",
            risk="normal",
            track=track,
            objective="Test",
            root_cause="Test",
            acceptance_criteria=[{"id": "AC-1", "desc": "ok", "verify_type": "automated"}],
        )
        snap = build_frozen_routing_snapshot(models_cfg=self.models_cfg, profile=self.profile, track=track)
        return self.fsm.start_run(task_contract=tc, routing_snapshot=snap, branch_name=f"gateforge/{run_id}")

    def test_wal_strict_fingerprint_no_blind_redispatch_and_expected_state_guard(self) -> None:
        run = self._start_run("run_wal_strict")
        ep = run["owner_epoch"]

        # Record intent and fail during dispatch -> UNKNOWN.
        with self.assertRaises(RuntimeError):
            self.wal.execute_with_wal(
                run_id=run["run_id"],
                owner_epoch=ep,
                op_type="pr_create",
                idempotency_key="key_strict_1",
                request={"branch": "gateforge/run_wal_strict", "base": "develop"},
                dispatch_fn=lambda _: (_ for _ in ()).throw(RuntimeError("network blip")),
            )

        # Reusing same idempotency_key with different request must raise WALIdempotencyConflictError.
        with self.assertRaises(WALIdempotencyConflictError):
            self.wal.execute_with_wal(
                run_id=run["run_id"],
                owner_epoch=ep,
                op_type="pr_create",
                idempotency_key="key_strict_1",
                request={"branch": "gateforge/run_wal_strict", "base": "main"},
                dispatch_fn=lambda _: {"pr_number": 999},
            )

        # Re-dispatching while UNKNOWN is forbidden (must reconcile first).
        calls = 0
        def _must_not_run(_: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {}
        with self.assertRaises(WALReconcileRequiredError):
            self.wal.execute_with_wal(
                run_id=run["run_id"],
                owner_epoch=ep,
                op_type="pr_create",
                idempotency_key="key_strict_1",
                request={"branch": "gateforge/run_wal_strict", "base": "develop"},
                dispatch_fn=_must_not_run,
            )
        self.assertEqual(calls, 0)

        # Conditional expected_state mismatch raises WALStateConflictError.
        op = self.wal.list_ops(run["run_id"])[0]
        with self.assertRaises(WALStateConflictError):
            self.wal._transition_state(
                op["op_id"], run["run_id"], ep, "CONFIRMED", expected_state="DISPATCHED"
            )

        # Reconcile to MANUAL_REQUIRED -> blocks future dispatch and resume auto-progression.
        self.wal.reconcile_pending(
            run_id=run["run_id"],
            owner_epoch=ep,
            probe_fn=lambda _: ReconcileOutcome("MANUAL_REQUIRED", error_text="ambiguous remote state"),
        )
        with self.assertRaises(WALManualRequiredError):
            self.wal.execute_with_wal(
                run_id=run["run_id"],
                owner_epoch=ep,
                op_type="pr_create",
                idempotency_key="key_strict_1",
                request={"branch": "gateforge/run_wal_strict", "base": "develop"},
                dispatch_fn=_must_not_run,
            )
        resumed = resume_run_pipeline(run_id=run["run_id"], state_root=self.tmp)
        self.assertTrue(resumed["blocked_by_manual_wal"])
        self.assertEqual(len(resumed["manual_required_wal"]), 1)

    def test_closeout_requires_explicit_human_confirmation_and_complete_preconditions(self) -> None:
        run = self._start_run("run_closeout_gate")
        ep = run["owner_epoch"]

        # Omitting human_confirmed (default False) must raise PermissionError.
        with self.assertRaises(PermissionError):
            confirm_done(
                store=self.store,
                wal=self.wal,
                run_id=run["run_id"],
                owner_epoch=ep,
                closes_issue=True,
            )

        # Wrong phase (SCOUT instead of GATE_DONE) must raise CloseoutPreconditionError.
        with self.assertRaises(CloseoutPreconditionError):
            confirm_done(
                store=self.store,
                wal=self.wal,
                run_id=run["run_id"],
                owner_epoch=ep,
                closes_issue=True,
                human_confirmed=True,
            )

        # Advance to GATE_DONE without merge_receipt -> still blocked!
        self.fsm.transition(run["run_id"], ep, phase="IMPLEMENT", status="RUNNING")
        h = build_control_plane_handoff(
            run_id=run["run_id"],
            round_num=1,
            owner_epoch=ep,
            base_sha="a" * 40,
            head_sha="b" * 40,
            merge_tree_sha="c" * 40,
            diff_text="diff --git a/x.py b/x.py\n+1\n",
            changed_files=["x.py"],
            expected_paths=["x.py"],
            high_risk_paths=[],
            local_checks=[LocalCheckResult("pytest", 0, self.cas.put_text("ok"))],
        )
        self.fsm.submit_handoff(run["run_id"], ep, h, high_risk_paths=[])
        v = build_verdict(
            verdict_id="v_close",
            run_id=run["run_id"],
            round_num=1,
            bound_candidate_id=h["candidate"]["candidate_id"],
            ci_triage=classify_ci_failure(exit_code=0, log_text="ok").to_contract_dict(),
            findings=[],
            oscillation_detected=False,
        )
        self.fsm.submit_verdict(run["run_id"], ep, v)
        self.fsm.mark_staging_not_applicable(run["run_id"], ep)

        with self.assertRaises(CloseoutPreconditionError):
            confirm_done(
                store=self.store,
                wal=self.wal,
                run_id=run["run_id"],
                owner_epoch=ep,
                closes_issue=True,
                human_confirmed=True,
            )

        # Once merge_receipt is present, confirm_done succeeds and closes cleanly.
        self.store.add_receipt(run["run_id"], ep, "merge_receipt", {"merged": True})
        res = confirm_done(
            store=self.store,
            wal=self.wal,
            run_id=run["run_id"],
            owner_epoch=ep,
            closes_issue=True,
            human_confirmed=True,
        )
        self.assertTrue(res["closes_issue"])
        final_run = self.store.get_run(run["run_id"])
        self.assertEqual(final_run["phase"], "CLOSED")
        self.assertEqual(final_run["status"], "COMPLETED")

    def test_verify_fail_closed_on_blank_or_unparseable_output_and_missing_ci_exit_code(self) -> None:
        with self.assertRaises(ReviewerOutputParseError):
            _parse_findings_from_stdout("")
        with self.assertRaises(ReviewerOutputParseError):
            _parse_findings_from_stdout("   \n\t  ")
        with self.assertRaises(ReviewerOutputParseError):
            _parse_findings_from_stdout("Looks good to me! No JSON here.")
        self.assertEqual(_parse_findings_from_stdout('{"findings": []}'), [])

        repo = self.tmp / "repo_verify"
        _init_git_repo(repo)
        with self.assertRaises(ValueError):
            run_independent_verify(
                run_id="run_any",
                state_root=self.tmp,
                repo_path=repo,
            )

    def test_fsm_allowed_phase_transitions_and_high_risk_waiting_human_gate(self) -> None:
        self.assertIn("SCOUT", ALLOWED_PHASE_TRANSITIONS)
        run = self._start_run("run_fsm_guard", track="heavy")
        ep = run["owner_epoch"]

        # Illegal phase jumps must be rejected.
        for illegal in ("VERIFY", "MERGE", "STAGING_VERIFY", "GATE_DONE", "CLOSED"):
            with self.assertRaises(TransitionError):
                self.fsm.transition(run["run_id"], ep, phase=illegal, status="RUNNING")

        self.fsm.transition(run["run_id"], ep, phase="IMPLEMENT", status="RUNNING")
        with self.assertRaises(TransitionError):
            self.fsm.transition(run["run_id"], ep, phase="MERGE", status="READY")

        # High-risk path hit forces WAITING_HUMAN even when already on heavy track.
        h = build_control_plane_handoff(
            run_id=run["run_id"],
            round_num=1,
            owner_epoch=ep,
            base_sha="a" * 40,
            head_sha="b" * 40,
            merge_tree_sha="c" * 40,
            diff_text="diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+x\n",
            changed_files=[".github/workflows/ci.yml"],
            expected_paths=[".github/workflows/ci.yml"],
            high_risk_paths=[".github/"],
            local_checks=[LocalCheckResult("pytest", 0, self.cas.put_text("ok"))],
        )
        updated = self.fsm.submit_handoff(run["run_id"], ep, h, high_risk_paths=[".github/"])
        self.assertEqual(updated["track"], "heavy")
        self.assertEqual(updated["status"], "WAITING_HUMAN")
        self.assertEqual(updated["phase_results"]["HIGH_RISK_GATE"], "WAITING_HUMAN")

    def test_merge_gate_rechecks_remote_head_base_policy_ci_and_lock_ttl_inside_lock(self) -> None:
        run = self._start_run("run_merge_gate")
        ep = run["owner_epoch"]
        head_sha = "b" * 40
        cand_id = "cand_1234567890abcdef12345678"
        approval = {"candidate_id": cand_id, "commit_id": head_sha, "approver": "alice", "approver_type": "human"}
        dispatched: list[dict[str, Any]] = []

        def _base_kwargs(**overrides: Any) -> dict[str, Any]:
            kw: dict[str, Any] = dict(
                store=self.store,
                wal=self.wal,
                locks=self.locks,
                claims=self.claims,
                profile=self.profile,
                run_id=run["run_id"],
                owner_epoch=ep,
                repo_id="github:org/demo",
                domain_ids=["core"],
                base_branch="develop",
                head_branch=f"gateforge/{run['run_id']}",
                task_kind="feature",
                active_candidate_id=cand_id,
                head_sha=head_sha,
                approval_receipt=approval,
                merge_dispatch_fn=lambda req: (dispatched.append(req) or {"merged": True}),
                remote_state_fn=lambda: {
                    "head_sha": head_sha,
                    "base_branch": "develop",
                    "approver": "alice",
                    "approver_type": "human",
                    "pr_author": "bob",
                    "required_ci_passed": True,
                },
                lock_ttl_seconds=30.0,
            )
            kw.update(overrides)
            return kw

        # Missing remote_state_fn must fail closed.
        with self.assertRaises(MergeGateError):
            execute_serial_merge(**_base_kwargs(remote_state_fn=None))

        # Remote head drift inside lock -> rejected.
        with self.assertRaises(ApprovalStaleError):
            execute_serial_merge(
                **_base_kwargs(
                    remote_state_fn=lambda: {
                        "head_sha": "f" * 40,
                        "base_branch": "develop",
                        "approver": "alice",
                        "approver_type": "human",
                        "required_ci_passed": True,
                    }
                )
            )

        # Remote base branch drift inside lock -> rejected.
        with self.assertRaises(MergeGateError):
            execute_serial_merge(
                **_base_kwargs(
                    remote_state_fn=lambda: {
                        "head_sha": head_sha,
                        "base_branch": "main",
                        "approver": "alice",
                        "approver_type": "human",
                        "required_ci_passed": True,
                    }
                )
            )

        # Bot approver under human_peer_review policy -> rejected.
        with self.assertRaises(PolicyGateError):
            execute_serial_merge(
                **_base_kwargs(
                    remote_state_fn=lambda: {
                        "head_sha": head_sha,
                        "base_branch": "develop",
                        "approver": "example-reviewer[bot]",
                        "approver_type": "bot",
                        "required_ci_passed": True,
                    }
                )
            )

        # Required CI not passing -> rejected.
        with self.assertRaises(MergeGateError):
            execute_serial_merge(
                **_base_kwargs(
                    remote_state_fn=lambda: {
                        "head_sha": head_sha,
                        "base_branch": "develop",
                        "approver": "alice",
                        "approver_type": "human",
                        "required_ci_passed": False,
                    }
                )
            )

        # Lock TTL expires during remote probe -> LockExpiredError before dispatch!
        def _slow_remote_probe() -> dict[str, Any]:
            self.clock.advance(45.0)
            return {
                "head_sha": head_sha,
                "base_branch": "develop",
                "approver": "alice",
                "approver_type": "human",
                "pr_author": "bob",
                "required_ci_passed": True,
            }

        with self.assertRaises(LockExpiredError):
            execute_serial_merge(**_base_kwargs(remote_state_fn=_slow_remote_probe, lock_ttl_seconds=30.0))
        self.assertEqual(dispatched, [])

        # All in-lock checks pass -> merge dispatches cleanly and records merge_receipt.
        op = execute_serial_merge(**_base_kwargs())
        self.assertEqual(op["state"], "CONFIRMED")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(len(self.store.list_receipts(run["run_id"], "merge_receipt")), 1)


if __name__ == "__main__":
    unittest.main()
