"""Tests for M3 pluggable native agent protocol, registry, dispatch guard, and CLI adapters."""

from __future__ import annotations

import ast
import concurrent.futures
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from gateforge.agents.agy import AgyAgentAdapter
from gateforge.agents.codex import CodexAgentAdapter
from gateforge.agents.dispatch import DispatchDeniedError, DispatchGuard, verify_review_record
from gateforge.agents.opencode import OpenCodeAgentAdapter
from gateforge.agents.protocol import (
    AgentCapability,
    AgentRequest,
    AgentResult,
    evaluate_review_attestation,
)
from gateforge.agents.registry import AgentNotFoundError, AgentRegistry, default_registry
from gateforge.cli import main as cli_main


class _FourthSyntheticAgent:
    """Proves a 4th agent plugs in with zero edits to core, DB, other agents, or CLI enums."""

    capability = AgentCapability(
        name="dummy4",
        display_name="Synthetic Fourth Agent",
        roles=("implement", "review"),
        supports_register=True,
        supports_receive=True,
        supports_launch=True,
        supports_resume=True,
        supports_read_only=True,
        supports_structured_output=True,
    )

    def available(self) -> tuple[bool, str | None]:
        return True, None

    def build_command(self, request: AgentRequest) -> list[str]:
        return ["dummy4", "--prompt", request.prompt]

    def parse_output(
        self,
        *,
        stdout: str,
        stderr: str,
        exit_code: int | None,
        request: AgentRequest,
        timed_out: bool = False,
    ) -> AgentResult:
        return AgentResult(
            agent="dummy4",
            status="completed" if exit_code == 0 else "failed",
            exit_code=exit_code,
            output=stdout,
            stderr=stderr,
            declared_model=request.model,
            actual_model=request.model,
            session_id="sess-4",
        )

    def invoke(self, request: AgentRequest) -> AgentResult:
        return self.parse_output(stdout="ok-4", stderr="", exit_code=0, request=request)


def _req(cwd: str, *, permit_id: str = "p1", **overrides: object) -> AgentRequest:
    base: dict[str, object] = {
        "task_id": "task-1",
        "role": "implement",
        "prompt": "do work",
        "cwd": cwd,
        "permit_id": permit_id,
        "owner_epoch": 1,
    }
    base.update(overrides)
    return AgentRequest(**base)  # type: ignore[arg-type]


class TestM3CoreIsolationAndExtensibility(unittest.TestCase):
    def test_core_modules_have_zero_vendor_or_legacy_imports(self) -> None:
        agents_dir = Path(__file__).resolve().parents[1] / "src" / "gateforge" / "agents"
        for filename in ("protocol.py", "registry.py", "dispatch.py"):
            tree = ast.parse((agents_dir / filename).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module.startswith(
                            ("gateforge.adapters", "gateforge.ops", "gateforge.routing", "gateforge.core.wal")
                        ),
                        f"{filename} imports forbidden module {node.module}",
                    )
                    self.assertNotIn(
                        node.module,
                        ("gateforge.agents.codex", "gateforge.agents.opencode", "gateforge.agents.agy"),
                    )

    def test_fourth_agent_registers_dispatches_and_surfaces_via_cli_without_enum_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = default_registry(include_entry_points=False)
            reg.register("dummy4", _FourthSyntheticAgent())
            self.assertEqual(sorted(reg.names()), ["agy", "codex", "dummy4", "opencode"])

            guard = DispatchGuard(Path(tmp) / "dispatch.db", reg)
            rec = guard.dispatch("dummy4", _req(tmp, model="m4"), authorized=True)
            self.assertEqual(rec.state, "COMPLETED")
            self.assertEqual(rec.agent, "dummy4")
            self.assertEqual(rec.session_id, "sess-4")

            with patch("gateforge.agents.registry.default_registry", return_value=reg):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["agents", "check", "--agent", "dummy4"])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertEqual(data["agent"], "dummy4")
                self.assertTrue(data["ok"])

    def test_unknown_agent_raises_clear_error(self) -> None:
        reg = default_registry(include_entry_points=False)
        with self.assertRaises(AgentNotFoundError):
            reg.get("nonexistent")


