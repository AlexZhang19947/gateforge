"""Regression witnesses for the original delivery architecture. No provider calls."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gateforge.adapters.codex_cli import _one_turn
from gateforge.adapters.go_runtime import zero_budget
from gateforge.adapters.local_git import local_git_env, check_local_git
from gateforge.cli import main
from gateforge.core.fsm import TransitionError
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL, WALReconcileRequiredError, validate_external_result
from gateforge.ops.discuss import build_rfc_with_verifier, write_rfc_artifact, promote_rfc_to_task_contracts
from gateforge.ops.orchestrator import run_delivery_pipeline, validate_assignment
from gateforge.ops.verify_and_pr import ReviewerOutputParseError, _parse_findings_from_stdout
from gateforge.routing.config import detect_local_models_config
from gateforge.routing.policy import RoutingPolicyError
from gateforge.routing.readiness import codex_incompatibility
from gateforge.verification.triage import classify_ci_failure
from gateforge.verification.tribunal import build_verdict
from test_execution_identity import history, replay, check
from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter, _seed_scout_run


class Admission(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "config"
        self.state = self.root / "state"

    def cli(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(["--config-root", str(self.config), "--state-root", str(self.state), *args])
        self.assertEqual(status, expected, err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue() else None

    def test_three_detected_clients_keep_distinct_roles(self):
        models, _ = detect_local_models_config(
            fallback_template={}, which_fn=lambda k: k if k in ("opencode", "codex", "orca") else None)
        self.assertEqual([models["slots"][role]["pool"] for role in
                          ("slot:coordinator", "slot:coder", "slot:auditor")],
                         ["orca_host", "opencode", "codex"])

    def test_known_incompatible_protocol_blocks_before_registration(self):
        _, cfg, state, *_ = _setup_workspace(self.root)
        with patch("gateforge.routing.readiness.codex_incompatibility",
                   return_value="CODEX_TURN_MODEL_UNAVAILABLE"), patch(
                       "gateforge.ops.orchestrator.create_isolated_worktree") as create:
            with self.assertRaisesRegex(RoutingPolicyError, "CODEX_TURN_MODEL_UNAVAILABLE"):
                run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="test",
                                      config_root=cfg, state_root=state)
            create.assert_not_called()
            self.assertFalse((state / "state.db").exists())

    def test_original_profile_is_static_and_never_substitutes(self):
        self.cli("init", "--original-route", "--project", "offline")
        model_file = self.config / "models.json"
        saved = model_file.read_bytes()
        self.cli("init", "--project", "offline")
        self.assertEqual(model_file.read_bytes(), saved)
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected child")):
            plan = self.cli("run", "--dry-run", "--project", "offline", "--goal", "test")
        slots = plan["routing_snapshot"]["frozen_slots"]
        self.assertEqual(slots["slot:coder"]["provider_id"], "opencode-go")
        self.assertEqual(slots["slot:auditor"]["adapter"], "codex_cli")
        self.assertEqual(slots["slot:coordinator"]["adapter"], "orca_host")
        readiness = plan["delivery_readiness"]
        self.assertFalse(readiness["authorized"])
        self.assertIn("GO_HOST_CUSTODY_UNAVAILABLE", readiness["blockers"])
        self.assertIn("GO_BINDING_REQUIRED", readiness["blockers"])

    def test_go_member_budget_shape_and_bounds(self):
        rule = dict(id="test-only", limit=0, scope="each", per="set", coverage="all",
                    shared=False, picked=False, models=[], vendors=[], resetsAt=10001)
        self.assertEqual(len(zero_budget({"budgets": [rule]}, 10)), 64)
        cases = [None, [], [rule, rule], [{}]]
        cases.extend([{**rule, k: v}] for k, v in [
            ("limit", False), ("limit", 1), ("scope", "combined"), ("per", "model"),
            ("shared", True), ("picked", True), ("coverage", "models"), ("models", [{}]),
            ("vendors", ["other"]), ("resetsAt", 10000), ("inputPriceAtLeast", 0)])
        for rows in cases:
            with self.subTest(rows=rows), self.assertRaisesRegex(RoutingPolicyError, "ZERO_BUDGET"):
                zero_budget({"budgets": rows}, 10)

    def test_step_evidence_requires_matching_completed_tools(self):
        self.assertTrue(check(replay(*history())[0])["verified"])
        for change in ("missing", "renamed", "failed", "different", "empty"):
            stream, page = history()
            tool = page["data"][0]["content"][0]
            if change == "missing":
                page["data"][0]["content"] = []
            elif change == "renamed":
                tool["name"] = "edit"
            elif change == "failed":
                tool["state"]["status"] = "error"
            elif change == "different":
                tool["id"] = "other"
            else:
                del stream[1]
                page["data"][0]["content"] = []
            self.assertFalse(check(replay(stream, page)[0])["verified"], change)

    def test_codex_unsupported_release_and_ambiguous_final(self):
        package = self.root / "package"
        binary = package / "bin" / "codex.js"
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o700)
        (package / "package.json").write_text(json.dumps({"name": "@openai/codex", "version": "0.180.0"}))
        self.assertEqual(codex_incompatibility(str(binary)), "CODEX_TURN_MODEL_UNAVAILABLE")
        final = {"type": "item.completed", "item": {"type": "agent_message", "text": "example"}}
        events = [{"type": "thread.started", "thread_id": "demo"}, {"type": "turn.started"},
                  final, final, {"type": "turn.completed", "usage": {}}]
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            _one_turn("\n".join(map(json.dumps, events)))

    def test_scope_prevents_implicit_bugfix_waiver(self):
        _, config, state, _, _ = _setup_workspace(self.root)
        coder = _StubCoderAdapter()
        with self.assertRaisesRegex(ValueError, "Bugfix"):
            run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="test",
                                  task_kind="bugfix", config_root=config, state_root=state,
                                  adapter_override=coder)
        self.assertFalse(coder.calls)
        self.assertFalse((state / "state.db").exists())

    def test_control_plane_git_does_not_inherit_helpers(self):
        repo, *_ = _setup_workspace(self.root)
        with patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "test", "OTHER_SECRET": "test"}):
            self.assertNotIn("GIT_EXTERNAL_DIFF", local_git_env())
            self.assertNotIn("OTHER_SECRET", local_git_env())
        marker = repo / ".git" / "hooks" / "pre-commit"
        marker.touch(mode=0o700)
        with self.assertRaisesRegex(TransitionError, "HOOK_REVIEW"):
            check_local_git(repo)

    def test_approved_draft_preserves_risk_and_acceptance(self):
        _, cfg, state, _, profile = _setup_workspace(self.root)
        project = profile["project_id"]
        repo = profile["repos"]["main"]["repo_id"]
        doc = build_rfc_with_verifier(topic="offline", tier="S", risk="high", must=["Additional check"])
        item = doc["proposed_items"][0]
        self.assertEqual(item["status"], "draft")
        self.assertEqual(doc["constraints"]["must"], ["Additional check"])
        write_rfc_artifact(artifact=doc, state_root=state)
        args = dict(rfc_id=doc["rfc_id"], state_root=state, project_id=project, repo_id=repo, config_root=cfg)
        self.assertEqual(promote_rfc_to_task_contracts(**args), [])
        contracts = promote_rfc_to_task_contracts(**args, approve_draft=True)
        contract, = contracts
        self.assertEqual((contract["risk"], contract["track"]), ("high", "heavy"))
        with self.assertRaises(ValueError):
            validate_assignment(dict(contract, run_id="../escape"), project, repo)
        f = self.root / "contract.json"
        f.write_text(json.dumps(contracts))
        plan = self.cli("run", "--project", project, "--contract", str(f), "--dry-run")
        self.assertEqual(plan["acceptance_count"], 2)
        self.assertEqual(plan["track"], "heavy")
        self.cli("run", "--project", project, "--contract", str(f), "--risk", "normal",
                 "--dry-run", expected=1)
        coder = _StubCoderAdapter()
        run_delivery_pipeline(project_id=project, repo_key="main", config_root=cfg, state_root=state,
                              run_id=contract["run_id"], goal=contract["objective"], tier="S", risk="high",
                              assignment=contract, adapter_override=coder)
        stored, = ControlPlaneStore(state / "state.db").get_contracts(contract["run_id"], "task_contract.v1")
        self.assertEqual(stored["acceptance_criteria"], contract["acceptance_criteria"])

    def test_invalid_merge_response_preserves_uncertainty(self):
        _, cfg, state, models, profile = _setup_workspace(self.root)
        _seed_scout_run(state_root=state, models_cfg=models, profile=profile, run_id="pending")
        wal = ExternalWAL(ControlPlaneStore(state / "state.db"))
        calls = []
        args = dict(run_id="pending", owner_epoch=1, op_type="pr_merge", idempotency_key="one",
                    request={"pr_number": 1}, dispatch_fn=lambda req: calls.append(req) or {"merged": False})
        with self.assertRaises(WALReconcileRequiredError):
            wal.execute_with_wal(**args)
        self.assertEqual(wal.list_pending_reconcile("pending")[0]["state"], "UNKNOWN")
        with self.assertRaises(WALReconcileRequiredError):
            wal.execute_with_wal(**args)
        self.assertEqual(len(calls), 1)
        for bad in ({}, {"merged": True}, {"merged": True, "merge_sha": "abc", "ok": False}):
            with self.assertRaises(WALReconcileRequiredError):
                validate_external_result("pr_merge", bad)


class VerdictTests(unittest.TestCase):
    def test_ambiguous_and_self_dismissing_responses_never_accepted(self):
        base = dict(finding_id="item", severity="blocking", summary="issue", evidence_refs=[])
        for rows in ([dict(base, rebuttal_ruling="DISMISSED")], [base, base],
                     [dict(base, grounding_status="grounded")], [{"summary": "incomplete"}]):
            with self.assertRaises(ReviewerOutputParseError):
                _parse_findings_from_stdout(json.dumps({"findings": rows}), strict=True)
        for raw in ('{"findings":[],"findings":[]}', 'Example: {"findings":[]}', '[]', '{"findings":[], "error":"x"}'):
            with self.assertRaises(ReviewerOutputParseError):
                _parse_findings_from_stdout(raw, strict=True)

    def test_coverage_ci_and_ruling_are_independent(self):
        def decision(code, log="", reviewed=2, findings=None):
            return build_verdict(verdict_id="v", run_id="r", round_num=1, bound_candidate_id="c",
                                 ci_triage=classify_ci_failure(exit_code=code, log_text=log).to_contract_dict(),
                                 findings=findings or [], oscillation_detected=False, total_files=2,
                                 reviewed_files=reviewed)["tribunal_decision"]
        self.assertEqual(decision(0), "UPHELD")
        self.assertEqual(decision(0, reviewed=0), "BLOCKED")
        self.assertEqual(decision(1, "502 Bad Gateway"), "BLOCKED")
        self.assertEqual(decision(1, "AssertionError"), "CHANGES_REQUESTED")
        self.assertEqual(decision(0, findings=[dict(finding_id="a", severity="blocking", summary="issue",
                                                    grounding_status="escalated_human",
                                                    rebuttal_ruling="DISMISSED")]), "ARBITRATION_REQUIRED")
