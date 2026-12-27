"""Tests for read-only shadow evaluation and CLI integration."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from gateforge.cli import main
from gateforge.core.redactor import scan_secret_findings
from gateforge.ops.shadow_eval import (
    evaluate_git_diff_shadow,
    extract_test_ids_from_source,
    write_shadow_report,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _build_repo(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "develop")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Shadow Test")
    _git(repo, "config", "commit.gpgsign", "false")

    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "def test_keep():\n    assert True\n\ndef test_removed():\n    assert True\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text("FIXTURE_VALUE = 1\n", encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "app.test.ts").write_text('it("keeps behavior", () => {});\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
        encoding="utf-8",
    )
    (repo / "alembic" / "versions").mkdir(parents=True)
    (repo / "alembic" / "versions" / "001.py").write_text("revision = '001'\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "def test_keep():\n    assert True\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text("FIXTURE_VALUE = 2\n", encoding="utf-8")
    (repo / "web" / "app.test.ts").write_text(
        'it("keeps behavior", () => {});\nit("adds coverage", () => {});\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feature")
    head_sha = _git(repo, "rev-parse", "HEAD").strip()
    return repo, base_sha, head_sha


class TestExtractTestIds(unittest.TestCase):
    def test_python_functions_and_class_methods(self) -> None:
        source = (
            "def helper():\n    pass\n\n"
            "def test_one():\n    pass\n\n"
            "async def test_two():\n    pass\n\n"
            "class TestGroup:\n"
            "    def test_method(self):\n        pass\n"
            "    def not_a_test(self):\n        pass\n"
        )
        ids = extract_test_ids_from_source("tests/test_mod.py", source)
        self.assertEqual(
            ids,
            [
                "tests/test_mod.py::test_one",
                "tests/test_mod.py::test_two",
                "tests/test_mod.py::TestGroup::test_method",
            ],
        )

    def test_python_syntax_error_degrades_to_empty(self) -> None:
        self.assertEqual(extract_test_ids_from_source("tests/test_bad.py", "def test_broken(:\n"), [])

    def test_js_and_ts_test_calls(self) -> None:
        source = (
            'it("first case", () => {});\n'
            "test('second case', () => {});\n"
            'test(`third case`, () => {});\n'
        )
        self.assertEqual(
            extract_test_ids_from_source("web/app.test.ts", source),
            [
                "web/app.test.ts::first case",
                "web/app.test.ts::second case",
                "web/app.test.ts::third case",
            ],
        )
        self.assertEqual(extract_test_ids_from_source("src/app.ts", source), [])


class TestShadowEval(unittest.TestCase):
    def test_evaluate_detects_high_risk_tampering_and_keeps_worktree_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base_sha, head_sha = _build_repo(root)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

            report = evaluate_git_diff_shadow(
                repo_path=repo, state_root=repo.parent/"state",
                base_ref="develop",
                head_ref="HEAD",
                high_risk_paths=["alembic/", ".github/"],
                protected_test_paths=["tests/"],
                initial_track="standard",
            )

            self.assertEqual(report["mode"], "shadow_read_only")
            self.assertEqual(report["base_sha"], base_sha)
            self.assertEqual(report["head_sha"], head_sha)
            self.assertEqual(len(report["canonical_diff_sha256"]), 64)
            self.assertIn("alembic/versions/001.py", report["changed_files"])
            self.assertIn("tests/conftest.py", report["changed_files"])
            self.assertEqual(report["high_risk_hits"], ["alembic/versions/001.py"])
            self.assertTrue(report["would_upgrade_to_heavy"])
            self.assertTrue(report["secret_scan_ok"])
            self.assertIsNone(report["ci_triage"])

            codes = {w["code"] for w in report["tamper_warnings"]}
            self.assertIn("TESTS_REMOVED", codes)
            self.assertIn("TEST_FIXTURE_MODIFIED", codes)
            removed = next(w for w in report["tamper_warnings"] if w["code"] == "TESTS_REMOVED")
            self.assertIn("tests/test_app.py::test_removed", removed["items"])

            second = evaluate_git_diff_shadow(
                repo_path=repo, state_root=repo.parent/"state",
                base_ref="develop",
                head_ref="HEAD",
                high_risk_paths=["alembic/"],
                initial_track="heavy",
            )
            self.assertFalse(second["would_upgrade_to_heavy"])
            self.assertEqual(second["canonical_diff_sha256"], report["canonical_diff_sha256"])

            triaged = evaluate_git_diff_shadow(
                repo_path=repo, state_root=repo.parent/"state",
                base_ref="develop",
                head_ref="HEAD",
                high_risk_paths=["alembic/"],
                ci_exit_code=1,
                ci_log_text="AssertionError: expected value",
            )
            self.assertIsNotNone(triaged["ci_triage"])
            self.assertEqual(triaged["ci_triage"]["category"], "PRODUCT_DEFECT")
            self.assertEqual(triaged["ci_triage"]["status"], "FAILED")

            passed = evaluate_git_diff_shadow(
                repo_path=repo, state_root=repo.parent/"state",
                base_ref="develop",
                head_ref="HEAD",
                ci_exit_code=0,
            )
            self.assertEqual(passed["ci_triage"]["status"], "PASSED")
            self.assertEqual(passed["ci_triage"]["category"], "NONE")

            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_write_shadow_report_redacts_and_uses_head_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head_sha = "abcdef0123456789abcdef0123456789abcdef01"
            synthetic = "ghp_" + "A" * 24
            report = {
                "mode": "shadow_read_only",
                "head_sha": head_sha,
                "note": synthetic,
                "nested": {"token": synthetic},
            }
            out_path = write_shadow_report(report, root / "state")
            self.assertEqual(out_path, root / "state" / "shadow_reports" / f"shadow_{head_sha[:12]}.json")
            text = out_path.read_text(encoding="utf-8")
            self.assertNotIn(synthetic, text)
            payload = json.loads(text)
            self.assertEqual(payload["note"], "<REDACTED>")
            self.assertEqual(payload["nested"]["token"], "<REDACTED>")

    def test_cli_shadow_eval_returns_zero_and_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base_sha, head_sha = _build_repo(root)
            config_root = root / "config"
            profile_dir = config_root / "profiles"
            profile_dir.mkdir(parents=True)
            profile = {
                "schema_version": "profile.v1",
                "project_id": "demo",
                "repos": {
                    "backend": {
                        "repo_id": "github:example/demo",
                        "local_path": str(repo),
                        "default_base_branch": "develop",
                        "verification": {
                            "l1_commands": ["pytest -q"],
                            "l2_commands": ["alembic heads"],
                            "protected_test_paths": ["tests/"],
                        },
                    }
                },
                "high_risk_paths": ["alembic/"],
            }
            (profile_dir / "demo.json").write_text(json.dumps(profile), encoding="utf-8")
            state_root = root / "state"

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = main(
                    [
                        "--config-root",
                        str(config_root),
                        "--state-root",
                        str(state_root),
                        "shadow-eval",
                        "--project",
                        "demo",
                        "--repo",
                        "backend",
                        "--write-report",
                    ]
                )
            self.assertEqual(code, 0)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(payload["mode"], "shadow_read_only")
            self.assertEqual(payload["base_sha"], base_sha)
            self.assertEqual(payload["head_sha"], head_sha)
            self.assertEqual(payload["high_risk_hits"], ["alembic/versions/001.py"])
            self.assertTrue(payload["would_upgrade_to_heavy"])
            self.assertTrue(payload["secret_scan_ok"])
            report_path = Path(payload["report_path"])
            self.assertTrue(report_path.exists())
            self.assertEqual(report_path.parent, state_root / "shadow_reports")
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_placeholders_and_variable_references_do_not_trigger_secret_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _ = _build_repo(root)
            placeholder_line = "api_" + 'key="test-dummy-key"'
            synthetic_line = "api_" + 'key="issue516-synthetic"'
            reference_line = "api_" + "key=settings.api_key"
            (repo / "tests" / "test_config.py").write_text(
                placeholder_line + "\n" + synthetic_line + "\n" + reference_line + "\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "add benign test config")

            report = evaluate_git_diff_shadow(
                repo_path=repo, state_root=repo.parent/"state",
                base_ref="develop",
                head_ref="HEAD",
                protected_test_paths=["tests/"],
            )
            self.assertEqual(report["secret_findings"], [])
            self.assertTrue(report["secret_scan_ok"])
            self.assertEqual(report["secret_scan_ok"], len(report["secret_findings"]) == 0)

    def test_high_confidence_token_in_test_file_is_reported_without_raw_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _ = _build_repo(root)
            token = "ghp_" + "A" * 24
            (repo / "tests" / "test_secret_leak.py").write_text(
                f'TOKEN = "{token}"\n',
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "add leaked token to test")

            report = evaluate_git_diff_shadow(
                repo_path=repo, state_root=repo.parent/"state",
                base_ref="develop",
                head_ref="HEAD",
                protected_test_paths=["tests/"],
            )
            self.assertFalse(report["secret_scan_ok"])
            self.assertEqual(report["secret_scan_ok"], len(report["secret_findings"]) == 0)
            self.assertEqual(
                report["secret_findings"],
                [{"path": "tests/test_secret_leak.py", "rule": "github_pat"}],
            )
            self.assertNotIn(token, json.dumps(report))

    def test_scan_secret_findings_reports_rule_without_value(self) -> None:
        token = "ghp_" + "A" * 24
        findings = scan_secret_findings(f'TOKEN = "{token}"', source_path="tests/test_secret.py")
        self.assertEqual(findings, [{"path": "tests/test_secret.py", "rule": "github_pat"}])
        self.assertNotIn(token, json.dumps(findings))

        real_line = "api_" + "key=supersecretvalue123"
        self.assertEqual(scan_secret_findings(real_line), [{"path": "<text>", "rule": "kv_secret"}])


if __name__ == "__main__":
    unittest.main()
