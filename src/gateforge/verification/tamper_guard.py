"""Test-tampering guard based on base vs head test inventory & protected fixture comparison.

Emits structured warnings for focused independent review rather than unconditionally
escalating every legitimate test refactor to heavy track.
"""

from __future__ import annotations

import re
from typing import Any

_FIXTURE_PATH_PATTERN = re.compile(r"(?:^|/)(?:conftest\.py|fixtures?/|__snapshots__/|test_helpers?\.py)")


def detect_test_tampering(
    *,
    base_test_ids: list[str],
    head_test_ids: list[str],
    changed_files: list[str],
    protected_test_paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Compare base vs head test inventories and flag deleted tests or weakened fixtures."""
    warnings: list[dict[str, Any]] = []

    base_set = set(base_test_ids)
    head_set = set(head_test_ids)
    removed = sorted(base_set - head_set)
    if removed:
        warnings.append(
            {
                "code": "TESTS_REMOVED",
                "severity": "warning",
                "count": len(removed),
                "items": removed[:20],
                "message": f"{len(removed)} test case(s) present in base are absent in head; verify intent in review",
            }
        )

    protected = [p.lstrip("./") for p in (protected_test_paths or [])]
    for path in changed_files:
        norm = path.lstrip("./")
        if _FIXTURE_PATH_PATTERN.search(norm):
            warnings.append(
                {
                    "code": "TEST_FIXTURE_MODIFIED",
                    "severity": "warning",
                    "path": norm,
                    "message": f"Shared test fixture/conftest modified ({norm}); verify assertions were not weakened",
                }
            )
        elif protected and any(norm == p or norm.startswith(p.rstrip("/") + "/") for p in protected):
            # Protected test file modified is only noted if tests were also removed.
            if removed:
                warnings.append(
                    {
                        "code": "PROTECTED_TEST_MODIFIED_WITH_REMOVAL",
                        "severity": "warning",
                        "path": norm,
                        "message": f"Protected test path {norm} changed alongside test removals",
                    }
                )
    return warnings
