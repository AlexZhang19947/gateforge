"""Regression cases for shared business and historical probe boundaries."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gateforge.adapters import crossproof
from gateforge.cli import main
from gateforge.core.fsm import RunStateMachine, TransitionError
from gateforge.core.model_invocation import Attempt
from gateforge.core.store import ControlPlaneStore, EpochConflictError
from gateforge.core.wal import ExternalWAL
from gateforge.ops.drive import _acquire_driver_lease
from gateforge.ops.inspection import inspect_invocation, probe_index
from gateforge.ops.issue_sync import check_issue_claim_status
from gateforge.ops.merge_gate import execute_serial_merge
from gateforge.ops.reconcile import reconcile_runs_readonly
from gateforge.ops.resolution_lab import OfflineLedger
from gateforge.ops.verify_and_pr import open_pr_with_wal
from gateforge.routing.quota import check_unscoped_launch
from gateforge.core.resolution import Refused
from resolution_fixtures import Authorities, Witness, proposal
from test_invocation_inspection import seed_ledger


class BusinessGuards(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "state"
        self.db = self.root / "state.db"

    def business(self, *, slot=None, phase="IMPLEMENT", status="RUNNING"):
        store = ControlPlaneStore(self.db)
        store.create_run(run_id="business", project_id="sample", repo_id="github:org/sample",
                         phase=phase, status=status, track="standard",
                         routing_snapshot={"frozen_slots":{"slot:coder":slot or {}}})
        return store

    def resources(self, store):
        with closing(store._connect()) as db:
            return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                         for table in ("locks","domain_claims"))

    def own(self, epoch=1):
        store = self.business()
        if epoch == 2:
            store.update_run_cas("business",1,increment_epoch=True)
        fsm = RunStateMachine(store)
        fsm.claims.claim(repo_id="github:org/sample",domain_id="test",run_id="business")
        fsm.locks.acquire(lock_key="unit",lock_level=1,run_id="business",owner_epoch=epoch)
        _acquire_driver_lease(store,run_id="business",owner_epoch=epoch,driver_id="business:drv:owner")
        self.assertEqual(self.resources(store),(2,1))
        return fsm

    def test_stale_controller_cannot_release_current_resources(self):
        fsm = self.own(2)
        stopped = Mock(return_value=True)
        for action in (lambda:fsm.abort("business",1),lambda:fsm.supersede("business",1,"another"),
                       lambda:fsm.takeover("business",1,is_executor_stopped_fn=stopped)):
            with self.assertRaises(EpochConflictError):
                action()
            self.assertEqual(self.resources(fsm.store),(2,1))
        stopped.assert_not_called()
        final = fsm.abort("business",2)
        self.assertEqual((final["status"],final["owner_epoch"]),("CANCELLED",3))
        self.assertEqual(self.resources(fsm.store),(0,0))

    def test_resource_release_rolls_back_with_failed_event(self):
        fsm = self.own()
        with patch.object(fsm.store,"_append_event_tx",side_effect=OSError), self.assertRaises(OSError):
            fsm.supersede("business",1,"other")
        self.assertEqual(self.resources(fsm.store),(2,1))
        self.assertEqual(fsm.store.get_run("business")["owner_epoch"],1)
        self.assertEqual(fsm.store.get_run("business")["status"],"RUNNING")

    def test_cancel_wins_against_stale_worktree_reservation(self):
        store = self.business(phase="SCOUT",status="BLOCKED")
        fsm = RunStateMachine(store)
        update = store.update_run_cas
        def race(*args,**kw):
            if kw["event_type"] == "IMPLEMENT_STARTED":
                RunStateMachine(ControlPlaneStore(self.db)).abort("business",1)
            return update(*args,**kw)
        with patch.object(store,"update_run_cas",side_effect=race), self.assertRaises(EpochConflictError):
            fsm.transition("business",1,phase="IMPLEMENT",status="RUNNING",event_type="IMPLEMENT_STARTED")
        self.assertEqual(store.get_run("business")["status"],"CANCELLED")
        self.assertEqual([r["event_type"] for r in store.list_events("business")],["RUN_CREATED","RUN_ABORTED"])

    def test_probe_rejection_precedes_injected_release(self):
        a = seed_ledger(self.root)
        locks,claims = Mock(),Mock()
        fsm = RunStateMachine(ControlPlaneStore(self.db),locks=locks,claims=claims)
        for action in (lambda:fsm.abort(a.run_id,1),lambda:fsm.supersede(a.run_id,1,"new")):
            with self.assertRaises(TransitionError):
                action()
        self.assertFalse(locks.mock_calls or claims.mock_calls)

    def test_empty_filter_never_reopens_as_unfiltered_business(self):
        a = seed_ledger(self.root)
        forbidden = Mock(side_effect=AssertionError)
        for status in ("RUNNING","CANCELLED"):
            with a.store.transaction() as db:
                db.execute("UPDATE runs SET status=?",(status,))
            before = {f:f.read_bytes() for f in self.root.iterdir()}
            with self.assertRaises(TransitionError):
                reconcile_runs_readonly(state_root=self.root,project_id="",pid_alive_fn=forbidden,
                                        worktree_inspector=forbidden,external_probe_fn=forbidden)
            for args in (["status"],["status","--reconcile"]):
                out = io.StringIO()
                with redirect_stdout(out),redirect_stderr(out):
                    rc=main(["--state-root",str(self.root),*args,"--project",""])
                self.assertEqual(rc,1)
                self.assertNotIn("PRIVATE_MARKER",out.getvalue())
                self.assertNotIn("routing_snapshot",out.getvalue())
            self.assertEqual(before,{f:f.read_bytes() for f in self.root.iterdir()})
        forbidden.assert_not_called()

    def test_inventory_does_not_reread_after_a_probe_arrives(self):
        self.business()
        from gateforge.ops import inspection
        inventory = inspection.inventory
        def insert(*args,**kwargs):
            result=inventory(*args,**kwargs)
            seed_ledger(self.root)
            return result
        seen=[]
        with patch.object(inspection,"inventory",side_effect=insert):
            view = reconcile_runs_readonly(state_root=self.root,pid_alive_fn=lambda _:False,
                                         worktree_inspector=lambda _:{},
                                         external_probe_fn=lambda r,_:seen.append(r["run_id"]))
        self.assertEqual(seen,["business"])
        self.assertNotIn("PRIVATE_MARKER",str(view))
        self.assertEqual(reconcile_runs_readonly(state_root=self.root)["scope"],"STATIC_ONLY")

    def test_driver_lease_before_or_after_review_blocks_seal(self):
        for early in (True,False):
            keys,control = Authorities(),Witness()
            lab=OfflineLedger(keys,control)
            self.addCleanup(lab.close)
            root=lab.fixture.db_path.parent
            a=seed_ledger(root)
            holder=a.run_id+":drv:holder"
            if early:
                _acquire_driver_lease(a.store,run_id=a.run_id,owner_epoch=1,driver_id=holder)
            lab.migrate()
            if early:
                with self.assertRaisesRegex(Refused,"INELIGIBLE"):
                    lab.review(a.attempt_id)
            else:
                req=proposal(lab.review(a.attempt_id),keys)
                with lab._transaction(write=True) as db:
                    db.execute("INSERT INTO locks VALUES (?,1,?,1,?,?)",
                               ("drive:"+a.run_id,holder,time.monotonic(),time.monotonic()+30))
                with self.assertRaisesRegex(Refused,"INELIGIBLE"):
                    lab.seal(req)
            self.assertIsNone(control.pending)
            self.assertEqual(inspect_invocation(root,a.attempt_id)["locks"],1)
            with lab._transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0],0)

    def test_sealed_driver_lease_cannot_be_reinserted(self):
        keys=Authorities()
        lab=OfflineLedger(keys,Witness())
        self.addCleanup(lab.close)
        a=seed_ledger(lab.fixture.db_path.parent)
        lab.migrate()
        lab.seal(proposal(lab.review(a.attempt_id),keys))
        with self.assertRaises(sqlite3.IntegrityError),lab._transaction(write=True) as db:
            db.execute("INSERT OR REPLACE INTO locks VALUES (?,1,?,1,1,2)",
                       ("drive:"+a.run_id,a.run_id+":drv:late"))

    def test_crossproof_disabled_even_when_found_or_injected(self):
        fake = Mock(side_effect=AssertionError("runner invoked"))
        commands = (
            (crossproof.run_crossproof_decide, dict(question="test",external_authorization="synthetic")),
            (crossproof.run_crossproof_verify, dict(trace_dir=self.root)),
            (crossproof.run_crossproof_xray, dict(targets=["sample"])),
        )
        with patch("subprocess.Popen",fake):
            for fn,options in commands:
                for runner in (None, fake):
                    with self.subTest(fn=fn.__name__,injected=runner is not None), self.assertRaisesRegex(
                            crossproof.CrossproofUnavailableError,"CROSSPROOF_ISOLATION_REQUIRED"):
                        fn(**options,executable=sys.executable,runner=runner)
        fake.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_mixed_root_denies_direct_pr_merge_wal_and_preview(self):
        store=self.business(phase="MERGE")
        seed_ledger(self.root)
        effect=Mock(side_effect=AssertionError("external operation"))
        wal=ExternalWAL(store)
        fsm=RunStateMachine(store)
        with patch("subprocess.Popen",effect),patch("gateforge.ops.issue_sync._build_client",effect):
            for action in (
                lambda:check_issue_claim_status(repo_id="github:org/sample",issue_number=7,state_root=self.root),
                lambda:open_pr_with_wal(state_root=self.root,run_id="business",profile={},
                                        pr_dispatch_fn=effect,legacy_guard=effect),
                lambda:execute_serial_merge(store=store,wal=wal,locks=fsm.locks,claims=fsm.claims,
                                            profile={},run_id="business",owner_epoch=1,repo_id="github:org/sample",
                                            domain_ids=[],base_branch="main",head_branch="topic",task_kind="feature",
                                            active_candidate_id="x",head_sha="d"*40,approval_receipt={},
                                            merge_dispatch_fn=effect,remote_state_fn=effect),
                lambda:wal.execute_with_wal(run_id="business", owner_epoch=1,op_type="pr_create",
                                            idempotency_key="test",request={},dispatch_fn=effect),
            ):
                with self.subTest(operation=action), self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
                    action()
        self.assertFalse(effect.mock_calls)
        self.assertFalse(wal.list_ops("business"))
        self.assertEqual(self.resources(store),(0,0))

    def test_cli_issue_lookup_static_rejection_and_ordinary_control(self):
        from test_batch3_drive_and_crossproof import _setup_workspace
        _,cfg,state,_,profile=_setup_workspace(self.root.parent)
        profile["integrations"]={"github":{"enabled":True}}
        (cfg/"profiles"/"proj-drive.json").write_text(json.dumps(profile))
        gh=Mock()
        gh.get_authenticated_login.return_value="synthetic"
        gh.get_issue.return_value={"assignees":[],"labels":[]}
        args=["--config-root",str(cfg),"--state-root",str(state),"run","--project","proj-drive",
              "--repo","main","--goal","test","--gh-issue","7","--dry-run"]
        with patch("gateforge.ops.issue_sync._build_client",return_value=gh) as client, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(args),0)
            self.assertEqual(gh.get_issue.call_count,1)
            seed_ledger(state)
            before={f:f.read_bytes() for f in state.iterdir() if f.is_file()}
            self.assertEqual(main(args),1)
            self.assertEqual(before,{f:f.read_bytes() for f in state.iterdir() if f.is_file()})
        client.assert_called_once()
        gh.get_authenticated_login.assert_called_once()
        gh.get_issue.assert_called_once()

    def test_provider_aliases_use_canonical_selector(self):
        for provider in ("openai","codex","codex_cli","host_runtime","orca","orca_host","host"):
            with self.subTest(provider=provider):
                store=ControlPlaneStore(self.db)
                run=store.create_run(run_id="work-"+provider,project_id="other",repo_id="local:demo",
                                     phase="IMPLEMENT",status="RUNNING",track="standard",
                                     routing_snapshot={"frozen_slots":{"slot:coder":{
                                         "provider":provider,"engine":"cli","model":"demo"}}})
                a=Attempt.prepare(store,run,"slot:coder",{},lambda _:None)
                a.advance("PREPARED","DISPATCHED")
                check_unscoped_launch(self.root)
                a.advance("DISPATCHED","UNKNOWN")
                check_unscoped_launch(self.root)
        seed_ledger(self.root)
        with self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
            check_unscoped_launch(self.root)

    @unittest.skipUnless(os.name=="posix","POSIX directory permissions")
    def test_new_state_private_under_group_writable_umask(self):
        old=os.umask(0o002)
        try:
            store=self.business()
        finally:
            os.umask(old)
        self.assertEqual(self.root.stat().st_mode&0o077,0)
        check_unscoped_launch(self.root)
        self.assertEqual(probe_index(self.root),({},1))
        self.root.chmod(0o775)
        with self.assertRaises(TransitionError):
            check_unscoped_launch(self.root)
        self.assertEqual(store.db_path.parent.stat().st_mode&0o777,0o775)

    def test_portable_read_path_never_downgrades_probe_ledger(self):
        from types import SimpleNamespace
        self.business()
        platform=SimpleNamespace(name="nt")
        with patch("gateforge.core.snapshot.os",platform),patch("gateforge.ops.inspection.os",platform):
            check_unscoped_launch(self.root)
            self.assertEqual(probe_index(self.root),({},1))
            seed_ledger(self.root)
            with self.assertRaises(TransitionError):
                probe_index(self.root)
            with self.assertRaises(TransitionError):
                check_unscoped_launch(self.root)
