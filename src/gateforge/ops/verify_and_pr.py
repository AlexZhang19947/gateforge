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
from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.core.fsm import RunStateMachine, check_branch_and_production_gate
from gateforge.core.store import ControlPlaneStore
from gateforge.core.wal import ExternalWAL
from gateforge.ops.orchestrator import select_adapter_for_slot
from gateforge.routing.policy import RoutingPolicyError, verify_actual_model
from gateforge.verification.grounding import evaluate_finding_grounding
from gateforge.verification.triage import classify_ci_failure
from gateforge.verification.tribunal import build_verdict, detect_code_oscillation


class VerifyGitError(RuntimeError):
    """Raised when the control-plane git diff for base..head cannot be computed."""


class ReviewerOutputParseError(ValueError):
    """Raised when independent reviewer output is empty or unparseable (fail-closed)."""


def _git_bytes(repo_path: Path, args: list[str]) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise VerifyGitError(f"git {' '.join(args)} failed: {stderr}")
    return proc.stdout


def _collect_base_to_head_diff(repo_path: Path, base_sha: str, head_sha: str) -> str:
    diff_bytes = _git_bytes(repo_path, ["diff", f"{base_sha}..{head_sha}"])
    return diff_bytes.decode("utf-8", errors="replace")


def _build_reviewer_prompt(*, diff_text: str, acceptance_criteria: list[dict[str, Any]]) -> str:
    """Build a reviewer prompt containing only acceptance criteria and the base..head diff."""
    ac_json = json.dumps(acceptance_criteria, indent=2, sort_keys=True, ensure_ascii=False)
    return (
        "You are an independent read-only code reviewer.\n"
        "Review the change strictly against the acceptance criteria below.\n"
        "Return ONLY a JSON object of the form "
        '{"findings": [{"finding_id": "...", "severity": "blocking|warning|info", '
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


def _coerce_findings(parsed: Any) -> list[dict[str, Any]] | None:
    if isinstance(parsed, dict):
        findings = parsed.get("findings")
        if isinstance(findings, list) and all(isinstance(f, dict) for f in findings):
            return [dict(f) for f in findings]
        return None
    if isinstance(parsed, list) and all(isinstance(f, dict) for f in parsed):
        return [dict(f) for f in parsed]
    return None


def _parse_findings_from_stdout(stdout: str) -> list[dict[str, Any]]:
    """Extract a findings list from pure JSON, fenced JSON, or a top-level findings object in prose.

    Fails closed (raises ReviewerOutputParseError) on blank, truncated, malformed, or
    unrelated JSON output so a crashed or malformed reviewer can never be mistaken for zero findings.
    """
    text = (stdout or "").strip()
    if not text:
        raise ReviewerOutputParseError("Reviewer produced empty output; failing closed")

    # If the output begins as JSON, it must parse completely as a valid findings payload.
    # Never descend into truncated JSON or fenced blocks embedded inside JSON strings.
    if text[0] in "{[":
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ReviewerOutputParseError(
                "Reviewer produced truncated or malformed JSON output; failing closed"
            ) from exc
        findings = _coerce_findings(parsed)
        if findings is not None:
            return findings
        raise ReviewerOutputParseError(
            "Reviewer JSON output is missing a valid findings list; failing closed"
        )

    # Check explicit line-anchored markdown fenced blocks first (must parse cleanly as complete JSON).
    # Anchoring to line boundaries prevents matching backticks embedded inside JSON strings.
    for match in re.finditer(
        r"^[ \t]*```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```[ \t]*\r?$",
        text,
        re.DOTALL | re.IGNORECASE | re.MULTILINE,
    ):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            parsed = json.loads(block)
        except (json.JSONDecodeError, ValueError):
            continue
        findings = _coerce_findings(parsed)
        if findings is not None:
            return findings

    # Fallback for prose wrapping a top-level {"findings": [...]} object.
    # Respect both '[' and '{' top-level JSON boundaries so we never descend into arrays,
    # truncated JSON documents, or unrelated objects, while ignoring prose tags like "[review]".
    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch not in "{[":
            idx += 1
            continue
        try:
            parsed, end_idx = decoder.raw_decode(text, idx)
        except (json.JSONDecodeError, ValueError):
            if ch == "[":
                # Only skip an explicitly closed prose tag like "[review]" or "[INFO]"
                # (contains no JSON delimiters ',', '{', '[', '"').
                tag_match = re.match(r"^\[[A-Za-z0-9_.\- /:]+\]", text[idx:])
                if tag_match is not None:
                    idx += tag_match.end()
                    continue
            raise ReviewerOutputParseError(
                "Reviewer output contains truncated or malformed JSON; failing closed"
            )
        if isinstance(parsed, dict) and "findings" in parsed:
            findings = _coerce_findings(parsed)
            if findings is not None:
                return findings
        idx = max(end_idx, idx + 1)

    raise ReviewerOutputParseError(
        "Reviewer output could not be parsed as valid findings JSON; failing closed"
    )


def _normalize_finding(raw: dict[str, Any], idx: int) -> dict[str, Any]:
    finding = dict(raw)
    if not finding.get("finding_id"):
        if finding.get("id") is not None:
            finding["finding_id"] = str(finding["id"])
        else:
            finding["finding_id"] = f"F-{idx + 1}"
    if not finding.get("severity"):
        finding["severity"] = "warning"
    if not finding.get("summary"):
        for key in ("message", "description", "title"):
            value = finding.get(key)
            if isinstance(value, str) and value.strip():
                finding["summary"] = value
                break
    return finding


def _latest_contract(store: ControlPlaneStore, run_id: str, schema_version: str) -> dict[str, Any]:
    contracts = store.get_contracts(run_id, schema_version)
    if not contracts:
        raise ValueError(f"Run {run_id} has no {schema_version} contract")
    return contracts[-1]


def run_independent_verify(
    *,
    run_id: str,
    state_root: Path,
    repo_path: Path,
    ci_exit_code: int | None = None,
    ci_log_text: str = "",
    reviewer_adapter_override: Any = None,
    findings_override: list[dict[str, Any]] | None = None,
    allow_findings_override: bool = False,
    expected_owner_epoch: int | None = None,
    expected_candidate_id: str | None = None,
    extra_pre_commit_check: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Run the independent read-only VERIFY reviewer loop and submit the verdict."""
    if ci_exit_code is None or isinstance(ci_exit_code, bool):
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
    run = store.get_run(run_id)
    live_epoch = int(run["owner_epoch"])
    if expected_owner_epoch is not None and live_epoch != int(expected_owner_epoch):
        from gateforge.core.store import EpochConflictError

        raise EpochConflictError(
            f"Run {run_id} owner_epoch mismatch: expected {expected_owner_epoch}, live {live_epoch}"
        )
    epoch = int(expected_owner_epoch) if expected_owner_epoch is not None else live_epoch

    handoff_contracts = store.get_contracts(run_id, "execution_handoff.v1")
    if not handoff_contracts:
        raise ValueError(f"Run {run_id} has no execution_handoff.v1 contract")
    handoff = handoff_contracts[-1]
    task_contract = _latest_contract(store, run_id, "task_contract.v1")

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
    diff_text = _collect_base_to_head_diff(repo_root, base_sha, head_sha)

    acceptance_criteria = list(task_contract.get("acceptance_criteria") or [])
    prompt = _build_reviewer_prompt(diff_text=diff_text, acceptance_criteria=acceptance_criteria)

    verification_payload: dict[str, Any] | None = None
    invocation: EngineInvocationResult | None = None

    # findings_override alone (without an injected adapter) means the caller has
    # supplied control-plane findings directly; otherwise invoke and verify the
    # frozen auditor slot before trusting any reviewer output.
    if findings_override is not None and reviewer_adapter_override is None:
        raw_findings = [dict(f) for f in findings_override]
    else:
        frozen_slots = (run.get("routing_snapshot") or {}).get("frozen_slots") or {}
        slot_cfg = frozen_slots.get("slot:auditor")
        if not isinstance(slot_cfg, dict):
            raise ValueError(f"Run {run_id} routing snapshot is missing frozen slot:auditor")
        slot_cfg = dict(slot_cfg)
        adapter = (
            reviewer_adapter_override
            if reviewer_adapter_override is not None
            else select_adapter_for_slot(slot_cfg)
        )
        declared_model = str(slot_cfg.get("model", ""))
        effort = str(slot_cfg.get("effort", "medium"))
        invocation = _invoke_reviewer_adapter(
            adapter,
            prompt=prompt,
            cwd=repo_root,
            model=declared_model,
            effort=effort,
        )

        try:
            verification = verify_actual_model(
                declared_model=declared_model,
                actual_model=invocation.actual_model,
                track=str(run["track"]),
            )
        except RoutingPolicyError as exc:
            store.add_receipt(
                run_id,
                epoch,
                "model_verification",
                {
                    "slot": "slot:auditor",
                    "declared_model": declared_model,
                    "actual_model": invocation.actual_model,
                    "verified": False,
                    "reason": str(exc),
                    "track": run["track"],
                },
            )
            raise

        verification_payload = {
            "slot": "slot:auditor",
            "declared_model": verification.declared_model,
            "actual_model": verification.actual_model,
            "verified": bool(verification.verified),
            "reason": verification.reason,
            "track": run["track"],
        }
        store.add_receipt(run_id, epoch, "model_verification", verification_payload)
        if not verification.verified:
            raise RoutingPolicyError(f"MODEL_VERIFICATION_FAILED_CLOSED: {verification.reason}")

        if getattr(invocation, "timed_out", False):
            raise RuntimeError(
                f"Independent reviewer timed out (exit_code={invocation.exit_code}); failing closed"
            )
        if invocation.exit_code != 0:
            raise RuntimeError(
                f"Independent reviewer exited with code {invocation.exit_code}: {invocation.stderr.strip()[:200]}"
            )

        raw_findings = _parse_findings_from_stdout(invocation.stdout)

    normalized = [_normalize_finding(f, idx) for idx, f in enumerate(raw_findings)]
    grounded_findings = [
        evaluate_finding_grounding(
            repo_root=repo_root,
            finding=finding,
            supplement_attempt=1,
        )
        for finding in normalized
    ]

    triage = classify_ci_failure(exit_code=ci_exit_code, log_text=ci_log_text)
    ci_triage = triage.to_contract_dict()

    prior_handoffs = handoff_contracts[:-1]
    oscillation = detect_code_oscillation(
        current_diff_sha256=str(candidate.get("canonical_diff_sha256") or ""),
        prior_handoffs=prior_handoffs,
        current_human_authored=bool(handoff.get("human_authored", False)),
        triggered_by_infra_rerun=(triage.category == "INFRA_FLAKY"),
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
        reviewed_files=len(changed_files),
        batched=False,
    )

    fsm = RunStateMachine(store)
    updated_run = fsm.submit_verdict(
        run_id,
        epoch,
        verdict,
        extra_pre_commit_check=extra_pre_commit_check,
    )
    return {
        "ok": True,
        "run_id": run_id,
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
        "model_verification": verification_payload,
        "run": updated_run,
    }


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


def _extract_pr_number(result: Any) -> int | None:
    if isinstance(result, bool):
        return None
    if isinstance(result, int):
        return result
    if isinstance(result, str) and result.strip().isdigit():
        return int(result.strip())
    if isinstance(result, dict):
        for key in ("pr_number", "number", "id"):
            value = result.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
        nested = result.get("pr")
        if isinstance(nested, dict):
            return _extract_pr_number(nested)
    return None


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
) -> dict[str, Any]:
    """Create a PR through the external WAL with ownership and branch/prod gates."""
    st_root = Path(state_root)
    store = ControlPlaneStore(st_root / "state.db")
    wal = ExternalWAL(store)
    run = store.get_run(run_id)
    epoch = int(run["owner_epoch"])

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
        legacy_guard.assert_not_legacy_owned(**legacy_kwargs)

    check_branch_and_production_gate(
        profile=profile,
        base_branch=resolved_base_branch,
        head_branch=branch_name,
        task_kind=str(run.get("task_kind") or "feature"),
        human_prod_approved=human_prod_approved,
        human_hotfix_approved=human_hotfix_approved,
    )

    request: dict[str, Any] = {
        "run_id": run_id,
        "repo_id": repo_id,
        "branch": branch_name,
        "branch_name": branch_name,
        "head_branch": branch_name,
        "base_branch": resolved_base_branch,
        "task_kind": run.get("task_kind"),
        "candidate_id": run.get("active_candidate_id"),
    }
    handoffs = store.get_contracts(run_id, "execution_handoff.v1")
    if handoffs:
        candidate = handoffs[-1].get("candidate") or {}
        for key in ("base_sha", "head_sha", "merge_tree_sha"):
            if candidate.get(key):
                request[key] = candidate[key]

    op = wal.execute_with_wal(
        run_id=run_id,
        owner_epoch=epoch,
        op_type="pr_create",
        idempotency_key=f"pr_create:{repo_id}:{branch_name}",
        request=request,
        dispatch_fn=pr_dispatch_fn,
    )

    pr_number = _extract_pr_number(op.get("result"))
    updated_run = run
    if pr_number is not None:
        updated_run = store.update_run_cas(
            run_id,
            epoch,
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
