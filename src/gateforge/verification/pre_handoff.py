"""Control-plane PreHandoffHook: builds trusted control_plane_facts for execution_handoff.v1."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from gateforge.adapters.isolation import sandbox, clean_env
from gateforge.adapters.process_utils import run_in_process_group
from gateforge.contracts.schemas import ContractValidationError, canonical_diff_hash, compute_candidate_id
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import TransitionError, match_high_risk_paths
from gateforge.core.redactor import contains_secret, redact_text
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
            proc = run_in_process_group(argv, cwd=str(cwd), env=clean_env(home), timeout_seconds=timeout_seconds)
            receipt = proc.cleanup_receipt or {}
            if (proc.timed_out or receipt.get("reaped") is not True
                    or (os.name == "posix" and receipt.get("process_group_terminated") is not True)):
                raise TransitionError("Local check outcome uncertain; reconcile before continuing")
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        digest = cas.put_text(combined)
        results.append(LocalCheckResult(cmd=cmd, returncode=proc.exit_code, stdout_cas_sha256=digest))
    return results


def _matches(path, scope):
    return path == scope or (scope.endswith("/") and path.startswith(scope))


def validate_scope(changed, expected, required=()):
    if not changed:
        raise ContractValidationError("EMPTY_CANDIDATE")
    if expected and not any(_matches(path, scope) for path in changed for scope in expected):
        raise ContractValidationError("DISJOINT_TASK_SCOPE")
    if any(not any(_matches(path, scope) for path in changed) for scope in required):
        raise ContractValidationError("MISSING_REQUIRED_CHANGE")


def check_repro_options(task_kind, causal_repro, waiver_reason):
    if task_kind != "bugfix":
        if causal_repro is not None or waiver_reason is not None:
            raise ValueError("Reproduction options require a bugfix task")
        return
    if causal_repro is None and isinstance(waiver_reason, str) and waiver_reason.strip() and not contains_secret(waiver_reason):
        return
    if isinstance(causal_repro, dict) and set(causal_repro) == {"command"} and waiver_reason is None:
        cmd = causal_repro["command"]
        if (isinstance(cmd, str) and cmd.strip() and not contains_secret(cmd)
                and not validate_local_checks([cmd]) and "\0" not in cmd):
            if sys.platform != "darwin" or not os.access("/usr/bin/sandbox-exec", os.X_OK):
                raise ValueError("Bugfix reproduction requires process isolation")
            return
    raise ValueError("Bugfix requires an isolated reproduction command or explicit waiver")


def _repro_check(command, cwd, cas, run_id, sha, expected_exit, guard):
    check, = run_local_checks(commands=[command], cwd=cwd, cas=cas, require_isolation=True, before_launch=guard)
    if check.returncode != expected_exit:
        raise ContractValidationError(f"Bugfix reproduction expected exit {expected_exit}, got {check.returncode}")
    cas.get_text(check.stdout_cas_sha256)
    receipt = dict(run_id=run_id, sha=sha, command=command, exit_code=check.returncode,
                   stdout_cas_sha256=check.stdout_cas_sha256)
    return cas.put_text(json.dumps(receipt, sort_keys=True))


def prepare_repro(*, causal_repro, waiver_reason, cwd, state_root, run_id, base_sha, guard, prior=None):
    if causal_repro is None and waiver_reason is None:
        return None
    if prior is not None:
        if (prior.get("command") != (causal_repro or {}).get("command")
                or prior.get("waiver_reason") != waiver_reason):
            raise ContractValidationError("Bugfix reproduction method changed")
        if causal_repro is not None:
            _validate_repro_receipt(RedactedCAS(state_root / "cas"), prior, "base_red_cas_sha256",
                                    run_id, base_sha, 1)
        elif prior.get("base_sha") != base_sha:
            raise ContractValidationError("Waiver baseline mismatch")
        return {k: v for k, v in prior.items() if k != "head_green_cas_sha256"}
    if waiver_reason is not None:
        from gateforge.routing.obligations import local_actor
        return dict(waiver_reason=waiver_reason, actor=local_actor(),
                    approved_at=utc_now_iso(), base_sha=base_sha)
    command = causal_repro["command"]
    red = _repro_check(command, cwd, RedactedCAS(state_root / "cas"), run_id, base_sha, 1, guard)
    return dict(command=command, base_red_cas_sha256=red)


def finish_repro(repro, *, cwd, cas, run_id, head_sha, guard):
    if not repro or "waiver_reason" in repro:
        return repro
    green = _repro_check(repro["command"], cwd, cas, run_id, head_sha, 0, guard)
    return {**repro, "head_green_cas_sha256": green}


def validate_handoff_scope(handoff, task, state_root):
    facts = handoff["control_plane_facts"]
    if task["run_id"] != handoff["run_id"]:
        raise ContractValidationError("Handoff task mismatch")
    validate_scope(facts["changed_files"], task.get("expected_paths", []), task.get("must_change_paths", []))
    if task["task_kind"] != "bugfix":
        return
    proof = facts["causal_repro"]
    if "waiver_reason" in proof:
        return
    cas = RedactedCAS(state_root / "cas")
    for key, sha_field, code in (("base_red_cas_sha256", "base_sha", 1),
                                  ("head_green_cas_sha256", "head_sha", 0)):
        _validate_repro_receipt(cas, proof, key, task["run_id"], handoff["candidate"][sha_field], code)


def _validate_repro_receipt(cas, proof, key, run_id, sha, code):
    try:
        receipt = json.loads(cas.get_text(proof[key]))
        if (receipt["run_id"] != run_id or receipt["sha"] != sha or receipt["command"] != proof["command"]
                or type(receipt["exit_code"]) is not int or receipt["exit_code"] != code):
            raise ValueError("Mismatch")
        cas.get_text(receipt["stdout_cas_sha256"])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise ContractValidationError("Invalid bugfix reproduction receipt") from exc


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
    must_change_paths: list[str] | None = None,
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
    validate_scope(changed_files, expected_paths, must_change_paths or [])
    if not diff_text.strip() or base_sha == head_sha:
        raise ContractValidationError("EMPTY_CANDIDATE")
    diff_sha = canonical_diff_hash(diff_text)
    cid = compute_candidate_id(
        base_sha=base_sha,
        head_sha=head_sha,
        merge_tree_sha=merge_tree_sha,
        canonical_diff_sha256=diff_sha,
    )
    secret_ok = not contains_secret(diff_text)
    expected_set = set(expected_paths)
    scope_expanded = bool(expected_set and any(not any(_matches(f, p) for p in expected_set) for f in changed_files))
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
