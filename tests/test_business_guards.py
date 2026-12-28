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
from resolution_fixtures import Authorities, Witness, historical, proposal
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
        fsm.claims.claim(repo_id="github:org/sample",domain_id="test",run_id="business",owner_epoch=epoch)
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
        self.assertEqual(seen,[])
        self.assertEqual(view["scope"], "STATIC_ONLY")
        self.assertNotIn("PRIVATE_MARKER",str(view))
        self.assertEqual(reconcile_runs_readonly(state_root=self.root)["scope"],"STATIC_ONLY")

    def test_driver_lease_before_or_after_review_blocks_seal(self):
        for early in (True,False):
            keys,control = Authorities(),Witness()
            lab=OfflineLedger(keys,control)
            self.addCleanup(lab.close)
            root=lab.fixture.db_path.parent
            a=historical(lab)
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
        a=historical(lab)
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

    @patch("gateforge.adapters.codex_cli.codex_preflight", return_value=None)
    def test_cli_issue_lookup_static_rejection_and_ordinary_control(self, _which):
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
            client.assert_not_called()
            args.append("--lookup-issue")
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
        with patch("gateforge.core.snapshot.os",platform), patch("gateforge.ops.inspection.os",platform), \
             patch("gateforge.routing.quota.os",platform), \
             patch.object(ControlPlaneStore,"_connect",side_effect=AssertionError("live connection")):
            check_unscoped_launch(self.root)
            self.assertEqual(probe_index(self.root),({},1))
        seed_ledger(self.root)
        before={p:p.read_bytes() for p in self.root.iterdir()}
        with patch("gateforge.core.snapshot.os",platform), patch("gateforge.ops.inspection.os",platform), \
             patch("gateforge.routing.quota.os",platform), \
             patch.object(ControlPlaneStore,"_connect",side_effect=AssertionError("live connection")):
            with self.assertRaises(TransitionError):
                probe_index(self.root)
            with self.assertRaises(TransitionError):
                check_unscoped_launch(self.root)
        self.assertEqual(before,{p:p.read_bytes() for p in self.root.iterdir()})

    def test_no_recovery_claim_or_callback_in_a_mixed_root(self):
        from gateforge.ops.orchestrator import resume_run_pipeline
        store=self.business()
        wal=ExternalWAL(store)
        wal.plan_and_record_intent(run_id="business", owner_epoch=1, op_type="pr_create",
                                   idempotency_key="example",request={})
        seed_ledger(self.root)
        callback=Mock(side_effect=AssertionError("external reconciliation"))
        for fn in (
            lambda:resume_run_pipeline(state_root=self.root,run_id="business",probe_fn=callback),
            lambda:wal.reconcile_pending(run_id="business",owner_epoch=1,probe_fn=callback),
        ):
            with self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
                fn()
            self.assertEqual(wal.get_op_by_key("example")["state"],"INTENT_RECORDED")
            self.assertEqual(self.resources(store),(0,0))
        callback.assert_not_called()

    @unittest.skipUnless(os.name=="posix","POSIX directory permissions")
    def test_first_delivery_and_rfc_create_private_roots(self):
        from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter
        from gateforge.ops.orchestrator import run_delivery_pipeline
        from gateforge.ops.discuss import write_rfc_artifact
        _,cfg,state,_,_=_setup_workspace(self.root.parent)
        self.assertFalse(state.exists())
        old=os.umask(0o002)
        try:
            result=run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="synthetic",state_root=state,
                                         config_root=cfg,adapter_override=_StubCoderAdapter(),local_check_commands=[])
            second=state.with_name("rfc-state")
            write_rfc_artifact(artifact={"rfc_id":"test"},state_root=second)
        finally:
            os.umask(old)
        self.assertTrue(result["ok"])
        for root in (state,second):
            self.assertEqual(root.stat().st_mode & 0o077,0)
            check_unscoped_launch(root)
        self.assertEqual(probe_index(state),({},1))

    def test_claim_and_batch_release_require_current_controller(self):
        fsm = self.own(2)
        for stale in (lambda: fsm.claims.release_all("business",owner_epoch=1),
                      lambda: fsm.locks.release_all_for_run("business",owner_epoch=1)):
            with self.assertRaises(EpochConflictError):
                stale()
            self.assertEqual(self.resources(fsm.store),(2,1))
        fsm.abort("business",2)
        for epoch in (2,3):
            with self.assertRaises(EpochConflictError):
                fsm.claims.claim(repo_id="github:org/sample",domain_id="test",run_id="business",owner_epoch=epoch)
        self.assertEqual(self.resources(fsm.store),(0,0))

    def test_reservation_cannot_adopt_changed_run_during_worktree_setup(self):
        from test_batch3_drive_and_crossproof import _setup_workspace
        from gateforge.ops.orchestrator import run_delivery_pipeline
        _,cfg,_,_,_=_setup_workspace(self.root.parent)
        for change in (dict(status="WAITING_HUMAN"),dict(branch_name="elsewhere"),
                       dict(worktree_path="elsewhere"),dict(routing_snapshot={}),
                       dict(status="TAKEN_OVER",increment_epoch=True)):
            rid="race_"+next(iter(change))+str(len(change))
            def change_pending(**kw):
                ControlPlaneStore(self.db).update_run_cas(rid,1,**change)
                return "a"*40
            invoke=Mock(side_effect=AssertionError)
            with self.subTest(change=change), patch("gateforge.ops.orchestrator.create_isolated_worktree",
                    side_effect=change_pending), patch("gateforge.ops.orchestrator.claim_github_issue",invoke), \
                    self.assertRaises((TransitionError,EpochConflictError)):
                run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="test",run_id=rid,
                                      config_root=cfg,state_root=self.root,gh_issue=1,adapter_override=invoke)
            self.assertFalse(invoke.mock_calls)
            events = ControlPlaneStore(self.db).list_events(rid)
            self.assertNotIn("IMPLEMENT_STARTED",[e["event_type"] for e in events])

    def test_empty_filter_without_database_is_rejected(self):
        with self.assertRaisesRegex(TransitionError,"PROJECT_REQUIRED"):
            reconcile_runs_readonly(state_root=self.root,project_id="  ")
        self.assertFalse(self.root.exists())

    def test_issue_preview_stops_between_client_calls(self):
        self.business()
        client=Mock()
        client.get_issue.side_effect=lambda *args:seed_ledger(self.root)
        with self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
            check_issue_claim_status(repo_id="github:org/sample",issue_number=1,state_root=self.root,client=client)
        client.get_authenticated_login.assert_not_called()

    def test_pr_dispatch_stops_if_scope_changes_after_branch_read(self):
        from gateforge.cli import _build_pr_dispatch_fn
        store = self.business(phase="MERGE")
        store.update_run_cas("business",1,branch_name="topic")
        def after(*args):
            seed_ledger(self.root)
            return "a"*40
        client=Mock()
        client.branch_sha.side_effect=after
        fn=_build_pr_dispatch_fn(state_root=self.root,run_id="business")
        with patch("gateforge.adapters.integrations.github.resolve_github_token",return_value="synthetic"), \
             patch("gateforge.adapters.integrations.github.GitHubClient",return_value=client), self.assertRaises(TransitionError):
            fn({"run_id":"business","owner_epoch":1,"repo_id":"github:org/sample",
                "branch_name":"topic","head_sha":"a"*40})
        client.branch_sha.assert_called_once()
        client.find_pr_by_head.assert_not_called()
        client.create_pull_request.assert_not_called()

    def test_external_wal_checks_actual_database_filename(self):
        store=self.business()
        seed_ledger(self.root)
        self.db.rename(self.root/"custom.db")
        store=ControlPlaneStore(self.root/"custom.db")
        callback=Mock()
        with self.assertRaises(TransitionError):
            ExternalWAL(store).execute_with_wal(run_id="business",owner_epoch=1,op_type="pr_create",
                                                idempotency_key="test",request={},dispatch_fn=callback)
        callback.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_no_scope_exemption_for_conflicting_alias_or_partial_policy(self):
        from gateforge.routing.quota import independent_slot
        slot=dict(provider="codex",engine="cli",model="demo",effort="high")
        self.assertTrue(independent_slot(slot))
        for mutation in (dict(adapter="orca_host"),dict(model_id="other"),dict(variant="low"),
                         dict(billing_policy={}),dict(permission_profile="demo"),dict(provider_id="opencode-go")):
            self.assertFalse(independent_slot({**slot,**mutation}))

    def test_fallback_requires_an_available_executor_before_commit(self):
        from gateforge.routing.policy import PoolSwitchDeniedError, evaluate_and_record_pool_switch
        from gateforge.adapters.orca_host import OrcaHostAdapter
        fallback=dict(pool="backup",provider="orca",engine="cli",model="demo",effort="high")
        store=self.business(slot=dict(pool="primary",provider="openai",model="demo",fallback_pools=[fallback]))
        old=store.get_run("business")["routing_snapshot"]
        for adapter in (None, OrcaHostAdapter(which_fn=lambda _:None), object()):
            with patch("gateforge.routing.policy.shutil.which",return_value=None), self.assertRaises(PoolSwitchDeniedError):
                evaluate_and_record_pool_switch(store=store,run_id="business",owner_epoch=1,slot_name="slot:coder",
                    phase="IMPLEMENT",candidate_id=None,failure_reason="timeout",original_executor_stopped=True,
                    partial_changed_files=[],prepared_adapter=adapter)
            self.assertEqual(store.get_run("business")["routing_snapshot"],old)

    @unittest.skipUnless(os.name=="posix","POSIX directory permissions")
    def test_shadow_report_new_state_private(self):
        from gateforge.ops.shadow_eval import write_shadow_report
        old=os.umask(0o002)
        try:
            write_shadow_report({"head_sha":"a"*40},self.root)
            self.business()
        finally:
            os.umask(old)
        self.assertEqual(self.root.stat().st_mode&0o077,0)
        check_unscoped_launch(self.root)

    def test_unresolved_probe_arriving_before_dispatch_stops_ordinary_callback(self):
        store=self.business(slot={"provider":"openai","adapter":"codex_cli","model":"demo"})
        a=Attempt.prepare(store,store.get_run("business"),"slot:coder",{},lambda _:None)
        seed_ledger(self.root)
        callback=Mock()
        with self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
            a.dispatch(callback)
        callback.assert_not_called()
        self.assertEqual(a.read()[0],"PREPARED")

    def test_driver_lease_between_reservation_and_write_preserves_evidence(self):
        keys,control=Authorities(),Witness()
        lab=OfflineLedger(keys,control)
        self.addCleanup(lab.close)
        a=historical(lab)
        lab.migrate()
        request=proposal(lab.review(a.attempt_id),keys)
        reserve=control.reserve
        def race(*args):
            ticket=reserve(*args)
            with lab._transaction(write=True) as db:
                db.execute("INSERT INTO locks VALUES (?,1,?,1,1,2)",("drive:"+a.run_id,a.run_id+":drv:late"))
            return ticket
        with patch.object(control,"reserve",side_effect=race), self.assertRaisesRegex(Refused,"INELIGIBLE"):
            lab.seal(request)
        self.assertIsNotNone(control.pending)
        with lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM locks").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0],0)

    @unittest.skipUnless(os.name=="posix","POSIX directory permissions")
    def test_untrusted_empty_root_denied_without_chmod_or_lock(self):
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o775)
        with self.assertRaisesRegex(TransitionError,"GO_SCOPE_UNVERIFIED"):
            check_unscoped_launch(self.root)
        with patch("gateforge.ops.issue_sync._build_client") as client, self.assertRaises(TransitionError):
            check_issue_claim_status(repo_id="github:org/sample",issue_number=1,state_root=self.root)
        client.assert_not_called()
        self.assertEqual(self.root.stat().st_mode&0o777,0o775)
        self.assertFalse(list(self.root.iterdir()))

    def test_replaced_business_file_cannot_invoke_old_callbacks(self):
        from gateforge.ops import inspection
        self.business()
        other=ControlPlaneStore(self.root/"alternate.db")
        inventory=inspection.inventory
        def swap(*args,**kwargs):
            view=inventory(*args,**kwargs)
            os.replace(other.db_path,self.db)
            return view
        callback=Mock(side_effect=AssertionError)
        with patch.object(inspection,"inventory",side_effect=swap):
            view=reconcile_runs_readonly(state_root=self.root,worktree_inspector=callback,
                                         pid_alive_fn=callback,external_probe_fn=callback)
        self.assertEqual(view["scope"],"STATIC_ONLY")
        callback.assert_not_called()

    def test_discussion_rechecks_after_factory_and_between_participants(self):
        from gateforge.ops.discuss import run_discuss
        for phase in ("factory","first"):
            root=self.root/phase
            adapter=Mock()
            def factory(participant):
                if phase=="factory":
                    seed_ledger(root)
                return adapter
            def respond(**kwargs):
                seed_ledger(root)
                return {"actual_model":"demo","exit_code":0,"stdout":"{}","stderr":""}
            adapter.invoke.side_effect=respond
            with self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
                run_discuss(topic="offline",state_root=root,
                            participants=[{"model":"demo","id":str(i)} for i in range(2)],adapter_factory=factory)
            self.assertEqual(adapter.invoke.call_count,int(phase=="first"))

    def test_no_git_or_checks_after_late_unknown(self):
        from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter
        from gateforge.ops.orchestrator import run_delivery_pipeline
        from gateforge.ops.usage import usage_report
        from dataclasses import replace
        _,cfg,state,_,_=_setup_workspace(self.root.parent)
        def invoke(**kwargs):
            result=_StubCoderAdapter().invoke(**kwargs)
            seed_ledger(state)
            return replace(result,usage={"input_tokens":7})
        adapter=Mock()
        adapter.invoke.side_effect=invoke
        effects=Mock(side_effect=AssertionError("external action after lost admission"))
        with patch("gateforge.ops.orchestrator._freeze_output",effects), \
             patch("gateforge.ops.orchestrator.run_local_checks",effects), \
             self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
            run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="test",run_id="late",
                                  state_root=state,config_root=cfg,adapter_override=adapter)
        effects.assert_not_called()
        reported=usage_report(state,"late")
        self.assertEqual(reported["attempts"][0]["state"],"UNKNOWN")
        self.assertEqual(reported["observed"]["tokens"]["input"],7)

    def test_issue_comment_read_cannot_authorize_later_post(self):
        from gateforge.ops.issue_sync import claim_github_issue
        from gateforge.adapters.integrations.github import GitHubClient
        store=self.business()
        client=GitHubClient(token="synthetic")
        client.get_issue=Mock(return_value={"assignees":[{"login":"demo"}],"labels":[]})
        client.get_authenticated_login=Mock(return_value="demo")
        def request(method,*args):
            self.assertEqual(method,"GET")
            seed_ledger(self.root)
            return []
        client._request=Mock(side_effect=request)
        with self.assertRaisesRegex(TransitionError,"GO_ALLOWANCE_UNRESOLVED"):
            claim_github_issue(store=store,run_id="business",owner_epoch=1,repo_id="github:org/sample",
                               issue_number=1,branch_name="topic",base_branch="main",
                               profile={"integrations":{"github":{"enabled":True}}},client=client)
        self.assertEqual(client._request.call_count,1)

    def test_issue_assignment_then_cancel_stops_remaining_writes(self):
        from gateforge.ops.issue_sync import claim_github_issue
        store=self.business()
        client=Mock()
        client.get_issue.return_value={"assignees":[],"labels":[]}
        client.get_authenticated_login.return_value="demo"
        client.add_assignees.side_effect=lambda *args:RunStateMachine(store).abort("business",1)
        with self.assertRaises(EpochConflictError):
            claim_github_issue(store=store,run_id="business",owner_epoch=1,repo_id="github:org/sample",
                               issue_number=1,branch_name="topic",base_branch="main",
                               profile={"integrations":{"github":{"enabled":True,"in_progress_label":"busy"}}},
                               client=client)
        client.add_assignees.assert_called_once()
        client.add_labels.assert_not_called()
        client.upsert_idempotent_issue_linkback.assert_not_called()
        self.assertEqual(ExternalWAL(store).list_ops("business")[0]["state"],"DISPATCHED")

    def test_unavailable_or_changed_scope_preserves_fallback_budget(self):
        from gateforge.routing.policy import PoolSwitchDeniedError,evaluate_and_record_pool_switch
        from gateforge.adapters.orca_host import OrcaHostAdapter
        fallback=dict(pool="backup",provider="orca",engine="cli",model="demo",effort="high")
        store=self.business(slot=dict(pool="primary",provider="openai",model="demo",fallback_pools=[fallback]))
        original=store.get_run("business")["routing_snapshot"]
        missing=OrcaHostAdapter(binary="offline-missing",which_fn=lambda name:"orca" if name=="orca" else None)
        broken=Mock()
        broken.is_available.side_effect=OSError
        drift=Mock()
        def change():
            seed_ledger(self.root)
            return True
        drift.is_available.side_effect=change
        for target in (missing,broken,drift):
            with self.assertRaises(PoolSwitchDeniedError):
                evaluate_and_record_pool_switch(store=store,run_id="business",owner_epoch=1,slot_name="slot:coder",
                    phase="IMPLEMENT",candidate_id=None,failure_reason="timeout",original_executor_stopped=True,
                    partial_changed_files=[],expected_slot=fallback,prepared_adapter=target)
            self.assertEqual(store.get_run("business")["routing_snapshot"],original)
        drift.is_available.assert_called_once()

    def test_pr_owner_change_after_lookup_never_creates(self):
        from gateforge.cli import _build_pr_dispatch_fn
        for outcome in ("cancel","takeover","normal"):
            with self.subTest(outcome=outcome),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                store=ControlPlaneStore(root/"state.db")
                store.create_run(run_id="business",project_id="demo",repo_id="github:org/sample",
                                 branch_name="topic",phase="MERGE",status="RUNNING",track="standard")
                client=Mock()
                client.branch_sha.side_effect=lambda owner,repo,branch: ("a" if branch=="topic" else "b")*40
                client.create_pull_request.return_value={"state":"open","number":7,
                    "head":{"sha":"a"*40,"ref":"topic","repo":{"full_name":"org/sample"}},
                    "base":{"sha":"b"*40,"ref":"main","repo":{"full_name":"org/sample"}}}
                store.update_run_cas("business",1,active_candidate_id="fixture")
                def change_owner(*args):
                    fsm=RunStateMachine(store)
                    if outcome=="cancel":
                        fsm.abort("business",1)
                    if outcome=="takeover":
                        fsm.takeover("business",1,is_executor_stopped_fn=lambda _:True)
                    return None
                client.find_pr_by_head.side_effect=change_owner
                wal=ExternalWAL(store)
                fn=_build_pr_dispatch_fn(state_root=root,run_id="business")
                def send():
                    return wal.execute_with_wal(run_id="business",owner_epoch=1,op_type="pr_create",
                        idempotency_key="topic",request={"run_id":"business","repo_id":"github:org/sample",
                            "branch_name":"topic","base_branch":"main","head_sha":"a"*40,
                            "head_branch":"topic","base_sha":"b"*40,"merge_tree_sha":"c"*40,
                            "candidate_id":"fixture"},
                        dispatch_fn=lambda r:fn({**r,"owner_epoch":1}))
                with patch("gateforge.adapters.integrations.github.resolve_github_token",return_value="synthetic"), \
                     patch("gateforge.adapters.integrations.github.GitHubClient",return_value=client):
                    if outcome=="normal":
                        self.assertEqual(send()["state"],"CONFIRMED")
                        client.create_pull_request.assert_called_once()
                    else:
                        with self.assertRaises(EpochConflictError):
                            send()
                        client.create_pull_request.assert_not_called()
                        self.assertEqual(wal.get_op_by_key("topic")["state"],"DISPATCHED")
                client.find_pr_by_head.assert_called_once()

    def test_portable_reconciliation_never_signals_a_process(self):
        from types import SimpleNamespace
        from gateforge.ops.reconcile import is_pid_alive
        store=self.business()
        store.update_run_cas("business",1,active_executor_pid=123)
        forbidden=Mock(side_effect=AssertionError)
        platform=SimpleNamespace(name="nt",kill=forbidden)
        with patch("gateforge.ops.reconcile.os",platform), patch("gateforge.core.snapshot.os",platform), \
             patch("gateforge.ops.inspection.os",platform),patch("gateforge.routing.quota.os",platform):
            self.assertIsNone(is_pid_alive(123))
            result=reconcile_runs_readonly(state_root=self.root,worktree_inspector=forbidden,
                                           external_probe_fn=forbidden,pid_alive_fn=forbidden)
        self.assertEqual(result["pid_state"],"UNKNOWN")
        self.assertEqual(result["scope"],"STATIC_ONLY")
        self.assertFalse(result["orphan_candidates"])
        forbidden.assert_not_called()

    def test_wal_rechecks_owner_after_claim_and_before_external_callback(self):
        from gateforge.routing import quota
        store=self.business()
        wal=ExternalWAL(store)
        launch=quota.check_store_launch
        callback=Mock()
        def cancel(*args):
            launch(*args)
            if any(row["state"]=="DISPATCHED" for row in wal.list_ops("business")):
                RunStateMachine(store).abort("business",1)
        with patch.object(quota,"check_store_launch",side_effect=cancel),self.assertRaises(EpochConflictError):
            wal.execute_with_wal(run_id="business",owner_epoch=1,op_type="pr_create",
                                 idempotency_key="write",request={},dispatch_fn=callback)
        callback.assert_not_called()
        self.assertEqual(wal.list_ops("business")[0]["state"],"DISPATCHED")

    def test_reconciliation_cannot_probe_after_takeover(self):
        from gateforge.routing import quota
        store=self.business()
        wal=ExternalWAL(store)
        with self.assertRaises(OSError):
            wal.execute_with_wal(run_id="business",owner_epoch=1,op_type="pr_create",
                                 idempotency_key="read",request={},dispatch_fn=Mock(side_effect=OSError))
        launch=quota.check_store_launch
        callback=Mock()
        def take(*args):
            launch(*args)
            if wal.list_ops("business")[0]["state"]=="RECONCILE":
                RunStateMachine(store).takeover("business",1,is_executor_stopped_fn=lambda _:True)
        with patch.object(quota,"check_store_launch",side_effect=take),self.assertRaises(EpochConflictError):
            wal.reconcile_pending(run_id="business",owner_epoch=1,probe_fn=callback)
        callback.assert_not_called()

    def test_busy_coder_cannot_replace_route_or_freeze_unrelated_project(self):
        from gateforge.routing.policy import PoolSwitchDeniedError, evaluate_and_record_pool_switch
        from gateforge.routing.quota import check_unscoped_launch
        fallback=dict(pool="backup",provider="orca",engine="cli",model="demo",effort="high")
        store=self.business(slot=dict(pool="primary",provider="openai",model="demo",effort="high",
                                      fallback_pools=[fallback]))
        run=store.get_run("business")
        a=Attempt.prepare(store,run,"slot:coder",{},lambda _:None)
        for old,new in (("PREPARED","DISPATCHED"),("DISPATCHED","UNKNOWN")):
            a.advance(old,new)
            with self.assertRaisesRegex(PoolSwitchDeniedError,"FALLBACK_PENDING_OPERATION"):
                evaluate_and_record_pool_switch(store=store,run_id="business",owner_epoch=1,slot_name="slot:coder",
                    phase="IMPLEMENT",candidate_id=None,failure_reason="timeout",original_executor_stopped=True,
                    partial_changed_files=[],prepared_adapter=Mock(is_available=Mock(return_value=True)))
            self.assertEqual(store.get_run("business")["routing_snapshot"],run["routing_snapshot"])
            check_unscoped_launch(self.root)
        store.create_run(run_id="other",project_id="other",repo_id="local:other",phase="SCOUT",status="READY",
                         track="standard",routing_snapshot={})
        self.assertEqual(store.get_run("other")["status"],"READY")

    def test_shadow_unknown_at_first_or_later_git_handoff(self):
        from gateforge.ops.shadow_eval import evaluate_git_diff_shadow
        def first_git(*args,**kwargs):
            seed_ledger(self.root)
            return Mock(stdout=b"abc")
        with patch("gateforge.ops.shadow_eval._run_git",side_effect=first_git) as git:
            for _ in range(2):
                with self.assertRaises(TransitionError):
                    evaluate_git_diff_shadow(repo_path=self.root,state_root=self.root,base_ref="HEAD")
            self.assertEqual(git.call_count,1)

    def test_claim_pause_same_epoch_stops_further_writes(self):
        from gateforge.ops.issue_sync import claim_github_issue
        store=self.business()
        client=Mock()
        client.get_issue.return_value={"assignees":[],"labels":[]}
        client.get_authenticated_login.return_value="demo"
        client.add_assignees.side_effect=lambda *args:store.update_run_cas("business",1,status="BLOCKED")
        with self.assertRaisesRegex(TransitionError,"ISSUE_AUTHORITY_CHANGED"):
            claim_github_issue(store=store,run_id="business",owner_epoch=1,repo_id="github:org/sample",
                               issue_number=1,branch_name="topic",base_branch="main",
                               profile={"integrations":{"github":{"enabled":True,"in_progress_label":"busy"}}},
                               client=client)
        client.add_assignees.assert_called_once()
        client.add_labels.assert_not_called()
        client.upsert_idempotent_issue_linkback.assert_not_called()

    def test_auto_crossproof_blocks_before_participants(self):
        from gateforge.ops.discuss import run_discuss
        factory=Mock()
        with patch.object(crossproof,"detect_crossproof",return_value=Mock(available=True)), \
             self.assertRaises(crossproof.CrossproofUnavailableError):
            run_discuss(topic="test",state_root=self.root,tier="L",verifier="auto",
                        participants=[{"model":"demo","provider":"openai"}],adapter_factory=factory)
        factory.assert_not_called()
