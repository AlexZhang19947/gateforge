"""Tests for smart gateforge init auto-detection and Next Steps output."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from gateforge.cli import main
from gateforge.routing.config import detect_local_models_config, explain_model_assignments


class TestSmartInit(unittest.TestCase):
    def test_detect_single_claude_tool_builds_valid_models_config(self) -> None:
        fallback = {"schema_version": "models.v1", "pools": {}, "slots": {}}
        cfg, detected = detect_local_models_config(
            fallback_template=fallback,
            which_fn=lambda name: "/usr/bin/claude" if name == "claude" else None,
        )
        self.assertEqual(detected, ["claude"])
        self.assertIn("claude_cli", cfg["pools"])
        self.assertEqual(cfg["slots"]["slot:coder"]["pool"], "claude_cli")
        self.assertEqual(cfg["slots"]["slot:auditor"]["pool"], "claude_cli")

    def test_detect_standalone_antigravity_via_agy_cli(self) -> None:
        fallback = {"schema_version": "models.v1", "pools": {}, "slots": {}}
        cfg, detected = detect_local_models_config(
            fallback_template=fallback,
            which_fn=lambda name: "/usr/local/bin/agy" if name == "agy" else None,
        )
        self.assertEqual(detected, ["antigravity"])
        self.assertIn("antigravity", cfg["pools"])
        self.assertEqual(cfg["pools"]["antigravity"]["command"], ["agy"])
        self.assertEqual(cfg["slots"]["slot:coordinator"]["pool"], "antigravity")

    def test_detect_zero_tools_falls_back_cleanly(self) -> None:
        fallback = {"schema_version": "models.v1", "pools": {"p": {"provider": "openai"}}, "slots": {}}
        cfg, detected = detect_local_models_config(
            fallback_template=fallback,
            which_fn=lambda _name: None,
        )
        self.assertEqual(detected, [])
        self.assertEqual(cfg, fallback)

    def test_explain_model_assignments_distinguishes_cross_vs_same_family(self) -> None:
        fallback = {"schema_version": "models.v1", "pools": {}, "slots": {}}
        cross_cfg, cross_detected = detect_local_models_config(
            fallback_template=fallback,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"opencode", "codex"} else None,
        )
        self.assertEqual(cross_cfg["slots"]["slot:coder"]["pool"],"codex")
        self.assertIn("opencode", cross_cfg["pools"])
        cross_cfg["slots"]["slot:coder"] = dict(pool="opencode",model="opencode-go/demo",effort="high")
        cross_exp = explain_model_assignments(
            models_cfg=cross_cfg,
            detected_tools=cross_detected,
            config_root=Path("/tmp/gf-cfg"),
        )
        self.assertEqual(cross_exp["diversity_tier"], "cross_family")
        self.assertEqual(cross_exp["slot_rationale"]["slot:coder"]["availability"],"BLOCKED")
        self.assertEqual(cross_exp["slot_rationale"]["slot:coder"]["restriction"],"GO_HOST_CUSTODY_UNAVAILABLE")
        self.assertEqual(cross_cfg["slots"]["slot:coder"]["pool"],"opencode")
        self.assertIn("slot:auditor", cross_exp["slot_rationale"])
        self.assertEqual(cross_exp["footprint"]["repo_files_added"], 0)
        self.assertIn("claude", cross_exp["undetected_tools"])

        single_cfg, single_detected = detect_local_models_config(
            fallback_template=fallback,
            which_fn=lambda name: "/usr/bin/claude" if name == "claude" else None,
        )
        single_exp = explain_model_assignments(
            models_cfg=single_cfg,
            detected_tools=single_detected,
            config_root=Path("/tmp/gf-cfg"),
        )
        self.assertEqual(single_exp["diversity_tier"], "same_family")

    def test_orca_and_opencode_recommend_supported_roles_and_warn_on_existing_alias(self):
        cfg, tools = detect_local_models_config(fallback_template={},
            which_fn=lambda name: name if name in ("orca","opencode") else None)
        self.assertEqual({s["pool"] for s in cfg["slots"].values()},{"orca_host"})
        for provider in ("deepseek","opencode_cli"):
            cfg["pools"]["opencode"]["provider"] = provider
            cfg["slots"]["slot:coder"] = dict(pool="opencode", model="legacy")
            info = explain_model_assignments(models_cfg=cfg,detected_tools=tools,config_root=Path("local"))
            self.assertEqual(info["slot_rationale"]["slot:coder"]["availability"],"BLOCKED")

    def test_cli_init_prints_assigned_slots_and_next_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main(["--config-root", tmp, "init", "--project", "starter"])
            self.assertEqual(code, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertIn("assigned_slots", out)
            self.assertIn("assignment_explanation", out)
            exp = out["assignment_explanation"]
            self.assertIn(exp["diversity_tier"], {"cross_family", "same_family"})
            self.assertEqual(exp["footprint"]["repo_files_added"], 0)
            self.assertIn("next_steps", out)
            self.assertGreaterEqual(len(out["next_steps"]), 3)


if __name__ == "__main__":
    unittest.main()
