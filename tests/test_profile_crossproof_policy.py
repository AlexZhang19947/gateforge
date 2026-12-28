"""Unit and integration tests for external profile layered Crossproof policy (v2.0.0)."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.crossproof import CrossproofAdapterError
from gateforge.adapters.process_utils import ProcessResult
from gateforge.cli import main as cli_main
from gateforge.contracts.schemas import canonical_diff_hash, compute_candidate_id, make_task_contract
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.doctor import run_doctor
from gateforge.ops.drive import drive_run_pipeline
from gateforge.ops.verify_and_pr import run_independent_verify
from gateforge.routing.config import (
    ConfigError,
    load_project_profile,
    resolve_crossproof_policy,
    validate_crossproof_policy,
)
from gateforge.verification.pre_handoff import build_control_plane_handoff


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> tuple[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "coerce ints")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return base_sha, head_sha


def _make_fake_trace_dir(repo: Path, name: str) -> Path:
    tdir = repo / ".trace" / name
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "manifest.json").write_text(
        json.dumps({"run_id": name, "status": "ok", "disposition": "ADOPT"}),
        encoding="utf-8",
    )
    (tdir / "events.jsonl").write_text(
        json.dumps({"event": "done", "entry_sha256": "a" * 64}) + "\n",
        encoding="utf-8",
    )
    return tdir


def _make_profile(
    project_id: str,
    repo_path: Path,
    *,
    crossproof: dict | None = None,
) -> dict:
    prof: dict = {
        "schema_version": "profile.v1",
        "project_id": project_id,
        "data_tier": "private",
        "allowed_providers": ["openai"],
        "repos": {
            "main": {
                "repo_id": f"github:org/{project_id}",
                "local_path": str(repo_path),
                "default_base_branch": "main",
            }
        },
        "release_topology": {
            "mode": "trunk_based",
            "production_branch": "main",
            "production_gate": "mandatory_human",
        },
        "environments": [],
    }
    if crossproof is not None:
        prof["crossproof"] = crossproof
    return prof


def _write_config_root(config_root: Path, profile: dict) -> None:
    (config_root / "profiles").mkdir(parents=True, exist_ok=True)
    (config_root / "models.json").write_text(
        json.dumps(
            {
                "schema_version": "models.v1",
                "pools": {
                    "codex": {
                        "engine": "cli",
                        "provider": "openai",
                        "family": "openai",
                        "command": ["codex", "exec"],
                        "allowed_data_tiers": ["public", "private"],
                    }
                },
                "slots": {
                    "slot:coordinator": {"pool": "codex", "model": "gpt-test", "effort": "medium"},
                    "slot:coder": {"pool": "codex", "model": "gpt-test", "effort": "high"},
                    "slot:auditor": {"pool": "codex", "model": "gpt-test", "effort": "high"},
                },
            }
        ),
        encoding="utf-8",
    )
    (config_root / "profiles" / f"{profile['project_id']}.json").write_text(
        json.dumps(profile, indent=2),
        encoding="utf-8",
    )


class _StubReviewerAdapter:
    def invoke(self, *, prompt: str, cwd: str, model: str, effort: str, read_only: bool = True):
        return EngineInvocationResult(
            exit_code=0,
            stdout=json.dumps({"findings": []}),
            stderr="",
            declared_model=model,
            actual_model=model,
        )


def _setup_run_in_verify(
    *,
    state_root: Path,
    repo_path: Path,
    project_id: str,
    run_id: str,
    tier: str,
    risk: str,
    base_sha: str,
    head_sha: str,
) -> str:
    track = "heavy" if (tier == "L" or risk == "high") else ("fast" if tier == "S" else "standard")
    store = ControlPlaneStore(state_root / "state.db")
    store.create_run(
        run_id=run_id,
        project_id=project_id,
        repo_id=f"github:org/{project_id}",
        phase="IMPLEMENT",
        status="RUNNING",
        track=track,
        task_kind="feature",
        routing_snapshot={
            "frozen_slots": {
                "slot:auditor": {
                    "pool": "codex",
                    "provider": "openai",
                    "family": "openai",
                    "model": "gpt-test",
                    "effort": "high",
                }
            }
        },
        worktree_path=str(repo_path),
        branch_name=f"gateforge/{run_id}",
    )
    fsm = RunStateMachine(store)
    tc = make_task_contract(
        run_id=run_id,
        project_id=project_id,
        repo_id=f"github:org/{project_id}",
        tier=tier,
        risk=risk,
        track=track,
        objective="Test layered crossproof policy",
        root_cause="Unit test fixture",
        acceptance_criteria=[{"id": "AC-1", "desc": "Works", "verify_type": "automated"}],
    )
    store.save_contract(run_id, 1, "task_contract.v1", tc)
    diff_text = _git(repo_path, "diff", f"{base_sha}..{head_sha}")
    merge_tree = _git(repo_path, "rev-parse", f"{head_sha}^{{tree}}")
    handoff = build_control_plane_handoff(
        run_id=run_id,
        round_num=1,
        owner_epoch=1,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_tree_sha=merge_tree,
        diff_text=diff_text,
        changed_files=["app.py"],
        expected_paths=["app.py"],
        high_risk_paths=[],
        local_checks=[],
        verification_mode="local_unit",
    )
    fsm.submit_handoff(run_id, 1, handoff)
    return handoff["candidate"]["candidate_id"]


def _make_fake_crossproof_runner(captured_cmds: list[list[str]]):
    def runner(cmd: list[str], *, cwd: str | None = None, timeout_seconds: float = 120.0) -> ProcessResult:
        captured_cmds.append(list(cmd))
        trace_dir = str(cmd[2]) if len(cmd) > 2 else ""
        run_id = Path(trace_dir).name if trace_dir else "run_fake"
        payload = {
            "ok": True,
            "run_id": run_id,
            "trace_dir": trace_dir,
            "verifier_id": "local",
            "log_sha256": "b" * 64,
            "sanitization_attestation_sha256": "c" * 64,
            "checks": {"hash_chain_and_cas": True},
        }
        return ProcessResult(exit_code=0, stdout=json.dumps(payload), stderr="", timed_out=False)

    return runner


class TestProfileCrossproofPolicy(unittest.TestCase):
    def setUp(self):
        from offline_adapters import allow_recorded_crossproof
        allow_recorded_crossproof(self)

    def test_validate_crossproof_policy_defaults_and_errors(self) -> None:
        normalized = validate_crossproof_policy({})
        self.assertEqual(normalized["enabled_tiers"], ["M", "L"])
        self.assertEqual(normalized["enabled_risks"], ["high"])
        self.assertEqual(normalized["discuss_verifier"], "none")
        self.assertEqual(normalized["verify_verifier"], "none")
        self.assertEqual(normalized["bin"], "crossproof")
        self.assertTrue(normalized["auto_trace_dir"])

        with self.assertRaises(ConfigError):
            validate_crossproof_policy("not-a-dict")
        with self.assertRaises(ConfigError):
            validate_crossproof_policy({"enabled_tiers": ["XL"]})
        with self.assertRaises(ConfigError):
            validate_crossproof_policy({"enabled_risks": ["critical"]})
        with self.assertRaises(ConfigError):
            validate_crossproof_policy({"discuss_verifier": "unknown"})
        with self.assertRaises(ConfigError):
            validate_crossproof_policy({"verify_verifier": "unknown"})
        with self.assertRaises(ConfigError):
            validate_crossproof_policy({"bin": ""})
        with self.assertRaises(ConfigError):
            validate_crossproof_policy({"auto_trace_dir": "yes"})

    def test_resolve_policy_layered_tiers_risks_and_cli_override(self) -> None:
        prof = {
            "schema_version": "profile.v1",
            "project_id": "demo",
            "crossproof": {
                "enabled_tiers": ["M", "L"],
                "enabled_risks": ["high"],
                "discuss_verifier": "crossproof",
                "verify_verifier": "crossproof",
                "bin": "/opt/bin/crossproof",
                "auto_trace_dir": True,
            },
        }
        # S + normal -> none
        res_s = resolve_crossproof_policy(profile=prof, stage="verify", tier="S", risk="normal")
        self.assertEqual(res_s["verifier"], "none")
        self.assertEqual(res_s["source"], "profile_unmatched")
        self.assertEqual(res_s["bin"], "/opt/bin/crossproof")

        # M + normal -> crossproof
        res_m = resolve_crossproof_policy(profile=prof, stage="verify", tier="M", risk="normal")
        self.assertEqual(res_m["verifier"], "crossproof")
        self.assertEqual(res_m["source"], "profile")

        # L + normal -> crossproof
        res_l = resolve_crossproof_policy(profile=prof, stage="discuss", tier="L", risk="normal")
        self.assertEqual(res_l["verifier"], "crossproof")
        self.assertEqual(res_l["source"], "profile")

        # S + high -> crossproof
        res_sh = resolve_crossproof_policy(profile=prof, stage="discuss", tier="S", risk="high")
        self.assertEqual(res_sh["verifier"], "crossproof")
        self.assertEqual(res_sh["source"], "profile")

        # Explicitly advisory policies permit an override
        with self.assertRaisesRegex(ConfigError, "CROSSPROOF_REQUIRED"):
            resolve_crossproof_policy(profile=prof, stage="verify", tier="L", risk="high", cli_verifier="none")
        prof["crossproof"]["required"] = False
        res_cli_none = resolve_crossproof_policy(
            profile=prof, stage="verify", tier="L", risk="high", cli_verifier="none"
        )
        self.assertEqual(res_cli_none["verifier"], "none")
        self.assertEqual(res_cli_none["source"], "cli")

        res_cli_cp = resolve_crossproof_policy(
            profile=prof, stage="discuss", tier="S", risk="normal", cli_verifier="crossproof", cli_bin="my-cp"
        )
        self.assertEqual(res_cli_cp["verifier"], "crossproof")
        self.assertEqual(res_cli_cp["source"], "cli")
        self.assertEqual(res_cli_cp["bin"], "my-cp")

        # Backward compatibility: no crossproof block
        legacy_prof = {"schema_version": "profile.v1", "project_id": "legacy"}
        res_legacy = resolve_crossproof_policy(profile=legacy_prof, stage="verify", tier="L", risk="high")
        self.assertEqual(res_legacy["verifier"], "none")
        self.assertEqual(res_legacy["source"], "default")
        self.assertEqual(res_legacy["bin"], "crossproof")
        self.assertTrue(res_legacy["auto_trace_dir"])

    def test_verify_layered_policy_auto_trace_dir_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            state_root = tmp / "state"
            base_sha, head_sha = _init_git_repo(repo)
            profile = _make_profile(
                "demo",
                repo,
                crossproof={
                    "enabled_tiers": ["M", "L"],
                    "enabled_risks": ["high"],
                    "discuss_verifier": "crossproof",
                    "verify_verifier": "crossproof",
                    "bin": "crossproof",
                    "auto_trace_dir": True,
                },
            )

            # 1) S-tier normal -> defaults to none (no crossproof invoked)
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_s_normal",
                tier="S",
                risk="normal",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            cmds_s: list[list[str]] = []
            res_s = run_independent_verify(
                run_id="run_s_normal",
                state_root=state_root,
                repo_path=repo,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter(),
                crossproof_runner=_make_fake_crossproof_runner(cmds_s),
                profile=profile,
            )
            self.assertIsNone(res_s["crossproof_evidence"])
            self.assertEqual(cmds_s, [])

            # 2) M-tier normal -> auto-enables crossproof & auto-binds .trace/run_m_normal
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_m_normal",
                tier="M",
                risk="normal",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            _make_fake_trace_dir(repo, "run_other_newer")
            run_trace = _make_fake_trace_dir(repo, "run_m_normal")
            from offline_adapters import bind_trace_fixture
            bind_trace_fixture(run_trace, state_root, "run_m_normal")
            cmds_m: list[list[str]] = []
            res_m = run_independent_verify(
                run_id="run_m_normal",
                state_root=state_root,
                repo_path=repo,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter(),
                crossproof_runner=_make_fake_crossproof_runner(cmds_m),
                profile=profile,
            )
            self.assertIsNotNone(res_m["crossproof_evidence"])
            self.assertEqual(res_m["crossproof_evidence"]["used"], "crossproof")
            self.assertTrue(res_m["crossproof_evidence"]["ok"])
            self.assertEqual(len(cmds_m), 1)
            self.assertEqual(Path(cmds_m[0][2]).resolve(), run_trace.resolve())

            # 3) M-tier with CLI explicit verifier="none" -> overrides profile
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_m_override",
                tier="M",
                risk="normal",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            profile["crossproof"]["required"] = False
            cmds_ov: list[list[str]] = []
            res_ov = run_independent_verify(
                run_id="run_m_override",
                state_root=state_root,
                repo_path=repo,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter(),
                verifier="none",
                crossproof_runner=_make_fake_crossproof_runner(cmds_ov),
                profile=profile,
            )
            self.assertIsNone(res_ov["crossproof_evidence"])
            self.assertEqual(cmds_ov, [])

            # 4) auto_trace_dir=False with no explicit trace_dir -> fail closed
            profile_no_auto = _make_profile(
                "demo",
                repo,
                crossproof={
                    "enabled_tiers": ["M", "L"],
                    "enabled_risks": ["high"],
                    "discuss_verifier": "crossproof",
                    "verify_verifier": "crossproof",
                    "bin": "crossproof",
                    "auto_trace_dir": False,
                },
            )
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_m_no_auto",
                tier="M",
                risk="normal",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            with self.assertRaises(CrossproofAdapterError):
                run_independent_verify(
                    run_id="run_m_no_auto",
                    state_root=state_root,
                    repo_path=repo,
                    ci_exit_code=0,
                    reviewer_adapter_override=_StubReviewerAdapter(),
                    crossproof_runner=_make_fake_crossproof_runner([]),
                    profile=profile_no_auto,
                )

            # 5) Legacy profile without crossproof block -> backward-compatible none
            legacy_profile = _make_profile("legacy", repo, crossproof=None)
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="legacy",
                run_id="run_legacy_l",
                tier="L",
                risk="high",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            cmds_leg: list[list[str]] = []
            res_leg = run_independent_verify(
                run_id="run_legacy_l",
                state_root=state_root,
                repo_path=repo,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter(),
                crossproof_runner=_make_fake_crossproof_runner(cmds_leg),
                profile=legacy_profile,
            )
            self.assertIsNone(res_leg["crossproof_evidence"])
            self.assertEqual(cmds_leg, [])

    def test_drive_dry_run_and_live_verify_respect_profile_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            config_root = tmp / "config"
            state_root = tmp / "state"
            base_sha, head_sha = _init_git_repo(repo)
            profile = _make_profile(
                "demo",
                repo,
                crossproof={
                    "enabled_tiers": ["M", "L"],
                    "enabled_risks": ["high"],
                    "discuss_verifier": "crossproof",
                    "verify_verifier": "crossproof",
                    "bin": "crossproof",
                    "auto_trace_dir": True,
                },
            )
            _write_config_root(config_root, profile)

            # S-tier normal -> drive dry-run resolves verifier="none"
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_drv_s",
                tier="S",
                risk="normal",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            dry_s = drive_run_pipeline(
                run_id="run_drv_s",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                dry_run=True,
            )
            self.assertEqual(dry_s["verifier"], "none")
            self.assertEqual(dry_s["verifier_source"], "profile_unmatched")

            # S-tier high-risk -> drive dry-run & live auto-enable crossproof
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_drv_high",
                tier="S",
                risk="high",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            run_trace = _make_fake_trace_dir(repo, "run_drv_high")
            from offline_adapters import bind_trace_fixture
            bind_trace_fixture(run_trace, state_root, "run_drv_high")
            dry_h = drive_run_pipeline(
                run_id="run_drv_high",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                dry_run=True,
            )
            self.assertEqual(dry_h["verifier"], "crossproof")
            self.assertEqual(dry_h["verifier_source"], "profile")

            cmds: list[list[str]] = []
            live_h = drive_run_pipeline(
                run_id="run_drv_high",
                until="verify",
                state_root=state_root,
                config_root=config_root,
                repo_path=repo,
                ci_exit_code=0,
                reviewer_adapter_override=_StubReviewerAdapter(),
                crossproof_runner=_make_fake_crossproof_runner(cmds),
            )
            self.assertTrue(live_h["ok"])
            self.assertEqual(len(cmds), 1)
            self.assertEqual(Path(cmds[0][2]).resolve(), run_trace.resolve())

    def test_cli_discuss_and_verify_dry_run_with_profile_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            config_root = tmp / "config"
            state_root = tmp / "state"
            base_sha, head_sha = _init_git_repo(repo)
            profile = _make_profile(
                "demo",
                repo,
                crossproof={
                    "enabled_tiers": ["M", "L"],
                    "enabled_risks": ["high"],
                    "discuss_verifier": "crossproof",
                    "verify_verifier": "crossproof",
                    "bin": "/nonexistent/fake-crossproof-bin",
                    "auto_trace_dir": True,
                },
            )
            _write_config_root(config_root, profile)

            # 1) discuss --project demo --tier S (normal) -> skips crossproof, exits 0
            out_s = io.StringIO()
            with redirect_stdout(out_s):
                rc_s = cli_main(
                    [
                        "--config-root",
                        str(config_root),
                        "--state-root",
                        str(state_root),
                        "discuss",
                        "--project",
                        "demo",
                        "--tier",
                        "S",
                        "--topic",
                        "Small tweak",
                    ]
                )
            self.assertEqual(rc_s, 0)
            payload_s = json.loads(out_s.getvalue())
            self.assertNotIn("verifier", payload_s)

            # 2) discuss --project demo --tier M (no --verifier) -> auto-enables crossproof -> fails closed on missing bin
            err_m = io.StringIO()
            with redirect_stderr(err_m):
                rc_m = cli_main(
                    [
                        "--config-root",
                        str(config_root),
                        "--state-root",
                        str(state_root),
                        "discuss",
                        "--project",
                        "demo",
                        "--tier",
                        "M",
                        "--topic",
                        "Medium design",
                    ]
                )
            self.assertEqual(rc_m, 1)
            self.assertIn("unavailable", err_m.getvalue().lower())

            # 3) discuss --project demo --tier M --verifier none -> cannot bypass required policy
            out_ov = io.StringIO()
            with redirect_stdout(out_ov):
                rc_ov = cli_main(
                    [
                        "--config-root",
                        str(config_root),
                        "--state-root",
                        str(state_root),
                        "discuss",
                        "--project",
                        "demo",
                        "--tier",
                        "M",
                        "--verifier",
                        "none",
                        "--topic",
                        "Medium design with override",
                    ]
                )
            self.assertNotEqual(rc_ov, 0)

            # 4) verify --dry-run reflects profile policy & auto_trace_dir binding
            _setup_run_in_verify(
                state_root=state_root,
                repo_path=repo,
                project_id="demo",
                run_id="run_cli_m",
                tier="M",
                risk="normal",
                base_sha=base_sha,
                head_sha=head_sha,
            )
            run_trace = _make_fake_trace_dir(repo, "run_cli_m")
            out_v = io.StringIO()
            with redirect_stdout(out_v):
                rc_v = cli_main(
                    [
                        "--config-root",
                        str(config_root),
                        "--state-root",
                        str(state_root),
                        "verify",
                        "run_cli_m",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_v, 0)
            payload_v = json.loads(out_v.getvalue())
            self.assertEqual(payload_v["verifier"], "crossproof")
            self.assertEqual(payload_v["verifier_source"], "profile")
            self.assertEqual(payload_v["crossproof_bin"], "/nonexistent/fake-crossproof-bin")
            self.assertEqual(Path(payload_v["crossproof_trace_dir"]).resolve(), run_trace.resolve())

            # 5) doctor fails closed when profile requires missing crossproof binary
            doc = run_doctor(project_id="demo", config_root=config_root)
            self.assertFalse(doc["ok"])
            cp_checks = [c for c in doc["checks"] if c["name"] == "crossproof:demo"]
            self.assertEqual(len(cp_checks), 1)
            self.assertFalse(cp_checks[0]["ok"])


if __name__ == "__main__":
    unittest.main()
