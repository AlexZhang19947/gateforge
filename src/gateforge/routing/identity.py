"""Canonical adapter resolution and invocation evidence shared by all consumers."""
from __future__ import annotations

from typing import Any

from gateforge.core.metering import event_counts, projection
from gateforge.core.model_invocation import uncertain
from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.opencode_runtime import selector, validate_steps

_ADAPTERS = {
    "openai": "codex_cli", "codex": "codex_cli", "codex_cli": "codex_cli",
    "opencode": "opencode_cli", "opencode-go": "opencode_cli",
    "deepseek": "opencode_cli", "opencode_cli": "opencode_cli",
    "host_runtime": "orca_host", "host": "orca_host", "orca": "orca_host", "orca_host": "orca_host",
}


def resolve_adapter(slot: dict[str, Any]) -> str:
    # A pool name is a user label, never an executable selector.
    engine = slot.get("engine", "cli")
    provider = slot.get("provider")
    explicit = slot.get("adapter")
    choices = [value for value in (explicit, engine if engine != "cli" else None, provider) if value]
    if not choices or any(x not in _ADAPTERS for x in choices) or len({_ADAPTERS[x] for x in choices}) != 1:
        raise ValueError("Unsupported or conflicting executor configuration")
    name = _ADAPTERS[choices[0]]
    model = slot.get("model", "")
    if model and name == "opencode_cli":
        canonical, _ = selector(model, slot.get("effort", "medium"))
        channel = canonical.split("/", 1)[0]
        channels = {"opencode", "opencode-go"} if provider == "opencode" else {provider}
        if channel not in channels or slot.get("provider_id", channel) != channel:
            raise ValueError("OpenCode channel mismatch")
    elif slot.get("provider_id", provider) != provider:
        raise ValueError("Conflicting provider identity")
    elif model.startswith(("opencode-go/", "opencode/")):
        raise ValueError("OpenCode model requires OpenCode adapter")
    return name


def verify_invocation(slot: dict[str, Any], result: EngineInvocationResult, *, role: str, track: str) -> dict[str, Any]:
    model, effort = slot["model"], slot.get("effort", "medium")
    adapter = resolve_adapter(slot)
    if adapter == "opencode_cli":
        status = validate_steps(result, model, effort)
        if status == "VERIFIED" and result.evidence_source != "native_assistant_message":
            status = "UNVERIFIED"
    else:
        status = "VERIFIED" if result.actual_model == model else ("MISMATCH" if result.actual_model else "UNVERIFIED")
    if result.declared_model != model:
        status = "MISMATCH"
    sources = {
        "opencode_cli": {"native_assistant_message"},
        "codex_cli": {"codex_turn", "adapter_metadata"},
        "orca_host": {"orca_read", "adapter_metadata"},
    }
    if result.evidence_source not in sources[adapter]:
        status = "UNVERIFIED"
    receipt = result.cleanup_receipt
    incomplete = uncertain(result)
    if incomplete:
        status = "UNVERIFIED"
    return {
        "completed": result.exit_code == 0 and not incomplete,
        "cleanup_receipt": ({key: receipt.get(key) is True for key in ("reaped", "process_group_terminated")}
                            if isinstance(receipt, dict) else None),
        "slot": role, "declared_model": model, "requested_variant": effort,
        "actual_model": result.actual_model, "session_id": result.session_id,
        "observed_events": event_counts(result.observed_events), "meter": projection(result),
        "native_steps": list(result.native_steps), "source": result.evidence_source,
        "vendor": None, "billing": "UNKNOWN", "observability": "observed_steps_only",
        "identity_status": status, "verified": status == "VERIFIED", "track": track,
        "reason": "ok" if status == "VERIFIED" else "MODEL_VERIFICATION_FAILED_CLOSED: " + status,
    }
