"""OpenCode 2.x: only session.message.list assistant records can attest a step."""

from __future__ import annotations

import json
import re
from typing import Any

from gateforge.adapters.base import EngineInvocationResult

# Supported selectors, not a claim about entitlement or the current remote catalog.
VARIANTS = {"low", "medium", "high", "max"}


def selector(model: str, effort: str) -> tuple[str, str]:
    name, _, embedded = model.partition("#")
    if not re.fullmatch(r"[\w][\w.-]*/[\w][\w./:-]*", name) or (embedded and embedded != effort):
        raise ValueError("Invalid OpenCode provider/model or conflicting variant")
    if "#" in model and not embedded:
        raise ValueError("Empty OpenCode variant")
    if effort not in VARIANTS or (name == "opencode-go/deepseek-v4.1-flash" and effort == "medium"):
        raise ValueError("Unsupported OpenCode variant")
    return name, effort


def observed_events(stdout: str) -> dict[str, int]:
    """Report only bounded categories, even for incomplete/rejected streams."""
    counts: dict[str, int] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
            kind = event.get("type")
            if kind == "tool_use" and event["part"].get("tool") in ("task", "agent"):
                kind = "subagent"
            if kind not in ("retry", "title", "generate", "compaction", "subagent", "step_start", "error"):
                continue
            counts[kind] = counts.get(kind, 0) + 1
        except (ValueError, TypeError, AttributeError, KeyError):
            continue
    return counts


def parse_stream(stdout: str) -> tuple[str, list[str], str, dict[str, int]]:
    """Accept a closed sequence of unique steps from one fresh CLI invocation."""
    session = ""
    steps: list[str] = []
    active = None
    text: list[str] = []
    usage: dict[str, int] = {}
    stopped = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        kind, sid, part = event["type"], event["sessionID"], event["part"]
        if stopped or not re.fullmatch(r"ses_[\w-]+", sid) or (session and session != sid):
            raise ValueError("mixed or trailing events")
        session = sid
        mid = part["messageID"]
        if not isinstance(mid, str) or not mid or part.get("sessionID", sid) != sid:
            raise ValueError("missing or inconsistent step identity")
        if kind == "step_start":
            if active or mid in steps:
                raise ValueError("overlapping or duplicated step")
            active = mid
            steps.append(mid)
            text.clear()
        elif active != mid:
            raise ValueError("orphaned event")
        elif kind == "text":
            text.append(part["text"])
        elif kind == "step_finish":
            if part["reason"] not in ("tool-calls", "stop"):
                raise ValueError("unexpected finish")
            active = None
            stopped = part["reason"] == "stop"
            for key in ("input", "output", "reasoning"):
                count = (part.get("tokens") or {}).get(key)
                if type(count) is int and count >= 0:
                    usage[key] = usage.get(key, 0) + count
        elif kind != "reasoning" and not (
            kind == "tool_use" and part.get("tool") not in (None, "task", "agent")
        ):
            raise ValueError("unsupported auxiliary, subagent or retry event")
    if not stopped or not "".join(text).strip():
        raise ValueError("missing final step or output")
    return session, steps, "".join(text), usage


def read_steps(payload: str, session: str, steps: list[str], final_text: str, counts: dict[str, int]) -> tuple[dict[str, str], ...]:
    page = json.loads(payload)
    if not isinstance(page["cursor"], dict) or any(page["cursor"].get(k) for k in ("next", "previous")):
        raise ValueError("incomplete native message history")
    records = []
    for row in page["data"]:
        if row.get("sessionID", session) != session or row["type"] != "assistant":
            raise ValueError("unrelated native message")
        for signal in ("retry", "error"):
            if row.get(signal) is not None:
                counts[signal] = counts.get(signal, 0) + 1
                raise ValueError("native step was retried or failed")
        content = row["content"]
        if not isinstance(content, list):
            raise ValueError("missing assistant content")
        for part in content:
            if part["type"] == "tool" and part["name"] in ("task", "agent"):
                counts["subagent"] = counts.get("subagent", 0) + 1
                raise ValueError("subagent execution not supported")
        if row["id"] == steps[-1]:
            text = "".join(part["text"] for part in content if part["type"] == "text")
            if text != final_text:
                raise ValueError("native output differs from stream")
        m = row["model"]
        records.append(dict(message_id=row["id"], provider=m["providerID"], model=m["id"],
                            variant=m["variant"], finish=row["finish"]))
    if [r["message_id"] for r in records] != steps:
        raise ValueError("message sequence differs")
    return tuple(records)


def validate_steps(result: EngineInvocationResult, model: str, effort: str) -> str:
    name, variant = selector(model, effort)
    provider, mid = name.split("/", 1)
    if not result.session_id or not result.native_steps:
        return "UNVERIFIED"
    seen = set()
    for i, step in enumerate(result.native_steps):
        msg = step.get("message_id")
        if not msg or msg in seen or step.get("finish") != (
            "stop" if i == len(result.native_steps) - 1 else "tool-calls"
        ):
            return "UNVERIFIED"
        seen.add(msg)
        if (step.get("provider"), step.get("model"), step.get("variant")) != (provider, mid, variant):
            return "MISMATCH"
    return "VERIFIED" if result.actual_model == name else "MISMATCH"
