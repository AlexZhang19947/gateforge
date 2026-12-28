"""B03. Simulated external operations only. No credentials or hosted service."""
import json
import unittest
from copy import deepcopy
from unittest.mock import Mock

from gateforge.core.locks import DomainClaimRegistry
from gateforge.core.wal import ExternalWAL, ReconcileOutcome, WALReconcileRequiredError, pr_number
from gateforge.ops.closeout import CloseoutPreconditionError, confirm_done
from gateforge.ops.drive import drive_run_pipeline
from gateforge.ops.merge_gate import MergeGateError, check_revision_evidence
from test_batch4_external_drive_and_crossproof_verify import _check_evidence, _deploy, _merge, _rehearse


class RemoteDeliveryTests(unittest.TestCase):
    def test_production_without_target_opens_only_a_proposal(self):
        import tempfile
        from pathlib import Path
        from offline_release import enable_rehearsal
        from gateforge.core.store import ControlPlaneStore
        from test_batch4_external_drive_and_crossproof_verify import (
            _setup_workspace, _seed_scout_run, _StubCoderAdapter, _StubReviewerAdapter,
        )
        enable_rehearsal(self)
        for empty in (None, [], [{"name": "staging"}], [{"name": "staging", "branch": "develop"}]):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as folder:
                _, cfg, state, models, profile = _setup_workspace(Path(folder), default_base_branch="main",
                                                                 environments=empty)
                if empty is None:
                    profile.pop("environments")
                    (cfg / "profiles/proj-b4.json").write_text(json.dumps(profile))
                _seed_scout_run(state_root=state, models_cfg=models, profile=profile,
                                run_id="hotfix", task_kind="hotfix")
                store = ControlPlaneStore(state / "state.db")
                merge = Mock(side_effect=_merge)
                args = dict(run_id="hotfix", state_root=state, config_root=cfg, ci_exit_code=0,
                            base_branch="main", human_prod_approved=True, human_hotfix_approved=True,
                            coder_adapter_override=_StubCoderAdapter(), reviewer_adapter_override=_StubReviewerAdapter([]),
                            pr_dispatch_fn=lambda req: {**req, "state":"open", "merged":False, "pr_number":77},
                            remote_state_fn=lambda: dict(_check_evidence(store,"hotfix"), base_branch="main"),
                            merge_dispatch_fn=merge)
                proposal = drive_run_pipeline(**args, until="pr")
                self.assertTrue(proposal["ok"], proposal)
                self.assertEqual(proposal["external_pr_number"], 77)
                result = drive_run_pipeline(**args, until="merge")
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["phase"], "MERGE")
                merge.assert_not_called()

    def test_number_aliases(self):
        for bad in (False, 0, -2, "01", "١", 1.0, {"id": 55}, {"number": 77, "pr_number": -1},
                    {"number": 77, "pr": {"number": 78}}, {"number": 1, "pr_number": True}):
            with self.subTest(bad=bad), self.assertRaises(WALReconcileRequiredError):
                pr_number(bad)
        self.assertEqual(pr_number({"number": "77", "pr_number": 77, "id": 201}), 77)

    def prepare(self, until="pr"):
        self.rid = "remote"
        self.store, _, self.state, self.cfg = _rehearse(self, self.rid, until, [{"name": "staging"}])
        self.wal = ExternalWAL(self.store)

    def drive(self, **kwargs):
        return drive_run_pipeline(run_id=self.rid, state_root=self.state, config_root=self.cfg, **kwargs)

    def test_in_lock_drift_and_precondition_denial(self):
        self.prepare()
        good = _check_evidence(self.store, self.rid)
        duplicate = deepcopy(good)
        duplicate["required_checks"].append("deploy")
        duplicate["required_apps"]["deploy"] = 102
        duplicate["check_runs"].append(dict(good["check_runs"][0], name="deploy"))
        with self.assertRaises(MergeGateError):
            check_revision_evidence(duplicate, good)
        for field, value in (("repo_id", "github:other/repo"), ("pr_number", 78), ("head_branch", "other"),
                             ("merge_tree_sha", "a"*40), ("approval_id", 999), ("atomic_merge", False),
                             ("state", "closed"), ("merged", True), ("approver_type", "Unknown"),
                             ("superseded", True), ("check_runs", [dict(good["check_runs"][0], superseded=True)]),
                             ("check_runs", [dict(good["check_runs"][0], base_sha="a"*40)]),
                             ("check_runs", [dict(good["check_runs"][0], id=109)])):
            with self.subTest(field=field):
                dispatch = Mock()
                result = self.drive(until="merge", remote_state_fn=Mock(side_effect=[good, {**good, field: value}]),
                                    merge_dispatch_fn=dispatch)
                self.assertFalse(result["ok"])
                dispatch.assert_not_called()
                self.assertEqual(self.store.get_run(self.rid)["phase"], "MERGE")

    def test_staging_target_cannot_disappear_after_pr(self):
        self.prepare()
        path = self.cfg / "profiles" / "proj-b4.json"
        profile = json.loads(path.read_text())
        profile["environments"] = []
        path.write_text(json.dumps(profile))
        dispatch = Mock()
        result = self.drive(until="merge", remote_state_fn=lambda: _check_evidence(self.store, self.rid),
                            merge_dispatch_fn=dispatch)
        self.assertFalse(result["ok"], result)
        dispatch.assert_not_called()

    def test_number_only_and_decimal_string_are_canonicalized_before_merge(self):
        self.prepare()
        remote = _check_evidence(self.store, self.rid)
        remote["number"] = str(remote.pop("pr_number"))
        dispatch = Mock(side_effect=_merge)
        result = self.drive(until="merge", remote_state_fn=lambda: remote, merge_dispatch_fn=dispatch)
        self.assertTrue(result["ok"], result)
        self.assertEqual(dispatch.call_args.args[0]["pr_number"], 77)

    def test_wrong_result_and_reconcile_keep_claims(self):
        self.prepare()
        remote = _check_evidence(self.store, self.rid)
        claims = DomainClaimRegistry(self.store)
        claims.claim(repo_id=remote["repo_id"], domain_id="core", run_id=self.rid)
        dispatch = Mock(side_effect=lambda req: dict(_merge(req), merge_sha=req["base_sha"]))
        result = self.drive(until="merge", remote_state_fn=lambda: remote, merge_dispatch_fn=dispatch)
        self.assertEqual(result["stop_reason"], "PENDING_WAL_RECONCILE", result)
        op, = self.wal.list_pending_reconcile(self.rid)
        self.assertEqual(op["state"], "UNKNOWN")
        request = op["request"]
        self.assertEqual(request["pr_number"], 77)
        for update in ({"pr_number": 78}, {"approval_id": 999}, {"actual_tree_sha": "e"*40},
                       {"merge_sha": request["base_sha"]}, {"merge_sha": "0"*40}, {"candidate_id": "other"},
                       {"actual_parent_sha": "f"*40}, {"parents": [request["head_sha"]]},
                       {"sha": "f"*40}, {"preconditions_enforced": False}):
            def probe(operation):
                operation["request"].update(update)
                return ReconcileOutcome("CONFIRMED", {**_merge(request), **update})
            with self.assertRaises(WALReconcileRequiredError):
                self.wal.reconcile_pending(run_id=self.rid, owner_epoch=1, probe_fn=probe)
        self.assertFalse(self.drive(until="merge", remote_state_fn=lambda: remote, merge_dispatch_fn=dispatch)["ok"])
        dispatch.assert_called_once()
        self.assertFalse(self.store.list_receipts(self.rid, "merge_receipt"))
        self.assertEqual(claims.list_claims(remote["repo_id"], "core"), [self.rid])
        self.wal.reconcile_pending(run_id=self.rid, owner_epoch=1,
                                   probe_fn=lambda _: ReconcileOutcome("CONFIRMED", _merge(request)))
        self.assertTrue(self.drive(until="merge")["ok"])
        self.assertEqual(claims.list_claims(remote["repo_id"], "core"), [])
        dispatch.assert_called_once()

    def test_confirmed_history_drift_does_not_restore_a_pr_number(self):
        self.prepare()
        self.store.update_run_cas(self.rid, 1, external_pr_number=None)
        op, = self.wal.list_ops(self.rid)
        for update in ({"repo_id": "github:wrong/repo"}, {"head_branch": "wrong"},
                       {"candidate_id": "stale"}, {"base_sha": "e"*40}):
            with self.store.transaction(run_id=self.rid) as conn:
                conn.execute("UPDATE wal_ops SET request_json=?,result_json=? WHERE op_id=?",
                             (json.dumps({**op["request"], **update}), json.dumps({**op["result"], **update}),
                              op["op_id"]))
            dispatch = Mock()
            result = self.drive(until="pr", pr_dispatch_fn=dispatch)
            self.assertFalse(result["ok"], result)
            dispatch.assert_not_called()
            self.assertIsNone(self.store.get_run(self.rid)["external_pr_number"])

    def test_staging_is_candidate_bound_and_requires_build_and_both_probes(self):
        self.prepare("merge")
        merge, = self.store.list_receipts(self.rid, "merge_receipt")
        self.store.add_receipt(self.rid, 1, "merge_receipt", {"merged": True}, candidate_id="other")
        good = {**_deploy(merge["payload"]), "status": "PASSED"}
        for field in ("artifact", "probe_before", "probe_after", "expected_artifact_digest"):
            def verify(*, merge_receipt, **kwargs):
                self.assertEqual(merge_receipt["candidate_id"], merge["candidate_id"])
                return {**good, field: None}
            result = self.drive(until="staging", staging_verify_fn=verify)
            self.assertEqual(result["stop_reason"], "STAGING_VERIFY_INVALID_OUTCOME", result)
        for field in ("probe_before", "probe_after"):
            for patch in ({"ok": False}, {"ok": 1}, {"environment": "dev"}):
                wrong = {**good, field: {**good[field], **patch}}
                result = self.drive(until="staging", staging_verify_fn=lambda **kwargs: wrong)
                self.assertEqual(result["stop_reason"], "STAGING_VERIFY_INVALID_OUTCOME", result)
        result = self.drive(until="staging", staging_verify_fn=lambda **kwargs: good)
        self.assertTrue(result["ok"], result)
        self.store.add_receipt(self.rid, 1, "staging_verify_receipt",
                               {**good, "probe_after": {}}, candidate_id=merge["candidate_id"])
        with self.assertRaises(CloseoutPreconditionError):
            confirm_done(store=self.store, wal=self.wal, run_id=self.rid, owner_epoch=1,
                         closes_issue=False, human_confirmed=True)

    def test_closeout_requires_exact_authorization_and_positive_acks_on_resume(self):
        store, _, _, _ = _rehearse(self, "issue", "merge",
                                     issue_refs={"closes": True, "github_issue": 12, "linear_id": "EX-1"})
        wal = ExternalWAL(store)
        gh = Mock(side_effect=lambda req: {**req, "closed": False})
        linear = Mock(side_effect=lambda req: {**req, "done": True})
        args = dict(store=store, wal=wal, run_id="issue", owner_epoch=1, human_confirmed=True,
                    github_issue=12, linear_id="EX-1", closes_issue=True,
                    github_dispatch_fn=gh, linear_dispatch_fn=linear)
        for override in ({"closes_issue": 1}, {"closes_issue": False}, {"github_issue": 14},
                         {"linear_id": "EX-2"}, {"linear_dispatch_fn": None}):
            with self.assertRaises(CloseoutPreconditionError):
                confirm_done(**{**args, **override})
        gh.assert_not_called()
        with self.assertRaises(WALReconcileRequiredError):
            confirm_done(**args)
        linear.assert_not_called()
        self.assertEqual(store.get_run("issue")["phase"], "GATE_DONE")
        self.assertFalse(store.list_receipts("issue", "confirm_done_receipt"))
        for change in ({"closed": False}, {"issue_number": 13}):
            with self.assertRaises(WALReconcileRequiredError):
                wal.reconcile_pending(run_id="issue", owner_epoch=1, probe_fn=lambda op: ReconcileOutcome(
                    "CONFIRMED", {**op["request"], "closed": True, **change}))
        wal.reconcile_pending(run_id="issue", owner_epoch=1, probe_fn=lambda op: ReconcileOutcome(
            "CONFIRMED", {**op["request"], "closed": True}))
        confirm_done(**args)
        self.assertEqual(store.get_run("issue")["phase"], "CLOSED")
        gh.assert_called_once()
        linear.assert_called_once()
