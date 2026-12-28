"""Stage 0 multi-family blind RFC discussion and promotion into task contracts.

Every participant receives only the topic and optional read-only repository
context.  Sibling replies are never included in another participant's prompt,
and the persisted RFC artifact passes through the secret redactor before it
touches disk.  Promotion never mutates a business repository; it only writes
the promoted contract ids back onto the RFC artifact under ``state_root``.
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

from gateforge.adapters.crossproof import (
    CrossproofAdapterError,
    CrossproofDecideResult,
    CrossproofUnavailableError,
    detect_crossproof,
    run_crossproof_decide,
)
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.metering import tokens
from gateforge.core.model_invocation import digest
from gateforge.core.store import utc_now_iso
from gateforge.core.fsm import TransitionError
from gateforge.ops.orchestrator import select_adapter_for_slot
from gateforge.adapters.base import EngineInvocationResult
from gateforge.routing.identity import verify_invocation
from gateforge.routing.config import load_project_profile, resolve_crossproof_policy
from gateforge.routing.obligations import high_risk_scope, local_actor, require_assignment_policy, verification_fingerprint

VALID_VERIFIERS = frozenset({"none", "auto", "crossproof"})


def _rfc_path(state_root: Path, rfc_id: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", rfc_id):
        raise ValueError("Invalid RFC id")
    return Path(state_root) / "rfcs" / f"{rfc_id}.json"


def _redact_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    return redact_obj(artifact)


def write_rfc_artifact(*, artifact: dict[str, Any], state_root: Path) -> Path:
    """Persist a redacted RFC artifact under ``<state_root>/rfcs/<rfc_id>.json``."""
    rfc_id = str(artifact.get("rfc_id") or "")
    if not rfc_id:
        raise ValueError("RFC artifact is missing rfc_id")
    path = _rfc_path(state_root, rfc_id)
    Path(state_root).mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    sanitized = _redact_artifact(artifact)
    path.write_text(json.dumps(sanitized, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _context_text(repo_path: Path | None) -> str:
    if repo_path is None:
        return "(none)"
    root = Path(repo_path)
    lines = [f"Repository (read-only): {root}"]
    if root.exists() and root.is_dir():
        entries: list[str] = []
        try:
            for child in sorted(root.iterdir(), key=lambda p: p.name)[:100]:
                if child.name in {".git", "__pycache__", ".venv", "node_modules"}:
                    continue
                entries.append(child.name + ("/" if child.is_dir() else ""))
        except OSError:
            entries = []
        if entries:
            lines.append("Top-level entries: " + ", ".join(entries))
    return "\n".join(lines)


def _build_discuss_prompt(*, topic: str, repo_path: Path | None) -> str:
    """Build a blind prompt from only the topic and optional read-only context."""
    context = redact_text(_context_text(repo_path))
    return (
        "You are an independent participant in a blind RFC review.\n"
        "You receive only the topic and optional read-only context below. "
        "You do not have access to any other participant's reply; form your own view.\n"
        "Do NOT modify any files. Return a JSON object with keys: "
        '{"summary": "...", "consensus": [...], "disagreements": [...], '
        '"blind_spots": [...], "proposed_items": [...]}.\n\n'
        "## Topic\n"
        f"{redact_text(topic)}\n\n"
        "## Read-only context\n"
        f"{context}"
    )


def _parse_json_object(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    candidates: list[str] = [text]
    for match in re.finditer(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE):
        block = match.group(1).strip()
        if block:
            candidates.append(block)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        for idx, ch in enumerate(candidate):
            if ch != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(candidate[idx:])
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _make_adapter(
    *,
    factory: Callable[..., Any] | None,
    participant: dict[str, Any],
    repo_path: Path | None,
    state_root: Path,
) -> Any:
    if (participant.get("provider_id") in ("opencode", "opencode-go")
            or participant.get("engine") == "opencode_cli"
            or str(participant.get("declared_model", "")).startswith(("opencode/", "opencode-go/"))
            or participant.get("provider") in ("opencode", "opencode-go", "deepseek", "opencode_cli")
            or participant.get("adapter") == "opencode_cli"
            or str(participant.get("model", "")).startswith(("opencode/", "opencode-go/"))):
        raise RuntimeError("OPENCODE_ISOLATION_REQUIRED")
    if factory is None:
        override = participant.get("adapter_override") or participant.get("adapter")
        if override is not None:
            return override
        return select_adapter_for_slot(participant)

    if not callable(factory):
        return factory

    try:
        sig = inspect.signature(factory)
        params = sig.parameters
    except (TypeError, ValueError):
        return factory(participant)

    values = {
        "participant": participant,
        "slot": participant,
        "config": participant,
        "participant_cfg": participant,
        "participant_config": participant,
        "repo_path": repo_path,
        "state_root": state_root,
    }
    kwargs: dict[str, Any] = {}
    positional: list[Any] = []
    has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    positional_params = [
        p
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    for idx, p in enumerate(positional_params):
        if p.name in values:
            positional.append(values[p.name])
        elif idx == 0:
            positional.append(participant)
        elif idx == 1:
            positional.append(repo_path)
        else:
            break
    for name, p in params.items():
        if p.kind is inspect.Parameter.KEYWORD_ONLY and name in values:
            kwargs[name] = values[name]
    if not positional_params and not kwargs and has_varkw:
        kwargs["participant"] = participant
    elif has_varkw and not positional_params and not kwargs:
        kwargs["participant"] = participant
    return factory(*positional, **kwargs)


def _call_with_supported_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    supported: dict[str, Any] = {}
    for name, value in kwargs.items():
        p = params.get(name)
        if p is not None and p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            supported[name] = value
    return fn(**supported)


def _invoke_participant(
    adapter: Any,
    *,
    prompt: str,
    cwd: Path,
    model: str,
    effort: str,
) -> dict[str, Any]:
    if hasattr(adapter, "invoke"):
        raw = _call_with_supported_kwargs(
            adapter.invoke,
            {
                "prompt": prompt,
                "cwd": str(cwd),
                "model": model,
                "effort": effort,
                "read_only": True,
                "timeout_seconds": 300.0,
            },
        )
    elif hasattr(adapter, "launch_agent"):
        raise RuntimeError("ORCA_READ_ONLY_AUTHORITY_REQUIRED")
    else:
        raise TypeError(f"Participant adapter {type(adapter).__name__} exposes neither invoke() nor launch_agent()")

    if isinstance(raw, dict):
        exit_code = raw.get("exit_code", raw.get("returncode", 1))
        stdout = raw.get("stdout", "")
        stderr = raw.get("stderr", "")
        timed_out = bool(raw.get("timed_out", False))
        actual_model = raw.get("actual_model")
        session_id = raw.get("session_id")
        usage = raw.get("usage")
    else:
        exit_code = getattr(raw, "exit_code", getattr(raw, "returncode", 1))
        stdout = getattr(raw, "stdout", "")
        stderr = getattr(raw, "stderr", "")
        timed_out = bool(getattr(raw, "timed_out", False))
        actual_model = getattr(raw, "actual_model", None)
        session_id = getattr(raw, "session_id", None)
        usage = getattr(raw, "usage", None)
    try:
        exit_code_int = int(exit_code)
    except (TypeError, ValueError):
        exit_code_int = 1
    return {
        "exit_code": exit_code_int,
        "stdout": stdout if isinstance(stdout, str) else str(stdout or ""),
        "stderr": stderr if isinstance(stderr, str) else str(stderr or ""),
        "timed_out": timed_out,
        "actual_model": actual_model,
        "result": raw,
        "session_id": session_id,
        "usage": usage,
    }


def _dedupe_extend(target: list[Any], values: Any) -> None:
    if values is None:
        return
    items = values if isinstance(values, list) else [values]
    seen = {json.dumps(item, sort_keys=True, default=str) for item in target}
    for item in items:
        if item is None:
            continue
        key = json.dumps(item, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            target.append(item)


def _normalize_verifier_mode(verifier: str | None) -> str:
    mode = str(verifier if verifier is not None else "none").strip().lower()
    if mode not in VALID_VERIFIERS:
        raise ValueError(f"Unsupported verifier mode {verifier!r}; allowed: {sorted(VALID_VERIFIERS)}")
    return mode


def _build_acceptance_criteria_from_crossproof(
    *,
    obligations: Sequence[dict[str, Any]],
    candidate: dict[str, Any],
    fallback_topic: str,
) -> list[dict[str, Any]]:
    acs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    witnesses = candidate.get("witnesses") or {}

    for idx, ob in enumerate(obligations):
        oid = str(ob.get("oid") or f"AC-{idx + 1}").strip()
        kind = str(ob.get("kind") or "").strip()
        stmt = str(ob.get("statement") or ob.get("text") or "").strip()
        if not stmt:
            continue
        desc = f"[{kind}] {stmt}" if kind else stmt
        wit = witnesses.get(oid) if isinstance(witnesses, dict) else None
        if isinstance(wit, dict):
            falsifier = str(wit.get("falsifier") or "").strip()
            if falsifier:
                desc = f"{desc} (falsifier: {falsifier})"
        ac_id = oid if oid not in seen_ids else f"{oid}-{idx + 1}"
        seen_ids.add(ac_id)
        acs.append({"id": ac_id, "desc": desc, "verify_type": "automated"})

    probe = str(candidate.get("falsification_probe") or "").strip()
    if probe:
        acs.append(
            {
                "id": f"AC-PROBE-{candidate.get('cid') or 'WIN'}",
                "desc": f"Falsification probe: {probe}",
                "verify_type": "automated",
            }
        )

    if not acs:
        acs.append(
            {
                "id": "AC-1",
                "desc": f"Deliver and verify: {candidate.get('title') or fallback_topic}",
                "verify_type": "automated",
            }
        )
    return acs


def _format_rejected_counterexamples(result: CrossproofDecideResult) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for cand in result.rejected_candidates:
        out.append(
            {
                "cid": cand.get("cid", ""),
                "title": cand.get("title", ""),
                "verdict": cand.get("verdict", "DROP"),
                "flaw": cand.get("flaw", ""),
                "veto_codes": list(cand.get("veto_codes") or []),
                "fragile_assumption": cand.get("fragile_assumption", ""),
                "falsification_probe": cand.get("falsification_probe", ""),
                "repair_instruction": cand.get("repair_instruction", ""),
                "prior_art_verdict": cand.get("prior_art_verdict", ""),
            }
        )
    return out


def apply_crossproof_decision_to_rfc(
    artifact: dict[str, Any],
    result: CrossproofDecideResult,
    *,
    verifier_mode: str = "crossproof",
    tier: str = "M",
) -> dict[str, Any]:
    """Map Crossproof decide winner, rejected counterexamples, and obligations onto an RFC artifact."""
    updated = dict(artifact)
    topic = str(updated.get("topic") or result.question or "")
    rejected_counterexamples = _format_rejected_counterexamples(result)

    consensus = list(updated.get("consensus") or [])
    disagreements = list(updated.get("disagreements") or [])
    blind_spots = list(updated.get("blind_spots") or [])

    if result.winner is not None and result.ok:
        _dedupe_extend(
            consensus,
            [f"crossproof_winner:{result.winner['cid']} {result.winner.get('title') or ''}".strip()],
        )

    for rej in rejected_counterexamples:
        summary_parts = [f"{rej['cid']} ({rej['verdict']}): {rej['title']}"]
        if rej["flaw"]:
            summary_parts.append(f"flaw={rej['flaw']}")
        if rej["veto_codes"]:
            summary_parts.append(f"vetos={','.join(rej['veto_codes'])}")
        _dedupe_extend(disagreements, [" | ".join(summary_parts)])
        if rej["fragile_assumption"]:
            _dedupe_extend(blind_spots, [f"{rej['cid']} fragile_assumption: {rej['fragile_assumption']}"])

    if not result.ok:
        _dedupe_extend(
            blind_spots,
            [f"crossproof_decide_no_winner:{result.status} ({result.disposition})"],
        )

    decision_evidence_base: dict[str, Any] = {
        "engine": "crossproof",
        "ok": result.ok,
        "exit_code": result.exit_code,
        "run_id": result.run_id,
        "trace_dir": result.trace_dir,
        "status": result.status,
        "disposition": result.disposition,
        "diversity_tier": result.diversity_tier,
        "obligation_set_sha256": result.obligation_set_sha256,
        "obligations": [dict(o) for o in result.obligations],
        "winner_cid": result.winner_cid,
        "dissent_cid": result.dissent_cid,
        "trace_summary": dict(result.trace_summary),
        "rejected_counterexamples": rejected_counterexamples,
    }

    proposed_items: list[dict[str, Any]] = []
    if result.ok and result.adopted_candidates:
        for idx, cand in enumerate(result.adopted_candidates):
            is_winner = cand.get("cid") == result.winner_cid
            title = str(cand.get("title") or topic or cand.get("cid") or f"item-{idx + 1}")
            proposal = str(cand.get("proposal") or title)
            root_cause = str(cand.get("baseline_residual_targeted") or f"Crossproof {result.run_id}: {title}")
            acs = _build_acceptance_criteria_from_crossproof(
                obligations=result.obligations,
                candidate=cand,
                fallback_topic=title,
            )
            scope_refs = [str(p) for p in (cand.get("scope_refs") or []) if str(p).strip()]
            proposed_items.append(
                {
                    "item_id": str(cand.get("cid") or f"item-{idx + 1}").lower(),
                    "title": title,
                    "objective": proposal,
                    "root_cause": root_cause,
                    "status": "draft" if is_winner else "reserve",
                    "tier": tier,
                    "risk": "normal",
                    "track": "heavy" if tier == "L" else ("fast" if tier == "S" else "standard"),
                    "task_kind": "feature",
                    "acceptance_criteria": acs,
                    "expected_paths": scope_refs,
                    "shared_domains": [],
                    "depends_on": [],
                    "issue_refs": {"closes": False},
                    "decision_evidence": {
                        **decision_evidence_base,
                        "candidate_cid": cand.get("cid", ""),
                        "is_winner": is_winner,
                        "fragile_assumption": cand.get("fragile_assumption", ""),
                        "falsification_probe": cand.get("falsification_probe", ""),
                        "obligation_verdicts": dict(cand.get("obligation_verdicts") or {}),
                    },
                }
            )
    else:
        # No ADOPT winner -> emit non-approved record so promote cannot silently approve an unsafe option.
        for idx, rej in enumerate(rejected_counterexamples):
            proposed_items.append(
                {
                    "item_id": str(rej.get("cid") or f"rejected-{idx + 1}").lower(),
                    "title": str(rej.get("title") or topic),
                    "objective": str(rej.get("title") or topic),
                    "root_cause": str(rej.get("flaw") or f"Rejected by Crossproof ({result.status})"),
                    "status": "rejected",
                    "tier": tier,
                    "risk": "normal",
                    "track": "standard",
                    "task_kind": "feature",
                    "acceptance_criteria": _normalize_acceptance_criteria([], fallback=topic),
                    "expected_paths": [],
                    "shared_domains": [],
                    "depends_on": [],
                    "issue_refs": {"closes": False},
                    "decision_evidence": {
                        **decision_evidence_base,
                        "candidate_cid": rej.get("cid", ""),
                        "is_winner": False,
                    },
                }
            )

    updated["consensus"] = consensus
    updated["disagreements"] = disagreements
    updated["blind_spots"] = blind_spots
    updated["obligations"] = [dict(o) for o in result.obligations]
    updated["rejected_counterexamples"] = rejected_counterexamples
    updated["proposed_items"] = proposed_items
    updated["verifier"] = {
        "mode": verifier_mode,
        "used": "crossproof",
        **decision_evidence_base,
    }
    return _redact_artifact(updated)


def _run_optional_crossproof(
    *,
    topic: str,
    verifier: str,
    tier: str = "M",
    repo_path: Path | None = None,
    must: Sequence[str] = (),
    forbid: Sequence[str] = (),
    anchors: Sequence[str] = (),
    crossproof_bin: str = "crossproof",
    crossproof_timeout: float = 300.0,
    crossproof_runner: Callable[..., Any] | None = None,
    external_authorization: str | None = None,
) -> tuple[CrossproofDecideResult | None, dict[str, Any]]:
    mode = _normalize_verifier_mode(verifier)
    if mode == "none":
        return None, {"mode": "none", "used": "none", "reason": "disabled"}

    if mode == "auto" and str(tier or "M").strip().upper() == "S":
        return None, {"mode": "auto", "used": "none", "reason": "skipped_for_tier_s"}

    if mode == "auto" and crossproof_runner is None:
        avail = detect_crossproof(crossproof_bin)
        if not avail.available:
            return None, {"mode": "auto", "used": "none", "reason": avail.reason}

    # Redact secrets before passing topic/constraints/anchors to external verifier CLI arguments.
    safe_topic = redact_text(topic)
    safe_must = tuple(redact_text(str(m)) for m in must)
    safe_forbid = tuple(redact_text(str(f)) for f in forbid)
    safe_anchors = tuple(redact_text(str(a)) for a in anchors)

    # Explicit `--verifier crossproof` or available `auto` runs fail-closed.
    result = run_crossproof_decide(
        question=safe_topic,
        external_authorization=external_authorization,
        cwd=repo_path,
        must=safe_must,
        forbid=safe_forbid,
        anchors=safe_anchors,
        timeout_seconds=crossproof_timeout,
        executable=crossproof_bin,
        runner=crossproof_runner,
    )
    return result, {"mode": mode, "used": "crossproof", "reason": "ok",
                    "bin_sha256": digest(crossproof_bin),
                    "authorization_digest": digest(external_authorization),
                    "billing_scope": "external", "cash_increment": None}


def _constraints(must, forbid, anchors, must_change):
    result = {}
    for key, values in (("must", must), ("forbid", forbid), ("anchors", anchors), ("must_change", must_change)):
        if isinstance(values, str) or any(not isinstance(x, str) or not x.strip() for x in values):
            raise ValueError(f"Invalid {key}")
        result[key] = [redact_text(x) for x in values]
    return result


def _draft_digest(artifact):
    return digest({k: v for k, v in artifact.items()
                   if k not in {"draft_sha256", "approvals", "promoted_contract_ids", "rfc_path"}})


def _seal_draft(artifact, constraints):
    artifact["constraints"] = constraints
    for index, item in enumerate(artifact["proposed_items"], 1):
        if isinstance(item, str):
            item = {"title": item}
            artifact["proposed_items"][index - 1] = item
        if not isinstance(item, dict):
            raise ValueError("Invalid discussion proposal")
        if artifact.get("verifier", {}).get("used") != "crossproof":
            for key in ("approved", "decision", "approval", "decision_evidence", "run_id", "issue_refs"):
                item.pop(key, None)
            item["status"] = "draft"
            item["item_id"] = f"item-{index}"
        if item.get("risk", "normal") not in ("normal", "high"):
            raise ValueError("Invalid proposed risk")
        item["tier"] = max(artifact["tier"], item.get("tier") or "S", key=("S", "M", "L").index)
        item["risk"] = "high" if "high" in (artifact["risk"], item.get("risk")) else "normal"
        item["track"] = ("heavy" if item["risk"] == "high" or item["tier"] == "L"
                         else "standard" if item["tier"] == "M" else "fast")
    artifact = _redact_artifact(artifact)
    artifact["draft_sha256"] = _draft_digest(artifact)
    return artifact


def require_approved_assignment(contract, state_root):
    """An exported JSON file cannot authorize itself or change approved terms."""
    approval = contract.get("approval")
    if not isinstance(approval, dict) or not isinstance(approval.get("rfc_id"), str):
        raise ValueError("Missing RFC approval")
    try:
        artifact = json.loads(_rfc_path(state_root, approval["rfc_id"]).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError("Original approved RFC unavailable") from exc
    receipt = artifact.get("approvals", {}).get(contract["run_id"])
    if (artifact.get("draft_sha256") != approval.get("draft_sha256")
            or _draft_digest(artifact) != approval.get("draft_sha256")
            or receipt != {**approval, "contract_sha256": digest(contract)}):
        raise ValueError("Approved draft or contract changed")


def run_discuss(
    *,
    topic: str,
    state_root: Path,
    participants: list[dict],
    repo_path: Path | None = None,
    adapter_factory: Callable[..., Any] | None = None,
    verifier: str = "none",
    tier: str = "M",
    risk: str = "normal",
    must: Sequence[str] = (),
    forbid: Sequence[str] = (),
    anchors: Sequence[str] = (),
    must_change: Sequence[str] = (),
    crossproof_bin: str = "crossproof",
    crossproof_timeout: float = 300.0,
    crossproof_runner: Callable[..., Any] | None = None,
    external_authorization: str | None = None,
) -> dict[str, Any]:
    """Run a blind multi-family Stage 0 review and persist a redacted RFC artifact."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    constraints = _constraints(must, forbid, anchors, must_change)
    verifier_mode = _normalize_verifier_mode(verifier)
    if tier not in ("S", "M", "L") or risk not in ("normal", "high"):
        raise ValueError("Invalid tier or risk")
    from gateforge.routing.quota import check_unscoped_launch
    state = Path(state_root)
    check_unscoped_launch(state)
    if verifier_mode == "crossproof" or (verifier_mode == "auto" and str(tier or "M").strip().upper() != "S"):
        from gateforge.adapters.crossproof import check_verifier
        check_verifier(verifier_mode, crossproof_bin, crossproof_runner)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    cwd = Path(repo_path) if repo_path is not None else state
    prompt = _build_discuss_prompt(topic=topic, repo_path=repo_path)

    prompt += "\nUser constraints: " + json.dumps(constraints, sort_keys=True)
    rfc_id = "rfc_" + uuid.uuid4().hex[:12]
    reports: list[dict[str, Any]] = []
    consensus: list[Any] = []
    disagreements: list[Any] = []
    blind_spots: list[Any] = []
    proposed_items: list[Any] = []

    for idx, raw_participant in enumerate(participants or []):
        participant = dict(raw_participant or {})
        participant_id = str(
            participant.get("participant_id")
            or participant.get("slot")
            or participant.get("id")
            or participant.get("name")
            or f"participant-{idx + 1}"
        )
        family = str(participant.get("family") or participant.get("family_id") or participant.get("provider") or "unknown")
        declared_model = str(participant.get("model") or participant.get("declared_model") or "unknown")
        effort = str(participant.get("effort") or "medium")

        invocation: dict[str, Any]
        check_unscoped_launch(state)
        try:
            adapter = _make_adapter(
                factory=adapter_factory,
                participant=participant,
                repo_path=repo_path,
                state_root=state,
            )
            check_unscoped_launch(state)
            invocation = _invoke_participant(
                adapter,
                prompt=prompt,
                cwd=cwd,
                model=declared_model,
                effort=effort,
            )
        except TransitionError:
            raise
        except Exception as exc:  # collect failed participant without leaking siblings
            invocation = {
                "exit_code": 1,
                "stdout": "",
                "stderr": f"{type(exc).__name__}: {exc}",
                "timed_out": False,
                "actual_model": None,
                "session_id": None,
                "usage": None,
            }

        stdout = invocation["stdout"]
        valid = not invocation["timed_out"] and invocation["exit_code"] == 0
        raw = invocation.get("result")
        if valid:
            slot = {**participant, "model": declared_model, "effort": effort}
            if isinstance(raw, EngineInvocationResult) and (slot.get("provider") or "/" in declared_model):
                if "/" in declared_model and not slot.get("provider"):
                    slot["provider"] = "opencode"
                try:
                    valid = verify_invocation(slot, raw, role=participant_id, track="standard")["verified"]
                except ValueError:
                    valid = False
            else:
                source = raw.get("evidence_source") if isinstance(raw, dict) else getattr(raw, "evidence_source", None)
                valid = (source != "synthetic_test" and "/" not in declared_model and declared_model != "unknown"
                         and invocation["actual_model"] == declared_model)
        parsed = _parse_json_object(stdout) if valid else None
        report_entry: dict[str, Any] = {
            "participant_id": participant_id,
            "slot": participant_id,
            "family": family,
            "model": declared_model,
            "declared_model": declared_model,
            "actual_model": invocation["actual_model"],
            "effort": effort,
            "read_only": True,
            "exit_code": invocation["exit_code"],
            "ok": valid,
            "timed_out": invocation["timed_out"],
            "report": redact_text(stdout) if valid else "",
            "stderr": redact_text(invocation["stderr"]),
            "session_id": invocation["session_id"],
            "usage": tokens(invocation["usage"]) or None,
        }
        if parsed is not None:
            report_entry["parsed"] = parsed
            if isinstance(parsed.get("summary"), str):
                report_entry["summary"] = parsed["summary"]
            if isinstance(parsed.get("findings"), list):
                report_entry["findings"] = parsed["findings"]
            _dedupe_extend(consensus, parsed.get("consensus"))
            _dedupe_extend(disagreements, parsed.get("disagreements"))
            _dedupe_extend(blind_spots, parsed.get("blind_spots"))
            _dedupe_extend(proposed_items, parsed.get("proposed_items"))
        if not report_entry["ok"] and not invocation["timed_out"]:
            _dedupe_extend(blind_spots, [f"participant {participant_id} ({family}) failed with exit code {invocation['exit_code']}"])
        reports.append(report_entry)

    artifact: dict[str, Any] = {
        "schema_version": "rfc.v1",
        "rfc_id": rfc_id,
        "tier": tier,
        "risk": risk,
        "topic": redact_text(topic),
        "created_at": utc_now_iso(),
        "families": sorted({str(r.get("family")) for r in reports if r["ok"]}),
        "participant_reports": reports,
        "consensus": consensus,
        "disagreements": disagreements,
        "blind_spots": blind_spots,
        "proposed_items": proposed_items,
        "promoted_contract_ids": [],
    }
    check_unscoped_launch(state)
    cp_result, verifier_meta = _run_optional_crossproof(
        topic=topic,
        verifier=verifier_mode,
        tier=tier,
        repo_path=repo_path,
        must=[*must, *(f"Required change: {path}" for path in must_change)],
        forbid=forbid,
        anchors=anchors,
        crossproof_bin=crossproof_bin,
        crossproof_timeout=crossproof_timeout,
        crossproof_runner=crossproof_runner,
        external_authorization=external_authorization,
    )
    if cp_result is not None:
        artifact = apply_crossproof_decision_to_rfc(
            artifact, cp_result, verifier_mode=verifier_mode, tier=tier
        )
        artifact["verifier"].update(verifier_meta)
    elif verifier_mode != "none":
        artifact["verifier"] = verifier_meta

    sanitized = _seal_draft(artifact, constraints)
    path = write_rfc_artifact(artifact=sanitized, state_root=state)
    return {**sanitized, "rfc_path": str(path)}


