"""Offline PR-1 contract tests with native-shaped, synthetic message pages."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.ops.discuss import run_discuss
from gateforge.ops.orchestrator import select_adapter_for_slot
from gateforge.routing.identity import verify_invocation

NAME = "deepseek-v4.1-flash"
MODEL = "opencode-go/" + NAME
SLOT = {"engine": "cli", "provider": "opencode", "model": MODEL, "effort": "high"}


def history():
    stream, rows = [], []
    for index in range(2):
        mid = f"msg_{index}"
        reason = "tool-calls" if not index else "stop"
        part = {"messageID": mid, "sessionID": "ses_original"}
        for kind, fields in (("step_start", {}), ("text", {"text": f"reply-{index}"}),
                             ("step_finish", {"reason": reason, "tokens": {"input": index + 2}})):
            stream.append({"sessionID": "ses_original", "type": kind, "part": {**part, **fields}})
        rows.append({"id": mid, "type": "assistant", "sessionID": "ses_original", "finish": reason,
                     "content": [{"type": "text", "text": f"reply-{index}"}],
                     "model": {"providerID": "opencode-go", "id": NAME, "variant": "high"}})
    def observed():
        return {"status": "completed", "input": {"filePath": "app.py"}, "output": "VALUE = 1\n"}

    stream[1] = {"sessionID": "ses_original", "type": "tool_use",
                 "part": {"messageID": "msg_0", "sessionID": "ses_original",
                          "id": "call_read", "tool": "read", "state": observed()}}
    rows[0]["content"] = [{"type": "tool", "name": "read", "id": "call_read", "state": observed()}]
    return stream, {"data": rows, "cursor": {}}


def replay(stream, page):
    from gateforge.adapters.process_utils import ProcessResult
    cleanup = {"reaped": True, "process_group_terminated": True}
    run = Mock(side_effect=[ProcessResult(0, "\n".join(map(json.dumps, stream)), "", cleanup_receipt=cleanup),
                            ProcessResult(0, json.dumps(page), "", cleanup_receipt=cleanup)])
    from offline_adapters import replay_recording
    result = replay_recording(OpenCodeCliAdapter(), run, prompt="test", cwd=".", model=MODEL, effort="high")
    return result, run


def check(result):
    return verify_invocation(SLOT, result, role="slot:coder", track="fast")


class Identity(unittest.TestCase):
    def test_ac01_to_05_selectors(self):
        fake = Mock()
        adapter = OpenCodeCliAdapter(runner=fake)
        for effort in ("high", "low"):
            for model in (MODEL, MODEL + "#" + effort):
                args = adapter.build_command(model=model, prompt="test", effort=effort)
                self.assertEqual(args[args.index("--model")+1], MODEL + "#" + effort)
                self.assertNotIn("--auto", args)
        for model, effort in ((MODEL + "#low", "high"), (MODEL, "medium"), (MODEL, "unknown"),
                              (MODEL + "#", "low"), (NAME, "low")):
            with self.assertRaises(ValueError):
                adapter.invoke(model=model, effort=effort, prompt="test", cwd=".")
        fake.assert_not_called()

    def test_ac06_07_68_69_each_step_matters(self):
        for idx in (0, 1):
            for field, bad in [("providerID", "opencode"), ("variant", "low"), ("id", NAME + "-fast")]:
                with self.subTest(index=idx, field=field):
                    stream, page = history()
                    page["data"][idx]["model"][field] = bad
                    result, _ = replay(stream, page)
                    self.assertEqual(check(result)["identity_status"], "MISMATCH")

    def test_ac08_19_20_21_22_25_native_messages_without_http_marker(self):
        stream, page = history()
        stream[0]["modelID"] = "unrelated-session-default"
        result, runner = replay(stream, page)
        self.assertEqual(runner.call_count, 2)
        lookup = runner.call_args.args[0]
        self.assertIn("session.message.list", lookup)
        self.assertIn("sessionID=ses_original", lookup)
        self.assertEqual(result.stdout, "reply-1")
        self.assertEqual(result.usage["input"], 5)
        proof = check(result)
        self.assertTrue(proof["verified"])
        self.assertEqual(len(proof["native_steps"]), 2)
        self.assertIsNone(proof["vendor"])
        self.assertEqual(proof["observability"], "observed_steps_only")
        self.assertFalse(check(replace(result, evidence_source="synthetic_test"))["verified"])

    def test_ac23_24_26_27_28_70_71_72_unknown_or_partial_never_passes(self):
        for error in ("tool", "retry", "title", "compaction", "generate", "subagent", "error",
                      "partial", "other_session", "other_message", "truncated", "replay", "order", "split"):
            with self.subTest(error=error):
                stream, page = history()
                if error == "other_session":
                    page["data"][0]["sessionID"] = "ses_wrong"
                elif error == "other_message":
                    page["data"][0]["id"] = "old"
                elif error == "partial":
                    page["cursor"]["next"] = "more"
                elif error == "truncated":
                    stream.pop()
                elif error == "replay":
                    stream.extend(stream[-3:])
                elif error == "order":
                    page["data"].reverse()
                elif error == "split":
                    stream[1]["sessionID"] = "ses_wrong"
                else:
                    part = dict(stream[1]["part"], tool="task" if error == "subagent" else "read",
                                input={"model": MODEL, "variant": "high"})
                    kind = "tool_use" if error in ("tool", "subagent") else error
                    stream.insert(2, dict(stream[1], type=kind, part=part))
                    if error == "tool":
                        del page["data"][0]["model"]
                result, _ = replay(stream, page)
                if error in ("retry", "title", "compaction", "generate", "subagent", "error"):
                    self.assertEqual(check(result)["observed_events"][error], 1)
                self.assertFalse(check(result)["verified"])
                self.assertEqual(result.stdout, "")

    def test_native_only_errors_and_replaced_output(self):
        for change in ({"retry": {"attempt": 2}}, {"error": {}}, {"content": []},
                       {"content": [{"type": "tool", "name": "task"}]}):
            with self.subTest(change=change):
                stream, page = history()
                page["data"][-1].update(change)
                result, _ = replay(stream, page)
                self.assertFalse(check(result)["verified"])
                self.assertEqual(result.stdout, "")

    def test_ac41_untrusted_participant_excluded(self):
        args = dict(topic="review",participants=[dict(SLOT, family="deepseek")])
        with tempfile.TemporaryDirectory() as root:
            factory = Mock()
            refused = run_discuss(state_root=Path(root),adapter_factory=factory,**args)
            factory.assert_not_called()
            self.assertFalse(refused["participant_reports"][0]["ok"])
            for variant in ("low","high"):
                stream, page = history()
                page["data"][0]["model"]["variant"] = variant
                result, _ = replay(stream, page)
                adapter = Mock(invoke=Mock(return_value=result))
                with patch("gateforge.ops.discuss._make_adapter", return_value=adapter) as make, \
                     patch("gateforge.ops.discuss.verify_invocation", wraps=verify_invocation) as verify:
                    artifact = run_discuss(state_root=Path(root), **args)
                make.assert_called_once()
                adapter.invoke.assert_called_once()
                verify.assert_called_once()
                self.assertEqual(check(result)["identity_status"],"MISMATCH" if variant == "low" else "VERIFIED")
                self.assertEqual(artifact["participant_reports"][0]["ok"],variant=="high")
                self.assertEqual(artifact["families"],["deepseek"] if variant=="high" else [])

    def test_ac89_slot_conflicts_and_unavailable_policy_rejected_before_dispatch(self):
        from gateforge.routing.policy import build_frozen_routing_snapshot, RoutingPolicyError
        pool = dict(provider="opencode", engine="cli", allowed_data_tiers=["private"])
        for override in ({"provider_id": "other"}, {"adapter": "codex_cli"}, {"billing_policy": {"limit": 0}},
                         {"variant": "low"}, {"model": "other/other"}, {"model_id": "unrelated"}):
            with self.subTest(override=override), self.assertRaises(RoutingPolicyError):
                build_frozen_routing_snapshot(
                    models_cfg={"pools": {"p": pool}, "slots": {"slot:coder": {**SLOT, "pool": "p", **override}}},
                    profile={"project_id": "demo", "allowed_providers": ["opencode"]}, track="standard")

    def test_ac88_89_pool_names_cannot_change_adapter(self):
        for label in ("host", "secondary", "opencode", "primary"):
            self.assertEqual(select_adapter_for_slot({"engine": "cli", "provider": "openai",
                                                      "pool": label}).engine_name, "codex_cli")
        for invalid in (dict(SLOT, adapter="codex_cli"), dict(SLOT, engine="host"),
                        dict(SLOT, provider="openai"), dict(SLOT, provider="opencode-go", model="other/id")):
            with self.assertRaises(ValueError):
                select_adapter_for_slot(invalid)
