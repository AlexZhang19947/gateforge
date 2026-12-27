"""M3a uses disposable databases only. No hosted service, account or OpenCode CLI."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from gateforge.cli import main
from gateforge.core.model_invocation import Attempt, digest
from gateforge.core.store import ControlPlaneStore


def seed_ledger(root, state="UNKNOWN", *, cap=1, verified=False):
    from legacy_probe import LegacyStore
    store = LegacyStore(root / "state.db")
    policy = dict(account_ref="b"*64, workspace_ref="a"*64, runtime_id="synthetic", max_in_flight=cap)
    slot = dict(model="opencode-go/deepseek-v4.1-flash", provider_id="opencode-go",
                model_id="deepseek-v4.1-flash", effort="high", subscription_policy=policy)
    route = {"frozen_slots": {"slot:coder": slot}}
    if verified:
        from gateforge.routing.policy import build_frozen_routing_snapshot
        route = build_frozen_routing_snapshot(models_cfg={
            "pools":{"go":{"provider":"opencode-go","family":"deepseek","subscription_policy":policy}},
            "slots":{"slot:coder":{"pool":"go","model":slot["model"],"effort":"high"}}},
            profile={"project_id":"PRIVATE_MARKER","data_tier":"public"},track="standard")
        slot = route["frozen_slots"]["slot:coder"]
        policy = slot["subscription_policy"]
    run = store.create_run(run_id="probe_"+"d"*64, project_id="PRIVATE_MARKER", repo_id="synthetic:probe",
                           phase="IMPLEMENT", track="standard", status="RUNNING",
                           routing_snapshot=route)
    if state == "NO_ATTEMPT":
        return None
    attempt = Attempt.prepare(store, run, "slot:coder", {"binding": "d"*64}, lambda conn: None)
    if state != "PREPARED":
        attempt.advance("PREPARED", "DISPATCHED")
        proof = {}
        if verified:
            proof["verification"] = {
                "source":"native_assistant_message", "identity_status":"VERIFIED", "verified":True,
                "actual_model":slot["model"], "session_id":"ses_synthetic",
                "completed":True, "invocation_id":attempt.attempt_id, "request_id":attempt.request_id,
                "slot":"slot:coder", "track":"standard", "declared_model":slot["model"], "requested_variant":"high",
                "native_steps":[{"model":slot["model_id"], "provider":"opencode-go", "variant":"high",
                                 "finish":"stop", "message_id":"msg_synthetic"}],
                "observed_events":{"step_start":1},
                "meter":{"schema":"meter.v1","status":"PARTIAL","steps":1,"duplicates":0,
                         "groups":{"primary":{"steps":1,"kind":"delta","input":3,"provider_usd":None}},
                         "events":{"step_start":1},"tokens":{"input":3},"provider_usd":None},
                "runtime":{**policy, "binding":"d"*64, "mode":"probe", "service":"standalone",
                           "expires_at":attempt.read()[1]["started_ns"]//10**9+1800}}
        attempt.advance("DISPATCHED", "UNKNOWN" if state == "UNKNOWN" else "RESULT", **proof)
    if state == "CHECKING":
        attempt.advance("RESULT", "COMMITTING")
        attempt.advance("COMMITTING", "COMMITTED")
        attempt.advance("COMMITTED", "CHECKING")
    return attempt


def native(path, *, empty=False):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY,version TEXT,parent_id TEXT,time_suspended INTEGER,
                doorbell INTEGER,time_idle INTEGER,time_busy INTEGER,resume_attempts INTEGER,model TEXT);
            INSERT INTO session_v2 VALUES ('PRIVATE_MARKER','2.6.7',NULL,1,0,NULL,1,0,
                '{"providerID":"opencode-go","id":"deepseek-v4.1-flash","variant":"high"}');
            CREATE TABLE session_message(session_id TEXT,type TEXT,data TEXT);
            INSERT INTO session_message VALUES ('PRIVATE_MARKER','user','PRIVATE_BODY');
            CREATE TABLE session_inbox(session_id TEXT);
            CREATE TABLE job(session_id TEXT,status TEXT);
            CREATE TABLE automation(id TEXT);
        """)
        if empty:
            conn.executescript("DELETE FROM session_v2; DELETE FROM session_message;")
    path.chmod(0o600)


class InspectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.attempt = seed_ledger(self.root)
        self.db = self.root / "native.db"
        native(self.db)

    def inspect(self, *flags, key=None, code=0):
        def contents():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir() if p.is_file()}
        before = contents()
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream), patch("subprocess.Popen") as launch, \
             patch("socket.socket") as network, patch.object(ControlPlaneStore, "_init_schema") as migration:
            actual = main(["--state-root", str(self.root), "invocation", "inspect",
                           key or self.attempt.attempt_id, *map(str, flags)])
        self.assertEqual(before, contents())
        for spy in (launch, network, migration):
            spy.assert_not_called()
        value = stream.getvalue()
        self.assertEqual(actual, code, value[:120])
        for private in ("PRIVATE_MARKER", "PRIVATE_BODY", str(self.root), self.attempt.run_id,
                        self.attempt.request_id, self.attempt.attempt_id, "a"*64, "b"*64):
            self.assertNotIn(private, value)
        return json.loads(value)

    def test_m2_suspended_session_keeps_block(self):
        result = self.inspect("--native-snapshot", self.db)
        self.assertEqual(result["execution_state"], "UNKNOWN")
        self.assertEqual(result["resolution_state"], "STILL_UNRESOLVED")
        self.assertEqual(result["native"]["claim"], "PRESENT")
        self.assertEqual(result["native"]["resume_attempts"], 0)
        self.assertTrue(result["ledger"]["consistent"])
        self.assertFalse(result["capacity_released"])
        self.assertFalse(result["may_redispatch"])
        self.assertIsNone(result["incremental_cash_usd"])

    def test_missing_key_reference_and_unknown_native(self):
        result = self.inspect(key=digest(self.attempt.attempt_id))
        self.assertEqual(result["native"]["status"], "NOT_SUPPLIED")
        self.assertEqual(result["action"], "MANUAL_REQUIRED")
        self.assertEqual(result["origin"], "UNVERIFIED")
        self.assertEqual(self.inspect(key="PRIVATE_MARKER", code=1)["reason"], "ATTEMPT_NOT_FOUND")

    def test_snapshot_rejects_unknown_version_and_ambiguous_association(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("UPDATE session_v2 SET version='unrecognized';")
        self.assertEqual(self.inspect("--native-snapshot", self.db)["native"]["status"], "UNSUPPORTED_VERSION")
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("INSERT INTO session_v2(id,parent_id) VALUES('another','child');")
        self.assertEqual(self.inspect("--native-snapshot", self.db)["native"]["status"], "AMBIGUOUS")

    def test_queue_and_automation_block_without_claim(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                UPDATE session_v2 SET time_suspended=NULL,doorbell=1,time_idle=2;
                INSERT INTO job VALUES ('child','running');
                INSERT INTO session_inbox VALUES ('child');
                INSERT INTO automation VALUES ('other');
            """)
        facts = self.inspect("--native-snapshot", self.db)["native"]
        self.assertEqual(facts["recovery_risk"], "PRESENT")
        self.assertEqual([facts[k] for k in ("jobs", "queued", "automations")], [1, 1, 1])
        self.assertTrue(facts["wake_pending"])

    def test_missing_or_damaged_evidence_never_initializes_a_db(self):
        with closing(sqlite3.connect(self.root / "state.db")) as db:
            db.executescript("UPDATE model_invocations SET checkpoint='PRIVATE_BODY';")
        self.assertEqual(self.inspect(code=1)["reason"], "EVIDENCE_UNSTABLE")
        with tempfile.TemporaryDirectory() as tmp:
            self.root = Path(tmp)
            self.assertEqual(self.inspect(code=1)["reason"], "EVIDENCE_UNSTABLE")
            self.assertEqual(list(self.root.iterdir()), [])

    def test_unstable_wal_journal_paths_and_views(self):
        alias = self.root / "alias"
        alias.symlink_to(self.db)
        parent = self.root / "parent"
        parent.symlink_to(self.root, target_is_directory=True)
        for source in (alias, parent / self.db.name, self.root / "missing"):
            self.assertEqual(self.inspect("--native-snapshot", source, code=1)["reason"], "EVIDENCE_UNSTABLE")
        for suffix in ("-wal", "-journal"):
            sidecar = self.root / (self.db.name + suffix)
            sidecar.write_bytes(b"unmerged")
            sidecar.chmod(0o600)
            self.assertEqual(self.inspect("--native-snapshot", self.db, code=1)["reason"], "EVIDENCE_UNSTABLE")
            sidecar.unlink()
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("DROP TABLE automation; CREATE VIEW automation AS SELECT data FROM session_message;")
        self.assertEqual(self.inspect("--native-snapshot", self.db, code=1)["reason"], "EVIDENCE_UNSTABLE")

    def test_swap_while_reading_invalidates_even_a_complete_result(self):
        from gateforge.core.snapshot import UnstableSnapshot, snapshot
        from gateforge.core.native_snapshot import NATIVE_TABLES
        with self.assertRaises(UnstableSnapshot):
            with snapshot(self.db, NATIVE_TABLES, private=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM automation").fetchone()[0], 0)
                self.db.rename(self.root / "old.db")
                native(self.db)

    def test_authorizer_denies_raw_bodies_and_private_tables(self):
        from gateforge.core.snapshot import snapshot
        from gateforge.core.native_snapshot import NATIVE_TABLES
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE unrelated(value TEXT)")
        with snapshot(self.db, NATIVE_TABLES, private=True) as db:
            for sql in ("SELECT data FROM session_message", "SELECT * FROM unrelated",
                        "UPDATE session_v2 SET doorbell=0", "ATTACH ':memory:' AS foreign_db"):
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql)

    def test_legacy_reads_do_not_open_git_or_writable_store(self):
        rid = self.attempt.run_id
        for args, code in ((["status"], 0), (["status","--reconcile"], 0),
                           (["usage",rid], 0), (["resume",rid], 1)):
            with self.subTest(cmd=args[0]):
                out = io.StringIO()
                with patch.object(ControlPlaneStore, "_connect", side_effect=AssertionError("non-snapshot")), \
                     patch("subprocess.Popen", side_effect=AssertionError("process")), \
                     patch("gateforge.ops.reconcile.is_pid_alive", side_effect=AssertionError("PID")), \
                     redirect_stdout(out), redirect_stderr(out):
                    self.assertEqual(main(["--state-root", str(self.root), *args]), code)
                self.assertNotIn("PRIVATE_MARKER", out.getvalue())
                self.assertNotIn(rid, out.getvalue())
                self.assertIn("MANUAL_REQUIRED", out.getvalue())

    def test_inconsistent_fence_and_checkpoint_cannot_imply_clearance(self):
        with closing(sqlite3.connect(self.root / "state.db")) as db:
            db.executescript("UPDATE wal_ops SET state='CONFIRMED';")
        result = self.inspect()
        self.assertFalse(result["ledger"]["manual_fence"])
        self.assertFalse(result["ledger"]["consistent"])
        self.assertFalse(result["capacity_released"])

    def test_stale_frozen_scope_is_not_free_capacity(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.routing.quota import check_capacity
        with closing(sqlite3.connect(self.root / "state.db")) as db:
            db.executescript("UPDATE model_invocations SET checkpoint='{}';")
        with self.assertRaisesRegex(TransitionError, "GO_SCOPE_UNVERIFIED"):
            check_capacity(self.root, {"workspace_ref":"a"*64, "max_in_flight":2, "runtime_id":"synthetic"})

    def test_plain_channel_and_injected_runner_do_not_open_an_inherited_store(self):
        import os
        from unittest.mock import Mock
        from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
        runner = Mock()
        with patch.dict(os.environ, {"OPENCODE_DB":str(self.db)}), patch("subprocess.Popen") as proc:
            for model in ("opencode/vendor", "opencode-go/deepseek-v4.1-flash"):
                for adapter in (OpenCodeCliAdapter(), OpenCodeCliAdapter(runner=runner)):
                    with self.assertRaisesRegex(RuntimeError, "ISOLATION_REQUIRED|BINDING_REQUIRED"):
                        adapter.invoke(cwd=str(self.root), prompt="offline", model=model, effort="high")
        runner.assert_not_called()
        proc.assert_not_called()

    def test_reserved_run_id_cannot_reach_worktree_or_hooks(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.ops.orchestrator import run_delivery_pipeline
        from gateforge.ops.drive import drive_run_pipeline
        from gateforge.ops.verify_and_pr import run_independent_verify
        options = dict(state_root=self.root, run_id=self.attempt.run_id)
        with patch("subprocess.Popen") as proc, patch("gateforge.ops.orchestrator.claim_github_issue") as claim:
            for fn, extras in ((run_delivery_pipeline, dict(project_id="demo", goal="test")),
                               (drive_run_pipeline, {}), (run_independent_verify, dict(repo_path=self.root))):
                with self.assertRaisesRegex(TransitionError, "PROBE_RUN_RESERVED"):
                    fn(**options, **extras)
        proc.assert_not_called()
        claim.assert_not_called()
        self.assertFalse((self.root / "model-locks").exists())

    def test_same_process_writer_not_disturbed(self):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            result = self.inspect("--native-snapshot", self.db, code=1)
            self.assertEqual(result["reason"], "EVIDENCE_UNSTABLE")
            self.assertTrue(writer.in_transaction)
            writer.rollback()

    def test_active_writer_in_another_process_blocks_snapshot(self):
        import subprocess
        import sys
        # This is an instrumented SQLite writer, never an OpenCode executable.
        script = ("import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN IMMEDIATE'); "
                  "print('ready',flush=True); sys.stdin.readline(); db.rollback(); db.close()")
        with subprocess.Popen([sys.executable, "-B", "-c", script, str(self.db)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                self.assertEqual(self.inspect("--native-snapshot", self.db, code=1)["reason"], "EVIDENCE_UNSTABLE")
            finally:
                child.communicate(input="done\n", timeout=10)

    def test_hidden_columns_may_not_substitute_private_fields(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                DROP TABLE session_message;
                CREATE TABLE session_message(session_id TEXT, data TEXT,
                        type TEXT GENERATED ALWAYS AS (data) VIRTUAL);
            """)
        self.assertEqual(self.inspect("--native-snapshot", self.db, code=1)["reason"], "EVIDENCE_UNSTABLE")

    def test_legacy_claim_is_only_a_hint(self):
        self.assertEqual(self.inspect()["legacy_claim"]["status"], "ABSENT")
        path = self.root / "probe.claim"
        path.touch(mode=0o600)
        path.write_text("d" * 40)
        report = self.inspect()
        self.assertEqual(report["legacy_claim"]["status"], "UNVERIFIED")
        self.assertFalse(report["can_resolve"])
        path.write_text("PRIVATE_BODY")
        self.inspect(code=1)

    def test_scope_and_slot_conflict_block_before_inspection(self):
        from gateforge.routing.quota import check_capacity
        from gateforge.core.fsm import TransitionError
        other = {"workspace_ref": "e"*64, "max_in_flight": 2, "runtime_id": "independent"}
        check_capacity(self.root, other)
        with self.assertRaisesRegex(TransitionError, "GO_RUNTIME_SCOPE_CONFLICT"):
            check_capacity(self.root, dict(other, runtime_id="synthetic"))
        with self.attempt.store.transaction() as db:
            data = json.loads(db.execute("SELECT checkpoint FROM model_invocations").fetchone()[0])
            data["allowance"]["workspace_ref"] = other["workspace_ref"]
            db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(data),))
        with self.assertRaisesRegex(TransitionError, "GO_SCOPE_UNVERIFIED"):
            check_capacity(self.root, other)

    def test_unbound_override_is_never_called(self):
        from unittest.mock import Mock
        from gateforge.ops.orchestrator import delivery_adapter
        from gateforge.ops.discuss import _make_adapter
        fake = Mock()
        for provider in ("opencode", "opencode-go"):
            slot = {"provider": provider, "model": provider + "/offline"}
            with self.assertRaisesRegex(RuntimeError, "ISOLATION_REQUIRED|BINDING_REQUIRED"):
                delivery_adapter(slot, self.root, self.root, "demo", "slot:coder", fake)
            with self.assertRaisesRegex(RuntimeError, "ISOLATION_REQUIRED"):
                _make_adapter(factory=fake, participant=slot, repo_path=None, state_root=self.root)
        with self.assertRaisesRegex(RuntimeError, "ISOLATION_REQUIRED"):
            _make_adapter(factory=fake, participant={"declared_model":"opencode-go/other",
                                                     "provider_id":"opencode-go"},
                          repo_path=None, state_root=self.root)
        fake.assert_not_called()

    def test_unknown_control_schema_is_not_a_v1_ledger(self):
        with closing(sqlite3.connect(self.root / "state.db")) as db:
            db.execute("PRAGMA user_version=999")
        self.assertEqual(self.inspect(code=1)["reason"], "EVIDENCE_UNSTABLE")

    def test_idle_child_is_still_a_native_hazard(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.core.native_snapshot import require_quiescent_native
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                UPDATE session_v2 SET time_idle=2, time_suspended=NULL;
                INSERT INTO session_v2 VALUES('child','2.6.7','PRIVATE_MARKER',NULL,0,2,1,0,'{}');
            """)
        result = self.inspect("--native-snapshot", self.db)
        self.assertEqual(result["native"]["children"], 1)
        self.assertEqual(result["native"]["recovery_risk"], "PRESENT")
        with self.assertRaisesRegex(TransitionError, "NATIVE_RECOVERY_UNRESOLVED"):
            require_quiescent_native(self.db)

    def test_incomplete_probe_holds_across_project_names(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.routing.quota import check_capacity
        for state in ("PREPARED", "RESULT", "CHECKING", "NO_ATTEMPT"):
            root = self.root / state
            seed_ledger(root, state)
            with self.subTest(state=state), self.assertRaisesRegex(TransitionError, "PROBE_ALREADY_REGISTERED"):
                check_capacity(root, {"workspace_ref":"a"*64, "max_in_flight":2, "runtime_id":"synthetic"})

    def test_route_and_allowance_rewrite_cannot_hide_unknown(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.routing.quota import check_capacity
        with self.attempt.store.transaction() as db:
            route = json.loads(db.execute("SELECT routing_snapshot_json FROM runs").fetchone()[0])
            raw = json.loads(db.execute("SELECT checkpoint FROM model_invocations").fetchone()[0])
            route["frozen_slots"]["slot:coder"]["subscription_policy"].update(
                runtime_id="moved", workspace_ref="e"*64)
            raw["allowance"]["workspace_ref"] = "e"*64
            db.execute("UPDATE runs SET routing_snapshot_json=?", (json.dumps(route),))
            db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(raw),))
        with self.assertRaisesRegex(TransitionError, "GO_SCOPE_UNVERIFIED"):
            check_capacity(self.root, {"workspace_ref":"a"*64, "max_in_flight":1, "runtime_id":"synthetic"})

    def test_mixed_snapshot_no_live_callbacks_or_route_dump(self):
        from gateforge.ops.reconcile import reconcile_runs_readonly
        self.attempt.store.create_run(run_id="ordinary", project_id="demo", repo_id="local:demo",
                                      phase="IMPLEMENT", track="standard", status="RUNNING",
                                      routing_snapshot={"sensitive": "PRIVATE_MARKER"})
        def forbidden(*args, **kwargs):
            self.fail("mixed inspection launched external checks")
        with patch.object(ControlPlaneStore, "_connect", side_effect=forbidden):
            result = reconcile_runs_readonly(state_root=self.root, worktree_inspector=forbidden,
                                             pid_alive_fn=forbidden, external_probe_fn=forbidden)
            self.assertEqual(result["total_runs"], 2)
            self.assertNotIn("PRIVATE_MARKER", json.dumps(result))
            self.assertNotIn(str(self.root), json.dumps(result))
            for cmd in (["status"], ["status", "--reconcile"]):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(main(["--state-root", str(self.root), *cmd]), 0)
                self.assertNotIn("PRIVATE_MARKER", out.getvalue())
                self.assertNotIn(str(self.root), out.getvalue())

    def test_old_schema_business_status_remains_available(self):
        with self.attempt.store.transaction() as db:
            db.execute("DROP TABLE model_invocations")
            db.execute("PRAGMA user_version=0")
        from gateforge.ops.inspection import probe_index
        # A damaged legacy probe is never treated as ordinary. Check a true
        # pre-invocation snapshot separately.
        from gateforge.core.fsm import TransitionError
        with self.assertRaisesRegex(TransitionError, "EVIDENCE_UNSTABLE"):
            probe_index(self.root)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ControlPlaneStore(root / "state.db")
            store.create_run(run_id="ordinary", project_id="demo", repo_id="local:demo",
                             phase="IMPLEMENT", track="standard", status="RUNNING")
            with store.transaction() as db:
                db.execute("DROP TABLE model_invocations")
                db.execute("PRAGMA user_version=0")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--state-root", tmp, "status"]), 0)
            self.assertIn("ordinary", out.getvalue())

    def test_usage_never_suggests_continuing_a_probe(self):
        from gateforge.ops.usage import usage_report
        with self.attempt.store.transaction() as db:
            db.execute("UPDATE model_invocations SET state='RESULT'")
        item, = usage_report(self.root, self.attempt.run_id)["attempts"]
        self.assertEqual(item["action"], "MANUAL_REQUIRED")

    def test_probe_business_effects_are_conflicts(self):
        with self.attempt.store.transaction() as db:
            db.execute("INSERT INTO locks VALUES ('lock',1,?,1,1,2)", (self.attempt.run_id,))
            db.execute("INSERT INTO receipts(run_id,receipt_type,payload_json,created_at) VALUES (?,?,?,?)",
                       (self.attempt.run_id, "unexpected", "{}", "offline"))
        report = self.inspect()
        self.assertFalse(report["ledger"]["consistent"])
        self.assertEqual((report["locks"],report["receipts"]), (1,1))

    def test_protected_root_blocks_external_entrypoints_before_locks(self):
        from unittest.mock import Mock
        from gateforge.core.fsm import TransitionError
        from gateforge.ops.orchestrator import run_delivery_pipeline
        from gateforge.ops.drive import drive_run_pipeline
        from gateforge.ops.verify_and_pr import run_independent_verify
        self.attempt.store.create_run(run_id="ordinary", project_id="demo", repo_id="local:demo",
                                      phase="IMPLEMENT", track="standard", status="READY")
        callback = Mock()
        options = dict(state_root=self.root, run_id="ordinary")
        with patch("subprocess.Popen") as proc, patch("gateforge.ops.drive._acquire_driver_lease") as lease:
            for fn, extras in ((run_delivery_pipeline, dict(project_id="demo", goal="test")),
                               (run_independent_verify, dict(repo_path=self.root))):
                with self.assertRaisesRegex(TransitionError, "GO_ALLOWANCE_UNRESOLVED"):
                    fn(**options, **extras)
            self.assertFalse(drive_run_pipeline(implement_fn=callback, **options)["ok"])
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                self.assertNotEqual(main(["--state-root",str(self.root),"discuss","--topic","offline",
                                          "--verifier","crossproof","--external-authorization","synthetic"]),0)
            self.assertIn("GO_ALLOWANCE_UNRESOLVED",out.getvalue())
            callback.assert_not_called()
            lease.assert_not_called()
            proc.assert_not_called()
        self.assertFalse((self.root / "model-locks").exists())

    def test_external_process_has_no_inherited_database(self):
        from gateforge.adapters.crossproof import _external_process, CrossproofUnavailableError
        with patch("subprocess.Popen") as launch, self.assertRaisesRegex(
                CrossproofUnavailableError, "CROSSPROOF_ISOLATION_REQUIRED"):
            _external_process(["synthetic"], cwd=None, timeout_seconds=1)
        launch.assert_not_called()

    def test_forged_terminal_does_not_clear_any_projection(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.ops.usage import usage_report
        from gateforge.ops.orchestrator import resume_run_pipeline
        from gateforge.routing.quota import check_capacity, check_unscoped_launch
        with self.attempt.store.transaction() as db:
            db.execute("UPDATE model_invocations SET state='APPLIED'")
        for f in (lambda: check_unscoped_launch(self.root),
                  lambda: check_capacity(self.root, {"workspace_ref":"e"*64, "max_in_flight":1, "runtime_id":"other"})):
            with self.assertRaisesRegex(TransitionError, "GO_SCOPE_UNVERIFIED"):
                f()
        self.assertEqual(self.inspect()["action"], "MANUAL_REQUIRED")
        self.assertTrue(resume_run_pipeline(state_root=self.root, run_id=self.attempt.run_id)["blocked_by_manual_wal"])
        self.assertEqual(usage_report(self.root, self.attempt.run_id)["attempts"][0]["action"], "MANUAL_REQUIRED")

    def test_forged_non_go_route_cannot_skip_fence(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.routing.quota import check_unscoped_launch
        with self.attempt.store.transaction() as db:
            cfg = {"frozen_slots":{"slot:coder":{"model":"offline","adapter":"codex_cli"}}}
            db.execute("UPDATE runs SET repo_id='ordinary', routing_snapshot_json=?", (json.dumps(cfg),))
            db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps({"input":{}}),))
        with self.assertRaisesRegex(TransitionError, "GO_SCOPE_UNVERIFIED"):
            check_unscoped_launch(self.root)

    def test_verify_and_drive_refuse_before_cli_migration(self):
        with self.attempt.store.transaction() as db:
            db.execute("PRAGMA user_version=0")
        before = (self.root / "state.db").read_bytes()
        for cmd in ("verify","drive"):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out), patch.object(ControlPlaneStore, "_init_schema") as init:
                self.assertEqual(main(["--state-root",str(self.root),cmd,"ordinary"]), 1)
            self.assertIn("GO_SCOPE_UNVERIFIED", out.getvalue())
            init.assert_not_called()
            self.assertEqual(before, (self.root / "state.db").read_bytes())
            self.assertFalse(list(self.root.glob("*.pre-invocations-*")))

    def test_ambiguous_scope_preserves_positive_risk(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("UPDATE session_v2 SET time_busy=3,time_idle=2,time_suspended=NULL,resume_attempts=1;")
            row = self.inspect("--native-snapshot",self.db,code=1)
            self.assertEqual(row["reason"], "EVIDENCE_UNSTABLE")
        facts = self.inspect("--native-snapshot",self.db)["native"]
        self.assertEqual(facts["recovery_risk"], "PRESENT")
        self.assertEqual(facts["resumed"], 1)
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("INSERT INTO session_v2(id,time_suspended,doorbell) VALUES ('other',1,1);")
        facts = self.inspect("--native-snapshot",self.db)["native"]
        self.assertEqual(facts["status"], "AMBIGUOUS")
        self.assertEqual(facts["claim"], "PRESENT")
        self.assertEqual(facts["wakes"], 1)

    def test_closed_probe_requires_complete_ordered_events(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.ops.inspection import probe_index, inspect_invocation
        from gateforge.ops.orchestrator import resume_run_pipeline
        from gateforge.ops.usage import usage_report
        from gateforge.routing.quota import check_capacity, check_unscoped_launch
        meter_cases = ("meter","meter-title","duplicate","duplicate-type","total","primary","conflict","ambiguous")
        for mutation in (*meter_cases, "expired", "retry", "auxiliary", "checked", "missing-time", "missing-policy", "valid", "repeat", "missing", "swap", "no-proof", "running", "epoch", "other-wal",
                         "wrong-model", "missing-session", "missing-message", "denial", "unreaped"):
            with self.subTest(mutation=mutation):
                root = self.root / mutation
                attempt = seed_ledger(root, "RESULT", verified=mutation != "no-proof")
                rid = attempt.run_id
                attempt.store.update_run_cas(
                    rid, attempt.epoch, expected_phase="IMPLEMENT", status="COMPLETED",
                    pre_commit_check=lambda conn: attempt.advance_tx(conn, "RESULT", "APPLIED"),
                    require_no_blocking_wal=True)
                with attempt.store.transaction() as db:
                    if mutation in (*meter_cases,"expired","retry","auxiliary","checked","missing-time","missing-policy"):
                        ck = json.loads(db.execute("SELECT checkpoint FROM model_invocations").fetchone()[0])
                        proof = ck["verification"]
                        meter = proof["meter"]
                        if mutation in ("meter","meter-title"):
                            meter["groups"]["title"] = {"steps":1}
                            if mutation=="meter":
                                meter["steps"] = 2
                        elif mutation in ("duplicate","duplicate-type"):
                            meter["duplicates"] = 1 if mutation=="duplicate" else False
                        elif mutation == "primary":
                            meter["groups"]["primary"]["steps"] = 2
                        elif mutation == "total":
                            meter["steps"] = 2
                        elif mutation in ("conflict","ambiguous"):
                            meter["status"] = mutation.upper()
                        elif mutation == "expired":
                            proof["runtime"]["expires_at"] = ck["started_ns"]//10**9-1
                        elif mutation == "checked":
                            proof["runtime"]["checked_at"] = 1
                        elif mutation == "missing-time":
                            del ck["started_ns"]
                        elif mutation == "missing-policy":
                            route = json.loads(db.execute("SELECT routing_snapshot_json FROM runs").fetchone()[0])
                            del route["frozen_slots"]["slot:coder"]["subscription_policy"]["min_remaining_pct"]
                            db.execute("UPDATE runs SET routing_snapshot_json=?", (json.dumps(route),))
                            db.execute("UPDATE model_invocations SET fingerprint=?", (
                                digest([route,"synthetic:probe",None,None,ck["input"]]),))
                        else:
                            proof["observed_events"] = {"retry":1,"step_start":2} if mutation=="retry" else {"title":1}
                        db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(ck),))
                    elif mutation in ("wrong-model", "missing-session", "missing-message", "denial", "unreaped"):
                        ck = json.loads(db.execute("SELECT checkpoint FROM model_invocations").fetchone()[0])
                        v = ck["verification"]
                        if mutation == "denial":
                            v["runtime"]["diagnostic"] = "HTTP_REQUEST_DENIED"
                        elif mutation == "unreaped":
                            ck["diagnostic"] = "PROCESS_GROUP_UNRESOLVED"
                        elif mutation == "wrong-model":
                            v["actual_model"] = "other"
                        elif mutation == "missing-session":
                            del v["session_id"]
                        else:
                            del v["native_steps"][0]["message_id"]
                        db.execute("UPDATE model_invocations SET checkpoint=?", (json.dumps(ck),))
                    elif mutation == "running":
                        db.execute("UPDATE runs SET status='RUNNING'")
                    elif mutation == "epoch":
                        db.execute("UPDATE runs SET owner_epoch=2")
                    elif mutation == "other-wal":
                        db.execute("INSERT INTO wal_ops(run_id,owner_epoch,op_type,idempotency_key,state,request_json,"
                                   "created_at,updated_at) VALUES (?,1,'pr_create','other','MANUAL_REQUIRED','{}','a','a')",
                                   (rid,))
                    elif mutation == "repeat":
                        db.execute("UPDATE events SET event_type='MODEL_DISPATCHED' WHERE event_type='MODEL_RESULT'")
                    elif mutation == "missing":
                        db.execute("DELETE FROM events WHERE event_type='MODEL_DISPATCHED'")
                    elif mutation == "swap":
                        db.execute("UPDATE events SET event_type=CASE WHEN event_type='MODEL_RESULT' THEN "
                                   "'MODEL_DISPATCHED' ELSE 'MODEL_RESULT' END WHERE event_type IN "
                                   "('MODEL_DISPATCHED','MODEL_RESULT')")
                valid = mutation == "valid"
                expected = "CLOSED" if valid else "MANUAL_REQUIRED"
                view = inspect_invocation(root, attempt.attempt_id)
                self.assertEqual(view["ledger"]["history_matches"], valid)
                if valid:
                    self.assertNotIn("PROBE_CHAIN_INCOMPLETE", view["gaps"])
                self.assertEqual(view["action"], expected)
                self.assertEqual(probe_index(root)[0][rid]["action"], expected)
                usage = usage_report(root,rid)["attempts"][0]
                self.assertEqual(usage["action"], expected)
                if mutation == "duplicate":
                    self.assertEqual((usage["tokens"]["input"],usage["duplicates"]),(3,1))
                self.assertEqual(resume_run_pipeline(run_id=rid, state_root=root)["blocked_by_manual_wal"], not valid)
                for call in (lambda: check_unscoped_launch(root), lambda: check_capacity(
                        root, {"workspace_ref":"a"*64, "runtime_id":"synthetic", "max_in_flight":1})):
                    if valid:
                        call()
                    else:
                        with self.assertRaisesRegex(TransitionError, "GO_SCOPE_UNVERIFIED"):
                            call()