def build_rfc_with_verifier(
    *,
    state_root: Path | None = None,
    topic: str,
    profile: dict | None = None,
    rfc_id: str | None = None,
    risk: str = "normal",
    verifier: str = "none",
    tier: str = "M",
    repo_path: Path | None = None,
    must: Sequence[str] = (),
    forbid: Sequence[str] = (),
    anchors: Sequence[str] = (),
    must_change: Sequence[str] = (),
    crossproof_bin: str = "crossproof",
    crossproof_timeout: float = 300.0,
    crossproof_runner: Callable[..., Any] | None = None,
    external_authorization: str | None = None,
) -> dict[str, Any]:
    """Create an RFC skeleton and optionally enrich it via Crossproof `decide`."""
    constraints = _constraints(must, forbid, anchors, must_change)
    verifier_mode = _normalize_verifier_mode(verifier)
    artifact = make_rfc_skeleton(topic=topic, rfc_id=rfc_id, tier=tier, risk=risk)
    if profile:
        heavy = high_risk_scope(profile, must_change)
        resolve_crossproof_policy(profile=profile, stage="discuss", tier=tier, risk=risk, heavy=heavy,
                                  cli_verifier=verifier_mode, cli_bin=crossproof_bin)
        artifact["discussion_profile"] = {
            "project_id": profile["project_id"],
            "policy_sha256": verification_fingerprint(profile),
            "heavy": heavy,
        }
    from gateforge.routing.config import default_state_root
    from gateforge.routing.quota import check_unscoped_launch
    if verifier != "none":
        check_unscoped_launch(state_root or default_state_root())
    cp_result, verifier_meta = _run_optional_crossproof(
        topic=topic,
        verifier=verifier_mode,
        tier=tier,
        repo_path=repo_path,
        must=[*must, *(f"Required change: {path}" for path in must_change)],
        forbid=forbid,
        anchors=anchors,
        crossproof_bin=crossproof_bin,
        crossproof_timeout=crossproof_timeout,
        crossproof_runner=crossproof_runner,
        external_authorization=external_authorization,
    )
    if cp_result is not None:
        artifact = apply_crossproof_decision_to_rfc(
            artifact, cp_result, verifier_mode=verifier_mode, tier=tier
        )
        artifact["verifier"].update(verifier_meta)
    elif verifier_mode != "none":
        artifact["verifier"] = verifier_meta
    return _seal_draft(artifact, constraints)


