"""Tests for smart gateforge init auto-detection and Next Steps output."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from gateforge.cli import main
from gateforge.routing.config import detect_local_models_config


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

    def test_detect_zero_tools_falls_back_cleanly(self) -> None:
        fallback = {"schema_version": "models.v1", "pools": {"p": {"provider": "openai"}}, "slots": {}}
        cfg, detected = detect_local_models_config(
            fallback_template=fallback,
            which_fn=lambda _name: None,
        )
        self.assertEqual(detected, [])
        self.assertEqual(cfg, fallback)

    def test_cli_init_prints_assigned_slots_and_next_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main(["--config-root", tmp, "init", "--project", "starter"])
            self.assertEqual(code, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertIn("assigned_slots", out)
            self.assertIn("next_steps", out)
            self.assertGreaterEqual(len(out["next_steps"]), 3)


if __name__ == "__main__":
    unittest.main()
