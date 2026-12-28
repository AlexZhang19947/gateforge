"""Regression tests for Batch 4: external `gateforge drive` closure & Crossproof post-verification."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.crossproof import (
    CrossproofAdapterError,
    CrossproofExecutionError,
    CrossproofParseError,
    CrossproofTimeoutError,
    CrossproofUnavailableError,
    build_crossproof_verify_command,
    build_crossproof_xray_command,
    parse_crossproof_verify_output,
    parse_crossproof_xray_output,
)
from gateforge.adapters.process_utils import ProcessResult
from gateforge.cli import main
from gateforge.contracts.schemas import ContractValidationError, make_task_contract, validate_verification_verdict
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops.closeout import confirm_done
from gateforge.ops.drive import ALLOWED_DRIVE_UNTIL, drive_run_pipeline, normalize_drive_until
from gateforge.ops.merge_gate import StagingVerifyOutcome
from gateforge.ops.verify_and_pr import run_independent_verify
from gateforge.routing.policy import build_frozen_routing_snapshot


def _init_git_repo(repo_dir: Path, *, default_branch: str = "develop") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", default_branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"], check=True, capture_output=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


def _check_evidence(store, rid):
    run = store.get_run(rid)
    candidate = store.get_contracts(rid, "execution_handoff.v1")[-1]["candidate"]
    return {**candidate, "state": "open", "merged": False, "repo_id": run["repo_id"], "pr_number": run["external_pr_number"],
            "head_branch": run["branch_name"], "atomic_merge": True, "approval_id": 107,
            "base_branch": "develop", "approved_commit_id": candidate["head_sha"], "approved": True,
            "required_ci_passed": True, "approval_state": "APPROVED", "approver": "alice",
            "approver_type": "User", "pr_author": "bob", "required_apps": {"test": 102},
            "required_checks": ["test"], "check_runs": [
                {"name": "test", "id": 101, "app_id": 102, "status": "completed",
                 "conclusion": "success", "base_sha": candidate["base_sha"], "head_sha": candidate["head_sha"]}]}


def _merge(req):
    return {**req, "state": "closed", "actual_parent_sha": req["base_sha"], "merged": True, "merge_sha": "d" * 40, "status": "MERGED",
            "actual_tree_sha": req["merge_tree_sha"], "preconditions_enforced": True}


def _deploy(merge):
    digest = "sha256:" + "e" * 64
    target = merge["staging_target"]
    probe = {"runtime_artifact_digest": digest, "deployed_sha": merge["merge_sha"], "ok": True,
             "environment": target["name"], "url": target.get("version_url") or target.get("url")}
    return {"environment": target["name"], "merge_sha": merge["merge_sha"], "smoke_passed": True, "expected_artifact_digest": digest,
            "probe_before": probe.copy(), "probe_after": probe.copy(),
            "artifact": {"repo_id": merge["repo_id"], "candidate_id": merge["candidate_id"], "build_id": 5,
                         "digest": digest, "source_sha": merge["merge_sha"]}}


def _setup_workspace(
    tmp_path: Path,
    *,
    high_risk_paths: list[str] | None = None,
    environments: list[dict[str, Any]] | None = None,
    release_topology: dict[str, Any] | None = None,
    approval_policy: dict[str, Any] | None = None,
    default_base_branch: str = "develop",
) -> tuple[Path, Path, Path, dict[str, Any], dict[str, Any]]:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir, default_branch=default_base_branch)
    config_root = tmp_path / "config"
    state_root = tmp_path / "state"
    (config_root / "profiles").mkdir(parents=True, exist_ok=True)

    models_cfg = {
        "schema_version": "models.v1",
        "pools": {
            "primary_coder": {"provider": "openai", "engine": "codex_cli", "models": ["gpt-coder"], "allowed_data_tiers": ["public", "private"]},
            "primary_auditor": {"provider": "openai", "engine": "codex_cli", "models": ["gpt-auditor"], "allowed_data_tiers": ["public", "private"]},
        },
        "slots": {
            "slot:coder": {"pool": "primary_coder", "model": "gpt-coder", "effort": "high"},
            "slot:auditor": {"pool": "primary_auditor", "model": "gpt-auditor", "effort": "high"},
        },
    }
    profile: dict[str, Any] = {
        "schema_version": "profile.v1",
        "project_id": "proj-b4",
        "allowed_providers": ["openai", "anthropic"],
        "high_risk_paths": list(high_risk_paths or []),
        "environments": list(environments or []),
        "approval_policy": dict(
            approval_policy
            or {
                "default": "human_peer_review",
                "high_risk": "mandatory_human",
            }
        ),
        "repos": {
            "main": {
                "repo_id": "github:demo/proj-b4",
                "local_path": str(repo_dir),
                "default_base_branch": default_base_branch,
                "verification": {"l1_commands": []},
            }
        },
        "release_topology": dict(
            release_topology
            or {
                "mode": "two_stage_promotion",
                "integration_branch": "develop",
                "production_branch": "main",
                "production_gate": "mandatory_human",
            }
        ),
    }
    (config_root / "models.json").write_text(json.dumps(models_cfg), encoding="utf-8")
    (config_root / "profiles" / "proj-b4.json").write_text(json.dumps(profile), encoding="utf-8")
    return repo_dir, config_root, state_root, models_cfg, profile


def _seed_scout_run(
    *,
    state_root: Path,
    models_cfg: dict[str, Any],
    profile: dict[str, Any],
    run_id: str = "run_b4_01",
    tier: str = "M",
    risk: str = "normal",
    track: str = "standard",
    shared_domains: list[str] | None = None,
    issue_refs=None,
    task_kind="feature",
) -> dict[str, Any]:
    store = ControlPlaneStore(state_root / "state.db")
    fsm = RunStateMachine(store)
    routing = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=profile, track=track)
    contract = make_task_contract(
        run_id=run_id,
        project_id="proj-b4",
        repo_id="github:demo/proj-b4",
        tier=tier,
        risk=risk,
        track=track,
        objective="Implement feature safely", task_kind=task_kind,
        root_cause="Need feature",
        acceptance_criteria=[{"id": "AC-1", "desc": "VALUE updated in app.py", "verify_type": "automated"}],
        expected_paths=["app.py"],
        shared_domains=shared_domains or ["core"], issue_refs=issue_refs,
    )
    return fsm.start_run(task_contract=contract, routing_snapshot=routing)


class _StubCoderAdapter:
    def __init__(self, *, filename: str = "app.py", content: str = "VALUE = 2\n") -> None:
        self.filename = filename
        self.content = content
        self.calls = 0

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
        self.calls += 1
        if self.filename == ".github/workflows/ci.yml":
            (Path(cwd) / "app.py").write_text("VALUE = 2\n")
        target = Path(cwd) / self.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.content.replace("{n}", str(self.calls)), encoding="utf-8")
        return EngineInvocationResult(
            exit_code=0,
            stdout="implemented",
            stderr="",
            declared_model=model,
            actual_model=model,
            session_id=f"coder-{self.calls}",
        )


class _StubReviewerAdapter:
    def __init__(self, findings: list[dict[str, Any]] | None = None) -> None:
        self.findings = list(findings or [])
        self.calls = 0

    def invoke(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str,
        effort: str,
        read_only: bool = True,
    ) -> EngineInvocationResult:
        self.calls += 1
        return EngineInvocationResult(
            exit_code=0,
            stdout=json.dumps({"findings": self.findings}),
            stderr="",
            declared_model=model,
            actual_model=model,
            session_id=f"reviewer-{self.calls}",
        )


def _create_fake_trace_dir(root: Path, run_id: str = "cp_run_01", *, secret: str = "") -> Path:
    tdir = root / ".trace" / run_id
    (tdir / "cas" / "ab").mkdir(parents=True, exist_ok=True)
    blob = b"hello-cas-blob"
    (tdir / "cas" / "ab" / hashlib.sha256(blob).hexdigest()).write_bytes(blob)
    ev = {
        "schema": "crossproof.trace.event.v1",
        "run_id": run_id,
        "seq": 1,
        "kind": "verify_event",
        "payload": {"note": f"ok {secret}".strip()},
        "prev_sha256": "",
        "entry_sha256": "a" * 64,
    }
    (tdir / "events.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    manifest = {
        "schema": "crossproof.trace.manifest.v1",
        "run_id": run_id,
        "kind": "decide",
        "status": "ADOPTED",
        "log_sha256": "b" * 64,
        "sanitization_attestation_sha256": "c" * 64,
    }
    (tdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tdir


def _crossproof_verify_json(
    *,
    ok: bool = True,
    run_id: str = "cp_run_01",
    log_sha256: str = "b" * 64,
    error_code: str = "",
    secret_in_details: str = "",
) -> str:
    payload = {
        "ok": ok,
        "verifier_id": "local",
        "trust_level": "LOCAL_TRACE_INTEGRITY_ONLY_NOT_THIRD_PARTY_SEAL",
        "run_id": run_id,
        "log_sha256": log_sha256 if ok else "",
        "checks": {
            "hash_chain_and_cas": ok,
            "model_anti_downgrade": True if ok else False,
            "causal_ablation_consistent": None,
            "held_fixed_files_intact": None,
            "zero_secret_leak": True,
        },
        "sanitization_attestation_sha256": "c" * 64,
        "details": {
            "event_count": 1,
            "cas_blob_count": 1,
            "error_code": error_code,
            "errors": [error_code] if error_code else [],
            **({"debug_note": secret_in_details} if secret_in_details else {}),
        },
    }
    return json.dumps(payload)


def _rehearse(case, rid, until="pr", environments=None, issue_refs=None):
    from offline_release import enable_rehearsal
    enable_rehearsal(case)
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    _, cfg, state, models, profile = _setup_workspace(Path(tmp.name), environments=environments)
    _seed_scout_run(state_root=state, models_cfg=models, profile=profile, run_id=rid, issue_refs=issue_refs)
    store = ControlPlaneStore(state / "state.db")
    result = drive_run_pipeline(
        run_id=rid, until=until, state_root=state, config_root=cfg, ci_exit_code=0,
        coder_adapter_override=_StubCoderAdapter(), reviewer_adapter_override=_StubReviewerAdapter([]),
        pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 77}, remote_state_fn=lambda: _check_evidence(store, rid),
        merge_dispatch_fn=_merge)
    case.assertTrue(result["ok"], result)
    return store, profile, state, cfg


class Batch4ExternalDriveTests(unittest.TestCase):
    def setUp(self):
        from offline_release import enable_rehearsal
        enable_rehearsal(self)

    def test_until_targets_include_external_stages_and_forbid_closed(self) -> None:
        self.assertEqual(
            ALLOWED_DRIVE_UNTIL,
            ("scout", "route_pre_review", "implement", "verify", "pr", "merge", "staging", "done"),
        )
        for target in ALLOWED_DRIVE_UNTIL:
            self.assertEqual(normalize_drive_until(target), target)
        with self.assertRaises(ValueError):
            normalize_drive_until("closed")

    def test_e2e_drive_until_done_with_staging_halts_at_gate_done_never_auto_closes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(
                Path(tmp),
                environments=[{"name": "staging", "url": "https://staging.example.test"}],
            )
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_e2e")
            coder = _StubCoderAdapter()
            reviewer = _StubReviewerAdapter([])
            store = ControlPlaneStore(state_root / "state.db")

            pr_calls: list[dict[str, Any]] = []
            merge_calls: list[dict[str, Any]] = []
            remote_calls: list[int] = []
            staging_calls: list[str] = []

            def pr_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                pr_calls.append(dict(req))
                return {**req, "state": "open", "merged": False, "pr_number": 77, "url": "https://github.com/demo/proj-b4/pull/77"}

            def remote_state() -> dict[str, Any]:
                remote_calls.append(1)
                handoffs = store.get_contracts("run_e2e", "execution_handoff.v1")
                head_sha = handoffs[-1]["candidate"]["head_sha"]
                return {
                    "head_sha": head_sha,
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_e2e"),
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                merge_calls.append(dict(req))
                return _merge(req)

            def staging_verify(*, run: dict[str, Any], store: ControlPlaneStore, merge_receipt: Any) -> StagingVerifyOutcome:
                staging_calls.append(str(run["run_id"]))
                return StagingVerifyOutcome(
                    status="PASSED",
                    reason="staging smoke ok",
                    deployment_receipt=_deploy(merge_receipt["payload"]),
                )

            res = drive_run_pipeline(
                run_id="run_e2e",
                until="done",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
                pr_dispatch_fn=pr_dispatch,
                remote_state_fn=remote_state,
                merge_dispatch_fn=merge_dispatch,
                staging_verify_fn=staging_verify,
            )

            # Iron rule: `--until done` MUST halt at GATE_DONE with WAITING_HUMAN and human_confirmed=False.
            self.assertFalse(res["ok"])
            self.assertEqual(res["phase"], "GATE_DONE")
            self.assertEqual(res["status"], "WAITING_HUMAN")
            self.assertEqual(res["stop_reason"], "WAITING_HUMAN")
            self.assertTrue(res["awaiting_human_confirmation"])
            self.assertFalse(res["human_confirmed"])
            self.assertEqual(res["external_pr_number"], 77)
            self.assertEqual(len(pr_calls), 1)
            self.assertEqual(len(merge_calls), 1)
            # remote_state_fn called at least twice: once lock-free, once inside merge lock.
            self.assertGreaterEqual(len(remote_calls), 2)
            self.assertEqual(staging_calls, ["run_e2e"])

            # Verify DB still at GATE_DONE / WAITING_HUMAN (never CLOSED) and no confirm_done_receipt.
            final_run = store.get_run("run_e2e")
            self.assertEqual(final_run["phase"], "GATE_DONE")
            self.assertEqual(final_run["status"], "WAITING_HUMAN")
            self.assertEqual(final_run["phase_results"]["STAGING_VERIFY"], "PASSED")
            self.assertEqual(store.list_receipts("run_e2e", "confirm_done_receipt"), [])

            # Explicit human confirm_done succeeds afterwards and closes the run.
            wal = ExternalWAL(store)
            done_res = confirm_done(
                store=store,
                wal=wal,
                run_id="run_e2e",
                owner_epoch=int(final_run["owner_epoch"]),
                closes_issue=False,
                human_confirmed=True,
            )
            self.assertEqual(done_res["run_id"], "run_e2e")
            self.assertEqual(store.get_run("run_e2e")["phase"], "CLOSED")
            self.assertEqual(store.get_run("run_e2e")["status"], "COMPLETED")

    def test_drive_until_pr_and_until_merge_without_staging_not_applicable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp), environments=[])
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_pr_merge")
            store = ControlPlaneStore(state_root / "state.db")
            coder = _StubCoderAdapter()
            reviewer = _StubReviewerAdapter([])
            pr_calls = 0
            merge_calls = 0

            def pr_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal pr_calls
                pr_calls += 1
                return {**req, "state": "open", "merged": False, "pr_number": 88}

            def remote_state() -> dict[str, Any]:
                head_sha = store.get_contracts("run_pr_merge", "execution_handoff.v1")[-1]["candidate"]["head_sha"]
                return {
                    "head_sha": head_sha,
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_pr_merge"),
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal merge_calls
                merge_calls += 1
                return _merge(req)

            # 1) Drive until PR: stops right after open-pr, zero merge calls.
            res_pr = drive_run_pipeline(
                run_id="run_pr_merge",
                until="pr",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=coder,
                reviewer_adapter_override=reviewer,
                pr_dispatch_fn=pr_dispatch,
                remote_state_fn=remote_state,
                merge_dispatch_fn=merge_dispatch,
            )
            self.assertTrue(res_pr["ok"])
            self.assertEqual(res_pr["stop_reason"], "UNTIL_REACHED")
            self.assertEqual(res_pr["phase"], "MERGE")
            self.assertEqual(res_pr["external_pr_number"], 88)
            self.assertEqual(pr_calls, 1)
            self.assertEqual(merge_calls, 0)

            # 2) Continue until merge: does NOT re-create PR (WAL idempotent), merges, marks STAGING NOT_APPLICABLE.
            res_merge = drive_run_pipeline(
                run_id="run_pr_merge",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                pr_dispatch_fn=pr_dispatch,
                remote_state_fn=remote_state,
                merge_dispatch_fn=merge_dispatch,
            )
            self.assertTrue(res_merge["ok"])
            self.assertEqual(res_merge["stop_reason"], "UNTIL_REACHED")
            self.assertEqual(res_merge["phase"], "GATE_DONE")
            self.assertEqual(res_merge["status"], "WAITING_HUMAN")
            self.assertEqual(store.get_run("run_pr_merge")["phase_results"]["STAGING_VERIFY"], "NOT_APPLICABLE")
            self.assertEqual(pr_calls, 1)
            self.assertEqual(merge_calls, 1)

    def test_drive_halts_on_high_risk_path_peer_approval_and_production_gate(self) -> None:
        # 1) High-risk path triggers WAITING_HUMAN at handoff and never touches PR/merge.
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(
                Path(tmp), high_risk_paths=[".github/"]
            )
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_hr")
            pr_called = False

            def pr_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal pr_called
                pr_called = True
                return {**req, "state": "open", "merged": False, "pr_number": 99}

            res_hr = drive_run_pipeline(
                run_id="run_hr",
                until="done",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(filename=".github/workflows/ci.yml", content="name: x\n"),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=pr_dispatch,
            )
            self.assertFalse(res_hr["ok"])
            self.assertEqual(res_hr["stop_reason"], "WAITING_HUMAN")
            self.assertFalse(pr_called)

        # 2) Production gate mandatory_human blocks direct merge to production branch without human_prod_approved.
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(
                Path(tmp),
                default_base_branch="main",
                release_topology={
                    "mode": "trunk_based",
                    "production_branch": "main",
                    "trunk_merge_triggers_production": True,
                    "production_gate": "mandatory_human",
                },
            )
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_prod_gate")
            pr_called = False

            def pr_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal pr_called
                pr_called = True
                return {**req, "state": "open", "merged": False, "pr_number": 100}

            res_pg = drive_run_pipeline(
                run_id="run_prod_gate",
                until="done",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=pr_dispatch,
                human_prod_approved=False,
            )
            self.assertFalse(res_pg["ok"])
            self.assertEqual(res_pg["stop_reason"], "WAITING_HUMAN")
            self.assertIn("PRODUCTION_GATE_MANDATORY_HUMAN", res_pg.get("error", ""))
            self.assertFalse(pr_called)

        # 3) Human peer approval policy blocks bot approval and never acquires merge lock.
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_bot_appr")
            store = ControlPlaneStore(state_root / "state.db")
            merge_called = False

            def pr_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                return {**req, "state": "open", "merged": False, "pr_number": 101}

            def remote_bot_approved() -> dict[str, Any]:
                head_sha = store.get_contracts("run_bot_appr", "execution_handoff.v1")[-1]["candidate"]["head_sha"]
                # Verify no merge lock is held during lock-free precheck.
                with store._connect() as conn:
                    merge_locks = conn.execute("SELECT lock_key FROM locks WHERE lock_key LIKE 'merge:%'").fetchall()
                self.assertEqual(merge_locks, [])
                return {
                    "head_sha": head_sha,
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_bot_appr"),
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "codex-reviewer[bot]",
                    "approver_type": "Bot",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal merge_called
                merge_called = True
                return {"merged": True}

            res_bot = drive_run_pipeline(
                run_id="run_bot_appr",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=pr_dispatch,
                remote_state_fn=remote_bot_approved,
                merge_dispatch_fn=merge_dispatch,
            )
            self.assertFalse(res_bot["ok"])
            self.assertEqual(res_bot["stop_reason"], "WAITING_HUMAN")
            self.assertIn("APPROVAL_POLICY_VIOLATION", res_bot.get("error", ""))
            self.assertFalse(merge_called)

    def test_drive_does_not_hold_merge_lock_while_waiting_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_wait_ci")
            store = ControlPlaneStore(state_root / "state.db")
            merge_called = False

            def remote_ci_pending() -> dict[str, Any]:
                head_sha = store.get_contracts("run_wait_ci", "execution_handoff.v1")[-1]["candidate"]["head_sha"]
                with store._connect() as conn:
                    merge_locks = conn.execute("SELECT lock_key FROM locks WHERE lock_key LIKE 'merge:%'").fetchall()
                self.assertEqual(merge_locks, [])
                return {
                    "head_sha": head_sha,
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_wait_ci"),
                    "base_branch": "develop",
                    "required_ci_passed": False,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal merge_called
                merge_called = True
                return {"merged": True}

            res = drive_run_pipeline(
                run_id="run_wait_ci",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 102},
                remote_state_fn=remote_ci_pending,
                merge_dispatch_fn=merge_dispatch,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "WAITING_CI")
            self.assertFalse(merge_called)
            with store._connect() as conn:
                remaining_locks = conn.execute("SELECT lock_key FROM locks").fetchall()
            self.assertEqual(remaining_locks, [])

    def test_in_lock_remote_drift_rejects_merge_and_releases_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_drift")
            store = ControlPlaneStore(state_root / "state.db")
            calls = 0
            merge_called = False

            def remote_drifts_in_lock() -> dict[str, Any]:
                nonlocal calls
                calls += 1
                head_sha = store.get_contracts("run_drift", "execution_handoff.v1")[-1]["candidate"]["head_sha"]
                # First call (lock-free precheck) matches; second call (inside merge lock) sees drifted head_sha!
                return {
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_drift"),
                    "head_sha": head_sha if calls == 1 else "drifted_sha_999999",
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal merge_called
                merge_called = True
                return {"merged": True}

            res = drive_run_pipeline(
                run_id="run_drift",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 103},
                remote_state_fn=remote_drifts_in_lock,
                merge_dispatch_fn=merge_dispatch,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "REMOTE_STATE_DRIFT")
            self.assertIn("drifted_sha_999999", res.get("error", ""))
            self.assertFalse(merge_called)
            self.assertEqual(calls, 2)
            # Ensure all merge locks and driver lease are cleanly released.
            with store._connect() as conn:
                self.assertEqual(conn.execute("SELECT lock_key FROM locks").fetchall(), [])

    def test_wal_dispatched_and_manual_required_block_blind_redispatch(self) -> None:
        for wal_state, expected_stop in (("DISPATCHED", "PENDING_WAL_RECONCILE"), ("MANUAL_REQUIRED", "BLOCKED_BY_MANUAL_WAL")):
            with self.subTest(wal_state=wal_state), tempfile.TemporaryDirectory() as tmp:
                _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
                _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_wal")
                store = ControlPlaneStore(state_root / "state.db")

                # First drive to VERIFY -> MERGE.
                res_v = drive_run_pipeline(
                    run_id="run_wal",
                    until="verify",
                    state_root=state_root,
                    config_root=config_root,
                    ci_exit_code=0,
                    coder_adapter_override=_StubCoderAdapter(),
                    reviewer_adapter_override=_StubReviewerAdapter([]),
                )
                self.assertTrue(res_v["ok"])
                self.assertEqual(res_v["phase"], "MERGE")

                # Inject an in-flight/manual WAL op for pr_create.
                run = store.get_run("run_wal")
                wal = ExternalWAL(store)
                op = wal.plan_and_record_intent(
                    run_id="run_wal",
                    owner_epoch=int(run["owner_epoch"]),
                    op_type="pr_create",
                    idempotency_key=f"pr_create:{run['repo_id']}:{run['branch_name']}",
                    request={"run_id": "run_wal"},
                )
                wal._transition_state(
                    int(op["op_id"]),
                    "run_wal",
                    int(run["owner_epoch"]),
                    wal_state,
                    expected_state="INTENT_RECORDED",
                )

                pr_called = False

                def pr_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                    nonlocal pr_called
                    pr_called = True
                    return {**req, "state": "open", "merged": False, "pr_number": 999}

                res_m = drive_run_pipeline(
                    run_id="run_wal",
                    until="pr",
                    state_root=state_root,
                    config_root=config_root,
                    pr_dispatch_fn=pr_dispatch,
                )
                self.assertFalse(res_m["ok"])
                self.assertEqual(res_m["stop_reason"], expected_stop)
                self.assertFalse(pr_called)


class Batch4CrossproofPostVerifyTests(unittest.TestCase):
    def setUp(self):
        from offline_release import enable_rehearsal
        enable_rehearsal(self)
        from offline_adapters import allow_recorded_crossproof
        allow_recorded_crossproof(self)

    def _seed_verify_ready_run(self, tmp_path: Path, run_id: str = "run_cp_v") -> tuple[Path, Path, Path]:
        repo_dir, config_root, state_root, models_cfg, profile = _setup_workspace(tmp_path)
        _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id=run_id)
        res = drive_run_pipeline(
            run_id=run_id,
            until="implement",
            state_root=state_root,
            config_root=config_root,
            coder_adapter_override=_StubCoderAdapter(),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["phase"], "VERIFY")
        store = ControlPlaneStore(state_root / "state.db")
        wt = Path(str(store.get_run(run_id)["worktree_path"]))
        return wt, config_root, state_root

    def test_crossproof_verify_and_xray_command_builders_and_parsers(self) -> None:
        cmd = build_crossproof_verify_command(executable="/usr/bin/crossproof", trace_dir="/tmp/.trace/r1", offline=True)
        self.assertEqual(cmd, ["/usr/bin/crossproof", "verify", "/tmp/.trace/r1", "--verifier", "local", "--offline", "--json"])

        xcmd = build_crossproof_xray_command(
            executable="/usr/bin/crossproof",
            targets=["metrics.csv"],
            invariants=["score>=0.9"],
        )
        self.assertEqual(xcmd, ["/usr/bin/crossproof", "xray", "metrics.csv", "--invariant", "score>=0.9", "--json"])

        parsed_ok = parse_crossproof_verify_output(_crossproof_verify_json(ok=True), exit_code=0)
        self.assertTrue(parsed_ok.ok)
        self.assertEqual(parsed_ok.log_sha256, "b" * 64)

        with self.assertRaises(CrossproofParseError):
            parse_crossproof_verify_output("{not-json", exit_code=0)
        with self.assertRaises(CrossproofParseError):
            parse_crossproof_verify_output(_crossproof_verify_json(ok=True), exit_code=2)
        with self.assertRaises(CrossproofParseError):
            parse_crossproof_xray_output("{}", exit_code=0)

    def test_verify_with_crossproof_pass_records_redacted_fingerprint_in_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt, _, state_root = self._seed_verify_ready_run(Path(tmp), run_id="run_cp_pass")
            tdir = _create_fake_trace_dir(wt, run_id="cp_pass_01")
            from offline_adapters import bind_trace_fixture
            bind_trace_fixture(tdir, state_root, "run_cp_pass")
            secret = "sk" + "-proj-" + "supersecretvalue1234567890abcd"

            def fake_runner(cmd: list[str], **kwargs: Any) -> ProcessResult:
                self.assertIn("verify", cmd)
                self.assertIn("--offline", cmd)
                self.assertIn("--json", cmd)
                return ProcessResult(
                    exit_code=0,
                    stdout=_crossproof_verify_json(ok=True, run_id="cp_pass_01", secret_in_details=f"leaked={secret}"),
                    stderr="",
                    timed_out=False,
                )

            res = run_independent_verify(
                run_id="run_cp_pass",
                state_root=state_root,
                repo_path=wt,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter([]),
                verifier="crossproof",
                crossproof_trace_dir=tdir,
                crossproof_runner=fake_runner,
            )
            self.assertEqual(res["tribunal_decision"], "UPHELD")
            self.assertEqual(res["phase"], "MERGE")
            ev = res["verdict"]["crossproof_evidence"]
            self.assertTrue(ev["ok"])
            self.assertEqual(ev["used"], "crossproof")
            self.assertEqual(ev["trace_fingerprint"]["log_sha256"], "b" * 64)
            self.assertEqual(ev["trace_fingerprint"]["events_tail_sha256"], "a" * 64)
            self.assertTrue(ev["trace_fingerprint"]["manifest_sha256"])
            # Full redaction enforced across persisted verdict.
            store = ControlPlaneStore(state_root / "state.db")
            persisted = store.get_contracts("run_cp_pass", "verification_verdict.v1")[-1]
            self.assertNotIn(secret, json.dumps(persisted))

    def test_verify_with_crossproof_failure_blocks_upheld_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt, _, state_root = self._seed_verify_ready_run(Path(tmp), run_id="run_cp_fail")
            tdir = _create_fake_trace_dir(wt, run_id="cp_fail_01")

            def fake_runner(cmd: list[str], **kwargs: Any) -> ProcessResult:
                return ProcessResult(
                    exit_code=2,
                    stdout=_crossproof_verify_json(ok=False, run_id="cp_fail_01", error_code="CORRUPT_EVENT_CHAIN:seq_1"),
                    stderr="",
                    timed_out=False,
                )

            res = run_independent_verify(
                run_id="run_cp_fail",
                state_root=state_root,
                repo_path=wt,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter([]),
                verifier="crossproof",
                crossproof_trace_dir=tdir,
                crossproof_runner=fake_runner,
            )
            self.assertEqual(res["tribunal_decision"], "BLOCKED")
            self.assertEqual(res["phase"], "VERIFY")
            self.assertEqual(res["status"], "BLOCKED")
            self.assertFalse(res["verdict"]["crossproof_evidence"]["ok"])

            # Schema-level invariant also refuses forged UPHELD with crossproof_evidence.ok=False.
            forged = dict(res["verdict"])
            forged["tribunal_decision"] = "UPHELD"
            with self.assertRaises(ContractValidationError):
                validate_verification_verdict(forged)

    def test_verify_with_crossproof_unavailable_timeout_unparseable_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt, _, state_root = self._seed_verify_ready_run(Path(tmp), run_id="run_cp_fc")
            tdir = _create_fake_trace_dir(wt, run_id="cp_fc_01")

            # 1) Unavailable binary -> CrossproofUnavailableError
            with self.assertRaises(CrossproofUnavailableError):
                run_independent_verify(
                    run_id="run_cp_fc",
                    state_root=state_root,
                    repo_path=wt,
                    ci_exit_code=0,
                    reviewer_adapter_override=_StubReviewerAdapter([]),
                    verifier="crossproof",
                    crossproof_trace_dir=tdir,
                    crossproof_bin="/nonexistent/crossproof-missing-bin",
                )

            # 2) Timeout -> CrossproofTimeoutError
            with self.assertRaises(CrossproofTimeoutError):
                run_independent_verify(
                    run_id="run_cp_fc",
                    state_root=state_root,
                    repo_path=wt,
                    ci_exit_code=0,
                    reviewer_adapter_override=_StubReviewerAdapter([]),
                    verifier="crossproof",
                    crossproof_trace_dir=tdir,
                    crossproof_runner=lambda cmd, **kw: ProcessResult(exit_code=-15, stdout="", stderr="", timed_out=True),
                )

            # 3) Abnormal exit code -> CrossproofExecutionError
            with self.assertRaises(CrossproofExecutionError):
                run_independent_verify(
                    run_id="run_cp_fc",
                    state_root=state_root,
                    repo_path=wt,
                    ci_exit_code=0,
                    reviewer_adapter_override=_StubReviewerAdapter([]),
                    verifier="crossproof",
                    crossproof_trace_dir=tdir,
                    crossproof_runner=lambda cmd, **kw: ProcessResult(exit_code=1, stdout="", stderr="crash", timed_out=False),
                )

            # 4) Unparseable stdout -> CrossproofParseError
            with self.assertRaises(CrossproofParseError):
                run_independent_verify(
                    run_id="run_cp_fc",
                    state_root=state_root,
                    repo_path=wt,
                    ci_exit_code=0,
                    reviewer_adapter_override=_StubReviewerAdapter([]),
                    verifier="crossproof",
                    crossproof_trace_dir=tdir,
                    crossproof_runner=lambda cmd, **kw: ProcessResult(exit_code=0, stdout="not-json", stderr="", timed_out=False),
                )

            # Run stayed cleanly in VERIFY with zero forged verdicts.
            store = ControlPlaneStore(state_root / "state.db")
            self.assertEqual(store.get_run("run_cp_fc")["phase"], "VERIFY")
            self.assertEqual(store.get_contracts("run_cp_fc", "verification_verdict.v1"), [])

    def test_verify_auto_mode_skips_cleanly_when_crossproof_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt, _, state_root = self._seed_verify_ready_run(Path(tmp), run_id="run_cp_auto")
            res = run_independent_verify(
                run_id="run_cp_auto",
                state_root=state_root,
                repo_path=wt,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter([]),
                verifier="auto",
                crossproof_bin="/nonexistent/crossproof-missing-bin",
            )
            self.assertEqual(res["tribunal_decision"], "UPHELD")
            self.assertEqual(res["phase"], "MERGE")
            ev = res["verdict"]["crossproof_evidence"]
            self.assertEqual(ev["mode"], "auto")
            self.assertEqual(ev["used"], "none")
            self.assertEqual(ev["status"], "skipped_unavailable")

    def test_cli_verify_and_drive_dry_run_support_new_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_cli_b4")

            out_v = io.StringIO()
            with redirect_stdout(out_v):
                rc_v = main([
                    "--config-root", str(config_root),
                    "--state-root", str(state_root),
                    "verify", "run_cli_b4", "--verifier", "crossproof", "--dry-run",
                ])
            self.assertEqual(rc_v, 0)
            payload_v = json.loads(out_v.getvalue())
            self.assertEqual(payload_v["verifier"], "crossproof")
            self.assertTrue(payload_v["dry_run"])

            out_d = io.StringIO()
            with redirect_stdout(out_d):
                rc_d = main([
                    "--config-root", str(config_root),
                    "--state-root", str(state_root),
                    "drive", "run_cli_b4", "--until", "done", "--verifier", "auto", "--dry-run",
                ])
            self.assertEqual(rc_d, 0)
            payload_d = json.loads(out_d.getvalue())
            self.assertEqual(payload_d["until"], "done")
            self.assertEqual(payload_d["verifier"], "auto")
            self.assertFalse(payload_d["human_confirmed"])
            self.assertEqual(
                payload_d["planned_phases"],
                ["SCOUT", "ROUTE_PRE_REVIEW", "IMPLEMENT", "VERIFY", "MERGE", "STAGING_VERIFY", "GATE_DONE"],
            )

    def test_drive_passes_verifier_crossproof_and_blocks_on_xray_refuted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_drv_xray")

            def fake_xray_refuted(cmd: list[str], **kwargs: Any) -> ProcessResult:
                self.assertIn("xray", cmd)
                return ProcessResult(
                    exit_code=2,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "status": "REFUTED",
                            "discriminator": {"cause_code": "INVARIANT_FAILED"},
                            "tables": [],
                            "invariants": [{"expr": "score>=0.9", "passed": False}],
                            "chart_checks": [],
                            "run_id": "xray_01",
                            "trace_dir": "",
                        }
                    ),
                    stderr="",
                    timed_out=False,
                )

            res = drive_run_pipeline(
                run_id="run_drv_xray",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                verifier="crossproof",
                crossproof_xray_targets=["metrics.csv"],
                crossproof_xray_invariants=["score>=0.9"],
                crossproof_runner=fake_xray_refuted,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "BLOCKED")
            self.assertEqual(res["phase"], "VERIFY")

    def test_in_lock_ttl_expiry_rejects_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_ttl")
            store = ControlPlaneStore(state_root / "state.db")

            now = [100.0]

            def fake_clock() -> float:
                return now[0]

            remote_calls = 0
            merge_called = False

            def remote_state() -> dict[str, Any]:
                nonlocal remote_calls
                remote_calls += 1
                head_sha = store.get_contracts("run_ttl", "execution_handoff.v1")[-1]["candidate"]["head_sha"]
                if remote_calls >= 2:
                    # Simulate long pause inside merge lock so TTL expires before WAL DISPATCHED.
                    now[0] += 120.0
                return {
                    "head_sha": head_sha,
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_ttl"),
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal merge_called
                merge_called = True
                return {"merged": True}

            res = drive_run_pipeline(
                run_id="run_ttl",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 105},
                remote_state_fn=remote_state,
                merge_dispatch_fn=merge_dispatch,
                merge_lock_ttl_seconds=10.0,
                clock_fn=fake_clock,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["stop_reason"], "LOCK_EXPIRED")
            self.assertFalse(merge_called)

    def test_concurrent_abort_during_remote_check_blocks_merge_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp))
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_abort_race")
            store = ControlPlaneStore(state_root / "state.db")
            fsm = RunStateMachine(store)
            merge_called = False
            remote_calls = 0

            def remote_then_abort() -> dict[str, Any]:
                nonlocal remote_calls
                remote_calls += 1
                run = store.get_run("run_abort_race")
                head_sha = store.get_contracts("run_abort_race", "execution_handoff.v1")[-1]["candidate"]["head_sha"]
                if remote_calls == 1:
                    # Simulate concurrent abort arriving right after lock-free precheck before merge lock/WAL dispatch.
                    fsm.abort("run_abort_race", int(run["owner_epoch"]), reason="concurrent_cancel")
                return {
                    "head_sha": head_sha,
                    "approved_commit_id": head_sha,
                    **_check_evidence(store, "run_abort_race"),
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                }

            def merge_dispatch(req: dict[str, Any]) -> dict[str, Any]:
                nonlocal merge_called
                merge_called = True
                return {"merged": True}

            res = drive_run_pipeline(
                run_id="run_abort_race",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 106},
                remote_state_fn=remote_then_abort,
                merge_dispatch_fn=merge_dispatch,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(merge_called)
            self.assertEqual(store.get_run("run_abort_race")["status"], "CANCELLED")

    def test_confirmed_wal_crash_recovery_for_pr_and_merge_and_staging_profile_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(Path(tmp), environments=[])
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_wal_rec")
            store = ControlPlaneStore(state_root / "state.db")

            # Advance to MERGE.
            res_v = drive_run_pipeline(
                run_id="run_wal_rec",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
            )
            self.assertTrue(res_v["ok"])
            run = store.get_run("run_wal_rec")
            wal = ExternalWAL(store)
            epoch = int(run["owner_epoch"])
            active_cid = str(run["active_candidate_id"])

            # Crash after real WAL confirmations, before the merge receipt and phase write.
            from unittest.mock import patch
            with patch("gateforge.ops.merge_gate.confirmed_merge", side_effect=OSError("crash")):
                with self.assertRaisesRegex(OSError, "crash"):
                    drive_run_pipeline(run_id="run_wal_rec", until="merge", state_root=state_root,
                                       config_root=config_root, pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 202},
                                       remote_state_fn=lambda: _check_evidence(store, "run_wal_rec"),
                                       merge_dispatch_fn=_merge)
            store.update_run_cas("run_wal_rec", epoch, external_pr_number=None)
            self.assertEqual(wal.list_ops("run_wal_rec")[-1]["state"], "CONFIRMED")

            # Resuming drive until merge must recover external_pr_number + merge_receipt and advance without calling remote_state_fn or dispatchers.
            res_rec = drive_run_pipeline(
                run_id="run_wal_rec",
                until="merge",
                state_root=state_root,
                config_root=config_root,
            )
            self.assertTrue(res_rec["ok"])
            self.assertEqual(res_rec["phase"], "GATE_DONE")
            self.assertEqual(res_rec["external_pr_number"], 202)
            self.assertEqual(len(store.list_receipts("run_wal_rec", "merge_receipt")), 1)

        # B2: Missing profile in STAGING_VERIFY must fail closed with PROFILE_REQUIRED.
        with tempfile.TemporaryDirectory() as tmp:
            _, config_root, state_root, models_cfg, profile = _setup_workspace(
                Path(tmp), environments=[{"name": "staging"}]
            )
            _seed_scout_run(state_root=state_root, models_cfg=models_cfg, profile=profile, run_id="run_st_prof")
            store = ControlPlaneStore(state_root / "state.db")
            res_m = drive_run_pipeline(
                run_id="run_st_prof",
                until="merge",
                state_root=state_root,
                config_root=config_root,
                ci_exit_code=0,
                coder_adapter_override=_StubCoderAdapter(),
                reviewer_adapter_override=_StubReviewerAdapter([]),
                pr_dispatch_fn=lambda req: {**req, "state": "open", "merged": False, "pr_number": 203},
                remote_state_fn=lambda: {
                    "head_sha": store.get_contracts("run_st_prof", "execution_handoff.v1")[-1]["candidate"]["head_sha"],
                    "approved_commit_id": store.get_contracts("run_st_prof", "execution_handoff.v1")[-1]["candidate"]["head_sha"],
                    **_check_evidence(store, "run_st_prof"),
                    "base_branch": "develop",
                    "required_ci_passed": True,
                    "approved": True,
                    "approval_state": "APPROVED",
                    "approver": "alice",
                    "approver_type": "User",
                    "pr_author": "bob",
                },
                merge_dispatch_fn=lambda req: _merge(req),
            )
            self.assertTrue(res_m["ok"])
            self.assertEqual(res_m["phase"], "STAGING_VERIFY")
            # Remove profile file before resuming STAGING_VERIFY.
            (config_root / "profiles" / "proj-b4.json").unlink()
            res_st = drive_run_pipeline(
                run_id="run_st_prof",
                until="staging",
                state_root=state_root,
                config_root=config_root,
            )
            self.assertFalse(res_st["ok"])
            self.assertEqual(res_st["stop_reason"], "PROFILE_REQUIRED")
            self.assertEqual(store.get_run("run_st_prof")["phase"], "STAGING_VERIFY")

    def test_relative_crossproof_trace_dir_resolved_against_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt, _, state_root = self._seed_verify_ready_run(Path(tmp), run_id="run_cp_rel")
            tdir = _create_fake_trace_dir(wt, run_id="cp_rel_01")
            from offline_adapters import bind_trace_fixture
            bind_trace_fixture(tdir, state_root, "run_cp_rel")
            seen_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> ProcessResult:
                seen_cmds.append(list(cmd))
                return ProcessResult(
                    exit_code=0,
                    stdout=_crossproof_verify_json(ok=True, run_id="cp_rel_01"),
                    stderr="",
                    timed_out=False,
                )

            res = run_independent_verify(
                run_id="run_cp_rel",
                state_root=state_root,
                repo_path=wt,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter([]),
                verifier="crossproof",
                crossproof_trace_dir=Path(".trace/cp_rel_01"),
                crossproof_runner=fake_runner,
            )
            self.assertEqual(res["tribunal_decision"], "UPHELD")
            self.assertEqual(seen_cmds[0][2], str(tdir.resolve()))


if __name__ == "__main__":
    unittest.main()
