"""Focused tests for `gateforge doctor` legacy delivery_matrix advisories."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from gateforge.ops.doctor import run_doctor


class TestDoctorAdvisories(unittest.TestCase):
    def _write_config(self, root: Path, *, with_crossproof: bool = False) -> None:
        profiles = root / "profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        models = {
            "schema_version": "models.v1",
            "pools": {
                "coord": {
                    "engine": "host",
                    "provider": "orca",
                    "family": "host",
                    "allowed_data_tiers": ["public"],
                },
                "go_coder": {
                    "engine": "cli",
                    "provider": "opencode-go",
                    "family": "glm",
                    "command": ["opencode", "run", "--standalone", "--format", "json"],
                    "allowed_data_tiers": ["public"],
                },
            },
            "slots": {
                "slot:coordinator": {"pool": "coord", "model": "orca-host"},
                "slot:coder": {"pool": "go_coder", "model": "opencode-go/glm-5"},
                "slot:auditor": {"pool": "go_coder", "model": "opencode-go/glm-5"},
            },
        }
        profile: dict[str, object] = {
            "schema_version": "profile.v1",
            "project_id": "sample",
            "data_tier": "public",
            "allowed_providers": ["orca", "opencode-go"],
            "repos": {
                "main": {
                    "repo_id": "github:example/sample",
                    "local_path": str(root),
                    "default_base_branch": "main",
                }
            },
            "release_topology": {
                "mode": "trunk_based",
                "production_branch": "main",
                "production_gate": "mandatory_human",
                "trunk_merge_triggers_production": False,
            },
        }
        if with_crossproof:
            profile["crossproof"] = {
                "enabled_tiers": ["M", "L"],
                "enabled_risks": ["normal", "high"],
                "discuss_verifier": "crossproof",
                "verify_verifier": "crossproof",
                "bin": "crossproof",
            }
        (root / "models.json").write_text(json.dumps(models), encoding="utf-8")
        (profiles / "sample.json").write_text(json.dumps(profile), encoding="utf-8")

    def test_delivery_matrix_remains_fail_closed_with_legacy_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_config(root, with_crossproof=True)

            report = run_doctor(project_id="sample", config_root=root, repo_root=root)

            self.assertFalse(report["ok"])
            by_name = {row["name"]: row for row in report["checks"]}

            matrix_check = by_name["delivery_matrix"]
            self.assertFalse(matrix_check["ok"])
            sample_blockers = matrix_check["detail"]["M/normal"]["blockers"]
            self.assertIn("GO_BINDING_REQUIRED", sample_blockers)
            self.assertIn("GO_HOST_CUSTODY_UNAVAILABLE", sample_blockers)
            self.assertIn("CROSSPROOF_ISOLATION_REQUIRED", sample_blockers)
            note = matrix_check.get("note", "")
            self.assertIn("retired v2 orchestration", note)
            self.assertIn("gateforge agents check --agent opencode", note)
            self.assertIn("scripts/crossproof_bridge.py", note)
            self.assertIn("docs/LOCAL.md", note)

            cp_check = by_name["crossproof:sample"]
            self.assertFalse(cp_check["ok"])
            self.assertIn("CROSSPROOF_ISOLATION_REQUIRED", cp_check["detail"])
            self.assertIn("scripts/crossproof_bridge.py", cp_check.get("note", ""))
            self.assertIn("docs/LOCAL.md", cp_check.get("note", ""))


if __name__ == "__main__":
    unittest.main()
