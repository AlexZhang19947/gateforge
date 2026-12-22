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
from typing import Any, Callable

from gateforge.contracts.schemas import make_task_contract
from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.store import utc_now_iso
from gateforge.ops.orchestrator import select_adapter_for_slot

APPROVED_STATUSES = frozenset({"approved", "accepted", "ready", "promote", "promoted"})


def _rfc_path(state_root: Path, rfc_id: str) -> Path:
    return Path(state_root) / "rfcs" / f"{rfc_id}.json"


def _redact_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    return redact_obj(artifact)


def write_rfc_artifact(*, artifact: dict[str, Any], state_root: Path) -> Path:
    """Persist a redacted RFC artifact under ``<state_root>/rfcs/<rfc_id>.json``."""
    rfc_id = str(artifact.get("rfc_id") or "")
    if not rfc_id:
        raise ValueError("RFC artifact is missing rfc_id")
    path = _rfc_path(state_root, rfc_id)
    path.parent.mkdir(parents=True, exist_ok=True)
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
        raw = _call_with_supported_kwargs(
            adapter.launch_agent,
            {
                "agent_id": "slot:rfc_participant",
                "model": model,
                "prompt": prompt,
                "workspace": str(cwd),
                "effort": effort,
            },
        )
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


def run_discuss(
    *,
    topic: str,
    state_root: Path,
    participants: list[dict],
    repo_path: Path | None = None,
    adapter_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run a blind multi-family Stage 0 review and persist a redacted RFC artifact."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    state = Path(state_root)
    state.mkdir(parents=True, exist_ok=True)
    cwd = Path(repo_path) if repo_path is not None else state
    prompt = _build_discuss_prompt(topic=topic, repo_path=repo_path)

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
        try:
            adapter = _make_adapter(
                factory=adapter_factory,
                participant=participant,
                repo_path=repo_path,
                state_root=state,
            )
            invocation = _invoke_participant(
                adapter,
                prompt=prompt,
                cwd=cwd,
                model=declared_model,
                effort=effort,
            )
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
        parsed = _parse_json_object(stdout)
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
            "ok": invocation["exit_code"] == 0 and not invocation["timed_out"],
            "timed_out": invocation["timed_out"],
            "report": redact_text(stdout),
            "stderr": redact_text(invocation["stderr"]),
            "session_id": invocation["session_id"],
            "usage": invocation["usage"],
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
        "topic": redact_text(topic),
        "created_at": utc_now_iso(),
        "families": sorted({str(r.get("family")) for r in reports}),
        "participant_reports": reports,
        "consensus": consensus,
        "disagreements": disagreements,
        "blind_spots": blind_spots,
        "proposed_items": proposed_items,
        "promoted_contract_ids": [],
    }
    sanitized = _redact_artifact(artifact)
    path = write_rfc_artifact(artifact=sanitized, state_root=state)
    return {**sanitized, "rfc_path": str(path)}


def make_rfc_skeleton(*, topic: str, rfc_id: str | None = None) -> dict[str, Any]:
    """Create a structured, promotable RFC skeleton (zero model invocations)."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    rid = rfc_id or ("rfc_" + uuid.uuid4().hex[:12])
    clean_topic = redact_text(topic)
    item = {
        "item_id": "item-1",
        "title": clean_topic,
        "objective": clean_topic,
        "root_cause": f"Stage 0 discussion topic: {clean_topic}",
        "status": "approved",
        "tier": "M",
        "risk": "normal",
        "track": "standard",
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
    return _redact_artifact(artifact)


def _is_approved_item(item: dict[str, Any], *, explicit: bool) -> bool:
    approved = item.get("approved")
    if isinstance(approved, bool):
        return approved
    status = item.get("status")
    if isinstance(status, str) and status.strip():
        return status.strip().lower() in APPROVED_STATUSES
    decision = item.get("decision")
    if isinstance(decision, str) and decision.strip():
        return decision.strip().lower() in APPROVED_STATUSES
    return explicit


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
) -> list[dict[str, Any]]:
    """Promote approved RFC items into validated task_contract.v1 dicts.

    Only the RFC artifact under ``state_root`` is updated with
    ``promoted_contract_ids``; no business repository is touched.
    """
    path = _rfc_path(state_root, rfc_id)
    if not path.exists():
        raise FileNotFoundError(f"RFC artifact not found: {path}")
    artifact = json.loads(path.read_text(encoding="utf-8"))
    explicit_items = items is not None
    raw_items: Any = items if explicit_items else (artifact.get("proposed_items") or artifact.get("items") or [])
    if not isinstance(raw_items, list):
        raise ValueError("RFC items must be a list")

    contracts: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        if not _is_approved_item(item, explicit=explicit_items):
            continue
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
        run_id = str(item.get("run_id") or f"{rfc_id}-{item_id}")
        contract = make_task_contract(
            run_id=run_id,
            project_id=project_id,
            repo_id=repo_id,
            tier=str(item.get("tier") or "M"),
            risk=str(item.get("risk") or "normal"),
            track=str(item.get("track") or "standard"),
            task_kind=str(item.get("task_kind") or "feature"),
            objective=objective,
            root_cause=root_cause,
            acceptance_criteria=acceptance_criteria,
            expected_paths=list(item.get("expected_paths") or []),
            shared_domains=list(item.get("shared_domains") or []),
            depends_on=list(item.get("depends_on") or []),
            issue_refs=item.get("issue_refs") or {"closes": False},
            api_contract_diff=item.get("api_contract_diff"),
        )
        contracts.append(contract)

    promoted = list(artifact.get("promoted_contract_ids") or [])
    for contract in contracts:
        cid = contract["run_id"]
        if cid not in promoted:
            promoted.append(cid)
    artifact["promoted_contract_ids"] = promoted
    write_rfc_artifact(artifact=artifact, state_root=state_root)
    return contracts
