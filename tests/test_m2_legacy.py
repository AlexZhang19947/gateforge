"""M2 legacy boundaries use disposable ledgers only."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateforge.contracts.schemas import ContractValidationError
from gateforge.core.fsm import TransitionError
from gateforge.core.model_invocation import Attempt
from gateforge.ops.inspection import inventory
from gateforge.ops.reconcile import reconcile_runs_readonly
import test_acceptance_matrix as matrix


class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.case = matrix.TestAcceptanceMatrixA01ToA29()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.store, self.fsm = self.case.store, self.case.fsm
        self.run = self.case._start_sample_run("sample", enter_implement=True)

    def test_pending_projection_never_reissues_or_hides_siblings(self):
        self.case._start_sample_run("other", enter_implement=True)
        Attempt.prepare(self.store, self.run, "slot:coder", {"format_version":2, "origin":"rehearsal"}, lambda c: None)
        for state, value in (("RESULT", None),("PREPARED", '{"input":{"format_version":2,"origin":"rehearsal"}}'),
                             ("UNKNOWN", '{}'), ("DISPATCHED", '{'), ("RESULT", '{"input":[]}'),
                             ("CHECKING", 'null'), ("RESULT", '{"input":{"format_version":2,"origin":"rehearsal"}}')):
            with self.subTest(state=state, value=value):
                with self.store.transaction(run_id="sample") as conn:
                    if value is None:
                        conn.execute("UPDATE model_invocations SET state='RESULT',checkpoint=CAST(X'FF' AS TEXT)")
                    else:
                        conn.execute("UPDATE model_invocations SET state=?,checkpoint=?", (state,value))
                before = {p.name:p.read_bytes() for p in self.case.tmp.iterdir() if p.is_file()}
                facts = inventory(self.case.tmp, details=True)[2]
                self.assertIsNone(facts["other"][-1])
                info = facts["sample"][-1]
                self.assertFalse(info["may_redispatch"])
                self.assertEqual(info["action"], "MANUAL_REQUIRED")
                runs = reconcile_runs_readonly(state_root=self.case.tmp)["runs"]
                self.assertEqual(len(runs), 2)
                self.assertEqual(next(r["model_invocation"] for r in runs if r["run_id"]=="sample"),info)
                self.assertEqual(before,{p.name:p.read_bytes() for p in self.case.tmp.iterdir() if p.is_file()})

    def test_bad_text_in_mixed_ledger_and_missing_column(self):
        from gateforge.core.model_invocation import summary
        from test_invocation_inspection import seed_ledger
        seed_ledger(self.case.tmp)
        Attempt.prepare(self.store,self.run,"slot:coder",{"origin":"rehearsal"},lambda c: None)
        with self.store.transaction(run_id="sample") as conn:
            conn.execute("UPDATE model_invocations SET checkpoint=CAST(X'FF' AS TEXT) WHERE run_id='sample'")
        self.assertEqual(summary(self.store,self.run)["action"],"MANUAL_REQUIRED")
        masked = inventory(self.case.tmp,details=True)[0]["sample"]
        self.assertEqual(masked["action"],"MANUAL_REQUIRED")
        self.assertFalse(masked["may_redispatch"])
        self.assertNotIn("run_id",masked)

    def test_mixed_missing_projection_columns(self):
        from test_invocation_inspection import seed_ledger
        seed_ledger(self.case.tmp)
        Attempt.prepare(self.store,self.run,"slot:coder",{"origin":"rehearsal"},lambda c: None)
        self.case._start_sample_run("other", enter_implement=True)
        with self.store.transaction(run_id="sample") as conn:
            for column in ("checkpoint","candidate","fingerprint"):
                conn.execute(f"ALTER TABLE model_invocations RENAME COLUMN {column} TO former_{column}")
        before = self.store.db_path.read_bytes()
        items = inventory(self.case.tmp,details=True)[0]
        self.assertTrue({"other","sample"} <= items.keys())
        self.assertEqual(items["sample"]["action"], "MANUAL_REQUIRED")
        self.assertTrue(items["sample"]["capacity_held"])
        self.assertFalse(items["sample"]["may_redispatch"])
        self.assertNotIn("run_id",items["other"])
        self.assertEqual(before,self.store.db_path.read_bytes())

    def test_missing_projection_columns(self):
        Attempt.prepare(self.store,self.run,"slot:coder",{"origin":"rehearsal"},lambda c: None)
        self.case._start_sample_run("other", enter_implement=True)
        with self.store.transaction(run_id="sample") as conn:
            for column in ("checkpoint","candidate","fingerprint"):
                conn.execute(f"ALTER TABLE model_invocations RENAME COLUMN {column} TO former_{column}")
        facts = inventory(self.case.tmp, details=True)[2]
        self.assertIsNone(facts["other"][-1])
        self.assertEqual(facts["sample"][-1]["action"],"MANUAL_REQUIRED")

    def test_previews_never_write_wal_sidecars_or_accept_unknown_versions(self):
        import contextlib
        import io
        from gateforge.cli import main
        for version in (1, 99):
            with self.store.transaction(run_id="sample") as conn:
                conn.execute(f"PRAGMA user_version={version}")
            before = {p.name:p.read_bytes() for p in self.case.tmp.iterdir() if p.is_file()}
            for cmd in ("verify", "open-pr"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    result = main(["--state-root",str(self.case.tmp),cmd,"sample","--dry-run"])
                self.assertEqual(result, int(version == 99), output.getvalue())
            self.assertEqual(before,{p.name:p.read_bytes() for p in self.case.tmp.iterdir() if p.is_file()})

    def test_failed_handback_is_atomic_and_retry_is_idempotent(self):
        taken = self.fsm.takeover("sample", self.run["owner_epoch"], is_executor_stopped_fn=lambda pid: True)
        epoch = taken["owner_epoch"]
        events = self.store.list_events("sample")
        good = self.case._make_handoff("sample",1,epoch,human_authored=True)
        def unchanged():
            self.assertEqual(taken,self.store.get_run("sample"))
            self.assertEqual(events,self.store.list_events("sample"))
            self.assertEqual([],self.store.get_contracts("sample","execution_handoff.v1"))
        for invalid in (dict(human_authored=True,round=1),dict(good,round=2),dict(good,run_id="other"),
                        dict(good,owner_epoch=epoch-1)):
            with self.assertRaises((TransitionError,ContractValidationError)):
                self.fsm.handback("sample",epoch,handoff=invalid)
            unchanged()
        original=self.store._append_event_tx
        def fail(conn,rid,owner,event,payload):
            original(conn,rid,owner,event,payload)
            if event=="HANDOFF_ACCEPTED":
                raise RuntimeError("injected interruption")
        with patch.object(self.store,"_append_event_tx",fail), self.assertRaisesRegex(RuntimeError,"interruption"):
            self.fsm.handback("sample",epoch,handoff=good)
        unchanged()
        from copy import deepcopy
        original_material = deepcopy(good)
        transition = self.fsm.transition
        def mutate(*args, **kwargs):
            good["control_plane_facts"]["changed_files"].append("late")
            return transition(*args, **kwargs)
        with patch.object(self.fsm,"transition",mutate), self.assertRaises(TransitionError):
            self.fsm.handback("sample",epoch,handoff=good)
        unchanged()
        good = original_material
        result=self.fsm.handback("sample",epoch,handoff=good)
        self.assertEqual(result["owner_epoch"],epoch+1)
        self.assertEqual(result["phase"],"VERIFY")
        self.store.append_event("sample", epoch+1, "AUDIT", {})
        self.assertEqual(result,self.fsm.handback("sample",epoch,handoff=good))
        with self.assertRaises(TransitionError):
            self.fsm.handback("sample",epoch,handoff=good,high_risk_paths=["different"])
        self.assertEqual(len(self.store.get_contracts("sample","execution_handoff.v1")),1)
