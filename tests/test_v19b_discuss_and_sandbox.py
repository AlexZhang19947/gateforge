"""Offline tests for v1.9b Stage 0 discuss/promote and counterexample sandbox."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from gateforge.adapters.base import EngineInvocationResult
from gateforge.cli import main
from gateforge.contracts.schemas import validate_task_contract
from gateforge.ops.discuss import promote_rfc_to_task_contracts, run_discuss
from gateforge.verification.challenger_sandbox import (
    build_isolated_docker_command,
    validate_counterexample,
)


class RecordingAdapter:
    def __init__(self, family: str, calls: list[dict[str, Any]], report: str) -> None:
        self.family = family
        self.calls = calls
        self.report = report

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
        self.calls.append(
            {
                "family": self.family,
                "prompt": prompt,
                "cwd": cwd,
                "model": model,
                "effort": effort,
                "read_only": read_only,
            }
        )
        return EngineInvocationResult(
            exit_code=0,
            stdout=self.report,
            stderr="",
            declared_model=model,
            actual_model=model,
            session_id=f"sess-{self.family}",
        )


def discussion_profile(root, project, repo):
    profiles = root / "profiles"
    profiles.mkdir()
    (profiles / f"{project}.json").write_text(json.dumps({
        "schema_version": "profile.v1", "project_id": project, "repos": {"main": {"repo_id": repo}},
    }))
    return root


class TestDiscussAndPromote(unittest.TestCase):
    def test_blind_isolation_redaction_and_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_root = tmp_path / "state"
            repo_path = tmp_path / "repo"
            repo_path.mkdir()
            (repo_path / "README.md").write_text("context\n", encoding="utf-8")

            calls: list[dict[str, Any]] = []
            secret_like = "gh" + "p_" + "A" * 24
            reports = {
                "family-a": json.dumps(
                    {
                        "summary": "alpha reply MARKER_ALPHA and token " + secret_like,
                        "consensus": ["use a bounded sandbox"],
                        "disagreements": ["rollout order"],
                        "blind_spots": ["missing metrics"],
                    }
                ),
                "family-b": json.dumps(
                    {
                        "summary": "beta reply MARKER_BETA",
                        "consensus": ["use a bounded sandbox"],
                        "proposed_items": ["item-a"],
                    }
                ),
            }

            def factory(participant: dict[str, Any]) -> RecordingAdapter:
                family = participant["family"]
                return RecordingAdapter(family, calls, reports[family])

            participants = [
                {"participant_id": "slot-a", "family": "family-a", "model": "model-a", "effort": "high"},
                {"participant_id": "slot-b", "family": "family-b", "model": "model-b", "effort": "medium"},
            ]
            artifact = run_discuss(
                topic="Design a blind review stage",
                state_root=state_root,
                participants=participants,
                repo_path=repo_path,
                adapter_factory=factory,
            )

            self.assertEqual(len(calls), 2)
            self.assertTrue(all(call["read_only"] for call in calls))
            for call in calls:
                self.assertIn("Design a blind review stage", call["prompt"])
                self.assertNotIn("MARKER_ALPHA", call["prompt"])
                self.assertNotIn("MARKER_BETA", call["prompt"])
                self.assertNotIn("sess-family", call["prompt"])
            # Participant A's reply must never be visible to participant B.
            prompt_b = next(c["prompt"] for c in calls if c["family"] == "family-b")
            self.assertNotIn("alpha reply", prompt_b)
            prompt_a = next(c["prompt"] for c in calls if c["family"] == "family-a")
            self.assertNotIn("beta reply", prompt_a)

            self.assertEqual(artifact["topic"], "Design a blind review stage")
            self.assertTrue(artifact["rfc_id"])
            self.assertTrue(artifact["created_at"])
            self.assertEqual(len(artifact["participant_reports"]), 2)
            self.assertIn("use a bounded sandbox", artifact["consensus"])
            self.assertIn("rollout order", artifact["disagreements"])
            self.assertIn("missing metrics", artifact["blind_spots"])
            self.assertEqual({r["family"] for r in artifact["participant_reports"]}, {"family-a", "family-b"})

            rfc_path = state_root / "rfcs" / f"{artifact['rfc_id']}.json"
            self.assertTrue(rfc_path.exists())
            disk_text = rfc_path.read_text(encoding="utf-8")
            self.assertNotIn(secret_like, disk_text)
            persisted = json.loads(disk_text)
            for key in (
                "rfc_id",
                "topic",
                "created_at",
                "participant_reports",
                "consensus",
                "disagreements",
                "blind_spots",
            ):
                self.assertIn(key, persisted)

            contracts = promote_rfc_to_task_contracts(
                rfc_id=artifact["rfc_id"],
                state_root=state_root,
                project_id="proj-1",
                config_root=discussion_profile(tmp_path, "proj-1", "repo-1"),
                repo_id="repo-1",
                approve_draft=True,
            )
            self.assertEqual(len(contracts), 1)
            contract = validate_task_contract(contracts[0])
            self.assertEqual(contract["schema_version"], "task_contract.v1")
            self.assertEqual(contract["project_id"], "proj-1")
            self.assertEqual(contract["repo_id"], "repo-1")

            updated = json.loads(rfc_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["promoted_contract_ids"], [contract["run_id"]])


class TestChallengerSandbox(unittest.TestCase):
    def test_isolated_docker_command_is_hardened_without_host_secrets(self) -> None:
        snapshot = Path("/var/tmp/snapshot-dir")
        script = Path("/var/tmp/script-dir/check.py")
        cmd = build_isolated_docker_command(
            image="python:3.12-slim",
            snapshot_dir=snapshot,
            script_path=script,
        )
        self.assertEqual(cmd[0], "docker")
        self.assertIn("--rm", cmd)
        self.assertIn("--network=none", cmd)
        self.assertIn("--read-only", cmd)
        self.assertIn("--cap-drop=ALL", cmd)
        self.assertIn("--security-opt=no-new-privileges", cmd)
        self.assertIn("--pids-limit", cmd)
        self.assertIn("--memory", cmd)
        self.assertIn("--cpus", cmd)
        self.assertIn("--tmpfs", cmd)
        self.assertIn("/tmp:rw,size=64m,nosuid,nodev", cmd)

        ro_mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
        self.assertTrue(any(str(snapshot) in mount and mount.endswith(":ro") for mount in ro_mounts))
        self.assertTrue(any(str(script) in mount and mount.endswith(":ro") for mount in ro_mounts))

        joined = " ".join(cmd)
        for forbidden in ("--env", "--env-file", "API_KEY", "TOKEN", "PASSWORD", "SECRET"):
            self.assertNotIn(forbidden, joined)
        self.assertEqual(cmd[-1], "/sandbox/script.py")
        self.assertEqual(cmd[-2], "python")

    def test_validate_counterexample_veto_power_invariant(self) -> None:
        valid = validate_counterexample(
            base_run={"exit_code": 0},
            head_run={"exit_code": 1},
            script_cas_sha256="script-sha",
            stdout_cas_sha256="stdout-sha",
        )
        self.assertEqual(valid["verdict"], "VALIDATED_COUNTEREXAMPLE")
        self.assertTrue(valid["veto_power"])

        base_failed = validate_counterexample(
            base_run={"exit_code": 2},
            head_run={"exit_code": 1},
            script_cas_sha256="script-sha",
            stdout_cas_sha256="stdout-sha",
        )
        self.assertEqual(base_failed["verdict"], "INVALID_COUNTEREXAMPLE")
        self.assertFalse(base_failed["veto_power"])
        self.assertTrue(base_failed["reason"])

        head_passed = validate_counterexample(
            base_run={"exit_code": 0},
            head_run={"exit_code": 0},
            script_cas_sha256="script-sha",
            stdout_cas_sha256="stdout-sha",
        )
        self.assertEqual(head_passed["verdict"], "INVALID_COUNTEREXAMPLE")
        self.assertFalse(head_passed["veto_power"])

        base_timeout = validate_counterexample(
            base_run={"exit_code": 0, "timed_out": True},
            head_run={"exit_code": 1},
            script_cas_sha256="script-sha",
            stdout_cas_sha256="stdout-sha",
        )
        self.assertFalse(base_timeout["veto_power"])

        head_timeout = validate_counterexample(
            base_run={"exit_code": 0},
            head_run={"exit_code": 1, "timed_out": True},
            script_cas_sha256="script-sha",
            stdout_cas_sha256="stdout-sha",
        )
        self.assertEqual(head_timeout["verdict"], "INVALID_COUNTEREXAMPLE")
        self.assertFalse(head_timeout["veto_power"])


class TestCliDiscussPromote(unittest.TestCase):
    def test_discuss_write_rfc_and_promote_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main(
                    [
                        "--state-root",
                        tmp,
                        "discuss",
                        "--topic",
                        "Add a review stage",
                        "--write-rfc",
                    ]
                )
            self.assertEqual(code, 0)
            artifact = json.loads(buf.getvalue())
            rfc_id = artifact["rfc_id"]
            self.assertTrue((Path(tmp) / "rfcs" / f"{rfc_id}.json").exists())

            promote_buf = io.StringIO()
            with redirect_stdout(promote_buf):
                code = main(
                    [
                        "--state-root",
                        tmp,
                        "--config-root", str(discussion_profile(Path(tmp), "proj-cli", "repo-cli")),
                        "promote",
                        rfc_id,
                        "--approve-draft",
                        "--project",
                        "proj-cli",
                        "--repo",
                        "repo-cli",
                    ]
                )
            self.assertEqual(code, 0)
            contracts = json.loads(promote_buf.getvalue())
            self.assertIsInstance(contracts, list)
            self.assertEqual(len(contracts), 1)
            contract = validate_task_contract(contracts[0])
            self.assertEqual(contract["schema_version"], "task_contract.v1")
            self.assertEqual(contract["project_id"], "proj-cli")
            self.assertEqual(contract["repo_id"], "repo-cli")


if __name__ == "__main__":
    unittest.main()
