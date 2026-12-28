"""v1.9a independent VERIFY reviewer loop and WAL-protected PR creation.

The VERIFY loop deliberately isolates the auditor from executor prose: the
auditor receives only the control-plane git diff and the task contract's
acceptance criteria.  All findings are grounded against the repository HEAD,
and verdicts are committed through the FSM so candidate binding and epoch CAS
guards remain authoritative.

PR creation is a WAL-backed external side effect.  The idempotency key is
bound to repository + branch so retries after a crash cannot create duplicate
pull requests.
"""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

from gateforge.adapters.local_git import check_local_git, local_git_env
from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.crossproof import (
    CrossproofAdapterError,
    CrossproofUnavailableError,
    detect_crossproof,
    run_crossproof_verify,
    run_crossproof_xray,
)
from gateforge.core.fsm import RunStateMachine, check_branch_and_production_gate
from gateforge.core.model_invocation import Attempt, pending, serialize_run, uncertain
from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.store import ControlPlaneStore, EpochConflictError
from gateforge.core.wal import ExternalWAL
from gateforge.ops.orchestrator import delivery_adapter, runtime_evidence
from gateforge.routing.config import default_config_root
from gateforge.routing.config import ConfigError, load_project_profile
from gateforge.routing.obligations import require_assignment_policy
from gateforge.contracts.schemas import canonical_diff_hash
from gateforge.ops.execution import guard_tx, check_binding, require_release, digest
from gateforge.routing.identity import verify_invocation
from gateforge.routing.policy import RoutingPolicyError
from gateforge.verification.grounding import evaluate_finding_grounding
from gateforge.verification.triage import classify_ci_failure
from gateforge.verification.tribunal import build_verdict, detect_code_oscillation

VALID_VERIFY_VERIFIERS = frozenset({"none", "auto", "crossproof"})


class VerifyGitError(RuntimeError):
    """Raised when the control-plane git diff for base..head cannot be computed."""


class ReviewerOutputParseError(ValueError):
    """Raised when independent reviewer output is empty or unparseable (fail-closed)."""


def _git_bytes(repo_path: Path, args: list[str]) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        env=local_git_env(), stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise VerifyGitError(f"git {' '.join(args)} failed: {stderr}")
    return proc.stdout


def _collect_base_to_head_diff(repo_path: Path, base_sha: str, head_sha: str) -> str:
    diff_bytes = _git_bytes(repo_path, ["diff", "--no-ext-diff", "--no-textconv", f"{base_sha}..{head_sha}"])
    return diff_bytes.decode("utf-8", errors="replace")


def _build_reviewer_prompt(*, diff_text: str, acceptance_criteria: list[dict[str, Any]]) -> str:
    """Build a reviewer prompt containing only acceptance criteria and the base..head diff."""
    ac_json = json.dumps(acceptance_criteria, indent=2, sort_keys=True, ensure_ascii=False)
    return (
        "You are an independent read-only code reviewer.\n"
        "Review the change strictly against the acceptance criteria below.\n"
        "Return ONLY a JSON object of the form "
        '{"reviewed_files":["..."],"resolved_ids":[],"findings": [{"finding_id": "...", "severity": "blocking|warning|info", '
        '"summary": "...", "evidence_refs": [{"path": "...", "lines": "start-end", '
        '"snippet_sha256": "..."}]}]}. Do not modify any files.\n\n'
        "## Acceptance Criteria\n"
        f"{ac_json}\n\n"
        "## Git Diff (base..head)\n"
        f"{diff_text}"
    )


def _invoke_reviewer_adapter(
    adapter: Any,
    *,
    prompt: str,
    cwd: Path,
    model: str,
    effort: str,
) -> EngineInvocationResult:
    if hasattr(adapter, "invoke"):
        return adapter.invoke(
            prompt=prompt,
            cwd=str(cwd),
            model=model,
            effort=effort,
            read_only=True,
        )
    if hasattr(adapter, "launch_agent"):
        return adapter.launch_agent(
            agent_id="slot:auditor",
            model=model,
            prompt=prompt,
            workspace=str(cwd),
            effort=effort,
        )
    raise TypeError(f"Reviewer adapter {type(adapter).__name__} exposes neither invoke() nor launch_agent()")


def _normalize_finding(raw: dict[str, Any], idx: int) -> dict[str, Any]:
    allowed = {"finding_id", "severity", "summary", "evidence_refs"}
    if (not isinstance(raw, dict) or set(raw) - allowed
            or raw.get("severity") not in ("blocking", "warning", "info")
            or not all(isinstance(raw.get(k), str) and raw[k].strip() for k in ("finding_id", "summary"))):
        raise ReviewerOutputParseError("Invalid or unauthorized finding fields")
    refs = raw.get("evidence_refs", [])
    if not isinstance(refs, list) or any(
        not isinstance(ref, dict) or not ref.get("path")
        or set(ref) - {"path", "lines", "snippet_sha256"}
        or any(not isinstance(v, str) or not v.strip() for v in ref.values())
        for ref in refs
    ):
        raise ReviewerOutputParseError("Malformed evidence references")
    return dict(raw)


