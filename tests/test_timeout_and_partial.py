"""Tests for track-based default timeouts, --timeout override, and partial_changed_files reporting."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.cli import compute_dry_run_plan
from gateforge.ops.orchestrator import resolve_executor_timeout_seconds, run_delivery_pipeline


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "develop"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"], check=True, capture_output=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


def _write_configs(cfg_root: Path, repo_dir: Path) -> None:
    (cfg_root / "profiles").mkdir(parents=True, exist_ok=True)
    models = {
        "schema_version": "models.v1",
        "pools": {
            "primary_coder": {
                "provider": "openai",
                "engine": "codex_cli",
                "family": "openai",
                "allowed_data_tiers": ["public", "private"],
            },
            "auditor_pool": {
                "provider": "anthropic",
                "engine": "claude_cli",
                "family": "anthropic",
                "allowed_data_tiers": ["public", "private"],
            },
        },
        "slots": {
            "slot:coordinator": {"pool": "primary_coder", "model": "gpt-6.2-sol", "effort": "medium"},
            "slot:coder": {"pool": "primary_coder", "model": "gpt-6.2-sol", "effort": "high"},
            "slot:auditor": {"pool": "auditor_pool", "model": "claude-opus-4-6", "effort": "high"},
        },
    }
    profile = {
        "schema_version": "profile.v1",
        "project_id": "demo",
        "allowed_providers": ["openai", "anthropic"],
        "repos": {
            "backend": {
                "repo_id": "github:acme/demo",
                "local_path": str(repo_dir),
                "default_base_branch": "develop",
            }
        },
    }
    (cfg_root / "models.json").write_text(json.dumps(models), encoding="utf-8")
    (cfg_root / "profiles" / "demo.json").write_text(json.dumps(profile), encoding="utf-8")


class _TimeoutPartialAdapter:
    engine_name = "fake_timeout"

    def __init__(self) -> None:
        self.received_timeout: float | None = None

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
        del prompt, effort, read_only
        self.received_timeout = timeout_seconds
        wt = Path(cwd)
        (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
        (wt / "new_fixture.json").write_text("{}\n", encoding="utf-8")
        return EngineInvocationResult(
            exit_code=143,
            stdout="",
            stderr="command timed out",
            declared_model=model,
            actual_model=model,
            session_id="sess-timeout",
            usage={},
        )


class TimeoutAndPartialTests(unittest.TestCase):
    def test_track_default_timeouts_and_override(self) -> None:
        self.assertEqual(resolve_executor_timeout_seconds("fast"), 600.0)
        self.assertEqual(resolve_executor_timeout_seconds("standard"), 1200.0)
        self.assertEqual(resolve_executor_timeout_seconds("heavy"), 1800.0)
        self.assertEqual(resolve_executor_timeout_seconds("fast", 900.0), 900.0)
        with self.assertRaises(ValueError):
            resolve_executor_timeout_seconds("standard", 0)

    def test_dry_run_exposes_effective_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            cfg = root / "cfg"
            _init_git_repo(repo)
            _write_configs(cfg, repo)

            plan_s = compute_dry_run_plan(project_id="demo", goal="small", tier="S", config_root=cfg)
            self.assertEqual(plan_s["track"], "fast")
            self.assertEqual(plan_s["executor_timeout_seconds"], 600.0)

            plan_m = compute_dry_run_plan(project_id="demo", goal="medium", tier="M", config_root=cfg)
            self.assertEqual(plan_m["track"], "standard")
            self.assertEqual(plan_m["executor_timeout_seconds"], 1200.0)

            plan_override = compute_dry_run_plan(
                project_id="demo",
                goal="custom",
                tier="M",
                timeout_seconds=1500.0,
                config_root=cfg,
            )
            self.assertEqual(plan_override["executor_timeout_seconds"], 1500.0)

    def test_timeout_failure_reports_partial_changed_files_and_passes_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            cfg = root / "cfg"
            state = root / "state"
            _init_git_repo(repo)
            _write_configs(cfg, repo)

            adapter = _TimeoutPartialAdapter()
            summary = run_delivery_pipeline(
                project_id="demo",
                repo_key="backend",
                goal="partial timeout test",
                tier="M",
                config_root=cfg,
                state_root=state,
                adapter_override=adapter,
            )
            self.assertFalse(summary["ok"])
            self.assertEqual(adapter.received_timeout, 1200.0)
            self.assertEqual(summary["executor_timeout_seconds"], 1200.0)
            self.assertEqual(sorted(summary["partial_changed_files"]), ["app.py", "new_fixture.json"])
            self.assertIn("resume in-place", summary["resume_hint"])


if __name__ == "__main__":
    unittest.main()