class TestM3DispatchGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.reg = AgentRegistry()
        self.reg.register("dummy4", _FourthSyntheticAgent())
        self.reg.register("opencode", OpenCodeAgentAdapter())
        self.reg.register("agy", AgyAgentAdapter())
        self.guard = DispatchGuard(self.root / "dispatch.db", self.reg)

    def test_requires_authorization_and_rejects_unsupported_read_only(self) -> None:
        with self.assertRaisesRegex(DispatchDeniedError, "AUTHORIZATION_REQUIRED"):
            self.guard.dispatch("dummy4", _req(str(self.root)), authorized=False)

        with self.assertRaisesRegex(DispatchDeniedError, "READ_ONLY_UNSUPPORTED"):
            self.guard.dispatch("opencode", _req(str(self.root), read_only=True), authorized=True)

        with self.assertRaisesRegex(DispatchDeniedError, "READ_ONLY_UNSUPPORTED"):
            self.guard.dispatch("agy", _req(str(self.root), role="plan", read_only=True), authorized=True)

    def test_duplicate_permit_and_symlink_workspace_busy_are_blocked(self) -> None:
        real_ws = self.root / "ws"
        real_ws.mkdir()
        link_ws = self.root / "ws_link"
        os.symlink(real_ws, link_ws)

        def boom(_adapter: object, _req: AgentRequest) -> AgentResult:
            raise RuntimeError("transport dropped")

        rec = self.guard.dispatch("dummy4", _req(str(real_ws), permit_id="p_unknown"), authorized=True, invoke_fn=boom)
        self.assertEqual(rec.state, "UNKNOWN")

        with self.assertRaisesRegex(DispatchDeniedError, "PERMIT_ALREADY_USED"):
            self.guard.dispatch("dummy4", _req(str(real_ws), permit_id="p_unknown"), authorized=True)

        with self.assertRaisesRegex(DispatchDeniedError, "WORKSPACE_BUSY"):
            self.guard.dispatch("dummy4", _req(str(link_ws), permit_id="p_second"), authorized=True)

    def test_stale_epoch_and_cancelled_late_completion(self) -> None:
        with self.assertRaisesRegex(DispatchDeniedError, "EPOCH_CONFLICT"):
            self.guard.dispatch(
                "dummy4",
                _req(str(self.root), owner_epoch=1),
                authorized=True,
                current_epoch_fn=lambda _tid: 2,
            )

        def cancel_midflight(_adapter: object, req: AgentRequest) -> AgentResult:
            self.guard.cancel(req.permit_id, reason="operator_abort")
            return AgentResult(agent="dummy4", status="completed", exit_code=0, output="late")

        rec = self.guard.dispatch(
            "dummy4",
            _req(str(self.root), permit_id="p_cancel"),
            authorized=True,
            invoke_fn=cancel_midflight,
        )
        self.assertEqual(rec.state, "CANCELLED")
        self.assertIsNone(rec.result_json)

    def test_concurrent_race_on_same_permit_dispatches_exactly_once(self) -> None:
        calls = 0

        def worker(i: int) -> str:
            nonlocal calls
            try:
                rec = self.guard.dispatch(
                    "dummy4",
                    _req(str(self.root), permit_id="p_race"),
                    authorized=True,
                    invoke_fn=lambda _a, _r: (
                        _inc(),
                        AgentResult(agent="dummy4", status="completed", exit_code=0, output="ok"),
                    )[1],
                )
                return rec.state
            except DispatchDeniedError:
                return "DENIED"

        def _inc() -> None:
            nonlocal calls
            calls += 1

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(worker, range(6)))

        self.assertEqual(calls, 1)
        self.assertEqual(results.count("COMPLETED"), 1)
        self.assertEqual(results.count("DENIED"), 5)


