"""Automated A01-A29 failure-path acceptance matrix for gateforge v1.8.0."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from gateforge.cli import compute_dry_run_plan
from gateforge.contracts.schemas import (
    ContractValidationError,
    make_task_contract,
    validate_execution_handoff,
    validate_verification_verdict,
)
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import PolicyGateError, RunStateMachine, TransitionError, check_branch_and_production_gate
from gateforge.core.locks import (
    DomainClaimRegistry,
    LEVEL_DOMAIN,
    LEVEL_MERGE,
    LEVEL_REPO,
    LegacyOwnershipConflictError,
    LegacyOwnershipGuard,
    LockContentionError,
    LockOrderError,
    OrderedLockManager,
)
from gateforge.core.redactor import REDACTED, contains_secret
from gateforge.core.store import ControlPlaneStore, EpochConflictError
from gateforge.core.wal import ExternalWAL, ReconcileOutcome
from gateforge.ops.closeout import CleanupSafetyError, archive_run, cleanup_run, confirm_done
from gateforge.ops.merge_gate import (
    ApprovalStaleError,
    DeploymentMismatchError,
    assert_approval_matches_candidate,
    execute_serial_merge,
    verify_staging_deployment,
)
from gateforge.routing.config import init_project_files, load_models_config, load_project_profile
from gateforge.routing.policy import RoutingPolicyError, build_frozen_routing_snapshot, verify_actual_model
from gateforge.verification.grounding import evaluate_finding_grounding, snippet_sha256
from gateforge.verification.pre_handoff import LocalCheckResult, build_control_plane_handoff
from gateforge.verification.tamper_guard import detect_test_tampering
from gateforge.verification.triage import classify_ci_failure
from gateforge.verification.tribunal import build_verdict, detect_code_oscillation


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestAcceptanceMatrixA01ToA29(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = ControlPlaneStore(self.tmp / "state.db")
        self.cas = RedactedCAS(self.tmp / "cas")
        self.clock = FakeClock()
        self.locks = OrderedLockManager(self.store, clock_fn=self.clock)
        self.claims = DomainClaimRegistry(self.store)
        self.wal = ExternalWAL(self.store)
        self.fsm = RunStateMachine(self.store, locks=self.locks, claims=self.claims, max_pre_handoff_retries=2)

        self.models_cfg = {
            "schema_version": "models.v1",
            "pools": {
                "p_cli": {"engine": "cli", "provider": "openai", "family": "openai", "allowed_data_tiers": ["public", "private"]},
                "p_alt": {"engine": "cli", "provider": "opencode", "family": "deepseek", "allowed_data_tiers": ["public", "private"]},
                "p_host": {"engine": "host", "provider": "host_runtime", "family": "google", "allowed_data_tiers": ["public", "private"]},
            },
            "slots": {
                "slot:coordinator": {"pool": "p_host", "model": "gemini-4-neon", "effort": "medium"},
                "slot:coder": {"pool": "p_alt", "model": "opencode-go/deepseek-v4.1-flash", "effort": "high"},
                "slot:auditor": {"pool": "p_cli", "model": "gpt-6.3-astra", "effort": "high"},
            },
        }
        self.profile = {
            "schema_version": "profile.v1",
            "project_id": "demo-app",
            "data_tier": "private",
            "allowed_providers": ["openai", "opencode", "host_runtime"],
            "repos": {
                "backend": {"repo_id": "github:org/backend", "local_path": str(self.tmp / "repo"), "default_base_branch": "develop"}
            },
            "release_topology": {
                "mode": "two_stage_promotion",
                "integration_branch": "develop",
                "production_branch": "main",
                "production_gate": "mandatory_human",
            },
            "environments": [{"name": "staging", "branch": "develop"}],
            "high_risk_paths": ["alembic/", ".github/"],
            "approval_policy": {"default": "bot_auto_approve", "high_risk": "human_peer_review"},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_sample_run(
        self,
        run_id: str = "run_1",
        track: str = "standard",
        task_kind: str = "feature",
        *,
        enter_implement: bool = False,
    ) -> dict:
        tc = make_task_contract(
            run_id=run_id,
            project_id="demo-app",
            repo_id="github:org/backend",
            tier="S" if track == "fast" else "M",
            risk="normal",
            track=track,
            task_kind=task_kind,
            objective="Fix validation",
            root_cause="Missing boundary check",
            acceptance_criteria=[{"id": "AC-1", "desc": "Reject invalid input", "verify_type": "automated"}],
            expected_paths=["app/service.py"],
        )
        snap = build_frozen_routing_snapshot(models_cfg=self.models_cfg, profile=self.profile, track=track)
        run = self.fsm.start_run(task_contract=tc, routing_snapshot=snap, branch_name=f"gateforge/{run_id}")
        if enter_implement:
            run = self.fsm.transition(run_id, run["owner_epoch"], phase="IMPLEMENT", status="RUNNING")
        return run

    def _advance_to_gate_done(self, run_id: str) -> dict:
        run = self._start_sample_run(run_id, enter_implement=True)
        ep = run["owner_epoch"]
        h = self._make_handoff(run_id, 1, ep)
        self.fsm.submit_handoff(run_id, ep, h, high_risk_paths=[])
        v = build_verdict(
            verdict_id=f"v_{run_id}",
            run_id=run_id,
            round_num=1,
            bound_candidate_id=h["candidate"]["candidate_id"],
            ci_triage=classify_ci_failure(exit_code=0, log_text="ok").to_contract_dict(),
            findings=[],
            oscillation_detected=False,
        )
        self.fsm.submit_verdict(run_id, ep, v)
        self.store.add_receipt(run_id, ep, "merge_receipt", {"merged": True, "merge_sha": "e" * 40}, candidate_id=h["candidate"]["candidate_id"])
        return self.fsm.mark_staging_not_applicable(run_id, ep)

    def _make_handoff(self, run_id: str, round_num: int, epoch: int, **kw) -> dict:
        defaults = dict(
            run_id=run_id,
            round_num=round_num,
            owner_epoch=epoch,
            base_sha="a" * 40,
            head_sha="b" * 40,
            merge_tree_sha="c" * 40,
            diff_text="diff --git a/app/service.py b/app/service.py\n+x = 1\n",
            changed_files=["app/service.py"],
            expected_paths=["app/service.py"],
            high_risk_paths=["alembic/", ".github/"],
            local_checks=[LocalCheckResult("pytest -q", 0, self.cas.put_text("1 passed"))],
        )
        defaults.update(kw)
        return build_control_plane_handoff(**defaults)

    def test_A01_pr_create_crash_reconciles_without_duplicate(self) -> None:
        run = self._start_sample_run("run_a01")
        with self.assertRaises(RuntimeError):
            self.wal.execute_with_wal(
                run_id=run["run_id"],
                owner_epoch=run["owner_epoch"],
                op_type="pr_create",
                idempotency_key="pr_create:run_a01",
                request={"branch": "gateforge/run_a01"},
                dispatch_fn=lambda _: (_ for _ in ()).throw(RuntimeError("crash after remote PR created")),
            )
        reconciled = self.wal.reconcile_pending(
            run_id=run["run_id"],
            owner_epoch=run["owner_epoch"],
            probe_fn=lambda op: ReconcileOutcome("CONFIRMED", {"pr_number": 42}),
        )
        self.assertEqual(reconciled[0]["state"], "CONFIRMED")
        self.assertEqual(reconciled[0]["result"]["pr_number"], 42)
        # Re-executing same idempotency key does NOT dispatch a second PR.
        calls = 0
        def _should_not_run(_):
            nonlocal calls
            calls += 1
            return {}
        again = self.wal.execute_with_wal(
            run_id=run["run_id"],
            owner_epoch=run["owner_epoch"],
            op_type="pr_create",
            idempotency_key="pr_create:run_a01",
            request={"branch": "gateforge/run_a01"},
            dispatch_fn=_should_not_run,
        )
        self.assertEqual(calls, 0)
        self.assertEqual(again["state"], "CONFIRMED")

    def test_A02_merge_timeout_reconciles_without_duplicate_merge(self) -> None:
        run = self._start_sample_run("run_a02")
        with self.assertRaises(TimeoutError):
            self.wal.execute_with_wal(
                run_id=run["run_id"],
                owner_epoch=run["owner_epoch"],
                op_type="pr_merge",
                idempotency_key="merge:run_a02:cand1",
                request={"pr_number": 7},
                dispatch_fn=lambda _: (_ for _ in ()).throw(TimeoutError("network timeout")),
            )
        # Simulate crash mid-RECONCILE as well: resume must still pick up RECONCILE state.
        op = self.wal.list_ops(run["run_id"])[0]
        self.wal._transition_state(op["op_id"], run["run_id"], run["owner_epoch"], "RECONCILE")
        pending = self.wal.list_pending_reconcile(run["run_id"])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "RECONCILE")
        done = self.wal.reconcile_pending(
            run_id=run["run_id"],
            owner_epoch=run["owner_epoch"],
            probe_fn=lambda _: ReconcileOutcome("CONFIRMED", {"merged": True, "merge_sha": "d" * 40}),
        )
        self.assertEqual(done[0]["state"], "CONFIRMED")
        self.assertEqual(self.wal.list_pending_reconcile(run["run_id"]), [])

    def test_A03_takeover_refused_while_executor_running(self) -> None:
        run = self._start_sample_run("run_a03")
        self.store.update_run_cas(run["run_id"], run["owner_epoch"], active_executor_pid=99999)
        with self.assertRaises(TransitionError):
            self.fsm.takeover(run["run_id"], run["owner_epoch"], is_executor_stopped_fn=lambda pid: False)

    def test_A04_concurrent_resume_only_one_owner_epoch_wins(self) -> None:
        run = self._start_sample_run("run_a04")
        ep = run["owner_epoch"]
        winner = self.store.update_run_cas(run["run_id"], ep, increment_epoch=True, status="RUNNING")
        self.assertEqual(winner["owner_epoch"], ep + 1)
        with self.assertRaises(EpochConflictError):
            self.store.update_run_cas(run["run_id"], ep, increment_epoch=True, status="RUNNING")

    def test_A05_legacy_owned_pr_rejected(self) -> None:
        lock_dir = self.tmp / "legacy_locks"
        lock_dir.mkdir()
        (lock_dir / "repo_pr_108.lock").write_text("active", encoding="utf-8")
        guard = LegacyOwnershipGuard(legacy_lock_dir=lock_dir)
        with self.assertRaises(LegacyOwnershipConflictError):
            guard.assert_not_legacy_owned(repo_id="github:org/backend", pr_number=108)

    def test_A06_base_change_creates_new_candidate_invalidating_old_verdict(self) -> None:
        run = self._start_sample_run("run_a06", enter_implement=True)
        h1 = self._make_handoff("run_a06", 1, run["owner_epoch"], base_sha="1" * 40, merge_tree_sha="2" * 40)
        self.fsm.submit_handoff("run_a06", run["owner_epoch"], h1)
        # Rebase onto a new base_sha produces a different candidate_id even with identical diff text.
        h2 = self._make_handoff("run_a06", 2, run["owner_epoch"], base_sha="9" * 40, merge_tree_sha="8" * 40)
        self.assertNotEqual(h1["candidate"]["candidate_id"], h2["candidate"]["candidate_id"])
        self.fsm.submit_handoff("run_a06", run["owner_epoch"], h2)
        stale_verdict = build_verdict(
            verdict_id="v1",
            run_id="run_a06",
            round_num=1,
            bound_candidate_id=h1["candidate"]["candidate_id"],
            ci_triage=classify_ci_failure(exit_code=0, log_text="ok").to_contract_dict(),
            findings=[],
            oscillation_detected=False,
        )
        with self.assertRaises(TransitionError):
            self.fsm.submit_verdict("run_a06", run["owner_epoch"], stale_verdict)

    def test_A07_approval_invalidated_when_candidate_sha_changes(self) -> None:
        with self.assertRaises(ApprovalStaleError):
            assert_approval_matches_candidate(
                approval_receipt={"candidate_id": "cand_old", "commit_id": "a" * 40},
                active_candidate_id="cand_new",
                head_sha="b" * 40,
            )

    def test_A08_staging_overwritten_mid_verify_marked_superseded(self) -> None:
        out = verify_staging_deployment(
            merge_sha="m" * 40,
            expected_artifact_digest="sha256:img1",
            probe_before={"deployed_sha": "s1" * 20, "runtime_artifact_digest": "sha256:img1"},
            probe_after={"deployed_sha": "s2" * 20, "runtime_artifact_digest": "sha256:img2"},
            is_ancestor_fn=lambda m, d: True,
            smoke_passed=False,
        )
        self.assertEqual(out.status, "SUPERSEDED")

    def test_A09_same_git_sha_different_artifact_digest_rejected(self) -> None:
        with self.assertRaises(DeploymentMismatchError):
            verify_staging_deployment(
                merge_sha="m" * 40,
                expected_artifact_digest="sha256:expected_img",
                probe_before={"deployed_sha": "m" * 40, "runtime_artifact_digest": "sha256:other_img"},
                probe_after={"deployed_sha": "m" * 40, "runtime_artifact_digest": "sha256:other_img"},
                is_ancestor_fn=lambda m, d: True,
                smoke_passed=True,
            )

    def test_A10_executor_cannot_self_dismiss_blocking_finding(self) -> None:
        run = self._start_sample_run("run_a10")
        h = self._make_handoff(
            "run_a10",
            1,
            run["owner_epoch"],
            rebuttal_requests=[
                {"finding_id": "F-1", "bound_verdict_id": "v1", "rationale": "pytest passed", "action": "DISMISSED"}
            ],
        )
        with self.assertRaises(ContractValidationError):
            validate_execution_handoff(h)

    def test_A11_fixture_weakening_triggers_tamper_warning(self) -> None:
        warnings = detect_test_tampering(
            base_test_ids=["test_a", "test_b"],
            head_test_ids=["test_a"],
            changed_files=["tests/conftest.py"],
            protected_test_paths=["tests/"],
        )
        codes = {w["code"] for w in warnings}
        self.assertIn("TESTS_REMOVED", codes)
        self.assertIn("TEST_FIXTURE_MODIFIED", codes)

    def test_A12_out_of_diff_evidence_grounded_and_ungrounded_not_silently_dropped(self) -> None:
        repo = self.tmp / "repo_a12"
        repo.mkdir()
        caller = repo / "app" / "caller.py"
        caller.parent.mkdir(parents=True)
        caller.write_text("line1\ncall_service()\nline3\n", encoding="utf-8")

        grounded = evaluate_finding_grounding(
            repo_root=repo,
            finding={
                "finding_id": "F-1",
                "severity": "blocking",
                "summary": "Caller broken outside diff",
                "evidence_refs": [{"path": "app/caller.py", "lines": "2-2", "snippet_sha256": snippet_sha256("call_service()")}],
            },
        )
        self.assertEqual(grounded["grounding_status"], "grounded")

        first_miss = evaluate_finding_grounding(
            repo_root=repo,
            finding={"finding_id": "F-2", "severity": "blocking", "summary": "Missing ref", "evidence_refs": []},
            supplement_attempt=0,
        )
        self.assertEqual(first_miss["grounding_status"], "needs_evidence")
        second_miss = evaluate_finding_grounding(
            repo_root=repo,
            finding={"finding_id": "F-2", "severity": "blocking", "summary": "Missing ref", "evidence_refs": []},
            supplement_attempt=1,
        )
        self.assertEqual(second_miss["grounding_status"], "escalated_human")

    def test_A13_ambiguous_ci_timeout_stays_unknown_never_green(self) -> None:
        tri = classify_ci_failure(exit_code=124, log_text="Command timed out after 600s")
        self.assertEqual(tri.category, "UNKNOWN")
        self.assertFalse(tri.rerun_allowed)
        verdict = build_verdict(
            verdict_id="v_a13",
            run_id="run_a13",
            round_num=1,
            bound_candidate_id="cand_x",
            ci_triage=tri.to_contract_dict(),
            findings=[],
            oscillation_detected=False,
        )
        self.assertEqual(verdict["tribunal_decision"], "BLOCKED")

    def test_A14_same_diff_infra_rerun_not_counted_as_oscillation(self) -> None:
        h1 = self._make_handoff("run_a14", 1, 1)
        diff_sha = h1["candidate"]["canonical_diff_sha256"]
        self.assertFalse(
            detect_code_oscillation(
                current_diff_sha256=diff_sha,
                prior_handoffs=[h1],
                triggered_by_infra_rerun=True,
            )
        )
        self.assertTrue(
            detect_code_oscillation(
                current_diff_sha256=diff_sha,
                prior_handoffs=[h1],
                triggered_by_infra_rerun=False,
            )
        )

    def test_A15_fast_track_hitting_high_risk_path_auto_upgrades_to_heavy(self) -> None:
        run = self._start_sample_run("run_a15", track="fast", enter_implement=True)
        self.assertEqual(run["track"], "fast")
        h = self._make_handoff("run_a15", 1, run["owner_epoch"], changed_files=["alembic/versions/001.py"])
        updated = self.fsm.submit_handoff("run_a15", run["owner_epoch"], h, high_risk_paths=["alembic/"])
        self.assertEqual(updated["track"], "heavy")
        self.assertEqual(updated["status"], "WAITING_HUMAN")

    def test_A16_partial_delivery_keeps_parent_issue_open(self) -> None:
        run = self._advance_to_gate_done("run_a16")
        actions_seen: list[str] = []
        res = confirm_done(
            store=self.store,
            wal=self.wal,
            run_id=run["run_id"],
            owner_epoch=run["owner_epoch"],
            closes_issue=False,
            human_confirmed=True,
            github_issue=55,
            github_dispatch_fn=lambda req: (actions_seen.append(req["action"]) or {"ok": True}),
            linear_id="ISS-55",
            linear_dispatch_fn=lambda req: (actions_seen.append(req["action"]) or {"ok": True}),
        )
        self.assertEqual(actions_seen, ["comment_progress", "comment_progress"])
        self.assertFalse(res["closes_issue"])

    def test_A17_github_done_succeeds_linear_fails_reconciles_only_linear(self) -> None:
        run = self._advance_to_gate_done("run_a17")
        gh_calls = 0
        def _gh(req):
            nonlocal gh_calls
            gh_calls += 1
            return {"closed": True}
        with self.assertRaises(ConnectionError):
            confirm_done(
                store=self.store,
                wal=self.wal,
                run_id=run["run_id"],
                owner_epoch=run["owner_epoch"],
                closes_issue=True,
                human_confirmed=True,
                github_issue=77,
                github_dispatch_fn=_gh,
                linear_id="ISS-77",
                linear_dispatch_fn=lambda _: (_ for _ in ()).throw(ConnectionError("linear 503")),
            )
        pending = self.wal.list_pending_reconcile(run["run_id"])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["op_type"], "linear_issue_sync")
        self.assertEqual(gh_calls, 1)

    def test_A18_dirty_worktree_refuses_cleanup(self) -> None:
        wt = self.tmp / "dirty_wt"
        wt.mkdir()
        with self.assertRaises(CleanupSafetyError):
            cleanup_run(
                worktree_path=wt,
                branch_absorbed=True,
                authorized_scopes={"worktree"},
                is_worktree_clean_fn=lambda _: False,
            )

    def test_A19_secrets_redacted_in_cas_and_archive(self) -> None:
        run = self._start_sample_run("run_a19")
        fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        digest = self.cas.put_text(f"Authorization: Bearer {fake_pat}\nAPI_KEY=supersecretvalue123")
        stored = self.cas.get_text(digest)
        self.assertNotIn(fake_pat, stored)
        self.assertFalse(contains_secret(stored))
        self.assertIn(REDACTED, stored)

        self.store.append_event(run["run_id"], run["owner_epoch"], "LOG", {"msg": f"token={fake_pat}"})
        arc = archive_run(store=self.store, run_id=run["run_id"], archive_dir=self.tmp / "archive")
        arc_text = arc.read_text(encoding="utf-8")
        self.assertNotIn(fake_pat, arc_text)

    def test_A20_trunk_based_prod_deploy_requires_human_approval(self) -> None:
        trunk_profile = {
            "release_topology": {
                "mode": "trunk_based",
                "production_branch": "main",
                "production_gate": "mandatory_human",
                "trunk_merge_triggers_production": True,
            }
        }
        with self.assertRaises(PolicyGateError):
            check_branch_and_production_gate(
                profile=trunk_profile,
                base_branch="main",
                head_branch="feat/x",
                task_kind="feature",
                human_prod_approved=False,
            )

    def test_A21_hot_reload_models_json_does_not_mutate_inflight_run_snapshot(self) -> None:
        cfg_root = self.tmp / "cfg_a21"
        init_project_files(
            project_id="demo-app",
            config_root=cfg_root,
            models_template=self.models_cfg,
            profile_template=self.profile,
        )
        run = self._start_sample_run("run_a21")
        orig_model = run["routing_snapshot"]["frozen_slots"]["slot:coder"]["model"]
        # Mutate models.json on disk.
        m = load_models_config(cfg_root)
        m["slots"]["slot:coder"]["model"] = "new-model-v9"
        (cfg_root / "models.json").write_text(json.dumps(m), encoding="utf-8")
        # In-flight run retains original frozen routing snapshot.
        reloaded_run = self.store.get_run("run_a21")
        self.assertEqual(reloaded_run["routing_snapshot"]["frozen_slots"]["slot:coder"]["model"], orig_model)

    def test_A22_corrupt_contract_or_unknown_enum_rejected_fail_closed(self) -> None:
        bad_verdict = {
            "schema_version": "verification_verdict.v1",
            "verdict_id": "v_bad",
            "run_id": "run_bad",
            "created_at": "2026-12-22T00:00:00Z",
            "round": 1,
            "bound_candidate_id": "cand_1",
            "ci_triage": {"status": "PASSED", "category": "MYSTERY_ENUM", "rerun_count": 0, "source": "control_plane"},
            "findings": [],
            "oscillation_detected": False,
            "tribunal_decision": "UPHELD",
        }
        with self.assertRaises(ContractValidationError):
            validate_verification_verdict(bad_verdict)

    def test_A23_no_staging_project_marks_phase_not_applicable(self) -> None:
        run = self._start_sample_run("run_a23", enter_implement=True)
        h = self._make_handoff("run_a23", 1, run["owner_epoch"])
        self.fsm.submit_handoff("run_a23", run["owner_epoch"], h, high_risk_paths=[])
        v = build_verdict(
            verdict_id="v_a23",
            run_id="run_a23",
            round_num=1,
            bound_candidate_id=h["candidate"]["candidate_id"],
            ci_triage=classify_ci_failure(exit_code=0, log_text="ok").to_contract_dict(),
            findings=[],
            oscillation_detected=False,
        )
        self.fsm.submit_verdict("run_a23", run["owner_epoch"], v)
        updated = self.fsm.mark_staging_not_applicable("run_a23", run["owner_epoch"])
        self.assertEqual(updated["phase"], "GATE_DONE")
        self.assertEqual(updated["phase_results"]["STAGING_VERIFY"], "NOT_APPLICABLE")

    def test_A24_dry_run_has_zero_side_effects(self) -> None:
        cfg_root = self.tmp / "cfg_a24"
        init_project_files(
            project_id="demo-app",
            config_root=cfg_root,
            models_template=self.models_cfg,
            profile_template=self.profile,
        )
        before_files = sorted(p.relative_to(self.tmp) for p in self.tmp.rglob("*"))
        plan = compute_dry_run_plan(project_id="demo-app", goal="Test dry run", config_root=cfg_root)
        after_files = sorted(p.relative_to(self.tmp) for p in self.tmp.rglob("*"))
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["side_effects"], "none")
        self.assertEqual(before_files, after_files)

    def test_A25_hotfix_requires_explicit_human_approval(self) -> None:
        with self.assertRaises(PolicyGateError):
            check_branch_and_production_gate(
                profile=self.profile,
                base_branch="main",
                head_branch="hotfix/urgent",
                task_kind="hotfix",
                human_prod_approved=True,
                human_hotfix_approved=False,
            )
        # Passes when both human hotfix and production approvals are granted.
        check_branch_and_production_gate(
            profile=self.profile,
            base_branch="main",
            head_branch="hotfix/urgent",
            task_kind="hotfix",
            human_prod_approved=True,
            human_hotfix_approved=True,
        )

    def test_A26_takeover_and_handback_preserve_round_and_exclude_human_from_oscillation(self) -> None:
        run = self._start_sample_run("run_a26", enter_implement=True)
        h1 = self._make_handoff("run_a26", 1, run["owner_epoch"])
        run = self.fsm.submit_handoff("run_a26", run["owner_epoch"], h1)
        taken = self.fsm.takeover("run_a26", run["owner_epoch"], is_executor_stopped_fn=lambda _: True)
        self.assertEqual(taken["status"], "TAKEN_OVER")
        self.assertEqual(taken["owner_epoch"], run["owner_epoch"] + 1)

        # Human reverts/edits back to the exact same diff_sha256: must NOT trigger AI oscillation.
        h2 = self._make_handoff("run_a26", 2, taken["owner_epoch"], human_authored=True)
        returned = self.fsm.handback("run_a26", taken["owner_epoch"], handoff=h2)
        self.assertEqual(returned["round"], 2)
        self.assertFalse(
            detect_code_oscillation(
                current_diff_sha256=h2["candidate"]["canonical_diff_sha256"],
                prior_handoffs=[h1],
                current_human_authored=True,
            )
        )

    def test_A27_pre_handoff_retry_limit_transitions_to_blocked(self) -> None:
        run = self._start_sample_run("run_a27", enter_implement=True)
        r1 = self.fsm.record_pre_handoff_failure(
            "run_a27", run["owner_epoch"], "lint fail 1", has_continuing_executor=True
        )
        self.assertEqual(r1["status"], "RUNNING")
        r2 = self.fsm.record_pre_handoff_failure(
            "run_a27", run["owner_epoch"], "lint fail 2", has_continuing_executor=True
        )
        self.assertEqual(r2["status"], "RUNNING")
        r3 = self.fsm.record_pre_handoff_failure(
            "run_a27", run["owner_epoch"], "lint fail 3", has_continuing_executor=True
        )
        self.assertEqual(r3["status"], "BLOCKED")

    def test_A28_lock_total_order_and_monotonic_ttl_expiry(self) -> None:
        r1 = self._start_sample_run("run_a28_1")
        r2 = self._start_sample_run("run_a28_2")
        # Acquiring merge then repo violates total order.
        self.locks.acquire(lock_key="merge:repoA", lock_level=LEVEL_MERGE, run_id=r1["run_id"], owner_epoch=1, ttl_seconds=10.0)
        with self.assertRaises(LockOrderError):
            self.locks.acquire(lock_key="repo:repoA", lock_level=LEVEL_REPO, run_id=r1["run_id"], owner_epoch=1, ttl_seconds=10.0)

        # Contention while TTL live; reclaimed automatically once monotonic clock passes TTL.
        with self.assertRaises(LockContentionError):
            self.locks.acquire(lock_key="merge:repoA", lock_level=LEVEL_MERGE, run_id=r2["run_id"], owner_epoch=1, ttl_seconds=10.0)
        self.clock.advance(11.0)
        self.locks.acquire(lock_key="merge:repoA", lock_level=LEVEL_MERGE, run_id=r2["run_id"], owner_epoch=1, ttl_seconds=10.0)

        # Full merge bundle succeeds in canonical order (repo -> domain1 -> domain2 -> merge).
        self.locks.release_all_for_run(r2["run_id"])
        keys = self.locks.acquire_merge_bundle(
            repo_id="repoB", domain_ids=["z_dom", "a_dom"], run_id=r2["run_id"], owner_epoch=1, ttl_seconds=15.0
        )
        self.assertEqual(keys, ["repo:repoB", "domain:repoB:a_dom", "domain:repoB:z_dom", "merge:repoB"])

    def test_A29_verify_actual_model_fail_closed(self) -> None:
        with self.assertRaises(RoutingPolicyError):
            verify_actual_model(declared_model="gpt-6.3-astra", actual_model=None, track="heavy")
        with self.assertRaises(RoutingPolicyError):
            verify_actual_model(declared_model="gpt-6.3-astra", actual_model="gpt-5-mini", track="standard", require_cross_family=True)
        res = verify_actual_model(declared_model="gpt-6.3-astra", actual_model="gpt-5-mini", track="fast")
        self.assertFalse(res.verified)
        with self.assertRaises(RoutingPolicyError):
            verify_actual_model(declared_model="deepseek-v4.1-flash", actual_model="opencode-go/deepseek-v4.1-flash", track="heavy")


if __name__ == "__main__":
    unittest.main()