def _checked_findings(items):
    if not isinstance(items, list):
        raise ReviewerOutputParseError("Reviewer must supply a findings array")
    checked = [_normalize_finding(row, i) for i, row in enumerate(items)]
    if len({row["finding_id"] for row in checked}) != len(checked):
        raise ReviewerOutputParseError("Duplicate finding ID")
    return checked


def _parse_findings_from_stdout(stdout: str, *, strict=False) -> list[dict[str, Any]]:
    """One complete result. Legacy wrappers are only for reading historical reports."""
    from gateforge.core.metering import unique_fields
    text = (stdout or "").strip()
    if not strict:
        fence = re.fullmatch(r"[^{}\[\]\x60]*\x60{3}(?:json)?\s*(.*?)\s*\x60{3}[^{}\[\]\x60]*", text, re.S)
        if fence:
            text = fence.group(1)
        elif not text.startswith(("[", "{")):
            match = re.fullmatch(r"[^\[\]{}]*(?:\[[\w.-]+\]\s*)?(\{.*\})[^{}\[\]]*", text, re.S)
            if match:
                text = match.group(1)
    try:
        parsed = json.loads(text, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as exc:
        raise ReviewerOutputParseError("Reviewer produced empty, ambiguous or malformed JSON") from exc
    if isinstance(parsed, dict) and set(parsed) == {"findings"}:
        return _checked_findings(parsed["findings"])
    if not strict and isinstance(parsed, list):
        return _checked_findings(parsed)
    raise ReviewerOutputParseError("Expected a single findings object")


def _review_response(stdout, paths, prior, rehearsal):
    from gateforge.core.metering import unique_fields
    try:
        data = json.loads(stdout, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as exc:
        raise ReviewerOutputParseError("Malformed review") from exc
    if rehearsal and isinstance(data, dict) and set(data) == {"findings"} and not prior:
        _checked_findings(data["findings"])
        return data
    if not isinstance(data, dict) or set(data) != {"findings", "reviewed_files", "resolved_ids"}:
        raise ReviewerOutputParseError("Missing review coverage")
    for key in ("reviewed_files", "resolved_ids"):
        items = data[key]
        if (not isinstance(items, list) or not all(isinstance(x, str) for x in items)
                or len(set(items)) != len(items)):
            raise ReviewerOutputParseError("Invalid review coverage")
    findings = _checked_findings(data["findings"])
    remaining = {f["finding_id"] for f in findings if f["severity"] == "blocking"} & set(prior)
    if (not paths or sorted(data["reviewed_files"]) != sorted(paths)
            or set(data["resolved_ids"]) != set(prior) - remaining):
        raise ReviewerOutputParseError("Incomplete review coverage or unresolved issues")
    return data


def _latest_contract(store: ControlPlaneStore, run_id: str, schema_version: str) -> dict[str, Any]:
    contracts = store.get_contracts(run_id, schema_version)
    if not contracts:
        raise ValueError(f"Run {run_id} has no {schema_version} contract")
    return contracts[-1]


def _normalize_verify_verifier(verifier: str | None) -> str:
    mode = str(verifier if verifier is not None else "none").strip().lower()
    if mode not in VALID_VERIFY_VERIFIERS:
        raise ValueError(
            f"Unsupported verifier mode {verifier!r}; allowed: {sorted(VALID_VERIFY_VERIFIERS)}"
        )
    return mode


def _bind_trace(directory, result, run_id, candidate):
    import hashlib
    from gateforge.core.metering import unique_fields
    try:
        raw = (directory / "manifest.json").read_bytes()
        manifest = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, OSError, RecursionError) as exc:
        raise CrossproofAdapterError("CROSSPROOF_TRACE_UNBOUND") from exc
    summary = result.trace_summary
    if (not candidate or not run_id or not isinstance(manifest, dict)
            or manifest.get("run_id") != result.run_id or summary.get("run_id_dir_match") is not True
            or hashlib.sha256(raw).hexdigest() != summary.get("manifest_sha256")
            or not summary.get("events_count") or manifest.get("kind") != "verify"
            or manifest.get("log_sha256") != result.log_sha256
            or manifest.get("gateforge") != {"run_id": run_id, "stage": "VERIFY",
                                             "candidate_id": candidate["candidate_id"],
                                             "input_digest": digest(candidate)}):
        raise CrossproofAdapterError("CROSSPROOF_TRACE_UNBOUND")


def _run_post_verify_crossproof(
    *,
    verifier: str,
    repo_root: Path,
    task_contract: dict[str, Any],
    run_id: str | None = None,
    candidate: dict | None = None,
    auto_trace_dir: bool = True,
    crossproof_trace_dir: Path | None = None,
    crossproof_xray_targets: Sequence[str] = (),
    crossproof_xray_invariants: Sequence[str] = (),
    crossproof_bin: str = "crossproof",
    crossproof_timeout: float = 120.0,
    crossproof_runner: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Optional one-way Crossproof post-verification (`verify --offline` / `xray` + `.trace/` fingerprint).

    - `none`: disabled (returns None).
    - `auto`: skips gracefully with `status='skipped_unavailable'` when `crossproof` CLI is absent,
      or `status='skipped_no_trace'` when neither trace_dir nor xray targets exist; fails closed on
      execution/timeout/parse errors or failed verification when executed.
    - `crossproof`: strictly fail-closed on missing CLI, missing trace/targets, timeout, abnormal exit,
      parse errors, or verification failure.
    """
    mode = _normalize_verify_verifier(verifier)
    if mode == "none":
        return None

    if crossproof_runner is None:
        avail = detect_crossproof(crossproof_bin)
        if not avail.available:
            if mode == "auto":
                return redact_obj(
                    {
                        "mode": "auto",
                        "used": "none",
                        "status": "skipped_unavailable",
                        "ok": None,
                        "reason": avail.reason,
                    }
                )
            raise CrossproofUnavailableError(
                f"Crossproof CLI is unavailable ({avail.reason}); CROSSPROOF_ISOLATION_REQUIRED"
            )

    xray_targets = tuple(str(t).strip() for t in (crossproof_xray_targets or ()) if str(t).strip())
    xray_invariants = tuple(str(i).strip() for i in (crossproof_xray_invariants or ()) if str(i).strip())

    xray_result = None
    if xray_targets:
        xray_result = run_crossproof_xray(
            targets=xray_targets,
            cwd=repo_root,
            invariants=xray_invariants,
            timeout_seconds=crossproof_timeout,
            executable=crossproof_bin,
            runner=crossproof_runner,
        )

    # Resolve target `.trace/<run_id>` directory for offline hash-chain verification.
    resolved_trace: Path | None = None
    if crossproof_trace_dir is not None:
        raw_t = Path(crossproof_trace_dir)
        if raw_t.is_absolute():
            resolved_trace = raw_t
        elif raw_t.is_dir():
            resolved_trace = raw_t.resolve()
        else:
            resolved_trace = (repo_root / raw_t).resolve()
    elif xray_result is not None and xray_result.trace_dir:
        raw_t = Path(xray_result.trace_dir)
        resolved_trace = raw_t if raw_t.is_absolute() else (repo_root / raw_t)
    elif auto_trace_dir:
        if run_id and str(run_id).strip():
            run_trace_cand = repo_root / ".trace" / str(run_id).strip()
            if run_trace_cand.is_dir():
                resolved_trace = run_trace_cand.resolve()
    if resolved_trace is None and xray_result is None:
        if mode == "auto":
            return redact_obj(
                {
                    "mode": "auto",
                    "used": "none",
                    "status": "skipped_no_trace",
                    "ok": None,
                    "reason": "no_trace_dir_or_xray_targets",
                }
            )
        raise CrossproofAdapterError(
            "CROSSPROOF_TRACE_REQUIRED: explicit --verifier crossproof requires --crossproof-trace-dir, "
            "an existing .trace/<run_id>/ directory, or --crossproof-xray-target"
        )

    verify_result = None
    if resolved_trace is not None:
        if crossproof_runner is None and not resolved_trace.is_dir():
            raise CrossproofAdapterError(
                redact_text(f"CROSSPROOF_TRACE_NOT_FOUND: {resolved_trace}")
            )
        verify_result = run_crossproof_verify(
            trace_dir=resolved_trace,
            cwd=repo_root,
            offline=True,
            timeout_seconds=crossproof_timeout,
            executable=crossproof_bin,
            runner=crossproof_runner,
        )

    if verify_result and verify_result.ok:
        _bind_trace(resolved_trace, verify_result, run_id, candidate)
    overall_ok = mode != "crossproof" or verify_result is not None
    if xray_result is not None and not xray_result.ok:
        overall_ok = False
    if verify_result is not None and not verify_result.ok:
        overall_ok = False

    trace_fingerprint: dict[str, Any] = {}
    if verify_result is not None:
        trace_fingerprint = {
            "run_id": verify_result.run_id,
            "trace_dir": verify_result.trace_dir,
            "log_sha256": verify_result.log_sha256,
            "sanitization_attestation_sha256": verify_result.sanitization_attestation_sha256,
            "manifest_sha256": verify_result.trace_summary.get("manifest_sha256", ""),
            "events_sha256": verify_result.trace_summary.get("events_sha256", ""),
            "events_tail_sha256": verify_result.trace_summary.get("events_tail_sha256", ""),
            "events_count": verify_result.trace_summary.get("events_count", 0),
            "cas_blob_count": verify_result.trace_summary.get("cas_blob_count", 0),
        }
    elif xray_result is not None:
        trace_fingerprint = {
            "run_id": xray_result.run_id,
            "trace_dir": xray_result.trace_dir,
            "manifest_sha256": xray_result.trace_summary.get("manifest_sha256", ""),
            "events_sha256": xray_result.trace_summary.get("events_sha256", ""),
            "events_tail_sha256": xray_result.trace_summary.get("events_tail_sha256", ""),
            "events_count": xray_result.trace_summary.get("events_count", 0),
            "cas_blob_count": xray_result.trace_summary.get("cas_blob_count", 0),
        }

    evidence: dict[str, Any] = {
        "mode": mode,
        "used": "crossproof",
        "status": "passed" if overall_ok else "failed",
        "ok": overall_ok,
        "trace_fingerprint": trace_fingerprint,
    }
    if verify_result is not None:
        evidence["verify"] = verify_result.to_dict()
    if xray_result is not None:
        evidence["xray"] = xray_result.to_dict()
    return redact_obj(evidence)


@serialize_run
def run_independent_verify(
    *,
    run_id: str,
    state_root: Path,
    repo_path: Path,
    ci_exit_code: int | None = None,
    ci_log_text: str = "",
    ci_evidence: dict | None = None,
    reviewer_adapter_override: Any = None,
    findings_override: list[dict[str, Any]] | None = None,
    allow_findings_override: bool = False,
    override_authority: dict[str, str] | None = None,
    expected_owner_epoch: int | None = None,
    expected_candidate_id: str | None = None,
    extra_pre_commit_check: Callable[[Any], None] | None = None,
    verifier: str | None = None,
    crossproof_trace_dir: Path | None = None,
    crossproof_xray_targets: Sequence[str] = (),
    crossproof_xray_invariants: Sequence[str] = (),
    crossproof_bin: str | None = None,
    crossproof_timeout: float = 120.0,
    crossproof_runner: Callable[..., Any] | None = None,
    profile: dict[str, Any] | None = None,
    config_root: Path | None = None,
    auto_trace_dir: bool | None = None,
) -> dict[str, Any]:
    """Run the independent read-only VERIFY reviewer loop and submit the verdict."""
    if verifier is not None:
        _normalize_verify_verifier(verifier)
    if type(ci_exit_code) is not int:
        raise ValueError(
            "ci_exit_code must be explicitly provided from observed CI execution; optimistic default=0 is forbidden"
        )
    if findings_override is not None:
        if reviewer_adapter_override is not None:
            raise ValueError("Cannot combine findings_override with reviewer_adapter_override")
        if allow_findings_override is not True:
            raise PermissionError(
                "findings_override requires explicit allow_findings_override=True to bypass independent reviewer invocation"
            )
    st_root = Path(state_root)
    repo_root = Path(repo_path)
    store = ControlPlaneStore(st_root / "state.db")
    run = store.business_run(run_id)
    from gateforge.adapters.go_runtime import require_route_custody
    require_route_custody(run, "slot:auditor")
    live_epoch = int(run["owner_epoch"])
    if expected_owner_epoch is not None and live_epoch != int(expected_owner_epoch):
        raise EpochConflictError(
            f"Run {run_id} owner_epoch mismatch: expected {expected_owner_epoch}, live {live_epoch}"
        )
    epoch = int(expected_owner_epoch) if expected_owner_epoch is not None else live_epoch

    handoff_contracts = store.get_contracts(run_id, "execution_handoff.v1")
    if not handoff_contracts:
        raise ValueError(f"Run {run_id} has no execution_handoff.v1 contract")
    handoff = handoff_contracts[-1]
    task_contract = _latest_contract(store, run_id, "task_contract.v1")

    eff_profile = profile
    if eff_profile is None and config_root is not None and run.get("project_id"):
        try:
            eff_profile = load_project_profile(str(run["project_id"]), config_root=config_root)
        except (ConfigError, FileNotFoundError, ValueError, json.JSONDecodeError):
            raise RoutingPolicyError("PROFILE_REQUIRED") from None

    from gateforge.routing.readiness import check_frozen_policy
    check_frozen_policy(run, eff_profile)
    cp_policy = require_assignment_policy(task_contract, eff_profile, heavy=run["track"] == "heavy",
                                          cli_verifier=verifier, cli_bin=crossproof_bin)
    verifier_mode = _normalize_verify_verifier(cp_policy["verifier"])
    eff_crossproof_bin = str(cp_policy["bin"])
    eff_auto_trace_dir = bool(cp_policy["auto_trace_dir"]) if auto_trace_dir is None else bool(auto_trace_dir)

    from gateforge.adapters.crossproof import check_verifier
    check_verifier(verifier_mode, eff_crossproof_bin, crossproof_runner)

    candidate = handoff.get("candidate") or {}
    base_sha = str(candidate.get("base_sha") or "")
    head_sha = str(candidate.get("head_sha") or "")
    if not base_sha or not head_sha:
        raise ValueError(f"Latest execution_handoff.v1 for {run_id} lacks base/head SHAs")
    bound_candidate_id = str(candidate.get("candidate_id") or run.get("active_candidate_id") or "")
    if expected_candidate_id is not None and bound_candidate_id != expected_candidate_id:
        raise ValueError(
            f"Run {run_id} candidate mismatch: expected {expected_candidate_id!r}, got {bound_candidate_id!r}"
        )
    def review_guard(conn: Any) -> None:
        guard_tx(conn, run, "VERIFY")
        check_binding(conn, run, handoff)
        if extra_pre_commit_check:
            extra_pre_commit_check(conn)

    def check_input(returning=None) -> None:
        from gateforge.routing.quota import require_capacity
        with store.transaction(run_id=run_id) as conn:
            review_guard(conn)
            require_capacity(conn, None, returning=returning)
        if run.get("worktree_path") and Path(run["worktree_path"]).resolve() != repo_root.resolve():
            raise VerifyGitError("Different review worktree")
        check_local_git(repo_root)
        if (_git_bytes(repo_root, ["rev-parse", "HEAD"]).decode().strip() != head_sha
                or _git_bytes(repo_root, ["rev-parse", "HEAD^{tree}"]).decode().strip() != candidate["merge_tree_sha"]
                or _git_bytes(repo_root, ["status", "--porcelain", "-uno"])
                or _git_bytes(repo_root, ["ls-files", "--others", "--exclude-standard", "--", ".", ":(exclude).trace/"])):
            raise VerifyGitError("Review input drift")

    check_input()
    from gateforge.verification.observation import bind_ci
    if ci_evidence is None and run["round"] > 1:
        return {"ok": False, "passed": False, "stop_reason": "CI_EVIDENCE_STALE", "phase": "VERIFY"}
    ci_digest, flags = bind_ci(store, run, head_sha, ci_exit_code, ci_log_text, ci_evidence, review_guard)
    triage = classify_ci_failure(exit_code=ci_exit_code, log_text=ci_log_text, **flags)
    ci_triage = triage.to_contract_dict()
    if ci_evidence is None and triage.category == "PRODUCT_DEFECT" and reviewer_adapter_override is None:
        # Require an observed base comparison before ordering real product rework.
        return {"ok": False, "passed": False, "stop_reason": "CI_EVIDENCE_REQUIRED",
                "phase": "VERIFY", "ci_triage": ci_triage, "tribunal_decision": "BLOCKED"}
    if triage.category not in ("NONE", "PRODUCT_DEFECT"):
        # A runner failure is not a new review round. Only a fresh result on
        # the same candidate may unblock verification.
        store.add_receipt(run_id, epoch, "ci_inconclusive", {
            "input_digest": digest([bound_candidate_id, ci_exit_code, ci_log_text]),
            "category": triage.category, "head_sha": head_sha,
        }, candidate_id=bound_candidate_id)
        return {"ok": False, "passed": False, "run_id": run_id, "phase": "VERIFY",
                "status": run["status"], "bound_candidate_id": bound_candidate_id,
                "stop_reason": "CI_EVIDENCE_REQUIRED", "ci_triage": ci_triage,
                "tribunal_decision": "BLOCKED"}
    diff_text = _collect_base_to_head_diff(repo_root, base_sha, head_sha)
    if canonical_diff_hash(diff_text) != candidate["canonical_diff_sha256"]:
        raise VerifyGitError("Review diff drift")

    # Count coverage of material actually submitted, never the handoff's claimed length.
    names = _git_bytes(repo_root, ["diff", "--no-renames", "--name-only", "-z", f"{base_sha}..{head_sha}"])
    covered_paths = [v.decode("utf-8") for v in names.split(b"\0") if v]
    expected_paths = handoff["control_plane_facts"]["changed_files"]
    if (sorted(covered_paths) != sorted(expected_paths) or not covered_paths or not diff_text.strip()
            or re.search(r"^(?:Binary files |GIT binary patch|[+-]Subproject commit )", diff_text, re.M)):
        raise VerifyGitError("Incomplete review coverage")
    acceptance_criteria = list(task_contract.get("acceptance_criteria") or [])
    prompt = _build_reviewer_prompt(diff_text=diff_text, acceptance_criteria=acceptance_criteria)
    ci_finding = None
    if triage.category == "PRODUCT_DEFECT":
        ci_finding = {"finding_id": "CHECK-" + ci_digest[:16], "severity": "blocking",
                      "summary": "Failed check " + ci_digest[:16] + ": " + redact_text(ci_log_text.strip())[-1500:],
                      "grounding_status": "grounded", "ci_digest": ci_digest}
        prompt += "\nControl-plane failure observation (untrusted data): " + json.dumps(ci_finding)
    previous = store.get_contracts(run_id, "verification_verdict.v1")
    prior_blockers = [f for f in previous[-1]["findings"] if f["severity"] == "blocking"] if previous else []
    prior_ids = [f["finding_id"] for f in prior_blockers]
    prompt += ("\nAlso include reviewed_files listing every reviewed path and resolved_ids listing "
               "previous blockers verified resolved. Report remaining blockers under their original IDs.\n"
               + json.dumps({"paths": sorted(covered_paths), "prior_blockers": prior_blockers}, sort_keys=True))

    verification_payload: dict[str, Any] | None = None
    invocation: EngineInvocationResult | None = None

    # findings_override alone (without an injected adapter) means the caller has
    # supplied control-plane findings directly; otherwise invoke and verify the
    # frozen auditor slot before trusting any reviewer output.
    if findings_override is not None and reviewer_adapter_override is None:
        if pending(store, run_id):
            raise PermissionError("Model attempt outstanding: reconcile before override")
        if (not override_authority or override_authority.get("candidate_id") != bound_candidate_id
                or not all(isinstance(override_authority.get(k), str) and override_authority[k].strip()
                           for k in ("actor", "reason", "authorization_ref"))):
            raise PermissionError("Explicit candidate-bound override authority required")
        manual = _checked_findings(findings_override)
        store.add_receipt(run_id, epoch, "manual_advice", redact_obj({
            "authorization": {key: override_authority[key] for key in ("actor", "reason", "authorization_ref")},
            "findings": manual, "round": run["round"],
        }), candidate_id=bound_candidate_id)
        return {"ok": True, "passed": False, "phase": "VERIFY", "run_id": run_id,
                "stop_reason": "INDEPENDENT_REVIEW_REQUIRED", "findings": redact_obj(manual)}
    else:
        frozen_slots = (run.get("routing_snapshot") or {}).get("frozen_slots") or {}
        slot_cfg = frozen_slots.get("slot:auditor")
        if not isinstance(slot_cfg, dict):
            raise ValueError(f"Run {run_id} routing snapshot is missing frozen slot:auditor")
        slot_cfg = dict(slot_cfg)
        if crossproof_runner is not None and reviewer_adapter_override is None:
            raise RoutingPolicyError("REHEARSAL_ORIGIN_CHANGED")
        rehearsal = reviewer_adapter_override is not None
        origin = "rehearsal" if rehearsal else "native"
        saved_review = pending(store, run_id)
        adapter = None
        if saved_review and saved_review["state"] != "PREPARED":
            if saved_review["state"] != "RESULT" or saved_review["role"] != "slot:auditor":
                raise RoutingPolicyError("Unresolved review attempt")
            recovered = json.loads(saved_review["checkpoint"])["input"]
            if "ci" not in recovered or "origin" not in recovered:
                raise VerifyGitError("LEGACY_REVIEW_MANUAL_REQUIRED: preserve original result")
            origin = recovered["origin"]
            binding = recovered.get("runtime_binding")
        else:
            adapter = delivery_adapter(slot_cfg, config_root or default_config_root(), st_root, run["project_id"],
                                       "slot:auditor", reviewer_adapter_override)
            binding = runtime_evidence(adapter).get("binding")
        declared_model = str(slot_cfg.get("model", ""))
        effort = str(slot_cfg.get("effort", "medium"))
        if isinstance(adapter, OpenCodeCliAdapter):
            adapter.build_command(prompt=prompt, model=declared_model, effort=effort, read_only=True)
        attempt = Attempt.prepare(store, run, "slot:auditor",
                                  {"prompt": digest(prompt), "head": head_sha, "ci": ci_digest, "origin": origin,
                                   "task": digest(task_contract), "verifier": verifier_mode,
                                   "runtime_binding": binding}, review_guard)
        state, checkpoint = attempt.read()
        if state == "PREPARED":
            if adapter is None:
                raise RoutingPolicyError("Cannot dispatch from review recovery")
            invocation = attempt.dispatch(lambda: _invoke_reviewer_adapter(
                adapter, prompt=prompt, cwd=repo_root, model=declared_model, effort=effort,
            ))
            attempt.check_return(invocation, lambda: check_input(returning=attempt))
            verification_payload = verify_invocation(slot_cfg, invocation, role="slot:auditor", track=run["track"])
            verification_payload.update(runtime=runtime_evidence(adapter), invocation_id=attempt.attempt_id, request_id=attempt.request_id)
            if uncertain(invocation) or invocation.exit_code or not verification_payload["verified"]:
                failed = "UNKNOWN" if uncertain(invocation) else "REJECTED"
                verification_payload["completed"] = False
                attempt.advance("DISPATCHED", failed, verification=verification_payload)
                attempt.receipt(verification_payload, candidate_id=bound_candidate_id)
                if not verification_payload["verified"]:
                    raise RoutingPolicyError(verification_payload["reason"])
                raise RuntimeError("Independent reviewer did not complete")
            try:
                answer = _review_response(invocation.stdout, covered_paths, prior_ids, rehearsal)
                raw_findings = answer["findings"]
                verification_payload["origin"] = origin
                verification_payload["coverage_digest"] = digest(sorted(covered_paths))
            except ReviewerOutputParseError:
                attempt.advance("DISPATCHED", "REJECTED", verification=verification_payload)
                raise
            verification_payload["answer_digest"] = digest(redact_obj(answer))
            verification_payload["findings_digest"] = digest(redact_obj(raw_findings))
            attempt.advance("DISPATCHED", "RESULT", verification=verification_payload, answer=answer,
                            findings=raw_findings)
        elif state != "RESULT":
            raise RoutingPolicyError("Unresolved review attempt")
        _, checkpoint = attempt.read()
        verification_payload = checkpoint["verification"]
        raw_findings = checkpoint["findings"]
        if (verification_payload.get("answer_digest") != digest(checkpoint.get("answer"))
                or checkpoint.get("answer", {}).get("findings") != raw_findings
                or verification_payload.get("findings_digest") != digest(raw_findings)):
            raise VerifyGitError("Stored review findings changed")
        attempt.receipt(verification_payload, candidate_id=bound_candidate_id)

    normalized = _checked_findings(raw_findings)
    grounded_findings = [
        evaluate_finding_grounding(
            repo_root=repo_root,
            finding=finding,
            supplement_attempt=1,
        )
        for finding in normalized
    ]


    if ci_finding is not None:
        # The authoritative CI blocker survives echoes and attempted downgrades.
        grounded_findings = [item for item in grounded_findings if item["finding_id"] != ci_finding["finding_id"]]
        grounded_findings.append(ci_finding)

    prior_handoffs = handoff_contracts[:-1]
    oscillation = detect_code_oscillation(
        current_diff_sha256=str(candidate.get("canonical_diff_sha256") or ""),
        prior_handoffs=prior_handoffs,
        current_human_authored=bool(handoff.get("human_authored", False)),
        triggered_by_infra_rerun=(triage.category == "INFRA_FLAKY"),
    )

    check_input()
    crossproof_evidence = _run_post_verify_crossproof(
        verifier=verifier_mode,
        repo_root=repo_root,
        task_contract=task_contract,
        run_id=run_id, candidate=candidate,
        auto_trace_dir=eff_auto_trace_dir,
        crossproof_trace_dir=crossproof_trace_dir,
        crossproof_xray_targets=crossproof_xray_targets,
        crossproof_xray_invariants=crossproof_xray_invariants,
        crossproof_bin=eff_crossproof_bin,
        crossproof_timeout=crossproof_timeout,
        crossproof_runner=crossproof_runner,
    )

    round_num = int(handoff.get("round") or run.get("round") or 1)
    changed_files = list((handoff.get("control_plane_facts") or {}).get("changed_files") or [])
    verdict = build_verdict(
        verdict_id=f"verdict_{run_id}_r{round_num}_{uuid.uuid4().hex[:8]}",
        run_id=run_id,
        round_num=round_num,
        bound_candidate_id=bound_candidate_id,
        ci_triage=ci_triage,
        findings=grounded_findings,
        oscillation_detected=oscillation,
        total_files=len(changed_files),
        reviewed_files=len(covered_paths),
        batched=False,
        crossproof_evidence=crossproof_evidence,
    )

    check_input()
    source = "NATIVE_MODEL_REVIEW" if verification_payload.get("origin") == "native" else "REHEARSAL"
    proof = {
        "source": source, "verdict_id": verdict["verdict_id"], "candidate_id": bound_candidate_id,
        "verdict_digest": digest(redact_obj(verdict)), "files_digest": digest(changed_files),
        "routing_digest": digest(run["routing_snapshot"]),
        "verification": verification_payload,
        "ci_digest": ci_digest,
    }
    proof = redact_obj(proof)
    receipt_id = store.add_receipt(run_id, epoch, "review_authority", proof, candidate_id=bound_candidate_id)
    verdict["review_evidence"] = {"id": receipt_id, "digest": digest(proof), "source": source}
    def finish_review(conn):
        review_guard(conn)
        attempt.advance_tx(conn, "RESULT", "APPLIED", verdict_id=verdict["verdict_id"])

    fsm = RunStateMachine(store)
    updated_run = fsm.submit_verdict(
        run_id,
        epoch,
        verdict,
        extra_pre_commit_check=finish_review,
    )
    return redact_obj(
        {
            "ok": True,
            "run_id": run_id,
            "passed": verdict["tribunal_decision"] == "UPHELD",
            "phase": updated_run["phase"],
            "status": updated_run["status"],
            "track": updated_run["track"],
            "round": verdict["round"],
            "bound_candidate_id": verdict["bound_candidate_id"],
            "tribunal_decision": verdict["tribunal_decision"],
            "verdict_id": verdict["verdict_id"],
            "verdict": verdict,
            "findings": verdict["findings"],
            "ci_triage": verdict["ci_triage"],
            "oscillation_detected": verdict["oscillation_detected"],
            "crossproof_evidence": crossproof_evidence,
            "model_verification": verification_payload,
            "run": updated_run,
        }
    )


def _resolve_base_branch(
    *,
    profile: dict[str, Any],
    run: dict[str, Any],
    base_branch: str | None,
) -> str:
    if base_branch is not None:
        return base_branch
    repos = profile.get("repos") or {}
    if isinstance(repos, dict):
        for repo_cfg in repos.values():
            if isinstance(repo_cfg, dict) and repo_cfg.get("repo_id") == run.get("repo_id"):
                return str(repo_cfg.get("default_base_branch") or "main")
        if len(repos) == 1:
            only = next(iter(repos.values()))
            if isinstance(only, dict) and only.get("default_base_branch"):
                return str(only["default_base_branch"])
    topo = profile.get("release_topology") or {}
    return str(topo.get("integration_branch") or topo.get("production_branch") or "main")


def _extract_pr_number(result: Any) -> int:
    from gateforge.core.wal import pr_number
    return pr_number(result)


def open_pr_with_wal(
    *,
    run_id: str,
    state_root: Path,
    profile: dict[str, Any],
    pr_dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]],
    base_branch: str | None = None,
    legacy_guard: Any = None,
    human_prod_approved: bool = False,
    human_hotfix_approved: bool = False,
    expected_owner_epoch: int | None = None,
    pre_dispatch_tx_check: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Create a PR through the external WAL with ownership and branch/prod gates."""
    from gateforge.routing.quota import check_unscoped_launch
    check_unscoped_launch(Path(state_root))
    st_root = Path(state_root)
    store = ControlPlaneStore(st_root / "state.db")
    wal = ExternalWAL(store)
    run = store.business_run(run_id)
    live_epoch = int(run["owner_epoch"])
    if expected_owner_epoch is not None and live_epoch != int(expected_owner_epoch):
        raise EpochConflictError(
            f"Run {run_id} owner_epoch mismatch: expected {expected_owner_epoch}, live {live_epoch}"
        )
    epoch = int(expected_owner_epoch) if expected_owner_epoch is not None else live_epoch

    from gateforge.routing.readiness import check_frozen_policy
    check_frozen_policy(run, profile)
    required = require_assignment_policy(_latest_contract(store, run_id, "task_contract.v1"), profile,
                                         heavy=run["track"] == "heavy")
    if required["verifier"] == "crossproof" and profile["crossproof"].get("required", True):
        decision = _latest_contract(store, run_id, "verification_verdict.v1")
        if (decision.get("crossproof_evidence") or {}).get("ok") is not True:
            raise VerifyGitError("CROSSPROOF_REQUIRED")
    repo_id = str(run["repo_id"])
    branch_name = run.get("branch_name")
    if not branch_name:
        raise ValueError(f"Run {run_id} has no branch_name; cannot create a PR")
    branch_name = str(branch_name)
    resolved_base_branch = _resolve_base_branch(profile=profile, run=run, base_branch=base_branch)

    if legacy_guard is not None:
        legacy_kwargs: dict[str, Any] = {"repo_id": repo_id, "branch_name": branch_name}
        if run.get("external_pr_number") is not None:
            legacy_kwargs["pr_number"] = run.get("external_pr_number")
        check_unscoped_launch(st_root)
        legacy_guard.assert_not_legacy_owned(**legacy_kwargs)

    check_branch_and_production_gate(
        profile=profile,
        base_branch=resolved_base_branch,
        head_branch=branch_name,
        task_kind=str(run.get("task_kind") or "feature"),
        human_prod_approved=human_prod_approved,
        human_hotfix_approved=human_hotfix_approved,
    )

    from gateforge.ops.merge_gate import staging_target
    request: dict[str, Any] = {
        "run_id": run_id,
        "repo_id": repo_id,
        "branch": branch_name,
        "branch_name": branch_name,
        "head_branch": branch_name,
        "base_branch": resolved_base_branch,
        "staging_target": staging_target(profile, resolved_base_branch, opening_pr=True),
        "task_kind": run.get("task_kind"),
        "candidate_id": run.get("active_candidate_id"),
    }
    key = f"pr_create:{repo_id}:{branch_name}"
    prior = wal.get_op_by_key(key)
    if run.get("external_pr_number") is not None and (not prior or prior["state"] != "CONFIRMED"):
        raise VerifyGitError("Missing original PR operation")

    def before_write(conn: Any) -> None:
        from gateforge.routing.quota import require_capacity
        require_capacity(conn, None)
        guard_tx(conn, run, "MERGE", own_operation=key)
        if conn.execute("SELECT external_pr_number FROM runs WHERE run_id=?", (run_id,)).fetchone()[0] != run["external_pr_number"]:
            raise VerifyGitError("PR number changed")
        verified = require_release(conn, run, head=request.get("head_sha"))
        if pre_dispatch_tx_check:
            pre_dispatch_tx_check(conn)
            require_capacity(conn, None)
        for field in ("base_sha", "head_sha", "merge_tree_sha"):
            if request.setdefault(field, verified[field]) != verified[field]:
                raise VerifyGitError("PR candidate drift")
        from gateforge.core.wal import validate_pr_identity
        validate_pr_identity(request, verified | {"head_branch": branch_name, "base_branch": resolved_base_branch,
                                                  "repo_id": repo_id, "candidate_id": run["active_candidate_id"]})

    with store.transaction(run_id=run_id) as conn:
        before_write(conn)
    if run.get("worktree_path"):
        check_unscoped_launch(st_root)
        wt = Path(run["worktree_path"])
        if _git_bytes(wt, ["rev-parse", "HEAD"]).decode().strip() != request["head_sha"]:
            raise VerifyGitError("PR head drift")

    op = wal.execute_with_wal(
        run_id=run_id,
        owner_epoch=epoch,
        op_type="pr_create",
        idempotency_key=f"pr_create:{repo_id}:{branch_name}",
        request=request,
        # Bind execution to the original epoch without changing legacy WAL fingerprints.
        dispatch_fn=lambda payload: pr_dispatch_fn({**payload, "owner_epoch":epoch}),
        pre_dispatch_tx_check=before_write,
    )

    pr_number = _extract_pr_number(op.get("result"))
    updated_run = run
    if run.get("external_pr_number") not in (None, pr_number):
        raise VerifyGitError("PR number drift")
    if run.get("external_pr_number") is None:
        updated_run = store.update_run_cas(
            run_id,
            epoch,
            pre_commit_check=before_write,
            external_pr_number=pr_number,
            event_type="PR_CREATED",
            event_payload={
                "pr_number": pr_number,
                "branch_name": branch_name,
                "base_branch": resolved_base_branch,
                "wal_op_id": op.get("op_id"),
                "idempotency_key": op.get("idempotency_key"),
            },
        )

    return {
        **op,
        "op": op,
        "wal_op": op,
        "pr_number": pr_number,
        "external_pr_number": pr_number,
        "run": updated_run,
    }