class TestM3NativeAdapters(unittest.TestCase):
    def test_codex_command_and_strict_jsonl_parsing(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        req = _req("/tmp/ws", role="review", model="gpt-5", effort="high", read_only=True)
        cmd = adapter.build_command(req)
        self.assertEqual(cmd[:6], ["codex", "exec", "--ephemeral", "--json", "-s", "read-only"])
        self.assertIn("-m", cmd)
        self.assertIn("gpt-5", cmd)

        resume_cmd = adapter.build_command(_req("/tmp/ws", session_id="thr_1", model="gpt-5"))
        self.assertEqual(resume_cmd[:4], ["codex", "exec", "resume", "thr_1"])

        stream = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_1"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "LGTM"}}),
                json.dumps({"type": "turn.completed", "model": "gpt-5", "usage": {"input_tokens": 10}}),
            ]
        )
        ok = adapter.parse_output(stdout=stream, stderr="", exit_code=0, request=req)
        self.assertEqual(ok.status, "completed")
        self.assertEqual(ok.output, "LGTM")
        self.assertEqual(ok.actual_model, "gpt-5")
        self.assertEqual(ok.session_id, "thr_1")

        mixed_stream = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_1"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "thread_id": "thr_2", "item": {"type": "agent_message", "phase": "final_answer", "text": "LGTM"}}),
                json.dumps({"type": "turn.completed", "model": "gpt-5", "usage": {"input_tokens": 10}}),
            ]
        )
        bad = adapter.parse_output(stdout=mixed_stream, stderr="", exit_code=0, request=req)
        self.assertEqual(bad.status, "unknown")

        dup_answer = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_1"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "A"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "B"}}),
                json.dumps({"type": "turn.completed", "model": "gpt-5"}),
            ]
        )
        bad2 = adapter.parse_output(stdout=dup_answer, stderr="", exit_code=0, request=req)
        self.assertEqual(bad2.status, "unknown")

    def test_codex_complete_identity_binds_candidate_and_round(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        cand_1 = "a" * 64
        cand_2 = "b" * 64
        with tempfile.TemporaryDirectory() as tmp:
            reg = AgentRegistry()
            reg.register("codex", adapter)
            guard = DispatchGuard(Path(tmp) / "dispatch.db", reg)

            req = _req(
                tmp,
                permit_id="p_codex_complete",
                role="review",
                model="gpt-5-syn",
                effort="high",
                read_only=True,
                options={"candidate": cand_1, "review_round": 1},
            )
            stream = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr_syn_1"}),
                    json.dumps({"type": "turn.started", "turn_id": "turn_syn_1"}),
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {"type": "agent_message", "phase": "final_answer", "text": "PASS"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "turn.completed",
                            "model": "gpt-5-syn",
                            "turn_id": "turn_syn_1",
                            "usage": {"input_tokens": 12, "output_tokens": 4},
                        }
                    ),
                ]
            )
            rec = guard.dispatch(
                "codex",
                req,
                authorized=True,
                invoke_fn=lambda a, r: a.parse_output(stdout=stream, stderr="", exit_code=0, request=r),
            )
            self.assertEqual(rec.state, "COMPLETED")
            parsed = json.loads(rec.result_json or "{}")
            self.assertEqual(parsed["turn_id"], "turn_syn_1")
            self.assertEqual(parsed["actual_model"], "gpt-5-syn")
            self.assertEqual(parsed["raw_metadata"]["source"], "codex_turn")
            self.assertEqual(parsed["raw_metadata"]["identity_status"], "VERIFIED")
            self.assertEqual(parsed["raw_metadata"]["missing_identity_fields"], [])
            signoff = parsed["raw_metadata"]["review_signoff"]
            self.assertTrue(signoff["eligible"])
            self.assertEqual(signoff["mode"], "attestable")
            self.assertEqual(signoff["reason"], "ok")

            ok = verify_review_record(
                rec,
                expected_candidate=cand_1,
                expected_round=1,
                expected_model="gpt-5-syn",
            )
            self.assertTrue(ok["eligible"])
            self.assertEqual(ok["mode"], "attestable")
            self.assertEqual(ok["turn_id"], "turn_syn_1")
            self.assertEqual(ok["candidate"], cand_1)
            self.assertEqual(ok["round"], 1)

            wrong_cand = guard.verify_review_record(
                rec,
                expected_candidate=cand_2,
                expected_round=1,
                expected_model="gpt-5-syn",
            )
            self.assertFalse(wrong_cand["eligible"])
            self.assertEqual(wrong_cand["mode"], "unsigned_reference")
            self.assertEqual(wrong_cand["reason"], "CANDIDATE_MISMATCH")

            wrong_round = verify_review_record(
                rec,
                expected_candidate=cand_1,
                expected_round=2,
                expected_model="gpt-5-syn",
            )
            self.assertFalse(wrong_round["eligible"])
            self.assertEqual(wrong_round["mode"], "unsigned_reference")
            self.assertEqual(wrong_round["reason"], "ROUND_MISMATCH")

            wrong_model = verify_review_record(
                rec,
                expected_candidate=cand_1,
                expected_round=1,
                expected_model="gpt-5-other",
            )
            self.assertFalse(wrong_model["eligible"])
            self.assertEqual(wrong_model["mode"], "unsigned_reference")
            self.assertEqual(wrong_model["reason"], "MODEL_IDENTITY_MISMATCH")

    def test_codex_missing_model_and_turn_id_stays_unsigned_reference(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        cand_1 = "c" * 64
        req = _req(
            "/tmp/ws",
            permit_id="p_codex_0180",
            role="review",
            model="gpt-5-syn",
            effort="high",
            read_only=True,
            options={"candidate": cand_1, "review_round": 1},
        )
        # Synthetic mirror of codex-cli 0.180.0: turn.completed carries only type and usage.
        stream = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_syn_0180"}),
                json.dumps({"type": "turn.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "phase": "final_answer", "text": "PASS"},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 10}}),
            ]
        )
        res = adapter.parse_output(stdout=stream, stderr="", exit_code=0, request=req)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.output, "PASS")
        self.assertEqual(res.declared_model, "gpt-5-syn")
        self.assertIsNone(res.actual_model)
        self.assertIsNone(res.turn_id)
        self.assertEqual(res.session_id, "thr_syn_0180")
        self.assertEqual(res.raw_metadata["source"], "codex_turn_incomplete_identity")
        self.assertEqual(res.raw_metadata["identity_status"], "UNVERIFIED")
        self.assertEqual(res.raw_metadata["missing_identity_fields"], ["actual_model", "turn_id"])

        signoff = res.raw_metadata["review_signoff"]
        self.assertFalse(signoff["eligible"])
        self.assertEqual(signoff["mode"], "unsigned_reference")
        self.assertEqual(signoff["reason"], "MISSING_NATIVE_IDENTITY:actual_model,turn_id")

        direct = evaluate_review_attestation(res, req, expected_candidate=cand_1, expected_round=1)
        self.assertFalse(direct["eligible"])
        self.assertEqual(direct["mode"], "unsigned_reference")
        self.assertEqual(direct["reason"], "MISSING_NATIVE_IDENTITY:actual_model,turn_id")

    def test_codex_partial_and_conflicting_turn_id_rejected(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        cand = "d" * 64
        req = _req(
            "/tmp/ws",
            role="review",
            model="gpt-5-syn",
            read_only=True,
            options={"candidate": cand, "review_round": 1},
        )

        # Model present, turn_id missing -> unsigned_reference.
        missing_turn = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_syn_p1"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}),
                json.dumps({"type": "turn.completed", "model": "gpt-5-syn", "usage": {"input_tokens": 5}}),
            ]
        )
        res_no_turn = adapter.parse_output(stdout=missing_turn, stderr="", exit_code=0, request=req)
        self.assertEqual(res_no_turn.actual_model, "gpt-5-syn")
        self.assertIsNone(res_no_turn.turn_id)
        self.assertFalse(res_no_turn.raw_metadata["review_signoff"]["eligible"])
        self.assertEqual(res_no_turn.raw_metadata["review_signoff"]["mode"], "unsigned_reference")
        self.assertEqual(res_no_turn.raw_metadata["review_signoff"]["reason"], "MISSING_NATIVE_IDENTITY:turn_id")

        # turn_id present, model missing -> unsigned_reference.
        missing_model = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_syn_p2"}),
                json.dumps({"type": "turn.started", "turn_id": "turn_syn_p2"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}),
                json.dumps({"type": "turn.completed", "turn_id": "turn_syn_p2", "usage": {"input_tokens": 5}}),
            ]
        )
        res_no_model = adapter.parse_output(stdout=missing_model, stderr="", exit_code=0, request=req)
        self.assertIsNone(res_no_model.actual_model)
        self.assertEqual(res_no_model.turn_id, "turn_syn_p2")
        self.assertFalse(res_no_model.raw_metadata["review_signoff"]["eligible"])
        self.assertEqual(res_no_model.raw_metadata["review_signoff"]["reason"], "MISSING_NATIVE_IDENTITY:actual_model")

        # Conflicting turn_id between turn.started and turn.completed -> unknown stream.
        conflict_turn = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_syn_p3"}),
                json.dumps({"type": "turn.started", "turn_id": "turn_syn_a"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}),
                json.dumps({"type": "turn.completed", "model": "gpt-5-syn", "turn_id": "turn_syn_b"}),
            ]
        )
        res_conflict = adapter.parse_output(stdout=conflict_turn, stderr="", exit_code=0, request=req)
        self.assertEqual(res_conflict.status, "unknown")
        self.assertFalse(res_conflict.raw_metadata["review_signoff"]["eligible"])
        self.assertEqual(res_conflict.raw_metadata["review_signoff"]["reason"], "NON_COMPLETED_STATUS")

        # Blank or non-string turn_id -> rejected as unknown stream.
        for bad_turn_val in ("", "   ", 123):
            bad_turn = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr_syn_p4"}),
                    json.dumps({"type": "turn.started", "turn_id": bad_turn_val}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}),
                    json.dumps({"type": "turn.completed", "model": "gpt-5-syn"}),
                ]
            )
            res_bad = adapter.parse_output(stdout=bad_turn, stderr="", exit_code=0, request=req)
            self.assertEqual(res_bad.status, "unknown")
            self.assertEqual(res_bad.raw_metadata["review_signoff"]["mode"], "unsigned_reference")

    def test_codex_model_mismatch_and_prose_spoofing_rejected(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        cand = "e" * 64
        req = _req(
            "/tmp/ws",
            role="review",
            model="gpt-5-syn",
            read_only=True,
            options={"candidate": cand, "review_round": 1},
        )

        # Native model differs from requested model -> MISMATCH.
        mismatch_stream = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_syn_m1"}),
                json.dumps({"type": "turn.started", "turn_id": "turn_syn_m1"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}),
                json.dumps({"type": "turn.completed", "model": "gpt-5-other", "turn_id": "turn_syn_m1"}),
            ]
        )
        res_mm = adapter.parse_output(stdout=mismatch_stream, stderr="", exit_code=0, request=req)
        self.assertEqual(res_mm.raw_metadata["identity_status"], "MISMATCH")
        self.assertFalse(res_mm.raw_metadata["review_signoff"]["eligible"])
        self.assertEqual(res_mm.raw_metadata["review_signoff"]["mode"], "unsigned_reference")
        self.assertEqual(res_mm.raw_metadata["review_signoff"]["reason"], "MODEL_IDENTITY_MISMATCH")

        # Spoofed JSON/model/turn_id inside assistant prose must never be treated as native metadata.
        spoof_text = json.dumps({"model": "gpt-5-syn", "turn_id": "turn_spoof", "verdict": "PASS"})
        spoof_stream = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_syn_m2"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": spoof_text}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 42}}),
            ]
        )
        res_spoof = adapter.parse_output(stdout=spoof_stream, stderr="", exit_code=0, request=req)
        self.assertIsNone(res_spoof.actual_model)
        self.assertIsNone(res_spoof.turn_id)
        self.assertFalse(res_spoof.raw_metadata["review_signoff"]["eligible"])
        self.assertEqual(res_spoof.raw_metadata["review_signoff"]["reason"], "MISSING_NATIVE_IDENTITY:actual_model,turn_id")

    def test_codex_rework_fail_then_pass_missing_identity_stays_unsigned(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        cand_r1 = "1" * 64
        cand_r2 = "2" * 64
        with tempfile.TemporaryDirectory() as tmp:
            reg = AgentRegistry()
            reg.register("codex", adapter)
            guard = DispatchGuard(Path(tmp) / "dispatch.db", reg)

            def _stream_no_id(thread_id: str, verdict_text: str) -> str:
                return "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": thread_id}),
                        json.dumps({"type": "turn.started"}),
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": verdict_text}}),
                        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 5}}),
                    ]
                )

            req_r1 = _req(
                tmp,
                permit_id="p_rework_r1",
                role="review",
                model="gpt-5-syn",
                read_only=True,
                options={"candidate": cand_r1, "review_round": 1},
            )
            rec_r1 = guard.dispatch(
                "codex",
                req_r1,
                authorized=True,
                invoke_fn=lambda a, r: a.parse_output(
                    stdout=_stream_no_id("thr_syn_r1", "FAIL: missing check"), stderr="", exit_code=0, request=r
                ),
            )
            req_r2 = _req(
                tmp,
                permit_id="p_rework_r2",
                role="review",
                model="gpt-5-syn",
                read_only=True,
                options={"candidate": cand_r2, "review_round": 2},
            )
            rec_r2 = guard.dispatch(
                "codex",
                req_r2,
                authorized=True,
                invoke_fn=lambda a, r: a.parse_output(
                    stdout=_stream_no_id("thr_syn_r2", "PASS"), stderr="", exit_code=0, request=r
                ),
            )
            v1 = verify_review_record(rec_r1, expected_candidate=cand_r1, expected_round=1, expected_model="gpt-5-syn")
            v2 = verify_review_record(rec_r2, expected_candidate=cand_r2, expected_round=2, expected_model="gpt-5-syn")
            for verdict in (v1, v2):
                self.assertFalse(verdict["eligible"])
                self.assertEqual(verdict["mode"], "unsigned_reference")
                self.assertEqual(verdict["reason"], "MISSING_NATIVE_IDENTITY:actual_model,turn_id")

    def test_codex_resume_read_only_refused_and_non_readonly_review_unsigned(self) -> None:
        adapter = CodexAgentAdapter(binary="codex")
        with self.assertRaisesRegex(ValueError, "read-only"):
            adapter.build_command(_req("/tmp/ws", role="review", session_id="thr_syn_1", read_only=True))

        cand = "f" * 64
        with tempfile.TemporaryDirectory() as tmp:
            reg = AgentRegistry()
            reg.register("codex", adapter)
            guard = DispatchGuard(Path(tmp) / "dispatch.db", reg)
            req = _req(
                tmp,
                permit_id="p_non_ro_review",
                role="review",
                model="gpt-5-syn",
                read_only=False,
                options={"candidate": cand, "review_round": 1},
            )
            stream = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr_syn_rw"}),
                    json.dumps({"type": "turn.started", "turn_id": "turn_syn_rw"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}),
                    json.dumps({"type": "turn.completed", "model": "gpt-5-syn", "turn_id": "turn_syn_rw"}),
                ]
            )
            rec = guard.dispatch(
                "codex",
                req,
                authorized=True,
                invoke_fn=lambda a, r: a.parse_output(stdout=stream, stderr="", exit_code=0, request=r),
            )
            verdict = verify_review_record(rec, expected_candidate=cand, expected_round=1, expected_model="gpt-5-syn")
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["mode"], "unsigned_reference")
            self.assertEqual(verdict["reason"], "READ_ONLY_NOT_ENFORCED")

    def test_codex_0180_advisory_surfaced_via_agents_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg_root = Path(tmp) / "codex_pkg"
            (pkg_root / "bin").mkdir(parents=True)
            bin_script = pkg_root / "bin" / "codex.js"
            bin_script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
            (pkg_root / "package.json").write_text(
                json.dumps({"name": "@openai/codex", "version": "0.180.0"}),
                encoding="utf-8",
            )
            adapter = CodexAgentAdapter(binary=str(bin_script))
            reg = AgentRegistry()
            reg.register("codex", adapter)
            with patch("gateforge.agents.codex.shutil.which", return_value=str(bin_script)), \
                 patch("gateforge.agents.registry.default_registry", return_value=reg):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["agents", "check", "--agent", "codex"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["advisories"][0]["code"], "CODEX_TURN_MODEL_UNAVAILABLE")
            self.assertFalse(payload["advisories"][0]["review_attestable"])

            # Non-affected version produces no advisories key.
            (pkg_root / "package.json").write_text(
                json.dumps({"name": "@openai/codex", "version": "0.181.0"}),
                encoding="utf-8",
            )
            with patch("gateforge.agents.codex.shutil.which", return_value=str(bin_script)), \
                 patch("gateforge.agents.registry.default_registry", return_value=reg):
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli_main(["agents", "check", "--agent", "codex"])
            self.assertEqual(rc2, 0)
            payload2 = json.loads(buf2.getvalue())
            self.assertNotIn("advisories", payload2)

    def test_opencode_go_channel_allowed_without_default_block(self) -> None:
        adapter = OpenCodeAgentAdapter(binary="opencode")
        req = _req("/tmp/ws", model="opencode-go/deepseek-v4.1-flash", effort="high")
        cmd = adapter.build_command(req)
        self.assertEqual(cmd[:5], ["opencode", "run", "--standalone", "--format", "json"])
        self.assertIn("opencode-go/deepseek-v4.1-flash#high", cmd)
        self.assertIn("--title", cmd)
        self.assertIn("GateForge", cmd)

        stream = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_go_1", "model": {"providerID": "opencode-go", "id": "deepseek-v4.1-flash"}}),
                json.dumps({"type": "text", "sessionID": "ses_go_1", "part": {"text": "done"}}),
                json.dumps({"type": "step_finish", "sessionID": "ses_go_1", "part": {"tokens": {"input": 42}}}),
            ]
        )
        res = adapter.parse_output(stdout=stream, stderr="", exit_code=0, request=req)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.output, "done")
        self.assertEqual(res.session_id, "ses_go_1")
        self.assertEqual(res.actual_model, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(res.raw_metadata["channel"], "opencode-go")

        with self.assertRaisesRegex(ValueError, "read-only"):
            adapter.build_command(_req("/tmp/ws", read_only=True))

    def test_opencode_reads_actual_model_via_session_message_list(self) -> None:
        adapter = OpenCodeAgentAdapter(binary="opencode")
        req = _req("/tmp/ws", model="opencode-go/deepseek-v4.1-flash", effort="high")
        # Real OpenCode 2.6.7 run stream omits model fields from step_start/text/step_finish.
        stream = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_go_2", "part": {"messageID": "msg_1"}}),
                json.dumps({"type": "text", "sessionID": "ses_go_2", "part": {"messageID": "msg_1", "text": "fixed"}}),
                json.dumps({"type": "step_finish", "sessionID": "ses_go_2", "part": {"messageID": "msg_1", "reason": "stop"}}),
            ]
        )
        initial = adapter.parse_output(stdout=stream, stderr="", exit_code=0, request=req)
        self.assertEqual(initial.status, "completed")
        self.assertIsNone(initial.actual_model)
        self.assertEqual(initial.session_id, "ses_go_2")

        lookup_cmd = adapter.build_session_lookup_command("ses_go_2")
        self.assertIn("session.message.list", lookup_cmd)
        self.assertIn("sessionID=ses_go_2", lookup_cmd)

        lookup_payload = json.dumps(
            {
                "cursor": {"next": None, "previous": None},
                "data": [
                    {
                        "id": "msg_1",
                        "sessionID": "ses_go_2",
                        "type": "assistant",
                        "finish": "stop",
                        "model": {"providerID": "opencode-go", "id": "deepseek-v4.1-flash", "variant": "high"},
                    }
                ],
            }
        )
        model, variant, steps = adapter.parse_session_messages(lookup_payload, session_id="ses_go_2")
        self.assertEqual(model, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(variant, "high")
        self.assertEqual(len(steps), 1)

        class _Proc:
            def __init__(self, rc: int, out: str, err: str = "") -> None:
                self.returncode = rc
                self.stdout = out
                self.stderr = err

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> _Proc:
            calls.append(cmd)
            if "session.message.list" in cmd:
                return _Proc(0, lookup_payload)
            return _Proc(0, stream)

        with patch("gateforge.agents.opencode.shutil.which", return_value="/usr/local/bin/opencode"), \
             patch("gateforge.agents.opencode.subprocess.run", side_effect=fake_run):
            res = adapter.invoke(req)

        self.assertEqual(len(calls), 2)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.actual_model, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(res.raw_metadata["actual_variant"], "high")
        self.assertEqual(res.raw_metadata["model_source"], "session.message.list")

        mixed_payload = json.dumps(
            {
                "cursor": {"next": None, "previous": None},
                "data": [
                    {"id": "m1", "sessionID": "ses_go_2", "type": "assistant", "model": {"providerID": "opencode-go", "id": "a", "variant": "high"}},
                    {"id": "m2", "sessionID": "ses_go_2", "type": "assistant", "model": {"providerID": "opencode-go", "id": "b", "variant": "high"}},
                ],
            }
        )
        with self.assertRaisesRegex(ValueError, "Mixed model identities"):
            adapter.parse_session_messages(mixed_payload, session_id="ses_go_2")

        # Real OpenCode 2.6.7 single-page response: non-null boundary cursors and omitted sessionID.
        v267_payload = json.dumps(
            {
                "cursor": {"previous": "prev_tok", "next": "next_tok"},
                "data": [
                    {
                        "id": "msg_real",
                        "type": "assistant",
                        "finish": "stop",
                        "model": {"providerID": "opencode-go", "id": "deepseek-v4.1-flash", "variant": "high"},
                        "retry": None,
                        "error": None,
                    }
                ],
            }
        )
        m2, v2, s2 = adapter.parse_session_messages(v267_payload, session_id="ses_go_2")
        self.assertEqual(m2, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(v2, "high")
        self.assertEqual(len(s2), 1)

        # Still fail closed when page fills limit and has a next cursor.
        full_page = json.dumps(
            {
                "cursor": {"previous": "p", "next": "n"},
                "data": [
                    {
                        "id": f"m{i}",
                        "type": "assistant",
                        "model": {"providerID": "opencode-go", "id": "deepseek-v4.1-flash", "variant": "high"},
                    }
                    for i in range(2)
                ],
            }
        )
        with self.assertRaisesRegex(ValueError, "Incomplete paginated"):
            adapter.parse_session_messages(full_page, session_id="ses_go_2", limit=2)

        # Still fail closed when explicit sessionID disagrees.
        wrong_sid = json.dumps(
            {
                "cursor": {"previous": "p", "next": "n"},
                "data": [
                    {
                        "id": "m1",
                        "sessionID": "ses_other",
                        "type": "assistant",
                        "model": {"providerID": "opencode-go", "id": "deepseek-v4.1-flash", "variant": "high"},
                    }
                ],
            }
        )
        with self.assertRaisesRegex(ValueError, "Unrelated message row"):
            adapter.parse_session_messages(wrong_sid, session_id="ses_go_2")

    def test_opencode_retry_error_stays_unknown_but_preserves_observability(self) -> None:
        adapter = OpenCodeAgentAdapter(binary="opencode")
        req = _req("/tmp/ws", model="opencode-go/deepseek-v4.1-flash", effort="high")
        stream = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_retry_1", "part": {"messageID": "m1"}}),
                json.dumps({"type": "retry", "sessionID": "ses_retry_1", "error": {"name": "APIError", "message": "secret-ish provider detail"}}),
                json.dumps({"type": "step_start", "sessionID": "ses_retry_1", "part": {"messageID": "m2"}}),
                json.dumps({"type": "text", "sessionID": "ses_retry_1", "part": {"messageID": "m2", "text": "recovered"}}),
                json.dumps({"type": "step_finish", "sessionID": "ses_retry_1", "part": {"messageID": "m2", "reason": "stop"}}),
            ]
        )
        res = adapter.parse_output(stdout=stream, stderr="", exit_code=0, request=req)
        self.assertEqual(res.status, "unknown")
        self.assertEqual(res.output, "")
        self.assertEqual(res.session_id, "ses_retry_1")
        self.assertTrue(res.raw_metadata["had_retry"])
        self.assertEqual(res.raw_metadata["error_kinds"], ["APIError"])
        self.assertEqual(
            res.raw_metadata["event_counts"],
            {"step_start": 2, "retry": 1, "text": 1, "step_finish": 1},
        )
        self.assertNotIn("secret-ish", json.dumps(res.to_dict()))

        mixed_stream = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_a"}),
                json.dumps({"type": "text", "sessionID": "ses_b", "part": {"text": "x"}}),
            ]
        )
        mixed = adapter.parse_output(stdout=mixed_stream, stderr="", exit_code=0, request=req)
        self.assertEqual(mixed.status, "unknown")
        self.assertIsNone(mixed.session_id)
        self.assertIn("Mixed sessionID", mixed.raw_metadata["parse_error"])

    def test_agy_direct_cli_no_orca_and_honest_read_only(self) -> None:
        adapter = AgyAgentAdapter(binary="agy")
        req = _req(
            "/tmp/ws",
            role="plan",
            model="gemini-2.5-pro",
            effort="high",
            session_id="conv-9",
            json_schema='{"type":"object"}',
        )
        cmd = adapter.build_command(req)
        self.assertEqual(cmd[:4], ["agy", "--print", "--output-format", "json"])
        self.assertIn("--mode", cmd)
        self.assertIn("plan", cmd)
        self.assertIn("--conversation", cmd)
        self.assertIn("conv-9", cmd)
        self.assertIn("--json-schema", cmd)
        self.assertNotIn("orca", cmd)

        payload = json.dumps(
            {
                "conversation_id": "conv-9",
                "model": "gemini-2.5-pro",
                "result": {"plan": "step1"},
                "usage": {"total_tokens": 99},
            }
        )
        res = adapter.parse_output(stdout=payload, stderr="", exit_code=0, request=req)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.session_id, "conv-9")
        self.assertEqual(res.actual_model, "gemini-2.5-pro")
        self.assertIn("step1", res.output)

        err = adapter.parse_output(
            stdout=json.dumps({"is_error": True, "error": "boom"}),
            stderr="",
            exit_code=0,
            request=req,
        )
        self.assertEqual(err.status, "unknown")

        with self.assertRaisesRegex(ValueError, "read-only"):
            adapter.build_command(_req("/tmp/ws", role="plan", read_only=True))


if __name__ == "__main__":
    unittest.main()
