"""Offline tests for the verify/open-pr CLI subcommands."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from gateforge.cli import build_parser, main
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.routing.policy import build_frozen_routing_snapshot


class TestCliVerifyOpenPr(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state_root = self.tmp / "state"
        self.config_root = self.tmp / "config"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        profile_dir = self.config_root / "profiles"
        profile_dir.mkdir(parents=True)
        self.profile = {
            "schema_version": "profile.v1",
            "project_id": "demo",
            "data_tier": "private",
            "repos": {
                "main": {
                    "repo_id": "github:example/demo",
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
        }
        (profile_dir / "demo.json").write_text(json.dumps(self.profile), encoding="utf-8")
        self.run_id = "run_cli_test"
        store = ControlPlaneStore(self.state_root / "state.db")
        fsm = RunStateMachine(store)
        contract = make_task_contract(
            run_id=self.run_id,
            project_id="demo",
            repo_id="github:example/demo",
            tier="M",
            risk="normal",
            track="standard",
            task_kind="feature",
            objective="demo",
            root_cause="demo",
            acceptance_criteria=[{"id": "AC-1", "desc": "done", "verify_type": "automated"}],
            expected_paths=[],
        )
        models_cfg = {
            "schema_version": "models.v1",
            "pools": {"auditor_pool": {"engine": "cli", "provider": "openai", "family": "openai", "allowed_data_tiers": ["public", "private"]}},
            "slots": {"slot:auditor": {"pool": "auditor_pool", "model": "gpt-6.3-astra"}},
        }
        snapshot = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=self.profile, track="standard")
        fsm.start_run(
            task_contract=contract,
            routing_snapshot=snapshot,
            branch_name=f"gateforge/{self.run_id}",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_help_flags_expose_new_subcommands(self) -> None:
        parser = build_parser()
        self.assertEqual(parser.parse_args(["verify", "run_x"]).command, "verify")
        parsed_open = parser.parse_args(["open-pr", "run_x", "--dry-run"])
        self.assertEqual(parsed_open.command, "open-pr")
        self.assertTrue(parsed_open.dry_run)

    def test_verify_dry_run_makes_no_state_or_reviewer_calls(self) -> None:
        out = io.StringIO()
        with mock.patch("gateforge.cli.run_independent_verify") as verify_mock:
            with redirect_stdout(out):
                code = main(
                    [
                        "--config-root",
                        str(self.config_root),
                        "--state-root",
                        str(self.state_root),
                        "verify",
                        self.run_id,
                        "--dry-run",
                    ]
                )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["side_effects"], "none")
        self.assertEqual(payload["repo_path"], str(self.repo))
        verify_mock.assert_not_called()

    def test_verify_execute_invokes_run_independent_verify(self) -> None:
        out = io.StringIO()
        fake = {"ok": True, "passed": True, "run_id": self.run_id, "tribunal_decision": "UPHELD"}
        with mock.patch("gateforge.cli.run_independent_verify", return_value=fake) as verify_mock:
            with redirect_stdout(out):
                code = main(
                    [
                        "--config-root",
                        str(self.config_root),
                        "--state-root",
                        str(self.state_root),
                        "verify",
                        self.run_id,
                        "--ci-exit-code",
                        "1",
                        "--ci-log-text",
                        "boom",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), fake)
        kwargs = verify_mock.call_args.kwargs
        self.assertEqual(kwargs["run_id"], self.run_id)
        self.assertEqual(kwargs["state_root"], self.state_root)
        self.assertEqual(kwargs["repo_path"], self.repo)
        self.assertEqual(kwargs["ci_exit_code"], 1)
        self.assertEqual(kwargs["ci_log_text"], "boom")

    def test_open_pr_defaults_to_dry_run_without_remote_write(self) -> None:
        out = io.StringIO()
        with mock.patch("gateforge.cli.open_pr_with_wal") as pr_mock:
            with redirect_stdout(out):
                code = main(
                    [
                        "--config-root",
                        str(self.config_root),
                        "--state-root",
                        str(self.state_root),
                        "open-pr",
                        self.run_id,
                    ]
                )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["side_effects"], "none")
        self.assertEqual(payload["request"]["base_branch"], "develop")
        self.assertEqual(payload["request"]["branch_name"], f"gateforge/{self.run_id}")
        pr_mock.assert_not_called()

    def test_open_pr_execute_invokes_open_pr_with_wal(self) -> None:
        out = io.StringIO()
        fake = {"ok": True, "pr_number": 7, "state": "CONFIRMED"}
        with mock.patch("gateforge.cli.open_pr_with_wal", return_value=fake) as pr_mock:
            with redirect_stdout(out):
                code = main(
                    [
                        "--config-root",
                        str(self.config_root),
                        "--state-root",
                        str(self.state_root),
                        "open-pr",
                        self.run_id,
                        "--execute",
                        "--base-branch",
                        "develop",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), fake)
        kwargs = pr_mock.call_args.kwargs
        self.assertEqual(kwargs["run_id"], self.run_id)
        self.assertEqual(kwargs["state_root"], self.state_root)
        self.assertEqual(kwargs["base_branch"], "develop")
        self.assertEqual(kwargs["profile"]["project_id"], "demo")
        self.assertTrue(callable(kwargs["pr_dispatch_fn"]))

    def test_open_pr_execute_missing_token_returns_error(self) -> None:
        stderr = io.StringIO()
        with mock.patch.dict("os.environ", {}, clear=True):
            with redirect_stderr(stderr):
                code = main(
                    [
                        "--config-root",
                        str(self.config_root),
                        "--state-root",
                        str(self.state_root),
                        "open-pr",
                        self.run_id,
                        "--execute",
                    ]
                )
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(stderr.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
