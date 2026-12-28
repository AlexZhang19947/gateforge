"""Offline accounting, file admission and scope regressions."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gateforge.adapters.orca_host import OrcaHostAdapter
from gateforge.adapters.process_utils import ProcessResult
from gateforge.core.metering import FIELDS
from gateforge.core.model_invocation import Attempt
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.inspection import probe_index
from gateforge.ops.usage import MAX_DOCUMENT_BYTES, usage_report
from gateforge.routing.identity import verify_invocation
from test_engine_adapters import RecordingRunner
from test_invocation_inspection import seed_ledger


class AccountingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_orca_only_attributable_counts_reach_attempt_and_totals(self):
        for i, (metadata, keep) in enumerate((
            ({"session_id":"other"}, False), ({"session_id":None},False),
            ({"session_id":"ours","sessionID":"other"}, False),
            ({"session_id":"ours","requestId":"stale"},False),
            ({"session_id":"ours","request":{"id":"sent","state":"failed"}},False),
            ({"session_id":"ours","state":"running","status":"done"},False),
            ({"session_id":"ours","request":{"id":"sent","state":"done"}},True),
            ({"session_id":"ours","usage":{"input":99,"request_id":"other"}},False),
            ({"session_id":"ours","model":None},True),
            ({"session_id":"ours","model":"different"},True),
            ({"session_id":"ours","request_id":"sent"},True),
            ({"session_id":"ours","missing_request":True},False),
            ({"session_id":"ours","answer":"second answer"},False),
        )):
            with self.subTest(index=i):
                raw = dict(model="test-model",usage={"input":99}, text="answer")
                raw.update(metadata)
                if not raw.pop("missing_request", False) and not any(k in raw for k in ("request", "requestId")):
                    raw["request_id"] = "sent"
                wait = dict(status="done",request_id="sent")
                runner = RecordingRunner([ProcessResult(0,json.dumps(item),"",False) for item in
                    ({"session_id":"ours"},{"request_id":"sent"},wait,{"result":raw})])
                host = OrcaHostAdapter(runner=runner, which_fn=lambda _: "fake")
                slot = dict(model="test-model",provider="host_runtime",engine="host",effort="high")
                store = ControlPlaneStore(self.root/"state.db")
                run = store.create_run(run_id=f"run-{i}",project_id="demo",repo_id="local:sample",phase="IMPLEMENT",
                                       status="RUNNING",track="standard",
                                       routing_snapshot={"frozen_slots":{"slot:coder":slot}})
                attempt = Attempt.prepare(store,run,"slot:coder",{},lambda db:None)
                result = attempt.dispatch(lambda:host.launch_agent(agent_id="agent",model=slot["model"],
                    prompt="fixture",workspace=str(self.root),effort="high",timeout_seconds=15))
                self.assertEqual(len(runner.calls),4)
                proof = verify_invocation(slot,result,role="slot:coder",track="standard")
                proof.update(invocation_id=attempt.attempt_id, request_id=attempt.request_id)
                attempt.advance("DISPATCHED","UNKNOWN",verification=proof)
                report = usage_report(self.root,run["run_id"])
                self.assertEqual(report["observed"]["tokens"]["input"],99 if keep else None)
                self.assertEqual(report["attempts"][0]["tokens"].get("input"),99 if keep else None)
                self.assertIsNone(report["observed"]["incremental_cash_usd"])
                if not keep:
                    self.assertFalse(proof["verified"])
                    self.assertFalse(result.stdout)

    def test_legacy_registration_and_hold_agree_with_status(self):
        for stage in ("NO_ATTEMPT","PREPARED","UNKNOWN","RESULT"):
            folder = self.root/stage
            seed_ledger(folder,stage)
            views = probe_index(folder)[0]
            rid, = views
            report = usage_report(folder,rid)
            self.assertEqual(report["dispatched"],int(stage in ("UNKNOWN","RESULT")))
            self.assertEqual(report["probe"],views[rid])
            self.assertTrue(report["probe"]["registered"])
            self.assertTrue(report["probe"]["capacity_held"])
            self.assertEqual(report["probe"]["action"],"MANUAL_REQUIRED")
            self.assertFalse(report["probe"]["may_redispatch"])
            self.assertIsNone(report["observed"]["incremental_cash_usd"])

    def test_unstable_probe_is_not_a_price_error(self):
        a = seed_ledger(self.root)
        with closing(sqlite3.connect(self.root/"state.db", isolation_level=None)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE runs SET updated_at='busy'")
            wal = self.root/"state.db-wal"
            self.assertGreater(wal.stat().st_size,0)
            before = wal.read_bytes()
            report = usage_report(self.root,a.run_id,rates=self.root/"missing")
            self.assertEqual(report,{"ok":False,"reason":"EVIDENCE_UNSTABLE"})
            self.assertEqual(wal.read_bytes(),before)
        self.assertEqual(usage_report(self.root,a.run_id,rates=self.root/"missing")["reason"],"INVALID_USAGE_INPUT")

    def test_reject_untrusted_documents_before_parsing(self):
        from gateforge.ops.usage import _document
        p = self.root/"price"
        p.write_text("{}")
        def refused(path,schema="rates.v1"):
            with patch("gateforge.ops.usage.json.loads") as parse, self.assertRaises((ValueError,OSError)):
                _document(path,schema)
            parse.assert_not_called()
        p.chmod(0o644)
        refused(p,"billing.v1")
        alias = self.root/"alias"
        alias.symlink_to(p)
        refused(alias)
        refused(self.root)
        if os.name == "posix":
            fifo = self.root/"pipe"
            os.mkfifo(fifo)
            refused(fifo)
        link = self.root/"linked"
        os.link(p,link)
        refused(p)
        oversized = self.root/"large"
        oversized.write_bytes(b" "*(MAX_DOCUMENT_BYTES+1))
        refused(oversized)
        for schema in ("billing.v1","rates.v1"):
            other = self.root/schema
            other.touch(mode=0o600)
            other.write_text("{}")
            real = os.open
            def swap(*args):
                replacement = self.root/"replacement"
                replacement.write_text("{}")
                replacement.chmod(0o600)
                replacement.replace(other)
                return real(*args)
            with patch("gateforge.ops.usage.os.open",side_effect=swap):
                refused(other,schema)

    def test_strict_document_keys_and_permissions(self):
        a = seed_ledger(self.root)
        report = usage_report(self.root,a.run_id)
        rates = dict(schema="rates.v1",currency="USD",unit="per_million",source_sha256="a"*64,
                     items={"test#high":dict.fromkeys(FIELDS,"1")})
        billing = dict(schema="billing.v1",currency="USD",source="operator_receipt",
                       run_ref=report["run_ref"],items={})
        for key,doc,mode in (("rates",rates,0o644),("billing",billing,0o600)):
            path = self.root/key
            path.touch(mode=mode)
            def submit(raw):
                path.write_text(raw)
                return usage_report(self.root,a.run_id,**{key:path})
            self.assertTrue(submit(json.dumps(doc))["ok"])
            for payload in (json.dumps(dict(doc,extra="SECRET_MARKER")),
                            '{"currency":"USD",'+json.dumps(doc)[1:],
                            json.dumps(dict(doc,items={"unexpected":{}}))):
                self.assertEqual(submit(payload),{"ok":False,"reason":"INVALID_USAGE_INPUT"})
            path.chmod(0o666)
            self.assertFalse(submit(json.dumps(doc))["ok"])

    def test_discussion_fixtures_never_read_the_default_ledger(self):
        import io
        from test_batch3_drive_and_crossproof import TestBatch3CrossproofAdapter
        from test_runtime_policy import PolicyTests
        home = self.root/"operator"
        home.mkdir()
        path = home/".local"/"state"/"gateforge"
        with patch.dict(os.environ, {"HOME":str(home)}):
            for seeded in (False,True):
                if seeded:
                    seed_ledger(path)
                calls = []
                real_connect = sqlite3.connect
                def observe(database,*args,**kwargs):
                    if str(path) in str(database) or path.as_uri() in str(database):
                        calls.append(True)
                        raise AssertionError("opened operator ledger")
                    return real_connect(database,*args,**kwargs)
                cases = unittest.defaultTestLoader.loadTestsFromTestCase(TestBatch3CrossproofAdapter)
                cases.addTest(PolicyTests("test_ac94_95_external_inference_needs_separate_authority"))
                with patch("sqlite3.connect",side_effect=observe):
                    outcome = unittest.TextTestRunner(stream=io.StringIO()).run(cases)
                self.assertEqual(calls,[])
                self.assertTrue(outcome.wasSuccessful(),outcome.errors+outcome.failures)
                self.assertGreaterEqual(outcome.testsRun,8)
                self.assertEqual((path/"state.db").exists(),seeded)

    def test_r56_cancel_interleaves_with_busy_takeover(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from gateforge.core.fsm import RunStateMachine
        from gateforge.core.store import EpochConflictError
        db = self.root/"state.db"
        store = ControlPlaneStore(db)
        store.create_run(run_id="active", project_id="sample", repo_id="local:test",phase="IMPLEMENT",
                         track="standard",status="RUNNING",routing_snapshot={})
        fsm = RunStateMachine(store)
        fsm.locks.acquire(lock_key="task",lock_level=1,run_id="active",owner_epoch=1)
        fsm.claims.claim(repo_id="local:test",domain_id="work",run_id="active",owner_epoch=1)
        ready, resume = Event(),Event()
        def executor_stopped(pid):
            ready.set()
            self.assertTrue(resume.wait(5))
            return True
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(fsm.takeover,"active",1,is_executor_stopped_fn=executor_stopped)
            try:
                self.assertTrue(ready.wait(5))
                RunStateMachine(ControlPlaneStore(db)).abort("active",1)
            finally:
                resume.set()
            with self.assertRaises(EpochConflictError):
                pending.result(timeout=5)
        run = store.get_run("active")
        self.assertEqual((run["status"],run["owner_epoch"]),("CANCELLED",2))
        self.assertEqual([e["event_type"] for e in store.list_events("active")],["RUN_CREATED","RUN_ABORTED"])
        with closing(store._connect()) as conn:
            for table in ("locks","domain_claims"):
                self.assertEqual(conn.execute("SELECT count(*) FROM "+table).fetchone()[0],0)

    def test_ambiguous_orca_acknowledgements_stop_at_first_conflict(self):
        for index,bad in (
            (0,'{"session_id":"A","state":"failed"}'),
            (1,'{"request_id":"sent","state":"failed","status":"done"}'),
            (0,'{"session_id":"A","sessionID":"B"}'),
            (0,'{"session_id":"A","session_id":"A"}'),
            (0,'{"result":{"sessionId":"A","outcome":{"sessionId":"B"}}}'),
            (1,'{"request_id":"sent","sessionId":"B"}'),
            (1,'{"request_id":"sent","requestID":"other"}'),
            (2,'[{"status":"done","request_id":"other"}]'),
            (2,'{"ok":false,"status":"done"}'),
            (2,'{"status":"running"}'),
            (2,'{"status":"done"}'),
        ):
            payloads = ['{"session_id":"A"}','{"request_id":"sent"}','{"status":"done"}']
            payloads[index] = bad
            runner = RecordingRunner([ProcessResult(0,data,"",False) for data in payloads])
            adapter = OrcaHostAdapter(runner=runner,which_fn=lambda _:"fake")
            with self.subTest(index=index,bad=bad), self.assertRaisesRegex(RuntimeError,"ACKNOWLEDGEMENT"):
                adapter.launch_agent(agent_id="agent",model="test",prompt="fixture",workspace=str(self.root))
            self.assertEqual(len(runner.calls),index+1)

    def test_codex_duplicate_keys_do_not_verify_or_count(self):
        from gateforge.adapters.codex_cli import CodexCliAdapter
        for tail in ('"model":"wrong","model":"demo","usage":{"input_tokens":99}',
                     '"model":"demo","usage":{"input_tokens":99,"input_tokens":0}'):
            events = ['{"type":"thread.started","thread_id":"A"}','{"type":"turn.started"}',
                      '{"type":"turn.completed",'+tail+'}']
            runner = RecordingRunner([ProcessResult(0,"\n".join(events),"",False)])
            result = CodexCliAdapter(runner=runner).invoke(prompt="offline",cwd=str(self.root),model="demo",effort="high")
            self.assertIsNone(result.actual_model)
            self.assertIsNone(result.usage)

    def test_invalid_checkpoint_is_ledger_failure(self):
        a = seed_ledger(self.root)
        with a.store.transaction() as db:
            db.execute("UPDATE model_invocations SET checkpoint='{'")
        self.assertEqual(usage_report(self.root,a.run_id)["reason"],"EVIDENCE_UNSTABLE")
