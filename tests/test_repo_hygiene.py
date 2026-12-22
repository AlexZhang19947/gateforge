"""Repository hygiene guardrails: forbid private paths, business names, and runtime dependencies."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from forge_harness.core.redactor import contains_secret

REPO_ROOT = Path(__file__).resolve().parents[1]

# Assemble forbidden tokens dynamically so this test file itself never embeds raw literals.
FORBIDDEN_PATTERNS = [
    re.compile(r"/" + "Users" + r"/" + "alex" + r"\b", re.I),
    re.compile("paper" + r"[-_]sop", re.I),
    re.compile("Fortune" + r"[-_]Squad", re.I),
    re.compile("signal" + "pass", re.I),
    re.compile("U0BNUH" + "5BYMC"),
]


class TestRepoHygiene(unittest.TestCase):
    def test_zero_third_party_core_dependencies(self) -> None:
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("dependencies = []", pyproject)

    def test_no_private_paths_business_literals_or_secrets(self) -> None:
        checked = 0
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if any(part in {".git", ".venv", "__pycache__", ".pytest_cache"} for part in path.parts):
                continue
            if path.resolve() == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            checked += 1
            for pat in FORBIDDEN_PATTERNS:
                self.assertIsNone(pat.search(text), f"Forbidden private/business token in {path}: {pat.pattern}")
            if path.name not in {"test_acceptance_matrix.py", "redactor.py"}:
                self.assertFalse(contains_secret(text), f"Secret-like literal detected in {path}")
        self.assertGreater(checked, 10)


if __name__ == "__main__":
    unittest.main()
