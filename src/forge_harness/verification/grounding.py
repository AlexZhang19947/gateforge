"""HEAD-anchored evidence grounding without silently dropping out-of-diff defects."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


def snippet_sha256(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def verify_evidence_ref(repo_root: Path, ref: dict[str, Any]) -> bool:
    """Verify that an evidence reference exists in HEAD worktree (in-diff or out-of-diff) and matches hash if given."""
    rel = ref.get("path")
    if not isinstance(rel, str) or not rel.strip():
        return False
    target = (Path(repo_root) / rel).resolve()
    try:
        target.relative_to(Path(repo_root).resolve())
    except ValueError:
        return False
    if not target.is_file():
        return False

    lines_spec = ref.get("lines")
    expected_hash = ref.get("snippet_sha256")
    if not lines_spec and not expected_hash:
        return True

    file_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    if lines_spec:
        try:
            parts = str(lines_spec).split("-", 1)
            start = int(parts[0])
            end = int(parts[1]) if len(parts) == 2 else start
        except ValueError:
            return False
        if start < 1 or end < start or end > len(file_lines):
            return False
        snippet = "\n".join(file_lines[start - 1 : end])
    else:
        snippet = "\n".join(file_lines)

    if expected_hash:
        return snippet_sha256(snippet) == expected_hash
    return True


def evaluate_finding_grounding(
    *,
    repo_root: Path,
    finding: dict[str, Any],
    supplement_attempt: int = 0,
) -> dict[str, Any]:
    """Evaluate grounding for a finding.

    - Allows evidence anywhere in HEAD (including out-of-diff callers/migrations).
    - Never silently drops ungrounded blocking findings: requests 1 evidence supplement,
      then escalates to human review if still ungrounded.
    """
    refs = finding.get("evidence_refs") or []
    updated = dict(finding)
    if refs and all(verify_evidence_ref(repo_root, r) for r in refs):
        updated["grounding_status"] = "grounded"
        return updated

    if updated.get("severity") == "blocking":
        updated["grounding_status"] = "needs_evidence" if supplement_attempt < 1 else "escalated_human"
    else:
        updated["grounding_status"] = "ungrounded"
    return updated
