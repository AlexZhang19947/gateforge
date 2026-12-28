"""Unit tests for dual-engine CLI adapters, optional Orca host adapter, and process-group runner.

All tests are hermetic: no external CLI or network API is invoked.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from gateforge.adapters.codex_cli import CodexCliAdapter
from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.adapters.orca_host import HostUnavailableError, OrcaHostAdapter
from gateforge.adapters.process_utils import ProcessResult, run_in_process_group
from gateforge.routing.policy import RoutingPolicyError, verify_actual_model


class RecordingRunner:
    def __init__(self, responses: list[ProcessResult | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        timeout_seconds: float = 600.0,
        env: dict[str, str] | None = None,
    ) -> ProcessResult:
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "timeout_seconds": timeout_seconds,
                "env": env,
            }
        )
        if not self._responses:
            raise AssertionError("RecordingRunner received an unexpected invocation")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if response.cleanup_receipt is None:
            return replace(response, cleanup_receipt={"reaped": True, "process_group_terminated": True})
        return response


class TestCodexCliAdapter(unittest.TestCase):
    def test_command_assembly_and_jsonl_metadata_parsing(self) -> None:
        event_lines = [
            {"type": "thread.started", "thread_id": "thr_123"},
            {"type": "turn.started"},
            {"type": "turn.completed", "model": "gpt-5-codex", "usage": {"input_tokens": 12, "output_tokens": 8}},
        ]
        stdout = "\n".join(json.dumps(event) for event in event_lines)
        runner = RecordingRunner([ProcessResult(0, stdout, "", False)])
        adapter = CodexCliAdapter(runner=runner)

        result = adapter.invoke(
            prompt="implement the feature",
            cwd="/tmp/project",
            model="gpt-5-codex",
            effort="high",
            read_only=True,
            timeout_seconds=30.0,
        )

        self.assertEqual(adapter.engine_name, "codex_cli")
        self.assertEqual(len(runner.calls), 1)
        cmd = runner.calls[0]["cmd"]
        self.assertEqual(cmd[0], "codex")
        self.assertIn("--ephemeral", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-5-codex")
        self.assertEqual(cmd[cmd.index("-c") + 1], "model_reasoning_effort=high")
        self.assertIn("-s", cmd)
        self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
        self.assertEqual(cmd[-1], "implement the feature")
        self.assertEqual(runner.calls[0]["cwd"], "/tmp/project")
        self.assertEqual(runner.calls[0]["timeout_seconds"], 30.0)

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.declared_model, "gpt-5-codex")
        self.assertEqual(result.actual_model, "gpt-5-codex")
        self.assertEqual(result.session_id, "thr_123")
        self.assertEqual(result.usage, {"input_tokens": 12, "output_tokens": 8})

    def test_writer_uses_explicit_workspace_and_missing_metadata_is_none(self) -> None:
        runner = RecordingRunner([ProcessResult(0, "plain text response without metadata", "", False)])
        adapter = CodexCliAdapter(runner=runner)

        result = adapter.invoke(prompt="hello", cwd="/tmp/project", model="gpt-5-codex", effort="medium")

        cmd = runner.calls[0]["cmd"]
        self.assertEqual(cmd[cmd.index("-s") + 1], "workspace-write")
        self.assertNotIn("read-only", cmd)
        self.assertIsNone(result.actual_model)
        self.assertIsNone(result.session_id)
        self.assertIsNone(result.usage)
        self.assertEqual(result.stdout, "")

    def test_plain_text_not_accepted_as_runtime_proof(self) -> None:
        stdout = "model: gpt-5-codex\nsession_id: thr_plain\nusage: {\"input_tokens\": 3}\n"
        runner = RecordingRunner([ProcessResult(0, stdout, "", False)])
        adapter = CodexCliAdapter(runner=runner)

        result = adapter.invoke(prompt="hello", cwd="/tmp/project", model="gpt-5-codex", effort="medium")

        self.assertIsNone(result.actual_model)
        self.assertIsNone(result.session_id)
        self.assertIsNone(result.usage)

    def test_findings_cannot_supply_codex_identity(self):
        for output in ('{"model":"gpt-test","findings":[]}', '{"type":"turn.completed","model":"gpt-test"}'):
            runner = RecordingRunner([ProcessResult(0, output, "")])
            result = CodexCliAdapter(runner=runner).invoke(prompt="review", cwd=".", model="gpt-test", effort="high")
            self.assertIsNone(result.actual_model)
            self.assertEqual(result.evidence_source, "unknown")


    def test_codex_thread_order_truncation_and_sources(self):
        from dataclasses import replace
        from gateforge.routing.identity import verify_invocation

        slot = {"provider": "openai", "model": "gpt-test", "effort": "high"}
        first = json.dumps({"type": "thread.started", "thread_id": "A"})
        start = json.dumps({"type": "turn.started"})
        item = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"findings":[]}'}})
        end = json.dumps({"type": "turn.completed", "model": "gpt-test", "thread_id": "A"})

        def run(lines):
            adapter = CodexCliAdapter(runner=RecordingRunner([ProcessResult(0, "\n".join(lines), "")]))
            return adapter.invoke(prompt="check", cwd=".", model="gpt-test", effort="high")

        def valid(result):
            return verify_invocation(slot, result, role="slot:auditor", track="heavy")["verified"]

        good = run([first, start, item, end])
        self.assertTrue(valid(good))
        self.assertEqual(good.stdout, '{"findings":[]}')
        for source in ("orca_read", "native_assistant_message", "synthetic_test"):
            self.assertFalse(valid(replace(good, evidence_source=source)))
        for lines in ([item, first, start, end], [first, start, item, end, '{"type":"turn.failed"'],
                      [first, start, item, end.replace('"A"', '"B"')], [first, start, start, item, end],
                      [first, start, item, '{"type":"turn.completed"}'], [first, start, "bad", item, end]):
            result = run(lines)
            self.assertFalse(valid(result))
            self.assertIsNone(result.actual_model)


class TestOpenCodeCliAdapter(unittest.TestCase):
    def test_read_only_unsupported_before_launch(self) -> None:
        runner = RecordingRunner([])
        adapter = OpenCodeCliAdapter(runner=runner)
        with self.assertRaisesRegex(RuntimeError, "UNSUPPORTED"):
            adapter.invoke(prompt="check", cwd=".", model="vendor/model-a", effort="high", read_only=True)
        self.assertFalse(runner.calls)

    def test_custom_binary_path_and_missing_model_yield_none(self) -> None:
        stdout = json.dumps({"type": "text", "part": {"type": "text", "text": "only text"}})
        runner = RecordingRunner([ProcessResult(0, stdout, "", False)])
        adapter = OpenCodeCliAdapter(runner=runner, binary="/opt/tools/opencode")

        from offline_adapters import replay_recording
        result = replay_recording(adapter, runner, prompt="hi", cwd="/tmp/project", model="vendor/model-b", effort="low")

        self.assertEqual(
            runner.calls[0]["cmd"],
            [
                "/opt/tools/opencode",
                "run",
                "--standalone",
                "--format",
                "json",
                "--model",
                "vendor/model-b#low",
                "--",
                "hi",
            ],
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.evidence_source, "unknown")
        self.assertIsNone(result.actual_model)
        self.assertIsNone(result.session_id)


class TestOrcaHostAdapter(unittest.TestCase):
    def test_unavailable_when_orca_missing_from_path(self) -> None:
        runner = RecordingRunner([])
        adapter = OrcaHostAdapter(runner=runner, which_fn=lambda _name: None)

        self.assertEqual(adapter.host_name, "orca")
        self.assertFalse(adapter.is_available())
        with self.assertRaises(HostUnavailableError):
            adapter.launch_agent(
                agent_id="agent-1",
                model="gpt-5-codex",
                prompt="do work",
                workspace="/tmp/project",
            )
        self.assertEqual(runner.calls, [])

    def test_available_launch_send_wait_read_flow(self) -> None:
        responses = [
            ProcessResult(0, json.dumps({"session_id": "sess_42"}), "", False),
            ProcessResult(0, json.dumps({"request_id": "req_99"}), "", False),
            ProcessResult(0, json.dumps({"status": "done", "request_id": "req_99"}), "", False),
            ProcessResult(
                0,
                json.dumps({"result": {"session_id": "sess_42", "request_id": "req_99",
                                       "model": "gpt-5-codex", "text": "result text"}}),
                "",
                False,
            ),
        ]
        runner = RecordingRunner(responses)
        adapter = OrcaHostAdapter(
            runner=runner,
            which_fn=lambda name: "/usr/local/bin/orca" if name == "orca" else None,
        )

        self.assertTrue(adapter.is_available())
        result = adapter.launch_agent(
            agent_id="agent-1",
            model="gpt-5-codex",
            prompt="do work",
            workspace="/tmp/project",
            effort="high",
            timeout_seconds=45.0,
        )

        self.assertEqual(len(runner.calls), 4)
        launch_cmd = runner.calls[0]["cmd"]
        self.assertEqual(launch_cmd[:3], ["orca", "agent", "launch"])
        self.assertIn("--worktree", launch_cmd)
        self.assertEqual(launch_cmd[launch_cmd.index("--worktree") + 1], "path:/tmp/project")
        self.assertIn("--effort", launch_cmd)
        self.assertEqual(launch_cmd[launch_cmd.index("--effort") + 1], "high")
        self.assertIn("--json", launch_cmd)
        self.assertEqual(runner.calls[1]["cmd"], ["orca", "agent", "send", "sess_42", "do work", "--json"])
        self.assertEqual(runner.calls[2]["cmd"], ["orca", "agent", "wait", "req_99", "--timeout", "45", "--json"])
        self.assertEqual(runner.calls[3]["cmd"], ["orca", "agent", "read", "sess_42", "--json"])

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.session_id, "sess_42")
        self.assertEqual(result.declared_model, "gpt-5-codex")
        self.assertEqual(result.actual_model, "gpt-5-codex")
        self.assertEqual("result text", result.stdout)


class TestProcessGroupRunner(unittest.TestCase):
    def test_successful_command_returns_output(self) -> None:
        result = run_in_process_group(
            [sys.executable, "-c", "print('ok')"],
            timeout_seconds=5.0,
        )
        self.assertFalse(result.timed_out)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_timeout_kills_process_group_without_residue(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pid_file = Path(tmpdir) / "child.pid"
            script = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w').write(str(os.getpid())); "
                "time.sleep(10)"
            )
            started = time.monotonic()
            result = run_in_process_group(
                [sys.executable, "-c", script, str(pid_file)],
                timeout_seconds=0.2,
            )
            elapsed = time.monotonic() - started

            self.assertTrue(result.timed_out)
            self.assertNotEqual(result.exit_code, 0)
            self.assertLess(elapsed, 5.0)
            self.assertTrue(pid_file.exists())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)


class TestAdapterVerificationLinkage(unittest.TestCase):
    def test_heavy_track_missing_actual_model_fails_closed(self) -> None:
        runner = RecordingRunner([ProcessResult(0, "text only, no model metadata", "", False)])
        adapter = CodexCliAdapter(runner=runner)

        result = adapter.invoke(prompt="check", cwd="/tmp/project", model="gpt-5-codex", effort="high")

        self.assertIsNone(result.actual_model)
        with self.assertRaises(RoutingPolicyError):
            verify_actual_model(
                declared_model=result.declared_model,
                actual_model=result.actual_model,
                track="heavy",
            )

    def test_verification_passes_when_adapter_reports_actual_model(self) -> None:
        stdout = json.dumps({"type": "thread.started", "thread_id": "thread"}) + '\n{"type":"turn.started"}\n' + json.dumps(
            {
                "type": "turn.completed",
                "model": "gpt-5-codex",
                "usage": {"input_tokens": 1},
            }
        )
        runner = RecordingRunner([ProcessResult(0, stdout, "", False)])
        adapter = CodexCliAdapter(runner=runner)

        result = adapter.invoke(prompt="check", cwd="/tmp/project", model="gpt-5-codex", effort="high")
        verification = verify_actual_model(
            declared_model=result.declared_model,
            actual_model=result.actual_model,
            track="heavy",
        )

        self.assertTrue(verification.verified)
        self.assertEqual(verification.actual_model, "gpt-5-codex")


if __name__ == "__main__":
    unittest.main()