def make_rfc_skeleton(*, topic: str, rfc_id: str | None = None, tier: str = "M", risk: str = "normal") -> dict[str, Any]:
    """Create a structured, promotable RFC skeleton (zero model invocations)."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    norm_tier = str(tier or "M").strip().upper()
    if norm_tier not in {"S", "M", "L"}:
        raise ValueError(f"Unsupported tier {tier!r}; allowed: ['S', 'M', 'L']")
    if risk not in {"normal", "high"}:
        raise ValueError("Invalid risk")
    track = "heavy" if risk == "high" or norm_tier == "L" else ("fast" if norm_tier == "S" else "standard")
    rid = rfc_id or ("rfc_" + uuid.uuid4().hex[:12])
    clean_topic = redact_text(topic)
    item = {
        "item_id": "item-1",
        "title": clean_topic,
        "objective": clean_topic,
        "root_cause": f"Stage 0 discussion topic: {clean_topic}",
        "status": "draft",
        "tier": norm_tier,
        "risk": risk,
        "track": track,
        "task_kind": "feature",
        "acceptance_criteria": [
            {
                "id": "AC-1",
                "desc": f"Deliver and verify: {clean_topic}",
                "verify_type": "automated",
            }
        ],
        "expected_paths": [],
        "shared_domains": [],
        "depends_on": [],
        "issue_refs": {"closes": False},
    }
    artifact = {
        "schema_version": "rfc.v1",
        "rfc_id": rid,
        "tier": norm_tier,
        "risk": risk,
        "topic": clean_topic,
        "created_at": utc_now_iso(),
        "families": [],
        "participant_reports": [],
        "consensus": [],
        "disagreements": [],
        "blind_spots": [],
        "proposed_items": [item],
        "promoted_contract_ids": [],
    }
    return _seal_draft(artifact, _constraints((), (), (), ()))


def _normalize_acceptance_criteria(raw: Any, *, fallback: str) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for idx, ac in enumerate(raw):
            if isinstance(ac, str) and ac.strip():
                normalized.append({"id": f"AC-{idx + 1}", "desc": ac.strip(), "verify_type": "automated"})
            elif isinstance(ac, dict):
                entry = dict(ac)
                entry.setdefault("id", f"AC-{idx + 1}")
                entry.setdefault("desc", str(entry.get("description") or entry.get("summary") or fallback))
                entry.setdefault("verify_type", "automated")
                normalized.append(entry)
    if not normalized:
        normalized.append({"id": "AC-1", "desc": fallback, "verify_type": "automated"})
    return normalized


def promote_rfc_to_task_contracts(
    *,
    rfc_id: str,
    state_root: Path,
    project_id: str,
    repo_id: str,
    items: list[dict] | None = None,
    approve_draft: bool = False,
    github_issue: int | None = None,
    linear_id: str | None = None,
    closes_issue: bool = False,
    config_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Promote approved RFC items into validated task_contract.v1 dicts.

    Only the RFC artifact under ``state_root`` is updated with
    ``promoted_contract_ids``; no business repository is touched.
    """
    path = _rfc_path(state_root, rfc_id)
    if not path.exists():
        raise FileNotFoundError(f"RFC artifact not found: {path}")
    artifact = json.loads(path.read_text(encoding="utf-8"))
    revision = _draft_digest(artifact)
    if artifact.get("rfc_id") != rfc_id or artifact.get("draft_sha256") != revision:
        raise ValueError("Legacy or changed RFC requires a fresh draft")
    if approve_draft is not True:
        return []
    proposals = artifact["proposed_items"]
    raw_items = proposals if items is None else items
    if not isinstance(raw_items, list) or any(item not in proposals for item in raw_items):
        raise ValueError("Approval must refer to stored drafts")
    if (type(closes_issue) is not bool or (closes_issue and github_issue is None and linear_id is None)
            or (github_issue is not None and (type(github_issue) is not int or github_issue <= 0))
            or (linear_id is not None and (not isinstance(linear_id, str) or not linear_id.strip()
                                          or linear_id != linear_id.strip()))):
        raise ValueError("Invalid issue authorization")
    refs = {"closes": closes_issue}
    if github_issue is not None:
        refs["github_issue"] = github_issue
    if linear_id is not None:
        refs["linear_id"] = linear_id
    if len(refs) > 1 and len(raw_items) != 1:
        raise ValueError("Approve one task per external issue binding")
    constraints = artifact["constraints"]

    top_verifier = artifact.get("verifier")
    rfc_used_crossproof = isinstance(top_verifier, dict) and top_verifier.get("used") == "crossproof"
    if rfc_used_crossproof:
        if (
            top_verifier.get("ok") is not True
            or top_verifier.get("exit_code") != 0
            or str(top_verifier.get("disposition") or "").upper() != "ADOPT"
            or not str(top_verifier.get("winner_cid") or "").strip()
        ):
            return []

    profile = load_project_profile(project_id, config_root=config_root)
    source = artifact.get("discussion_profile")
    target_sha = verification_fingerprint(profile)
    if source and (source["project_id"] != project_id or source["policy_sha256"] != target_sha):
        raise ValueError("RFC_VERIFICATION_POLICY_CHANGED: refresh the draft for the target project")
    contracts: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, dict) or raw.get("status") != "draft":
            continue
        item = dict(raw)
        item_id = str(item.get("item_id") or item.get("id") or f"item-{idx + 1}")
        objective = str(
            item.get("objective")
            or item.get("title")
            or item.get("description")
            or item.get("summary")
            or artifact.get("topic")
            or item_id
        )
        root_cause = str(
            item.get("root_cause")
            or item.get("problem")
            or item.get("rationale")
            or f"Derived from RFC {rfc_id}: {objective}"
        )
        acceptance_criteria = _normalize_acceptance_criteria(
            item.get("acceptance_criteria", item.get("acceptance")),
            fallback=objective,
        )
        for role, values in constraints.items():
            for number, value in enumerate(values, 1):
                acceptance_criteria.append({"id": f"USER-{role.upper()}-{number}",
                                            "desc": f"[{role}] {value}", "verify_type": "manual"})
        decision_evidence = item.get("decision_evidence")
        if rfc_used_crossproof:
            # Never synthesize or copy winner evidence onto an item whose decision_evidence was stripped/emptied.
            if not isinstance(decision_evidence, dict) or not decision_evidence:
                raise ValueError(
                    f"Refusing to promote item {item_id!r} from Crossproof RFC without explicit decision_evidence"
                )
            if decision_evidence.get("engine") != "crossproof":
                raise ValueError(
                    f"Refusing to promote item {item_id!r}: expected Crossproof decision_evidence"
                )
            top_winner = str(top_verifier.get("winner_cid") or "").strip()
            ev_cid = str(decision_evidence.get("candidate_cid") or "").strip()
            if not ev_cid or ev_cid.lower() != item_id.lower():
                raise ValueError(
                    f"Refusing to promote item {item_id!r}: candidate_cid {ev_cid!r} does not match item"
                )
            if decision_evidence.get("is_winner") is not True or ev_cid != top_winner:
                raise ValueError(
                    f"Refusing to promote non-winner Crossproof candidate {ev_cid!r} (winner is {top_winner!r})"
                )
        if isinstance(decision_evidence, dict) and decision_evidence.get("engine") == "crossproof":
            winner_cid = str(decision_evidence.get("winner_cid") or "").strip()
            candidate_cid = str(decision_evidence.get("candidate_cid") or "").strip()
            if (
                decision_evidence.get("ok") is not True
                or decision_evidence.get("exit_code") != 0
                or str(decision_evidence.get("disposition") or "").upper() != "ADOPT"
                or not winner_cid
                or not candidate_cid
            ):
                raise ValueError(
                    "Refusing to promote item with non-ADOPT or incomplete Crossproof decision_evidence"
                )
        run_id = f"{rfc_id}-{item_id}"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id) or any(c["run_id"] == run_id for c in contracts):
            raise ValueError("Invalid or duplicate promoted id")
        risk = "high" if "high" in (item.get("risk"), artifact.get("risk")) else str(item.get("risk") or "normal")
        if not isinstance(item.get("expected_paths", []), list):
            raise ValueError("Invalid proposed paths")
        contract = make_task_contract(
            run_id=run_id,
            project_id=project_id,
            repo_id=repo_id,
            tier=str(item.get("tier") or "M"),
            risk=risk,
            track="heavy" if risk == "high" else str(item.get("track") or "standard"),
            task_kind=str(item.get("task_kind") or "feature"),
            objective=objective,
            root_cause=root_cause,
            acceptance_criteria=acceptance_criteria,
            expected_paths=list(dict.fromkeys([*(item.get("expected_paths") or []), *constraints["must_change"]])),
            must_change_paths=constraints["must_change"],
            shared_domains=list(item.get("shared_domains") or []),
            depends_on=list(item.get("depends_on") or []),
            issue_refs=refs,
            api_contract_diff=item.get("api_contract_diff"),
            decision_evidence=decision_evidence if isinstance(decision_evidence, dict) else None,
        )
        contract["constraints"] = constraints
        heavy = bool((source or {}).get("heavy")) or high_risk_scope(profile, contract["expected_paths"])
        if heavy:
            contract["track"] = "heavy"
        contract["rfc_policy"] = {
            "tier": artifact["tier"], "risk": artifact["risk"], "heavy": heavy,
            "target_policy_sha256": target_sha,
            "discuss_bin_sha256": (top_verifier or {}).get("bin_sha256"),
        }
        require_assignment_policy(contract, profile)
        contract["approval"] = {"rfc_id": rfc_id, "draft_sha256": revision,
                                "approved_at": utc_now_iso(), "actor": local_actor()}
        artifact.setdefault("approvals", {})[run_id] = {**contract["approval"], "contract_sha256": digest(contract)}
        contracts.append(contract)

    promoted = list(artifact.get("promoted_contract_ids") or [])
    for contract in contracts:
        cid = contract["run_id"]
        if cid not in promoted:
            promoted.append(cid)
    artifact["promoted_contract_ids"] = promoted
    write_rfc_artifact(artifact=artifact, state_root=state_root)
    return contracts
