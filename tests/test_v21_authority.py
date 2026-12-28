"""Offline release, policy, replay and recovery regressions."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gateforge.adapters.crossproof import CrossproofAdapterError, CrossproofUnavailableError
from gateforge.cli import compute_dry_run_plan
from gateforge.core.fsm import TransitionError
from gateforge.core.model_invocation import digest, pending_summary
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.execution import require_release
from gateforge.ops.orchestrator import run_delivery_pipeline
from gateforge.ops.verify_and_pr import (
    ReviewerOutputParseError, _bind_trace, _review_response, run_independent_verify,
)
from gateforge.routing.config import ConfigError, resolve_crossproof_policy
from gateforge.routing.policy import RoutingPolicyError
from gateforge.verification.observation import bind_ci
from gateforge.verification.tribunal import build_verdict
from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter, _StubReviewerAdapter


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo, self.cfg, self.state, self.models, self.profile = _setup_workspace(Path(tmp.name))
        self.args = dict(project_id="proj-drive", goal="offline", repo_key="main",
                         config_root=self.cfg, state_root=self.state)
        self.coder = _StubCoderAdapter()
        self.reviewer = _StubReviewerAdapter()

    def implement(self):
        result = run_delivery_pipeline(**self.args, run_id="run", adapter_override=self.coder)
        self.store = ControlPlaneStore(self.state / "state.db")
        self.verify = dict(run_id="run", repo_path=Path(result["worktree_path"]),
                           state_root=self.state, reviewer_adapter_override=self.reviewer)
        return self.store.get_run("run")

    def test_coordinator_is_never_an_executor(self):
        from gateforge.ops.drive import drive_run_pipeline
        from test_batch3_drive_and_crossproof import _seed_scout_run
        from gateforge.adapters.base import EngineInvocationResult
        self.models["slots"]["slot:coordinator"] = dict(self.models["slots"]["slot:auditor"])
        _seed_scout_run(state_root=self.state, models_cfg=self.models, profile=self.profile, run_id="three")

        def inert(**kw):
            (Path(kw["cwd"]) / "app.py").write_text("VALUE = 4")
            return EngineInvocationResult(exit_code=0, stdout="done", stderr="", declared_model=kw["model"],
                                          actual_model=kw["model"], session_id="offline-coder",
                                          evidence_source="codex_turn",
                                          cleanup_receipt={"reaped": True, "process_group_terminated": True})
        with patch("gateforge.adapters.codex_cli.codex_preflight", return_value=None), patch(
                "gateforge.adapters.codex_cli.CodexCliAdapter.invoke", side_effect=inert) as transport:
            result = drive_run_pipeline(run_id="three", config_root=self.cfg, state_root=self.state,
                                        until="implement")
        self.assertEqual(result["phase"], "VERIFY", result)
        transport.assert_called_once()

    def test_rehearsal_never_claims_real_issue(self):
        self.profile["integrations"] = {"github": {"enabled": True}}
        (self.cfg / "profiles/proj-drive.json").write_text(json.dumps(self.profile))
        with patch("gateforge.ops.orchestrator.claim_github_issue") as claim, self.assertRaisesRegex(
                RoutingPolicyError, "REHEARSAL_EXTERNAL_WRITE_DENIED"):
            run_delivery_pipeline(**self.args, gh_issue=7, adapter_override=self.coder)
        claim.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_external_git_policy_cannot_be_silently_removed(self):
        import os
        from gateforge.ops.reconcile import inspect_worktree_readonly
        from gateforge.ops.closeout import check_worktree_clean
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "organization-policy"}):
            with self.assertRaisesRegex(TransitionError, "GIT_POLICY_SOURCE"):
                run_delivery_pipeline(**self.args, adapter_override=self.coder)
            self.assertIsNone(inspect_worktree_readonly(str(self.repo))["dirty"])
            self.assertFalse(check_worktree_clean(self.repo))
        self.assertFalse(self.state.exists())

    def test_approved_failure_rework_has_a_stable_problem(self):
        self.implement()
        result = run_independent_verify(**self.verify, ci_exit_code=1,
                                        ci_log_text="AssertionError: expected five")
        issue, = result["findings"]
        self.assertTrue(issue["finding_id"].startswith("CHECK-"))
        self.assertIn("expected five", issue["summary"])
        self.assertEqual(result["tribunal_decision"], "CHANGES_REQUESTED")

    def test_protected_output_requires_manual_review_without_reissue(self):
        from gateforge.ops.orchestrator import resume_run_pipeline
        self.profile["protected_test_paths"] = ["app.py"]
        (self.cfg / "profiles/proj-drive.json").write_text(json.dumps(self.profile))
        with self.assertRaisesRegex(TransitionError, "PROTECTED_OUTPUT"):
            self.implement()
        result = resume_run_pipeline(run_id="run", state_root=self.state)
        self.assertEqual(result["model_invocation"]["action"], "MANUAL_REQUIRED")
        self.assertEqual(result["model_invocation"]["reason"], "PROTECTED_OUTPUT_REQUIRES_REVIEW")
        self.assertEqual(self.coder.calls, 1)

    def test_cli_cannot_start_an_unreachable_delivery(self):
        from gateforge.cli import main
        import contextlib
        import io
        err = io.StringIO()
        with patch("gateforge.cli.drive_run_pipeline") as driver, contextlib.redirect_stderr(err):
            rc = main(["--state-root", str(self.state), "drive", "run", "--until", "done"])
        driver.assert_not_called()
        self.assertEqual(rc, 1)
        self.assertIn("EXTERNAL_CONTROLLER_REQUIRED", err.getvalue())

    def test_secondary_overrides_cannot_authorize_primary_dispatch(self):
        with patch("gateforge.ops.orchestrator.delivery_adapter") as adapter, self.assertRaisesRegex(
                RoutingPolicyError, "REHEARSAL_ORIGIN_CHANGED"):
            run_delivery_pipeline(**self.args, fallback_adapter_override=self.coder)
        adapter.assert_not_called()
        from gateforge.adapters.codex_cli import CodexCliAdapter
        with self.assertRaisesRegex(RoutingPolicyError, "Native adapters"):
            run_delivery_pipeline(**self.args, adapter_override=CodexCliAdapter())
        self.implement()
        with patch("gateforge.ops.verify_and_pr.delivery_adapter") as reviewer, self.assertRaisesRegex(
                RoutingPolicyError, "REHEARSAL_ORIGIN_CHANGED"):
            run_independent_verify(**dict(self.verify, reviewer_adapter_override=None),
                                   ci_exit_code=0, verifier="none", crossproof_runner=lambda: None)
        reviewer.assert_not_called()

    def test_new_obligation_invalidates_old_route(self):
        from gateforge.routing.readiness import check_frozen_policy
        run = self.implement()
        with self.assertRaisesRegex(RoutingPolicyError, "VERIFICATION_POLICY_CHANGED"):
            check_frozen_policy(run, {"crossproof": {"verify_verifier": "crossproof"}})

    def test_production_proposal_cannot_reuse_develop_probe(self):
        from gateforge.ops.merge_gate import staging_target, MergeGateError
        profile = {"release_topology": {"mode": "two_stage_promotion", "production_branch": "main",
                                         "integration_branch": "develop"},
                   "environments": [{"name": "staging", "branch": "develop"}]}
        for branch in ("develop", None):
            if not branch:
                profile["environments"][0].pop("branch")
            target = staging_target(profile, "main", opening_pr=True)
            self.assertEqual(target["name"], "production_review_required")
            with self.assertRaises(MergeGateError):
                staging_target(profile, "main")

    def test_orca_participant_requires_read_only_support(self):
        from gateforge.ops.discuss import _invoke_participant
        from types import SimpleNamespace
        from unittest.mock import Mock
        launch = Mock()
        with self.assertRaisesRegex(RuntimeError, "READ_ONLY"):
            _invoke_participant(SimpleNamespace(launch_agent=launch), prompt="test", cwd=self.repo,
                                model="fixture", effort="high")
        launch.assert_not_called()

    def test_before_lock(self):
        with patch("gateforge.routing.readiness.shutil.which", return_value=None):
            self.assertIn("CODEX_NOT_INSTALLED", compute_dry_run_plan(**self.args)["delivery_readiness"]["blockers"])
            with self.assertRaisesRegex(RoutingPolicyError, "CODEX_NOT_INSTALLED"):
                run_delivery_pipeline(**self.args)
        for timeout in (0, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                run_delivery_pipeline(**self.args, timeout_seconds=timeout, adapter_override=self.coder)
        del self.models["slots"]["slot:auditor"]
        (self.cfg / "models.json").write_text(json.dumps(self.models))
        with self.assertRaisesRegex(RoutingPolicyError, "SLOT_REQUIRED"):
            run_delivery_pipeline(**self.args, adapter_override=self.coder)
        self.assertEqual(self.coder.calls, 0)
        self.assertFalse(self.state.exists())

    def test_signature_policy_is_never_disabled(self):
        for key, value in (("commit.gpgSign", "true"), ("gpg.ssh.program", "untrusted")):
            subprocess.run(["git", "config", key, value], cwd=self.repo, check=True)
            with self.assertRaisesRegex(TransitionError, "GIT_SIGNING_REVIEW_REQUIRED"):
                run_delivery_pipeline(**self.args, adapter_override=self.coder)
            self.assertFalse(self.state.exists())
            subprocess.run(["git", "config", "--unset", key], cwd=self.repo, check=True)

    def test_heavy_cannot_drop_normal_or_high_obligation(self):
        for risks in (["normal"], ["high"]):
            self.profile["crossproof"] = {"enabled_tiers": [], "enabled_risks": risks,
                                          "verify_verifier": "crossproof", "required": True}
            (self.cfg / "profiles/proj-drive.json").write_text(json.dumps(self.profile))
            for tier in ("S", "L"):
                with self.assertRaises(ConfigError):
                    resolve_crossproof_policy(stage="verify", tier=tier, risk="normal", heavy=True,
                                              profile=self.profile, cli_verifier="none")
            plan = compute_dry_run_plan(**self.args, tier="L")
            self.assertIn("CROSSPROOF_ISOLATION_REQUIRED", plan["delivery_readiness"]["blockers"])
            with self.assertRaises(CrossproofUnavailableError):
                run_delivery_pipeline(**self.args, tier="L", adapter_override=self.coder)
        self.assertEqual(self.coder.calls, 0)
        self.assertFalse(self.state.exists())

    def test_rehearsal_fails_real_release_and_requires_actual_review_row(self):
        self.implement()
        result = run_independent_verify(**self.verify, ci_exit_code=0)
        self.assertEqual(result["verdict"]["review_evidence"]["source"], "REHEARSAL")
        run = self.store.get_run("run")
        with self.store.transaction(run_id="run") as conn:
            with self.assertRaisesRegex(TransitionError, "Rehearsal"):
                require_release(conn, run)
            conn.execute("UPDATE model_invocations SET state='RESULT' WHERE role='slot:auditor'")
            with self.assertRaisesRegex(TransitionError, "invocation missing"):
                require_release(conn, run)

    def test_structured_ci_and_conflicting_signals(self):
        current = self.implement()
        result = run_independent_verify(**self.verify, ci_exit_code=1, ci_log_text="AssertionError: 502 Bad Gateway")
        self.assertEqual(result["stop_reason"], "CI_EVIDENCE_REQUIRED")
        candidate = self.store.get_contracts("run", "execution_handoff.v1")[-1]["candidate"]
        head = candidate["head_sha"]
        observation = dict(repo_id=current["repo_id"], candidate_id=current["active_candidate_id"],
                           head_sha=head, exit_code=1, log_digest=digest("AssertionError"),
                           source="local", check_run_id="123", attempt=1, baseline_also_failed=True,
                           cancelled=False, superseded=False)
        result = run_independent_verify(**self.verify, ci_exit_code=1, ci_log_text="AssertionError",
                                        ci_evidence=observation)
        self.assertEqual(result["ci_triage"]["category"], "BASELINE_BROKEN")
        self.assertEqual(self.reviewer.calls, 0)
        with self.assertRaisesRegex(ValueError, "STALE"):
            bind_ci(self.store, current, head, 1, "AssertionError",
                    dict(observation, baseline_also_failed=False), lambda conn: None)
        with self.assertRaisesRegex(ValueError, "STALE"):
            bind_ci(self.store, current, head, 1, "AssertionError",
                    dict(observation, candidate_id="other"), lambda conn: None)

    def test_coverage_and_resolution(self):
        answer = dict(findings=[], reviewed_files=["a"], resolved_ids=["F"])
        self.assertEqual(_review_response(json.dumps(answer), ["a"], ["F"], False), answer)
        for bad in (dict(answer, reviewed_files=[]), dict(answer, resolved_ids=[]),
                    dict(answer, reviewed_files=["a", "a"]), {"findings": []}):
            with self.assertRaises(ReviewerOutputParseError):
                _review_response(json.dumps(bad), ["a"], ["F"], False)
        result = build_verdict(verdict_id="v", run_id="r", round_num=1, bound_candidate_id="c",
                               ci_triage={"status":"PASSED","category":"NONE","source":"control_plane"},
                               findings=[], oscillation_detected=False)
        self.assertEqual(result["tribunal_decision"], "BLOCKED")

    def test_previous_trace_cannot_validate_new_candidate(self):
        from offline_adapters import bind_trace_fixture
        from gateforge.adapters.crossproof import _summarize_trace_dir
        from test_profile_crossproof_policy import _make_fake_trace_dir
        self.implement()
        directory = _make_fake_trace_dir(self.repo, "old")
        bind_trace_fixture(directory, self.state, "run")
        candidate = self.store.get_contracts("run", "execution_handoff.v1")[-1]["candidate"]
        response = SimpleNamespace(trace_summary=_summarize_trace_dir(str(directory), expected_run_id="old"),
                                   log_sha256="b"*64, run_id="old")
        _bind_trace(directory, response, "run", candidate)
        for rid, changed in (("other", candidate), ("run", dict(candidate, head_sha="b"*40))):
            with self.assertRaises(CrossproofAdapterError):
                _bind_trace(directory, response, rid, changed)

    def test_pre_upgrade_checkpoints_are_never_dispatched(self):
        for phase, state in (("IMPLEMENT", "RESULT"), ("IMPLEMENT", "COMMITTED"),
                             ("IMPLEMENT", "CHECKED"), ("VERIFY", "RESULT")):
            row = dict(phase=phase, state=state, role="fixture", request_id="r", attempt_id="a",
                       owner_epoch=1, round=1, checkpoint=json.dumps({"input": {"prompt": "old"}}))
            summary = pending_summary(row, {"owner_epoch": 1})
            self.assertEqual(summary["action"], "MANUAL_REQUIRED")
            self.assertFalse(summary["may_redispatch"])
            self.assertIn("LEGACY", summary["reason"])
