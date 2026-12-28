"""Pure, bounded usage projections. Metering is never model identity evidence."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import Any

FIELDS = ("input", "output", "reasoning", "cache_read", "cache_write")
EVENTS = ("step_start", "retry", "subagent", "title", "generate", "compaction", "error")
KINDS = ("delta", "cumulative")
GROUPS = ("primary", "title", "generate", "compaction", "subagent")
WINDOWS = ("rolling", "weekly", "monthly")


HOOK_DENIALS = (
    "ZERO_BUDGET_UNVERIFIED", "HOOK_DENIED", "TITLE_REQUEST_DENIED", "AUXILIARY_REQUEST_DENIED",
    "RETRY_DENIED", "CONTEXT_DENIED", "PRIMARY_REQUEST_DENIED", "HTTP_REQUEST_DENIED",
    "ACCOUNT_MISMATCH", "WORKSPACE_MISMATCH", "GO_UNAVAILABLE", "PAID_FALLBACK_ENABLED",
    "QUOTA_BLOCKED_ROLLING", "QUOTA_BLOCKED_WEEKLY", "QUOTA_BLOCKED_MONTHLY", "BILLING_UNVERIFIED",
)

DIAGNOSTICS = (
    *HOOK_DENIALS, "FIXED_TITLE_REQUIRED",
    "PROCESS_GROUP_UNRESOLVED", "CONTEXT_UNVERIFIED", "PRIMARY_HOOK_UNVERIFIED",
    "HTTP_HOOK_UNVERIFIED", "CATALOG_HOOK_UNAVAILABLE", "METADATA_UNAVAILABLE",
    "NATIVE_ACCOUNT_MISMATCH", "UNAUTHORIZED_NATIVE_TOOL", "UNAUTHORIZED_STREAM_TOOL",
    "UNKNOWN_NATIVE_CONTENT", "RUNTIME_DRIFT", "GO_MODEL_UNAVAILABLE", "VARIANT_UNAVAILABLE",
)


def diagnostic(value):
    """Never persist a free-form error, provider body or exception class name."""
    if isinstance(value, Exception):
        value = value.args[0] if len(value.args) == 1 else None
    return value if type(value) is str and value in DIAGNOSTICS else "UNKNOWN"


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate evidence field")
    return result


def integer(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def dollars(value: Any) -> str | None:
    """Validate finite nonnegative USD amounts without binary floating point summation."""
    if type(value) not in (str, int, float, Decimal) or len(str(value)) > 48:
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount.as_tuple().exponent > 10 or not 0 <= amount < 10**10 or amount.as_tuple().exponent < -15:
        return None
    return format(amount, "f")


def tokens(raw: Any) -> dict[str, int]:
    """Accept only counters. Cache and reasoning fields can overlap other counters."""
    if not isinstance(raw, dict):
        return {}
    cache = raw.get("cache")
    cache = cache if isinstance(cache, dict) else {}
    result = {}
    for field, aliases in (
        ("input", ("input", "input_tokens")),
        ("output", ("output", "output_tokens")),
        ("reasoning", ("reasoning", "reasoning_output_tokens", "reasoning_tokens")),
        ("cache_read", ("cache_read", "cached_input_tokens", "cache_read_input_tokens")),
        ("cache_write", ("cache_write", "cache_creation_input_tokens")),
    ):
        values = [raw[k] for k in aliases if k in raw]
        if field.startswith("cache_") and field[6:] in cache:
            values.append(cache[field[6:]])
        if values and all(integer(v) == values[0] and integer(v) is not None for v in values):
            result[field] = values[0]
    return result


def event_counts(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in EVENTS if integer(raw.get(k)) is not None}


def combine(rows: list[dict], kind: str = "delta") -> dict:
    """Missing fields stay missing. A reset makes that cumulative series ambiguous."""
    if not rows or kind not in KINDS:
        return {}
    result = {}
    for key in (*FIELDS, "provider_usd"):
        values = [row.get(key) for row in rows]
        if None in values:
            continue
        if key == "provider_usd":
            values = list(map(Decimal, values))
        if kind == "cumulative" and any(b < a for a, b in zip(values, values[1:])):
            continue
        total = sum(values) if kind == "delta" else values[-1]
        if key == "provider_usd":
            result[key] = dollars(total)
        elif integer(total) is not None:
            result[key] = total
    return result


def _sample(part: dict) -> tuple[str, dict]:
    raw = part.get("tokens")
    mode = part.get("usage_kind", "delta")
    if isinstance(raw, dict):
        declared = raw.get("usage_kind", mode)
        if "usage_kind" in part and mode != declared:
            return "ambiguous", {}
        mode = declared
    if mode not in KINDS:
        return "ambiguous", {}
    return mode, {**tokens(raw), "provider_usd": dollars(part.get("cost"))}


def stream_meter(stdout: str, native_costs: dict | None = None) -> dict:
    """OpenCode v2 step_finish tokens are per step unless explicitly marked cumulative.

    Count the first copy of a step only. Reject conflicting copies and mixed series.
    A broken stream can still yield observed usage, never a successful execution.
    """
    session = None
    steps = {}
    starts = {}
    duplicates = 0
    incomplete = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            try:
                event = json.loads(line, parse_float=Decimal, object_pairs_hook=unique_fields)
            except json.JSONDecodeError:
                incomplete = True
                continue
            except (ValueError, InvalidOperation):
                return {"status": "AMBIGUOUS"}
            if event["type"] not in ("step_start", "step_finish"):
                continue
            part = event["part"]
            sid, mid = event["sessionID"], part["messageID"]
            if (not isinstance(sid, str) or not sid or not isinstance(mid, str) or not mid
                    or part.get("sessionID", sid) != sid or session not in (None, sid)):
                return {"status": "AMBIGUOUS"}
            session = sid
            group = part.get("kind", event.get("kind", starts.get(mid, "primary")))
            if (group not in GROUPS or event.get("kind", group) != group
                    or starts.get(mid, group) != group or (mid in steps and steps[mid][0] != group)):
                return {"status": "AMBIGUOUS"}
            if event["type"] == "step_start":
                starts[mid] = group
                continue
            mode, row = _sample(part)
            # A replayed CLI finish may substitute zero when native cost was absent.
            price = row.get("provider_usd")
            native = dollars((native_costs or {}).get(mid))
            if price is not None and (Decimal(price) == 0 or native is not None):
                if native is None or Decimal(price) != Decimal(native):
                    row["provider_usd"] = None
            if row.get("provider_usd") is not None:
                row["provider_usd"] = Decimal(row["provider_usd"])
            sample = (group, mode, row)
            if mid in steps:
                if sample != steps[mid]:
                    return {"status": "CONFLICT"}
                duplicates += 1
            else:
                steps[mid] = sample
        except (TypeError, KeyError, AttributeError, ValueError, InvalidOperation, RecursionError):
            incomplete = True
    if not steps:
        return {"status": "UNKNOWN"}
    incomplete |= starts.keys() != steps.keys()
    groups = {}
    for group in GROUPS:
        batch = [(kind, row) for name, kind, row in steps.values() if name == group]
        if not batch:
            continue
        kinds = {kind for kind, _ in batch}
        if len(kinds) != 1 or not kinds <= set(KINDS):
            return {"status": "AMBIGUOUS"}
        kind = batch[0][0]
        counters = combine([row for _, row in batch], kind)
        incomplete |= any(field not in counters for field in FIELDS)
        groups[group] = {"steps": len(batch), "kind": kind, **counters}
    return {"status": "PARTIAL" if incomplete else "OBSERVED", "duplicates": duplicates,
            "steps": len(steps), "groups": groups, **combine(list(groups.values()))}


def projection(result) -> dict:
    """Persist a small allowlist even for custom adapters."""
    raw = result.meter if isinstance(result.meter, dict) else {}
    status = raw.get("status")
    counts = tokens(raw if raw else result.usage)
    if not raw:
        status = "SNAPSHOT" if counts else "UNKNOWN"
    groups = {}
    parts = raw.get("groups")
    for name in GROUPS:
        part = parts.get(name) if isinstance(parts, dict) else None
        if isinstance(part, dict) and part.get("kind") in KINDS:
            groups[name] = {**tokens(part), "kind": part["kind"], "steps": integer(part.get("steps")),
                            "provider_usd": dollars(part.get("provider_usd"))}
    return {"schema": "meter.v1", "tokens": counts, "groups": groups,
            "steps": integer(raw.get("steps")), "duplicates": integer(raw.get("duplicates")),
            "events": event_counts(result.observed_events), "provider_usd": dollars(raw.get("provider_usd")),
            "status": status if status in ("OBSERVED", "PARTIAL", "SNAPSHOT", "AMBIGUOUS", "CONFLICT") else "UNKNOWN"}
