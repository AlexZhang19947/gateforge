"""Control-plane PreHandoffHook: builds trusted control_plane_facts for execution_handoff.v1."""

from __future__ import annotations

import re
import sys
import tempfile
import subprocess
from gateforge.adapters.isolation import sandbox, clean_env
from gateforge.core.redactor import redact_text
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from gateforge.contracts.schemas import canonical_diff_hash, compute_candidate_id
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import match_high_risk_paths
from gateforge.core.redactor import contains_secret
from gateforge.core.store import utc_now_iso
from gateforge.verification.tamper_guard import detect_test_tampering


@dataclass(frozen=True)
class LocalCheckResult:
    cmd: str
    returncode: int
    stdout_cas_sha256: str


_FORBIDDEN_EXTERNAL_WRITE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bgh\b[^;&|]*\b(pr|issue|release)\s+(create|merge|close|edit|comment)\b"),
    re.compile(r"(?i)\bgh\b[^;&|]*\bapi\b[^;&|]*((-X|--method)[\s=]+(POST|PUT|PATCH|DELETE)\b|(\s|^)(-[fF]|--field|--raw-field|--input)\b)"),
    re.compile(r"(?i)\bgit\b[^;&|]*\bpush\b"),
    re.compile(r"(?i)\bgit\b[^;&|]*\bremote\s+set-url\b"),
)


def validate_local_checks(commands: list[str]) -> str | None:
    """Reject local check commands that attempt forbidden external writes during batch-3 drive."""
    for cmd in commands:
        for pat in _FORBIDDEN_EXTERNAL_WRITE_PATTERNS:
            if pat.search(cmd):
                return f"FORBIDDEN_EXTERNAL_WRITE_COMMAND: {redact_text(cmd)}"
    return None


def run_local_checks(
    *,
    commands: list[str],
    cwd: Path,
    cas: RedactedCAS,
    timeout_seconds: float = 300.0,
    require_isolation: bool = False,
    before_launch: Callable[[], None] | None = None,
) -> list[LocalCheckResult]:
    error = validate_local_checks(commands)
    if error:
        raise ValueError(error)
    results: list[LocalCheckResult] = []
    for cmd in commands:
        with tempfile.TemporaryDirectory(prefix="gf-check-home-") as tmp:
            home = Path(tmp)
            argv = ["/bin/sh", "-c", cmd]
            if sys.platform == "darwin" or require_isolation:
                argv = sandbox(argv, home=home, work=cwd, mode="check")
            if before_launch:
                before_launch()
            proc = subprocess.run(argv, cwd=str(cwd), env=clean_env(home), stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=timeout_seconds)
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        digest = cas.put_text(combined)
        results.append(LocalCheckResult(cmd=cmd, returncode=proc.returncode, stdout_cas_sha256=digest))
    return results


def build_control_plane_handoff(
    *,
    run_id: str,
    round_num: int,
    owner_epoch: int,
    base_sha: str,
    head_sha: str,
    merge_tree_sha: str,
    diff_text: str,
    changed_files: list[str],
    expected_paths: list[str],
    high_risk_paths: list[str],
    local_checks: list[LocalCheckResult],
    verification_mode: str = "local_unit",
    human_authored: bool = False,
    base_test_ids: list[str] | None = None,
    head_test_ids: list[str] | None = None,
    protected_test_paths: list[str] | None = None,
    causal_repro: dict[str, Any] | None = None,
    rebuttal_requests: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble execution_handoff.v1 with control-plane-computed candidate_id and facts."""
    diff_sha = canonical_diff_hash(diff_text)
    cid = compute_candidate_id(
        base_sha=base_sha,
        head_sha=head_sha,
        merge_tree_sha=merge_tree_sha,
        canonical_diff_sha256=diff_sha,
    )
    secret_ok = not contains_secret(diff_text)
    expected_set = set(expected_paths)
    scope_expanded = bool(expected_set and any(f not in expected_set for f in changed_files))
    high_risk_hits = match_high_risk_paths(changed_files, high_risk_paths)
    tamper_warnings = detect_test_tampering(
        base_test_ids=base_test_ids or [],
        head_test_ids=head_test_ids or [],
        changed_files=changed_files,
        protected_test_paths=protected_test_paths,
    )

    facts: dict[str, Any] = {
        "changed_files": sorted(set(changed_files)),
        "high_risk_paths_hit": high_risk_hits,
        "scope_expanded": scope_expanded,
        "secret_scan_ok": secret_ok,
        "verification_mode": verification_mode,
        "local_check_isolation": ("macos_sandbox" if sys.platform == "darwin" else "env_only") if local_checks else "not_run",
        "test_tampering_warnings": tamper_warnings,
        "local_checks": [
            {"cmd": c.cmd, "returncode": c.returncode, "stdout_cas_sha256": c.stdout_cas_sha256}
            for c in local_checks
        ],
    }
    if causal_repro is not None:
        facts["causal_repro"] = causal_repro

    return {
        "schema_version": "execution_handoff.v1",
        "run_id": run_id,
        "created_at": utc_now_iso(),
        "round": round_num,
        "owner_epoch": owner_epoch,
        "human_authored": human_authored,
        "candidate": {
            "candidate_id": cid,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "merge_tree_sha": merge_tree_sha,
            "canonical_diff_sha256": diff_sha,
        },
        "control_plane_facts": facts,
        "executor_claims": {
            "rebuttal_requests": rebuttal_requests or [],
        },
    }
