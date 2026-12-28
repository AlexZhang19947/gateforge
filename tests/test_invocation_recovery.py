"""Regression probes for PR-2 use only disposable state and offline adapters."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateforge.core.store import ControlPlaneStore
from gateforge.ops.drive import drive_run_pipeline
from gateforge.ops.orchestrator import resume_run_pipeline
from gateforge.ops.verify_and_pr import run_independent_verify
from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter, _StubReviewerAdapter, _seed_scout_run


class LostProcess(BaseException):
    """Do not run ordinary adapter failure handling."""


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _, self.cfg, self.state, models, profile = _setup_workspace(Path(tmp.name))
        self.run_id = "offline"
        _seed_scout_run(state_root=self.state, models_cfg=models, profile=profile, run_id=self.run_id)
        self.store = ControlPlaneStore(self.state / "state.db")
        self.coder = _StubCoderAdapter()
        self.reviewer = _StubReviewerAdapter([[], []])

    def drive(self):
        return drive_run_pipeline(run_id=self.run_id, config_root=self.cfg, state_root=self.state,
                                  until="implement", coder_adapter_override=self.coder)

    def verify(self):
        wt = Path(self.store.get_run(self.run_id)["worktree_path"])
        return run_independent_verify(run_id=self.run_id, repo_path=wt, state_root=self.state, ci_exit_code=0,
                                      reviewer_adapter_override=self.reviewer)

    def assert_readable_checkpoint(self):
        from gateforge.ops.inspection import inventory
        model = inventory(self.state, details=True)[2][self.run_id][-1]
        self.assertEqual(model["action"], "CONTINUE_ORIGINAL", model)
        self.assertFalse(model["may_redispatch"])

    def test_review_result_survives_downstream_crash(self):
        self.assertTrue(self.drive()["ok"])
        with patch("gateforge.ops.verify_and_pr._run_post_verify_crossproof", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.verify()
        self.assert_readable_checkpoint()
        with patch("gateforge.ops.verify_and_pr.delivery_adapter", side_effect=AssertionError("reopened")):
            self.assertEqual(self.verify()["phase"], "MERGE")
        self.assertEqual(self.reviewer.calls, 1)

    def test_recover_committed_output(self):
        with patch("gateforge.ops.drive._collect_git_facts", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        self.assert_readable_checkpoint()
        with patch("gateforge.ops.drive.delivery_adapter", side_effect=AssertionError("reopened")):
            self.assertEqual(self.drive()["phase"], "VERIFY")
        self.assertEqual(self.coder.calls, 1)

    def test_truncated_checked_handoff_is_manual(self):
        from gateforge.core.model_invocation import pending, summary
        with patch("gateforge.ops.drive.execution.bind_execution", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        self.assert_readable_checkpoint()
        checkpoint = json.loads(pending(self.store, self.run_id)["checkpoint"])
        from copy import deepcopy
        from gateforge.ops.inspection import inventory
        for field in ("source", "native_steps", "meter"):
            broken = deepcopy(checkpoint)
            del broken["verification"][field]
            with self.store.transaction(run_id=self.run_id) as db:
                db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(broken),))
            self.assertEqual(summary(self.store, self.store.get_run(self.run_id))["action"],"MANUAL_REQUIRED")
            self.assertEqual(inventory(self.state,details=True)[2][self.run_id][-1]["action"],"MANUAL_REQUIRED")
        checkpoint["verification"]["completed"] = False
        with self.store.transaction(run_id=self.run_id) as db:
            db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(checkpoint),))
        self.assertEqual(summary(self.store, self.store.get_run(self.run_id))["action"],"MANUAL_REQUIRED")
        checkpoint["verification"]["completed"] = True
        checkpoint["handoff"] = {"run_id":self.run_id}
        with self.store.transaction(run_id=self.run_id) as db:
            db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(checkpoint),))
        self.assertEqual(summary(self.store, self.store.get_run(self.run_id))["action"],"MANUAL_REQUIRED")
        self.assertEqual(self.coder.calls, 1)

    def test_ac77_prepared_but_not_dispatched(self):
        from gateforge.core.model_invocation import Attempt, pending
        with patch.object(Attempt, "dispatch", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        self.assert_readable_checkpoint()
        self.assertEqual(pending(self.store, self.run_id)["state"], "PREPARED")
        self.assertEqual(self.coder.calls, 0)
        self.assertTrue(self.drive()["ok"])
        self.assertEqual(self.coder.calls, 1)

    def test_ac45_48_78_82_crash_before_session_id(self):
        from gateforge.core.model_invocation import pending
        with patch.object(self.coder, "invoke", side_effect=LostProcess) as spy:
            with self.assertRaises(LostProcess):
                self.drive()
            for _ in range(3):
                result = resume_run_pipeline(run_id=self.run_id, state_root=self.state)
                self.assertTrue(result["needs_probe"])
                self.assertEqual(result["model_invocation"]["action"], "MANUAL_REQUIRED")
                self.assertFalse(self.drive()["ok"])
            self.assertEqual(spy.call_count, 1)
        self.assertEqual(pending(self.store, self.run_id)["state"], "DISPATCHED")

    def test_ac46_79_result_before_receipt(self):
        from gateforge.core.model_invocation import Attempt, pending
        with patch.object(Attempt, "receipt", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        row = pending(self.store, self.run_id)
        self.assertEqual(row["state"], "RESULT")
        self.assertNotIn("Task contract", row["checkpoint"])
        self.assertEqual(self.drive()["phase"], "VERIFY")
        self.assertEqual(self.coder.calls, 1)
        receipt, = self.store.list_receipts(self.run_id, "model_verification")
        self.assertEqual(receipt["payload"]["invocation_id"], row["attempt_id"])

    def test_ac47_timeout_is_not_permission_to_retry(self):
        from dataclasses import replace
        from gateforge.core.model_invocation import pending
        original = self.coder.invoke
        def timeout(**kw):
            return replace(original(**kw), timed_out=True, exit_code=124)
        with patch.object(self.coder, "invoke", timeout):
            self.assertFalse(self.drive()["ok"])
            self.assertEqual(pending(self.store, self.run_id)["state"], "UNKNOWN")
            self.assertFalse(self.drive()["ok"])
        self.assertEqual(self.coder.calls, 1)
        self.assertTrue((Path(self.store.get_run(self.run_id)["worktree_path"]) / "app.py").exists())

    def test_ac80_crash_before_commit_receipt(self):
        from gateforge.core.model_invocation import Attempt
        import subprocess
        advance = Attempt.advance
        def interrupt(attempt, expected, state, **kwargs):
            if state == "COMMITTED":
                raise LostProcess()
            advance(attempt, expected, state, **kwargs)
        with patch.object(Attempt, "advance", interrupt):
            with self.assertRaises(LostProcess):
                self.drive()
        wt = Path(self.store.get_run(self.run_id)["worktree_path"])
        def head():
            return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt)
        before = head()
        self.assertTrue(self.drive()["ok"])
        self.assertEqual(head(), before)
        self.assertEqual(self.coder.calls, 1)
        self.assertEqual(len(self.store.get_contracts(self.run_id, "execution_handoff.v1")), 1)

    def test_ac80_crash_after_binding_does_not_repeat_checks(self):
        from gateforge.core.fsm import RunStateMachine
        with patch.object(RunStateMachine, "submit_handoff", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        with patch("gateforge.ops.drive.run_local_checks", side_effect=AssertionError("repeated checks")):
            self.assertTrue(self.drive()["ok"])
        self.assertEqual(self.coder.calls, 1)
        self.assertEqual(len(self.store.list_receipts(self.run_id, "execution_binding")), 1)

    def test_ac50_96_takeover_before_commit(self):
        from gateforge.ops import orchestrator
        original = orchestrator._commit_worktree_changes
        def lose_owner(*args, **kwargs):
            self.store.update_run_cas(self.run_id, 1, increment_epoch=True, status="TAKEN_OVER")
            return original(*args, **kwargs)
        with patch.object(orchestrator, "_commit_worktree_changes", lose_owner):
            self.assertFalse(self.drive()["ok"])
        run = self.store.get_run(self.run_id)
        self.assertEqual(run["status"], "TAKEN_OVER")
        self.assertFalse(self.store.get_contracts(self.run_id, "execution_handoff.v1"))
        self.assertTrue(resume_run_pipeline(run_id=self.run_id, state_root=self.state)["needs_probe"])

    def test_ac97_expired_lease_stops_before_staging(self):
        import subprocess
        from gateforge.ops import orchestrator
        original = orchestrator._commit_worktree_changes
        def lose_lease(*args, **kw):
            with self.store.transaction() as conn:
                conn.execute("UPDATE locks SET expires_mono=0 WHERE lock_key=?", ("drive:" + self.run_id,))
            return original(*args, **kw)
        with patch.object(orchestrator, "_commit_worktree_changes", lose_lease):
            result = self.drive()
        self.assertFalse(result["ok"])
        wt = Path(self.store.get_run(self.run_id)["worktree_path"])
        self.assertFalse(subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=wt))
        self.assertTrue(subprocess.check_output(["git", "diff", "--name-only"], cwd=wt))
        self.assertFalse(self.store.get_contracts(self.run_id, "execution_handoff.v1"))

    def test_ac51_changed_prompt_cannot_claim_same_slot(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.core.model_invocation import Attempt
        from gateforge.ops.execution import guard_tx
        self.assertTrue(self.drive()["ok"])
        run = self.store.get_run(self.run_id)
        def claim(prompt):
            return Attempt.prepare(self.store, run, "slot:auditor", {"prompt": prompt},
                                   lambda conn: guard_tx(conn, run, "VERIFY"))
        first = claim("a")
        self.assertEqual(first.attempt_id, claim("a").attempt_id)
        with self.assertRaises(TransitionError):
            claim("b")

    def test_ac44_81_two_processes_one_recovery(self):
        import multiprocessing
        from gateforge.core.model_invocation import Attempt
        with patch.object(Attempt, "dispatch", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        ctx = multiprocessing.get_context("spawn")
        rendezvous = ctx.Barrier(2)
        counter = ctx.Value("i", 0)
        workers = [ctx.Process(target=_contend, args=(self.state, self.cfg, rendezvous, counter)) for _ in range(2)]
        for proc in workers:
            proc.start()
        for proc in workers:
            proc.join(30)
            self.assertEqual(proc.exitcode, 0)
        self.assertEqual(counter.value, 1)
        self.assertEqual(len(self.store.get_contracts(self.run_id, "execution_handoff.v1")), 1)

    def test_ac98_99_upgrade_backup_and_legacy_fence(self):
        import sqlite3
        from contextlib import closing
        from gateforge.core.model_invocation import pending
        from gateforge.core.wal import ExternalWAL
        legacy = self.state / "legacy.db"
        with closing(self.store._connect()) as source, closing(sqlite3.connect(legacy)) as copy:
            source.backup(copy)
            copy.execute("DROP TABLE model_invocations")
            copy.execute("PRAGMA user_version=0")
        before = legacy.read_bytes()
        self.assertIsNone(pending(ControlPlaneStore(legacy, read_only=True), self.run_id))
        self.assertEqual(before, legacy.read_bytes())
        upgraded = ControlPlaneStore(legacy)
        snapshot, = self.state.glob("legacy.db.pre-invocations-*")
        with closing(sqlite3.connect(snapshot)) as backup:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(snapshot.stat().st_mode & 0o077, 0)
        self.assertEqual(upgraded.get_run(self.run_id), self.store.get_run(self.run_id))
        self.assertEqual(upgraded.get_run(self.run_id), ControlPlaneStore(snapshot, read_only=True).get_run(self.run_id))
        with patch.object(self.coder, "invoke", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                self.drive()
        self.assertEqual(len(ExternalWAL(self.store).list_manual_required(self.run_id)), 1)
        with closing(sqlite3.connect(legacy)) as db:
            db.execute("PRAGMA user_version=22")
        with self.assertRaises(RuntimeError):
            ControlPlaneStore(legacy)


    def test_ac49_confirmed_quota_error_cannot_leave_go(self):
        from offline_adapters import allow_recorded_opencode
        allow_recorded_opencode(self)
        from gateforge.adapters.base import EngineInvocationResult
        from gateforge.ops.orchestrator import run_delivery_pipeline
        from unittest.mock import Mock
        cfg_path = self.cfg / "models.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["pools"]["go"] = {"engine": "cli", "provider": "opencode", "allowed_data_tiers": ["private"]}
        cfg["slots"]["slot:coder"] = {"pool": "go", "model": "opencode-go/deepseek-v4.1-flash",
                                      "effort": "high", "fallback_pools": [{"pool": "primary_coder", "model": "gpt"}]}
        cfg_path.write_text(json.dumps(cfg))
        path = self.cfg / "profiles/proj-drive.json"
        profile = json.loads(path.read_text())
        profile["allowed_providers"].append("opencode")
        path.write_text(json.dumps(profile))
        model = cfg["slots"]["slot:coder"]["model"]
        primary, fallback = Mock(engine_name="opencode_cli"), Mock()
        primary.invoke.return_value = EngineInvocationResult(
            exit_code=1, stderr="quota exceeded", stdout="", actual_model=model, declared_model=model,
            session_id="ses_local", evidence_source="native_assistant_message",
            native_steps=({"message_id":"m","provider":"opencode-go","model":"deepseek-v4.1-flash",
                           "variant":"high","finish":"stop"},),
            cleanup_receipt={"reaped":True,"process_group_terminated":True})
        result = run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="limit", run_id="limit",
                                       state_root=self.state, config_root=self.cfg, adapter_override=primary,
                                       fallback_adapter_override=fallback)
        primary.invoke.assert_called_once()
        fallback.invoke.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertNotIn("pool_switch", result)

    def test_ac80_run_to_drive_same_commit(self):
        from gateforge.ops.orchestrator import run_delivery_pipeline
        with patch("gateforge.ops.orchestrator._collect_git_facts", side_effect=LostProcess):
            with self.assertRaises(LostProcess):
                run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="origin", run_id="initial",
                                      state_root=self.state, config_root=self.cfg, adapter_override=self.coder)
        self.run_id = "initial"
        self.assertEqual(self.drive()["phase"], "VERIFY")
        self.assertEqual(self.coder.calls, 1)

    def test_ambiguous_check_completion_not_repeated(self):
        with patch("gateforge.ops.drive.run_local_checks", side_effect=LostProcess) as checks:
            with self.assertRaises(LostProcess):
                self.drive()
            self.assertFalse(self.drive()["ok"])
            self.assertEqual(checks.call_count, 1)
        self.assertEqual(self.coder.calls, 1)


    def test_ac98_99_active_legacy_review_never_redispatches(self):
        from contextlib import closing
        from gateforge.core.fsm import TransitionError
        from gateforge.core.wal import ExternalWAL

        self.assertTrue(self.drive()["ok"])
        cid = self.store.get_run(self.run_id)["active_candidate_id"]
        self.store.add_receipt(self.run_id, 1, "model_verification",
                               {"slot": "slot:auditor", "verified": True}, candidate_id=cid)
        saved = self.store.list_receipts(self.run_id)
        self.store.create_run(run_id="old", project_id="proj-drive", repo_id="github:demo/proj-drive",
                              phase="IMPLEMENT", status="RUNNING", track="standard")
        with closing(self.store._connect()) as db:
            db.execute("DROP TABLE model_invocations")
            db.execute("PRAGMA user_version=0")
        for _ in range(2):
            with self.assertRaises(TransitionError):
                self.verify()
            self.assertFalse(self.drive()["ok"])
            for rid in (self.run_id, "old"):
                barrier, = ExternalWAL(self.store).list_manual_required(rid)
                self.assertEqual(barrier["op_type"], "legacy_model_v0")
        self.assertEqual(self.store.list_receipts(self.run_id), saved)
        self.assertEqual(self.reviewer.calls, 0)


    def test_structured_unknown_overrules_success_and_cleanup(self):
        from dataclasses import replace
        from gateforge.core.model_invocation import pending, uncertain
        from gateforge.adapters.base import EngineInvocationResult
        for code in (0, 1):
            for reason in ("timeout", "unknown_external_side_effect"):
                result = EngineInvocationResult(
                    code, "", "", "test", "test", exit_reason=reason,
                    cleanup_receipt={"reaped": True, "process_group_terminated": True})
                self.assertTrue(uncertain(result))
        self.drive()
        original = self.reviewer.invoke
        with patch.object(self.reviewer, "invoke", lambda **kw: replace(original(**kw), exit_reason="timeout")):
            with self.assertRaises(RuntimeError):
                self.verify()
        self.assertEqual(pending(self.store, self.run_id)["state"], "UNKNOWN")
        with self.assertRaises(RuntimeError):
            self.verify()
        self.assertEqual(self.reviewer.calls, 1)

    def test_structured_timeout_cannot_claim_fallback_or_commit(self):
        from unittest.mock import Mock
        from gateforge.adapters.base import EngineInvocationResult
        from gateforge.core.model_invocation import pending
        from gateforge.ops.orchestrator import run_delivery_pipeline

        cfg_path = self.cfg / "models.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["pools"]["fallback"] = cfg["pools"]["primary_coder"]
        cfg["slots"]["slot:coder"]["fallback_pool"] = "fallback"
        cfg_path.write_text(json.dumps(cfg))
        for code, reason in ((1, "timeout"), (0, "unknown_external_side_effect")):
            adapter, fallback = Mock(engine_name="codex_cli"), Mock()
            adapter.invoke.return_value = EngineInvocationResult(
                code, "", "", "gpt-coder", "gpt-coder", exit_reason=reason,
                cleanup_receipt={"reaped": True, "process_group_terminated": True})
            result = run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="conflict",
                                           run_id=reason, state_root=self.state, config_root=self.cfg,
                                           adapter_override=adapter, fallback_adapter_override=fallback)
            self.assertFalse(result["ok"])
            adapter.invoke.assert_called_once()
            fallback.invoke.assert_not_called()
            self.assertEqual(pending(self.store, reason)["state"], "UNKNOWN")
            self.assertFalse(self.store.get_contracts(reason, "execution_handoff.v1"))

    def test_dirty_check_cannot_be_restored_as_checked(self):
        from gateforge.core.model_invocation import pending
        def dirty(**args):
            (args["cwd"] / "unexpected").write_text("modified by check")
            return []
        with patch("gateforge.ops.drive.run_local_checks", dirty):
            self.assertFalse(self.drive()["ok"])
        self.assertEqual(pending(self.store, self.run_id)["state"], "CHECKING")
        (Path(self.store.get_run(self.run_id)["worktree_path"]) / "unexpected").unlink()
        self.assertFalse(self.drive()["ok"])
        self.assertFalse(self.store.get_contracts(self.run_id, "execution_handoff.v1"))


def _contend(state, cfg, rendezvous, counter):
    class CountingCoder(_StubCoderAdapter):
        def invoke(self, **kw):
            with counter.get_lock():
                counter.value += 1
            return super().invoke(**kw)
    rendezvous.wait(timeout=15)
    drive_run_pipeline(run_id="offline", state_root=state, config_root=cfg, until="implement",
                       coder_adapter_override=CountingCoder())
