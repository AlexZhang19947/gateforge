"""Disposable-ledger integration tests, with no live execution capability."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gateforge.cli import main
from gateforge.core.fsm import RunStateMachine, TransitionError
from gateforge.core.locks import DomainClaimRegistry, OrderedLockManager
from gateforge.core.model_invocation import digest, pending, summary
from gateforge.core.resolution import Refused
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops.drive import drive_run_pipeline
from gateforge.ops.inspection import inspect_invocation, probe_index
from gateforge.ops.orchestrator import resume_run_pipeline
from gateforge.ops.probe_lab import rehearse, _Controller
from gateforge.ops.reconcile import reconcile_runs_readonly
from gateforge.ops.resolution_lab import OfflineLedger
from gateforge.ops.usage import usage_report
from gateforge.routing.quota import check_capacity
from resolution_fixtures import Authorities, Witness, paired, proposal
from test_invocation_inspection import seed_ledger


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.keys, self.control = Authorities(), Witness()
        self.lab = OfflineLedger(self.keys, self.control)
        self.addCleanup(self.lab.close)
        self.root = self.lab.fixture.db_path.parent
        self.old = seed_ledger(self.root, cap=2)
        self.rid = self.old.run_id
        self.store = ControlPlaneStore(self.root / "state.db")
        self.now = int(time.time())
        clock = patch("time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def seal(self):
        self.lab.migrate()
        request = proposal(self.lab.review(self.old.attempt_id), self.keys)
        self.anchor = self.lab.seal(request)["operation_ref"]
        self.now += 10
        return paired(self.lab, self.keys, self.anchor)

    def count(self, table):
        with self.lab._transaction() as db:
            return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_r18_shared_sealed_projection_and_empty_drive(self):
        self.seal()
        ro = ControlPlaneStore(self.lab.fixture.db_path, read_only=True)
        before = {p:p.read_bytes() for p in self.root.iterdir()}
        forbidden = Mock(side_effect=AssertionError("unexpected side effect"))
        with patch("subprocess.Popen", forbidden), patch("socket.socket", forbidden):
            self.assertEqual(pending(ro, self.rid)["state"], "UNKNOWN")
            usage = usage_report(self.root, self.rid)
            self.assertEqual(usage["dispatched"], 1)
            self.assertIsNone(usage["observed"]["incremental_cash_usd"])
            resume = resume_run_pipeline(run_id=self.rid, state_root=self.root, probe_fn=forbidden)
            self.assertTrue(resume["blocked_by_manual_wal"])
            rec = reconcile_runs_readonly(state_root=self.root, external_probe_fn=forbidden, pid_alive_fn=forbidden)
            self.assertFalse(rec["orphan_candidates"])
            for result in (summary(ro, {"run_id":self.rid}), resume["model_invocation"], rec["sealed_runs"][0],
                           usage["attempts"][0], inspect_invocation(self.root, self.old.attempt_id)):
                self.assertEqual(result["action"], "SEALED")
                self.assertTrue(result["capacity_held"])
                self.assertEqual(result["audit_state"], "CONFIRMED")
                self.assertFalse(result["may_redispatch"])
                self.assertNotIn("PRIVATE_MARKER", json.dumps(result))
            self.assertFalse(drive_run_pipeline(run_id=self.rid, state_root=self.root, dry_run=True)["planned_phases"])
            for cmd in (["status"], ["status","--reconcile"], ["drive",self.rid,"--dry-run"], ["usage",self.rid]):
                buf = io.StringIO()
                with redirect_stderr(buf), redirect_stdout(buf):
                    rc = main(["--state-root", str(self.root), *cmd])
                self.assertEqual(rc, 0, buf.getvalue()[:140])
                self.assertIn("SEALED", buf.getvalue())
                self.assertNotIn(self.rid, buf.getvalue())
        forbidden.assert_not_called()
        self.assertEqual(before, {p:p.read_bytes() for p in self.root.iterdir()})
        self.lab.stop(self.old.attempt_id, "REVOKED", "a"*64)
        self.assertEqual(probe_index(self.root)[0][self.rid]["hold_reason"], "REVOKED")

    def test_r14_r55_writes_refused_before_resource_release(self):
        fsm = RunStateMachine(self.store)
        locks, claims = OrderedLockManager(self.store), DomainClaimRegistry(self.store)
        rid = self.rid
        with self.old.store.transaction() as db:
            db.execute("INSERT INTO locks VALUES ('test',1,?,1,1,10)", (rid,))
            db.execute("INSERT INTO domain_claims VALUES ('d','test','test',?,'time')", (rid,))
        forbidden = Mock(side_effect=AssertionError)
        for fn in (
            lambda: fsm.handback(rid,1,handoff={}),
            lambda: fsm.abort(rid,1), lambda: fsm.supersede(rid,1,"replacement"),
            lambda: fsm.takeover(rid,1,is_executor_stopped_fn=forbidden),
            lambda: locks.release_all_for_run(rid), lambda: claims.release_all(rid),
            lambda: locks.acquire(run_id=rid,owner_epoch=1,lock_key="new",lock_level=1),
            lambda: claims.claim(run_id=rid,repo_id="test",domain_id="x"),
            lambda: self.store.update_run_cas(rid,1,status="COMPLETED",pre_commit_check=forbidden),
            lambda: self.store.add_receipt(rid,1,"late",{}),
            lambda: self.store.append_event(rid,1,"late",{}),
            lambda: self.store.save_contract(rid,1,"late",{}),
            lambda: ExternalWAL(self.store).plan_and_record_intent(run_id=rid,owner_epoch=1,op_type="pr_create",
                                                                 idempotency_key="other",request={}),
            lambda: drive_run_pipeline(run_id=rid,state_root=self.root,implement_fn=forbidden),
        ):
            with self.subTest(fn=fn), self.assertRaises(TransitionError):
                fn()
        for query in ("DELETE FROM wal_ops", "UPDATE runs SET status='CANCELLED'", "DELETE FROM locks",
                      "UPDATE model_invocations SET state='APPLIED'", "DELETE FROM domain_claims"):
            with self.assertRaises(TransitionError), self.store.transaction() as db:
                db.execute(query)
        forbidden.assert_not_called()
        with self.store.transaction() as db:
            for table in ("locks","domain_claims","wal_ops"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)
        self.assertEqual(self.old.read()[0], "UNKNOWN")

    def test_r60_single_fresh_probe_and_no_replay(self):
        grant = self.seal()
        with patch("subprocess.Popen") as launch, patch("socket.socket") as network:
            result = rehearse(self.lab, grant)
            self.assertEqual(result["state"], "APPLIED")
            with self.assertRaisesRegex(Refused,"SERIAL_USED"):
                rehearse(self.lab, grant)
        launch.assert_not_called()
        network.assert_not_called()
        self.assertEqual([p for _,p in self.control.actions],
                         ["METADATA","CATALOG","QUOTA","FIXED_TITLE","PRIMARY","HTTP","READBACK","REAPED"])
        self.assertEqual([self.count(t) for t in ("runs","probe_grants","receipts","wal_ops")], [2,1,1,1])
        self.assertEqual(self.lab.receipt(self.old.attempt_id)["execution_state"],"UNKNOWN")
        report = usage_report(self.root,grant.plan.rid)
        self.assertEqual(report["dispatched"],1)
        self.assertEqual(report["observed"]["tokens"]["input"],4)
        self.assertIsNone(report["observed"]["incremental_cash_usd"])
        with self.assertRaises(TransitionError):
            check_capacity(self.root, None)

    def test_r16_r49_no_legacy_cross_purpose_or_rebinding(self):
        real = self.seal()
        p = real.plan
        self.now -= 10
        same_second = paired(self.lab, self.keys, self.anchor)
        self.now += 11
        for item in (same_second, replace(real, permit=real.limit), replace(real, limit=real.permit),
                     replace(real, limit=self.keys.sign("LIMIT_PROOF", p.ref, serial=p.limit_serial)),
                     replace(real, plan=replace(p, project="b"*64)), replace(real, plan=replace(p, cap=2)),
                     replace(real, plan=replace(p, binary="a"*64)), replace(real, plan=replace(p, runtime="changed")),
                     paired(self.lab, self.keys, self.anchor, account="f"*64),
                     paired(self.lab, self.keys, self.anchor, root="d"*64),
                     paired(self.lab, self.keys, self.anchor, generation=2)):
            with self.assertRaises(Refused):
                rehearse(self.lab, item)
        self.assertEqual(self.count("probe_grants"),0)
        self.assertFalse(self.control.actions)

    def test_r50_cross_project_serial_and_proof_are_single_use(self):
        grant = self.seal()
        rehearse(self.lab,grant)
        for serial in (grant.permit.serial, grant.limit.serial):
            for purpose in ("permit_serial", "limit_serial"):
                other = paired(self.lab,self.keys,self.anchor, project=digest("other"), **{purpose:serial})
                with self.assertRaisesRegex(Refused, "SERIAL_USED"):
                    rehearse(self.lab,other)
        self.assertEqual(self.count("probe_grants"), 1)
        self.assertEqual(len(self.control.actions), 8)

    def test_r38_r56_shared_capacity_and_native_exclusion(self):
        from threading import Event
        self.seal()
        for name in ("one","two","smaller","third"):
            self.control.mappings[digest(name)] = ("a"*64,"b"*64,name,digest("version"))
        def fresh(name, cap=2):
            return paired(self.lab,self.keys,self.anchor, runtime=name, native=digest(name),
                          project=digest("project-"+name),cap=cap)
        ready = {name:Event() for name in ("one","two")}
        release = Event()
        transition = _Controller.transition

        def paused(control, stage):
            transition(control,stage)
            if stage == "PREPARED":
                ready[control.grant.plan.runtime].set()
                self.assertTrue(release.wait(8))

        with patch.object(_Controller, "transition", paused), ThreadPoolExecutor(2) as pool:
            try:
                a = pool.submit(rehearse,self.lab,fresh("one"))
                self.assertTrue(ready["one"].wait(5))
                with self.assertRaisesRegex(Refused,"SCOPE_HELD"):
                    rehearse(self.lab,fresh("one"))
                with self.assertRaisesRegex(Refused,"CAPACITY_FULL"):
                    rehearse(self.lab,fresh("smaller",1))
                b = pool.submit(rehearse,self.lab,fresh("two"))
                self.assertTrue(ready["two"].wait(5))
                with self.assertRaisesRegex(Refused,"CAPACITY_FULL"):
                    rehearse(self.lab,fresh("third"))
            finally:
                release.set()
            self.assertEqual([job.result()["state"] for job in (a,b)],["APPLIED","APPLIED"])
        self.assertEqual(self.count("receipts"),2)
        self.assertEqual([p for _,p in self.control.actions].count("HTTP"),2)

    def test_r43_r44_revocation_at_handoff_never_sends_next_action(self):
        grant = self.seal()
        simulate = self.control.simulate

        def revoke(plan, who, head, purpose, expiry, peers):
            if purpose == "HTTP":
                self.control.generation += 1
            return simulate(plan, who, head, purpose, expiry, peers)

        with patch.object(self.control,"simulate",side_effect=revoke), self.assertRaises(Refused):
            rehearse(self.lab,grant)
        actions = [x[1] for x in self.control.actions]
        self.assertEqual(actions[-1],"PRIMARY")
        self.assertNotIn("HTTP",actions)
        self.assertEqual(self.count("receipts"),0)
        self.assertEqual(probe_index(self.root)[0][grant.plan.rid]["execution_state"],"DISPATCHED")
        with self.assertRaises(Refused):
            rehearse(self.lab,grant)

    def test_r59_revocation_between_registration_and_dispatch(self):
        grant = self.seal()
        advance = _Controller.transition

        def invalidate(control,stage):
            advance(control,stage)
            if stage == "REGISTERED":
                self.lab.stop(self.old.attempt_id,"CONFLICT","c"*64)
        with patch.object(_Controller, "transition", invalidate), self.assertRaises(Refused):
            rehearse(self.lab,grant)
        self.assertEqual(self.count("probe_grants"),1)
        self.assertEqual(self.count("model_invocations"),1)
        self.assertNotIn("PRIMARY", [p for _,p in self.control.actions])

    def test_r15_r44_unknown_and_resubmission_are_sticky(self):
        grant = self.seal()
        self.assertEqual(rehearse(self.lab, grant,outcome="UNKNOWN")["state"],"UNKNOWN")
        reroll = paired(self.lab,self.keys,self.anchor, cap=2,runtime="other",native=digest("other"))
        for item in (grant,reroll):
            with self.assertRaises(Refused):
                rehearse(self.lab,item)
        self.assertEqual(self.count("wal_ops"),2)
        self.assertEqual(self.count("receipts"),0)
        self.assertEqual([p for _,p in self.control.actions].count("HTTP"),1)

    def test_r51_confirm_loss_reconciles_only_that_step(self):
        grant = self.seal()
        commit = self.control.commit

        def interrupt(*args):
            commit(*args)
            raise OSError

        with patch.object(self.control,"commit",side_effect=interrupt), self.assertRaises(OSError):
            rehearse(self.lab, grant)
        with self.lab._transaction() as db:
            op = db.execute("SELECT operation_ref FROM probe_steps").fetchone()[0]
        self.lab.confirm(op)
        self.lab.confirm(op)
        with self.assertRaises(Refused):
            rehearse(self.lab,grant)
        self.assertEqual(self.count("probe_steps"),1)
        self.assertEqual(self.count("probe_grants"),1)
        self.assertEqual(self.count("receipts"),0)
        self.assertNotIn("PRIMARY", [p for _,p in self.control.actions])


    def test_r38_unrelated_seal_survives_other_workspace_stop(self):
        from legacy_probe import LegacyStore
        from gateforge.core.model_invocation import Attempt
        fixture = LegacyStore(self.lab.fixture.db_path)
        route = fixture.get_run(self.rid)["routing_snapshot"]
        route["frozen_slots"]["slot:coder"]["subscription_policy"].update(
            runtime_id="independent", workspace_ref="e"*64)
        other = fixture.create_run(run_id="probe_"+"e"*64, project_id="other",
                                   repo_id="synthetic:probe", phase="IMPLEMENT",
                                   track="standard", status="RUNNING", routing_snapshot=route)
        sibling = Attempt.prepare(fixture, other, "slot:coder", {"binding":"e"*64}, lambda db:None)
        sibling.advance("PREPARED","DISPATCHED")
        sibling.advance("DISPATCHED","UNKNOWN")
        self.lab.migrate()
        req = proposal(self.lab.review(self.old.attempt_id), self.keys, custody="SEALED_NATIVE")
        self.anchor = self.lab.seal(req)["operation_ref"]
        self.now += 4
        first = paired(self.lab,self.keys,self.anchor)
        second = self.lab.seal(proposal(self.lab.review(sibling.attempt_id),self.keys))
        self.lab.stop(self.old.attempt_id,"REVOKED","e"*64)
        self.now += 12
        with self.assertRaisesRegex(Refused,"ANCHOR_UNAVAILABLE"):
            rehearse(self.lab, first)
        alias = paired(self.lab,self.keys,second["operation_ref"], workspace="e"*64,
                       runtime="changed", native=req.facts()["native"])
        with self.assertRaisesRegex(Refused,"NATIVE_SCOPE_CONFLICT"):
            rehearse(self.lab,alias)
        self.control.mappings[digest("independent")] = ("e"*64,"b"*64,"independent",digest("version"))
        permit = paired(self.lab,self.keys,second["operation_ref"], workspace="e"*64,
                        runtime="independent",native=digest("independent"))
        self.assertEqual(rehearse(self.lab,permit)["state"],"APPLIED")
        self.assertFalse(self.lab.receipt(self.old.attempt_id)["witness_current"])

    def test_r47_r52_registered_native_drift_and_missing_allowance(self):
        grant = self.seal()
        self.control.mappings[grant.plan.native] = ("other",)*4
        with self.assertRaisesRegex(Refused,"UNTRUSTED_NATIVE"):
            rehearse(self.lab,grant)
        self.assertEqual(self.count("probe_grants"),0)
        self.assertEqual(self.control.actions,[])
        self.assertEqual(self.count("receipts"),0)

    def test_r30_r43_no_followup_after_dynamic_revocation(self):
        grant = self.seal()
        original = self.control.simulate
        def interrupt(*args):
            result = original(*args)
            if args[3] == "CATALOG":
                self.control.generation += 1
            return result
        with patch.object(self.control,"simulate",side_effect=interrupt), self.assertRaises(Refused):
            rehearse(self.lab,grant)
        self.assertEqual([purpose for _,purpose in self.control.actions],["METADATA","CATALOG"])
        self.assertEqual(self.count("probe_grants"),0)

    def test_r51_no_restart_after_each_committed_stage(self):
        from gateforge.core.resolution_audit import STAGES
        for stop in STAGES:
            with self.subTest(stage=stop):
                lab = OfflineLedger(self.keys, Witness())
                self.addCleanup(lab.close)
                old = seed_ledger(lab.fixture.db_path.parent)
                lab.migrate()
                anchor = lab.seal(proposal(lab.review(old.attempt_id), self.keys))["operation_ref"]
                self.now += 2
                grant = paired(lab,self.keys,anchor)
                original = lab.confirm
                def interrupt(op):
                    with lab._transaction() as db:
                        stage = db.execute("SELECT stage FROM probe_steps WHERE operation_ref=?", (op,)).fetchone()[0]
                    if stage == stop:
                        raise OSError("lost response")
                    return original(op)
                with patch.object(lab,"confirm",side_effect=interrupt), self.assertRaises(OSError):
                    rehearse(lab,grant)
                before = list(lab._witness.actions)
                status = probe_index(lab.fixture.db_path.parent)[0][grant.plan.rid]
                self.assertEqual(status["audit_state"],"PENDING_CONFIRM")
                self.assertTrue(status["capacity_held"])
                self.assertEqual(status["action"],"MANUAL_REQUIRED")
                with lab._transaction() as db:
                    op = db.execute("SELECT operation_ref FROM probe_steps WHERE stage=?", (stop,)).fetchone()[0]
                    self.assertEqual(db.execute("SELECT count(*) FROM probe_grants").fetchone()[0],1)
                lab.confirm(op)
                with self.assertRaisesRegex(Refused,"SERIAL_USED"):
                    rehearse(lab,grant)
                self.assertEqual(lab._witness.actions,before)
                self.assertLessEqual([s for _,s in before].count("HTTP"),1)

    def test_r50_no_registration_without_ordered_preflight(self):
        grant = self.seal()
        control = _Controller(self.lab,grant)
        with self.lab._witness.session(grant.plan, control.controller, control.deadline), self.assertRaises(Refused):
            control.transition("REGISTERED")
        self.assertEqual(self.count("probe_grants"),0)
        self.assertIsNone(self.control.pending)


    def test_no_http_without_registration_and_dispatch(self):
        grant = self.seal()
        c = _Controller(self.lab, grant)
        with self.control.session(grant.plan, c.controller, c.deadline):
            for action in ("METADATA", "CATALOG", "QUOTA"):
                c.handoff(action)
            for action in ("FIXED_TITLE", "PRIMARY", "HTTP"):
                with self.assertRaisesRegex(Refused,"WRONG_HANDOFF"):
                    c.handoff(action)
            self.assertEqual(self.count("probe_grants"), 0)
            c.transition("REGISTERED")
            with self.assertRaisesRegex(Refused, "WRONG_HANDOFF"):
                c.handoff("FIXED_TITLE")
        with self.assertRaisesRegex(Refused,"SESSION_ENDED"), self.control.session(grant.plan, c.controller, c.deadline):
            self.fail("ended controller reopened")
        self.assertNotIn("HTTP",[p for _,p in self.control.actions])

    def test_r60_independent_reply_deduplication_and_conflict(self):
        grant = self.seal()
        read = self.control.responses

        def duplicate(*args):
            item, = read(*args)
            return item, dict(item)
        with patch.object(self.control,"responses",side_effect=duplicate):
            rehearse(self.lab,grant)
        self.assertEqual(self.count("receipts"),1)
        self.assertEqual(usage_report(self.root, grant.plan.rid)["observed"]["tokens"]["input"],4)
        def conflict(*args):
            item, = read(*args)
            return item, dict(item,transport="e"*64)
        with patch.object(self.control,"responses",side_effect=conflict), self.assertRaisesRegex(Refused,"INVALID_RECEIPT"):
            rehearse(self.lab,paired(self.lab,self.keys,self.anchor))
        self.assertEqual(self.count("receipts"),1)

    def test_invalid_registration_step_cannot_reserve_or_cross_sessions(self):
        grant = self.seal()
        c = _Controller(self.lab,grant)
        with self.control.session(grant.plan, c.controller, c.deadline):
            for purpose in ("METADATA","CATALOG","QUOTA"):
                c.handoff(purpose)
            for stage in ("PREPARED", "DISPATCHED", "HTTP", "APPLIED", "BAD"):
                with self.assertRaisesRegex(Refused, "INVALID_STEP"):
                    c.transition(stage)
            self.assertIsNone(self.control.pending)
            self.assertEqual(self.count("probe_grants"),0)
            other = paired(self.lab,self.keys,self.anchor)
            with self.assertRaisesRegex(Refused, "CONTROL_LOST"):
                self.control.reserve_step(other.plan,c.controller,self.control.head[1],
                                          "e"*64,"REGISTERED",c.deadline,frozenset())
        self.assertIsNone(self.control.pending)
        self.assertEqual(rehearse(self.lab,grant)["state"],"APPLIED")

    def test_r56_stale_active_controller_cannot_share_capacity(self):
        self.seal()
        a = paired(self.lab,self.keys,self.anchor,cap=2)
        self.control.mappings[digest("two")] = ("a"*64,"b"*64,"two",digest("version"))
        ctrl = _Controller(self.lab,a)
        with self.control.session(a.plan, ctrl.controller, ctrl.deadline):
            for action in ("METADATA","CATALOG","QUOTA"):
                ctrl.handoff(action)
            for stage in ("REGISTERED","PREPARED","DISPATCHED"):
                ctrl.transition(stage)
            binding = self.control.mappings.pop(a.plan.native)
            for reason in ("drift", "expired"):
                if reason == "expired":
                    self.control.mappings[a.plan.native] = binding
                    self.now = ctrl.deadline+1
                b = paired(self.lab,self.keys,self.anchor,cap=2,runtime="two",native=digest("two"))
                with self.subTest(reason=reason), self.assertRaisesRegex(Refused, "ORPHANED_PROBE"):
                    rehearse(self.lab,b)
                self.assertEqual(len(self.control.actions),3)
                self.assertIsNone(self.control.pending)

    def test_r51_orphaned_dispatch_cannot_use_spare_capacity(self):
        self.seal()
        grant = paired(self.lab,self.keys,self.anchor,cap=2)
        c = _Controller(self.lab,grant)
        with self.control.session(grant.plan, c.controller, c.deadline):
            for purpose in ("METADATA","CATALOG","QUOTA"):
                c.handoff(purpose)
            for step in ("REGISTERED","PREPARED","DISPATCHED"):
                c.transition(step)
        self.control.mappings[digest("spare")] = ("a"*64,"b"*64,"spare",digest("version"))
        spare = paired(self.lab,self.keys,self.anchor,native=digest("spare"),runtime="spare",cap=2)
        with self.assertRaisesRegex(Refused,"ORPHANED_PROBE"):
            rehearse(self.lab,spare)
        self.assertEqual(len(self.control.actions),3)

    def test_r58_lost_confirmation_during_stop(self):
        grant = self.seal()
        commit = self.control.commit
        def lost(*args):
            commit(*args)
            raise OSError
        with patch.object(self.control,"commit",side_effect=lost), self.assertRaises(OSError):
            rehearse(self.lab,grant)
        report = usage_report(self.root,grant.plan.rid)
        self.assertEqual(report["dispatched"],0)
        self.assertEqual(report["probe"]["probe_stage"],"REGISTERED")
        self.assertTrue(report["probe"]["capacity_held"])
        with patch("gateforge.ops.resolution_lab._append",side_effect=OSError), self.assertRaises(OSError):
            self.lab.stop(self.old.attempt_id,"REVOKED","e"*64)
        self.assertFalse(self.lab.receipt(self.old.attempt_id)["witness_current"])
        stopped = self.lab.stop(self.old.attempt_id,"REVOKED","e"*64)
        self.assertEqual(stopped,self.lab.stop(self.old.attempt_id,"REVOKED","e"*64))
        self.assertEqual(usage_report(self.root,grant.plan.rid)["probe"]["audit_state"],"CONFIRMED")
        self.assertEqual(self.count("probe_grants"),1)
        self.assertEqual(self.count("receipts"),0)
        self.assertFalse(self.control.pending)
        with self.assertRaises(Refused):
            rehearse(self.lab,grant)

    def test_r49_operator_billing_cannot_prove_zero(self):
        self.seal()
        path = self.root/"billing.json"
        path.write_text(json.dumps({"schema":"billing.v1","currency":"USD","run_ref":digest(self.rid),
                                    "source":"operator_receipt","items":{digest(self.old.attempt_id):{
                                        "confirmed":True,"receipt_sha256":"c"*64,"incremental_cash_usd":"0"}}}))
        report = usage_report(self.root,self.rid,billing=path)
        self.assertIsNone(report["observed"]["incremental_cash_usd"])
        self.assertIn("unverified_operator_amounts",report["attempts"][0])

    def test_r55_probe_issue_has_no_client_calls_and_ordinary_lock_is_independent(self):
        from gateforge.ops.issue_sync import claim_github_issue
        with patch("gateforge.ops.issue_sync._build_client") as client, self.assertRaises(TransitionError):
            claim_github_issue(store=self.store, run_id=self.rid, owner_epoch=1, repo_id="github:demo/sample",
                               issue_number=1, branch_name="topic", base_branch="main",
                               profile={"integrations":{"github":{"enabled":True}}})
        client.assert_not_called()
        with self.old.store.transaction() as db:
            db.execute("INSERT INTO locks VALUES ('old',1,?,1,1,2)", (self.rid,))
        self.store.create_run(run_id="ordinary",project_id="other",repo_id="demo",
                              phase="IMPLEMENT",track="standard",status="RUNNING")
        OrderedLockManager(self.store,clock_fn=lambda:25).acquire(
            run_id="ordinary",owner_epoch=1,lock_key="fresh",lock_level=1)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM locks").fetchone()[0],2)

    def test_ordinary_live_ledger_still_allows_business_reads(self):
        from gateforge.core.model_invocation import Attempt
        # The ordinary operation was already dispatched when the unresolved
        # probe appeared. A new unscoped action must no longer start then.
        lab = OfflineLedger(self.keys, Witness())
        self.addCleanup(lab.close)
        store = lab.fixture
        root = store.db_path.parent
        route = {"frozen_slots":{"slot:coder":{"model":"ordinary","adapter":"codex_cli"}}}
        run = store.create_run(run_id="ordinary",project_id="other",repo_id="demo",phase="IMPLEMENT",
                                    track="standard",status="RUNNING",routing_snapshot=route)
        attempt = Attempt.prepare(store,run,"slot:coder",{},lambda c: None)
        attempt.advance("PREPARED","DISPATCHED")
        old = seed_ledger(root, cap=2)
        with closing(sqlite3.connect(store.db_path)) as conn:
            conn.execute("BEGIN")
            conn.execute("SELECT * FROM runs").fetchall()
            self.assertTrue(usage_report(root,"ordinary")["ok"])
            self.assertTrue(resume_run_pipeline(state_root=root,run_id="ordinary")["needs_probe"])
        lab.migrate()
        anchor = lab.seal(proposal(lab.review(old.attempt_id), self.keys))["operation_ref"]
        self.now += 10
        grant = paired(lab, self.keys, anchor)
        self.assertEqual(rehearse(lab,grant)["state"],"APPLIED")


class WorkerTests(unittest.TestCase):
    def test_r32_r50_r51_r54_two_process_fences_and_wal_crash(self):
        import os
        import subprocess
        import sys
        if os.name != "posix":
            self.skipTest("requires POSIX process isolation")
        for name in ("migration","registration","crash"):
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).with_name("probe_process.py")),
                                         name], capture_output=True, text=True, timeout=20, env={})
                self.assertEqual(result.returncode, 0, result.stderr[-1600:])
                self.assertIn(name,result.stdout)
