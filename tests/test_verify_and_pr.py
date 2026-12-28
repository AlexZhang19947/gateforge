"""Hermetic offline tests for v1.9a independent VERIFY and WAL PR creation."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import PolicyGateError, RunStateMachine
from gateforge.core.locks import LegacyOwnershipConflictError, LegacyOwnershipGuard
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops.verify_and_pr import open_pr_with_wal, run_independent_verify
from gateforge.routing.policy import RoutingPolicyError, build_frozen_routing_snapshot
from gateforge.verification.pre_handoff import LocalCheckResult, build_control_plane_handoff


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


class MockReviewerAdapter:
    engine_name = "mock_auditor"

    def __init__(
        self,
        *,
        findings: list[dict[str, Any]] | None = None,
        actual_model: str | None = None,
        stdout: str | None = None,
        exit_code: int = 0,
    ) -> None:
        self.findings = findings if findings is not None else []
        self.actual_model = actual_model
        self.stdout = stdout
        self.exit_code = exit_code
        self.calls: list[dict[str, Any]] = []

    def invoke(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str,
        effort: str,
        read_only: bool = False,
        timeout_seconds: float = 600.0,
    ) -> EngineInvocationResult:
        del timeout_seconds
        self.calls.append(
            {
                "prompt": prompt,
                "cwd": cwd,
                "model": model,
                "effort": effort,
                "read_only": read_only,
            }
        )
        actual = self.actual_model if self.actual_model is not None else model
        output = self.stdout if self.stdout is not None else json.dumps({"findings": self.findings})
        return EngineInvocationResult(
            exit_code=self.exit_code,
            stdout=output,
            stderr="",
            declared_model=model,
            actual_model=actual,
            session_id="mock-review-session",
            usage={"input_tokens": 5, "output_tokens": 3},
        )


class TestVerifyAndPr(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "checkout", "-q", "-b", "develop")
        _git(self.repo, "config", "user.name", "Test Reviewer")
        _git(self.repo, "config", "user.email", "reviewer@example.invalid")
        _git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / "app").mkdir()
        (self.repo / "app" / "service.py").write_text(
            "def service():\n    return 'v1'\n", encoding="utf-8"
        )
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD").strip()

        _git(self.repo, "checkout", "-q", "-b", "gateforge/feature")
        (self.repo / "app" / "service.py").write_text(
            "def service():\n    return 'v2'\n", encoding="utf-8"
        )
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "feature")
        self.head_sha = _git(self.repo, "rev-parse", "HEAD").strip()
        self.merge_tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}").strip()
        self.diff_text = _git(self.repo, "diff", f"{self.base_sha}..{self.head_sha}")

        self.state_root = self.tmp / "state"
        self.cas = RedactedCAS(self.state_root / "cas")
        self.models_cfg = {
            "schema_version": "models.v1",
            "pools": {
                "auditor_pool": {
                    "engine": "cli",
                    "provider": "openai",
                    "family": "openai",
                    "allowed_data_tiers": ["public", "private"],
                }
            },
            "slots": {
                "slot:auditor": {"pool": "auditor_pool", "model": "gpt-6.3-astra", "effort": "high"},
            },
        }
        self.profile = {
            "schema_version": "profile.v1",
            "project_id": "demo-app",
            "data_tier": "private",
            "allowed_providers": ["openai"],
            "repos": {
                "backend": {
                    "repo_id": "github:example/backend",
                    "local_path": str(self.repo),
                    "default_base_branch": "develop",
                }
            },
            "release_topology": {
                "mode": "two_stage_promotion",
                "integration_branch": "develop",
                "production_branch": "main",
                "production_gate": "mandatory_human",
            },
            "environments": [],
            "high_risk_paths": [],
            "approval_policy": {"default": "human_peer_review", "high_risk": "human_peer_review"},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _store(self) -> ControlPlaneStore:
        return ControlPlaneStore(self.state_root / "state.db")

    def _start_run(self, run_id: str, *, track: str = "standard") -> dict[str, Any]:
        store = self._store()
        fsm = RunStateMachine(store)
        tier = "L" if track == "heavy" else "M"
        task_contract = make_task_contract(
            run_id=run_id,
            project_id="demo-app",
            repo_id="github:example/backend",
            tier=tier,
            risk="normal",
            track=track,
            task_kind="feature",
            objective="Update service to v2",
            root_cause="service still returns v1",
            acceptance_criteria=[
                {"id": "AC-1", "desc": "Service returns v2", "verify_type": "automated"}
            ],
            expected_paths=["app/service.py"],
        )
        snapshot = build_frozen_routing_snapshot(
            models_cfg=self.models_cfg,
            profile=self.profile,
            track=track,
        )
        run = fsm.start_run(
            task_contract=task_contract,
            routing_snapshot=snapshot,
            branch_name=f"gateforge/{run_id}",
        )
        return fsm.transition(run_id, int(run["owner_epoch"]), phase="IMPLEMENT", status="RUNNING")

    def _submit_handoff(
        self,
        run_id: str,
        *,
        include_executor_prose: bool = False,
    ) -> dict[str, Any]:
        store = self._store()
        fsm = RunStateMachine(store)
        run = store.get_run(run_id)
        rebuttals = None
        if include_executor_prose:
            rebuttals = [
                {
                    "finding_id": "F-1",
                    "bound_verdict_id": "verdict_prev",
                    "rationale": "EXECUTOR_ONLY_PROSE_MUST_NOT_REACH_AUDITOR",
                }
            ]
        handoff = build_control_plane_handoff(
            run_id=run_id,
            round_num=1,
            owner_epoch=int(run["owner_epoch"]),
            base_sha=self.base_sha,
            head_sha=self.head_sha,
            merge_tree_sha=self.merge_tree_sha,
            diff_text=self.diff_text,
            changed_files=["app/service.py"],
            expected_paths=["app/service.py"],
            high_risk_paths=[],
            local_checks=[LocalCheckResult("pytest -q", 0, self.cas.put_text("1 passed"))],
            rebuttal_requests=rebuttals,
        )
        fsm.submit_handoff(run_id, int(run["owner_epoch"]), handoff, high_risk_paths=[])
        return handoff

    def test_empty_wal_key_cannot_exempt_unresolved_work(self):
        from gateforge.core.fsm import TransitionError
        from gateforge.core.wal import ExternalWAL
        from unittest.mock import Mock, patch
        rid = "empty-key"
        self._start_run(rid)
        self._submit_handoff(rid)
        store = self._store()
        epoch = store.get_run(rid)["owner_epoch"]
        wal = ExternalWAL(store)
        for key in ("","  "):
            with self.assertRaisesRegex(ValueError,"Nonempty"):
                wal.plan_and_record_intent(run_id=rid,owner_epoch=epoch,op_type="pr_create",
                                           idempotency_key=key,request={})
        self.assertEqual(wal.list_ops(rid),[])
        with store.transaction(run_id=rid) as db:
            db.execute("INSERT INTO wal_ops(run_id,owner_epoch,op_type,idempotency_key,state,request_json,"
                       "created_at,updated_at) VALUES (?,?,'pr_create','','DISPATCHED','{}','x','x')",(rid,epoch))
        reviewer = Mock()
        with patch("gateforge.ops.verify_and_pr._git_bytes") as git, self.assertRaises(TransitionError):
            run_independent_verify(run_id=rid,state_root=self.state_root,repo_path=self.repo,
                                   ci_exit_code=0,reviewer_adapter_override=reviewer)
        self.assertFalse(reviewer.mock_calls)
        git.assert_not_called()
        with store.transaction(run_id=rid) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM model_invocations").fetchone()[0],0)

    def test_review_drift_after_reply_preserves_only_usage(self):
        from gateforge.ops.usage import usage_report
        from gateforge.ops.verify_and_pr import VerifyGitError
        rid = "review-drift"
        self._start_run(rid)
        self._submit_handoff(rid)
        reviewer = MockReviewerAdapter(findings=[])
        original = reviewer.invoke
        def drift(**kwargs):
            result = original(**kwargs)
            (self.repo/"unexpected").write_text("change")
            return result
        reviewer.invoke = drift
        with self.assertRaisesRegex(VerifyGitError,"Review input drift"):
            run_independent_verify(run_id=rid,state_root=self.state_root,repo_path=self.repo,
                                   ci_exit_code=0,reviewer_adapter_override=reviewer)
        row, = usage_report(self.state_root,rid)["attempts"]
        self.assertEqual((row["state"],row["tokens"]["input"]),("UNKNOWN",5))
        self.assertEqual(len(reviewer.calls),1)
        self.assertEqual(self._store().get_run(rid)["phase"],"VERIFY")

    def test_upheld_transitions_verify_to_merge_with_prompt_isolation(self) -> None:
        run_id = "run_upheld"
        self._start_run(run_id)
        self._submit_handoff(run_id, include_executor_prose=True)

        reviewer = MockReviewerAdapter(findings=[])
        result = run_independent_verify(
            run_id=run_id,
            state_root=self.state_root,
            repo_path=self.repo,
            ci_exit_code=0,
            ci_log_text="",
            reviewer_adapter_override=reviewer,
        )

        self.assertEqual(result["tribunal_decision"], "UPHELD")
        self.assertEqual(result["phase"], "MERGE")
        self.assertEqual(result["status"], "READY")
        self.assertEqual(len(reviewer.calls), 1)
        call = reviewer.calls[0]
        self.assertTrue(call["read_only"])
        self.assertEqual(call["model"], "gpt-6.3-astra")
        self.assertEqual(call["cwd"], str(self.repo))
        self.assertIn("Service returns v2", call["prompt"])
        self.assertIn("return 'v2'", call["prompt"])
        self.assertNotIn("EXECUTOR_ONLY_PROSE_MUST_NOT_REACH_AUDITOR", call["prompt"])

        store = self._store()
        run = store.get_run(run_id)
        self.assertEqual(run["phase"], "MERGE")
        self.assertEqual(run["status"], "READY")
        verdicts = store.get_contracts(run_id, "verification_verdict.v1")
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["tribunal_decision"], "UPHELD")
        receipts = store.list_receipts(run_id, "model_verification")
        self.assertTrue(receipts[-1]["payload"]["verified"])

    def test_runner_incident_does_not_consume_review_or_return_to_coding(self):
        rid = "ci_incident"
        self._start_run(rid)
        self._submit_handoff(rid)
        reviewer = MockReviewerAdapter()
        args = dict(run_id=rid, state_root=self.state_root, repo_path=self.repo,
                    reviewer_adapter_override=reviewer)
        result = run_independent_verify(**args, ci_exit_code=1, ci_log_text="502 Bad Gateway")
        self.assertEqual(result["stop_reason"], "CI_EVIDENCE_REQUIRED")
        self.assertFalse(reviewer.calls)
        self.assertEqual(self._store().get_run(rid)["phase"], "VERIFY")
        self.assertEqual(self._store().get_contracts(rid, "verification_verdict.v1"), [])
        self.assertTrue(run_independent_verify(**args, ci_exit_code=0)["passed"])
        self.assertEqual(len(reviewer.calls), 1)

    def test_changes_requested_transitions_verify_to_implement(self) -> None:
        run_id = "run_changes"
        self._start_run(run_id)
        self._submit_handoff(run_id)

        reviewer = MockReviewerAdapter(findings=[])
        result = run_independent_verify(
            run_id=run_id,
            state_root=self.state_root,
            repo_path=self.repo,
            ci_exit_code=1,
            ci_log_text="AssertionError: expected v2",
            reviewer_adapter_override=reviewer,
        )

        self.assertEqual(result["tribunal_decision"], "CHANGES_REQUESTED")
        self.assertEqual(result["phase"], "IMPLEMENT")
        self.assertEqual(result["status"], "READY")
        run = self._store().get_run(run_id)
        self.assertEqual(run["phase"], "IMPLEMENT")
        self.assertEqual(run["status"], "READY")

    def test_ungrounded_blocking_finding_escalates_to_arbitration_waiting_human(self) -> None:
        run_id = "run_ungrounded"
        self._start_run(run_id)
        self._submit_handoff(run_id)

        reviewer = MockReviewerAdapter(
            findings=[
                {
                    "finding_id": "F-1",
                    "severity": "blocking",
                    "summary": "Claim without evidence",
                    "evidence_refs": [],
                }
            ]
        )
        result = run_independent_verify(
            run_id=run_id,
            state_root=self.state_root,
            repo_path=self.repo,
            ci_exit_code=0,
            reviewer_adapter_override=reviewer,
        )

        self.assertEqual(result["tribunal_decision"], "ARBITRATION_REQUIRED")
        self.assertEqual(result["phase"], "VERIFY")
        self.assertEqual(result["status"], "WAITING_HUMAN")
        self.assertEqual(result["findings"][0]["grounding_status"], "escalated_human")
        run = self._store().get_run(run_id)
        self.assertEqual(run["phase"], "VERIFY")
        self.assertEqual(run["status"], "WAITING_HUMAN")

    def test_verify_actual_model_mismatch_fails_closed_on_heavy_track(self) -> None:
        run_id = "run_heavy_mismatch"
        self._start_run(run_id, track="heavy")
        self._submit_handoff(run_id)

        reviewer = MockReviewerAdapter(findings=[], actual_model="gpt-5-mini")
        with self.assertRaises(RoutingPolicyError):
            run_independent_verify(
                run_id=run_id,
                state_root=self.state_root,
                repo_path=self.repo,
                ci_exit_code=0,
                reviewer_adapter_override=reviewer,
            )

        store = self._store()
        run = store.get_run(run_id)
        self.assertEqual(run["phase"], "VERIFY")
        self.assertEqual(run["status"], "RUNNING")
        self.assertEqual(store.get_contracts(run_id, "verification_verdict.v1"), [])
        receipts = store.list_receipts(run_id, "model_verification")
        self.assertFalse(receipts[-1]["payload"]["verified"])

    def test_findings_override_without_adapter_uses_supplied_findings(self) -> None:
        run_id = "run_override"
        self._start_run(run_id)
        handoff = self._submit_handoff(run_id)

        result = run_independent_verify(
            run_id=run_id,
            state_root=self.state_root,
            repo_path=self.repo,
            ci_exit_code=0,
            override_authority={"actor": "peer", "reason": "reviewed", "authorization_ref": "offline",
                                "candidate_id": handoff["candidate"]["candidate_id"]},
            findings_override=[
                {
                    "finding_id": "F-1",
                    "severity": "warning",
                    "summary": "Style note only",
                    "evidence_refs": [],
                }
            ],
            allow_findings_override=True,
        )
        self.assertEqual(result["stop_reason"], "INDEPENDENT_REVIEW_REQUIRED")
        self.assertFalse(result["passed"])
        self.assertEqual(result["phase"], "VERIFY")
        self.assertFalse(self._store().get_contracts(run_id, "verification_verdict.v1"))
        second = run_independent_verify(run_id=run_id, state_root=self.state_root, repo_path=self.repo,
                                        ci_exit_code=0, reviewer_adapter_override=MockReviewerAdapter(findings=[]))
        self.assertEqual(second["phase"], "MERGE")

    def test_open_pr_with_wal_is_idempotent_and_records_pr_number(self) -> None:
        run_id = "run_pr_idempotent"
        run = self._start_run(run_id)
        self._submit_handoff(run_id)
        run_independent_verify(run_id=run_id, state_root=self.state_root, repo_path=self.repo,
                               ci_exit_code=0, reviewer_adapter_override=MockReviewerAdapter(findings=[]))
        calls: list[dict[str, Any]] = []

        from offline_release import enable_rehearsal
        enable_rehearsal(self)

        def dispatch(request: dict[str, Any]) -> dict[str, Any]:
            calls.append(request)
            return {**request, "state": "open", "merged": False, "pr_number": 321}

        first = open_pr_with_wal(
            run_id=run_id,
            state_root=self.state_root,
            profile=self.profile,
            pr_dispatch_fn=dispatch,
        )
        second = open_pr_with_wal(
            run_id=run_id,
            state_root=self.state_root,
            profile=self.profile,
            pr_dispatch_fn=dispatch,
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["repo_id"], run["repo_id"])
        self.assertEqual(calls[0]["base_branch"], "develop")
        self.assertEqual(calls[0]["branch_name"], f"gateforge/{run_id}")
        self.assertEqual(first["state"], "CONFIRMED")
        self.assertEqual(second["state"], "CONFIRMED")
        self.assertEqual(first["pr_number"], 321)
        self.assertEqual(second["pr_number"], 321)
        self.assertEqual(
            first["idempotency_key"],
            f"pr_create:{run['repo_id']}:gateforge/{run_id}",
        )

        store = self._store()
        updated = store.get_run(run_id)
        self.assertEqual(updated["external_pr_number"], 321)
        ops = ExternalWAL(store).list_ops(run_id)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["op_type"], "pr_create")

    def test_open_pr_enforces_production_gate(self) -> None:
        run_id = "run_pr_prod_gate"
        self._start_run(run_id)
        self._submit_handoff(run_id)
        run_independent_verify(run_id=run_id, state_root=self.state_root, repo_path=self.repo,
                               ci_exit_code=0, reviewer_adapter_override=MockReviewerAdapter(findings=[]))
        trunk_profile = copy.deepcopy(self.profile)
        trunk_profile["release_topology"] = {
            "mode": "trunk_based",
            "integration_branch": "develop",
            "production_branch": "main",
            "production_gate": "mandatory_human",
            "trunk_merge_triggers_production": True,
        }
        calls: list[dict[str, Any]] = []

        from offline_release import enable_rehearsal
        enable_rehearsal(self)

        def dispatch(request: dict[str, Any]) -> dict[str, Any]:
            calls.append(request)
            return {**request, "state": "open", "merged": False, "pr_number": 55}

        with self.assertRaises(PolicyGateError):
            open_pr_with_wal(
                run_id=run_id,
                state_root=self.state_root,
                profile=trunk_profile,
                pr_dispatch_fn=dispatch,
                base_branch="main",
                human_prod_approved=False,
            )
        self.assertEqual(calls, [])
        store = self._store()
        self.assertEqual(ExternalWAL(store).list_ops(run_id), [])
        self.assertIsNone(store.get_run(run_id)["external_pr_number"])

        approved = open_pr_with_wal(
            run_id=run_id,
            state_root=self.state_root,
            profile=trunk_profile,
            pr_dispatch_fn=dispatch,
            base_branch="main",
            human_prod_approved=True,
        )
        self.assertEqual(approved["state"], "CONFIRMED")
        self.assertEqual(len(calls), 1)

    def test_open_pr_enforces_branch_and_legacy_gates(self) -> None:
        branch_run_id = "run_pr_branch_gate"
        self._start_run(branch_run_id)
        calls: list[dict[str, Any]] = []

        def dispatch(request: dict[str, Any]) -> dict[str, Any]:
            calls.append(request)
            return {"pr_number": 88}

        with self.assertRaises(PolicyGateError):
            open_pr_with_wal(
                run_id=branch_run_id,
                state_root=self.state_root,
                profile=self.profile,
                pr_dispatch_fn=dispatch,
                base_branch="main",
            )
        self.assertEqual(calls, [])

        legacy_run_id = "run_pr_legacy"
        self._start_run(legacy_run_id)
        lock_dir = self.tmp / "legacy_locks"
        lock_dir.mkdir()
        (lock_dir / f"gateforge_{legacy_run_id}.lock").write_text("active", encoding="utf-8")
        guard = LegacyOwnershipGuard(legacy_lock_dir=lock_dir)
        with self.assertRaises(LegacyOwnershipConflictError):
            open_pr_with_wal(
                run_id=legacy_run_id,
                state_root=self.state_root,
                profile=self.profile,
                pr_dispatch_fn=dispatch,
                legacy_guard=guard,
            )
        self.assertEqual(calls, [])
        store = self._store()
        self.assertEqual(ExternalWAL(store).list_ops(branch_run_id), [])
        self.assertEqual(ExternalWAL(store).list_ops(legacy_run_id), [])

    def test_ac59_61_stop_and_candidate_guards_precede_side_effects(self) -> None:
        for tag in ("WAITING_HUMAN", "BLOCKED", "UNKNOWN", "TAKEN_OVER", "CANCELLED",
                    "SUPERSEDED", "FAILED", "WAITING_LOCK", "PENDING_DONE", "COMPLETED",
                    "drift", "wrong_phase", "high_risk", "manual"):
            with self.subTest(tag=tag):
                self._start_run(tag)
                self._submit_handoff(tag)
                store = self._store()
                changes = {"drift": {"active_candidate_id": "old"},
                           "high_risk": {"phase_results": {"HIGH_RISK_GATE": "WAITING_HUMAN"}},
                           "wrong_phase": {"phase": "IMPLEMENT"},
                           "manual": {"status": "MANUAL_REQUIRED"}}
                store.update_run_cas(tag, 1, **changes.get(tag, {"status": tag}))
                reviewer = MockReviewerAdapter(findings=[])
                with self.assertRaises(RuntimeError):
                    run_independent_verify(run_id=tag, state_root=self.state_root, repo_path=self.repo,
                                           ci_exit_code=0, reviewer_adapter_override=reviewer)
                self.assertEqual(reviewer.calls, [])
                self.assertEqual(store.list_receipts(tag, "model_verification"), [])

    def test_ac61_direct_pr_without_allowed_verdict_never_dispatches(self) -> None:
        for tag in ("BLOCKED", "UNKNOWN", "WAITING_HUMAN", "RUNNING", "READY"):
            with self.subTest(tag=tag):
                self._start_run(tag)
                self._store().update_run_cas(tag, 1, status=tag, phase="MERGE" if tag == "READY" else "IMPLEMENT")
                calls = []
                with self.assertRaises(RuntimeError):
                    open_pr_with_wal(run_id=tag, state_root=self.state_root, profile=self.profile,
                                     pr_dispatch_fn=lambda req: calls.append(req) or {"number": 7})
                self.assertFalse(calls)
                self.assertFalse(ExternalWAL(self._store()).list_ops(tag))

    def test_ac40_68_wrong_provider_or_effort_never_upheld(self) -> None:
        from offline_adapters import allow_recorded_opencode
        allow_recorded_opencode(self)
        from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
        self.models_cfg["pools"]["auditor_pool"].update(provider="opencode", family="deepseek")
        self.profile["allowed_providers"].append("opencode")
        self.models_cfg["slots"]["slot:auditor"]["model"] = "opencode-go/deepseek-v4.1-flash"
        self._start_run("wrong")
        self._submit_handoff("wrong")
        payload = [{"type": "assistant", "model": {"providerID": "opencode", "variant": "low",
                                                    "id": "deepseek-v4.1-flash"}},
                   {"type": "text", "part": {"text": '{"findings":[]}'}}]
        adapter = OpenCodeCliAdapter(runner=lambda cmd, **kw: (0, "\n".join(map(json.dumps, payload)), ""))
        with self.assertRaises(RuntimeError):
            run_independent_verify(run_id="wrong", state_root=self.state_root, repo_path=self.repo,
                                   ci_exit_code=0, reviewer_adapter_override=adapter)
        self.assertFalse(self._store().get_contracts("wrong", "verification_verdict.v1"))
        from unittest.mock import Mock
        for channel, variant in (("opencode", "high"), ("opencode-go", "low")):
            independent_id = "wrong_" + variant
            self._start_run(independent_id)
            self._submit_handoff(independent_id)
            reviewer = Mock()
            name = "deepseek-v4.1-flash"
            reviewer.invoke.return_value = EngineInvocationResult(
                exit_code=0, stdout='{"findings":[]}', stderr="", declared_model="opencode-go/" + name,
                actual_model=channel + "/" + name, session_id="ses_fixture", evidence_source="native_assistant_message",
                cleanup_receipt={"reaped": True, "process_group_terminated": True},
                native_steps=({"message_id": "msg_1", "provider": channel, "model": name,
                               "variant": variant, "finish": "stop"},))
            with self.assertRaises(RoutingPolicyError):
                run_independent_verify(run_id=independent_id, state_root=self.state_root, repo_path=self.repo,
                                       ci_exit_code=0, reviewer_adapter_override=reviewer)
            reviewer.invoke.assert_called_once()
            self.assertFalse(self._store().get_contracts(independent_id, "verification_verdict.v1"))

    def test_ac90_override_must_be_bound_to_this_candidate(self):
        self._start_run("override")
        self._submit_handoff("override")
        for auth in (None, {"actor": "a", "reason": "manual", "authorization_ref": "r", "candidate_id": "stale"}):
            with self.assertRaises(PermissionError):
                run_independent_verify(run_id="override", state_root=self.state_root, repo_path=self.repo,
                                       ci_exit_code=0, findings_override=[], allow_findings_override=True,
                                       override_authority=auth)
        self.assertFalse(self._store().get_contracts("override", "verification_verdict.v1"))



if __name__ == "__main__":
    unittest.main()
