"""Headless OpenCode CLI execution adapter."""

from __future__ import annotations

from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.process_utils import (
    call_runner,
    extract_metadata_from_events,
    extract_metadata_from_text,
    parse_json_events,
)


class OpenCodeCliAdapter:
    """ExecutorAdapter implementation for OpenCode's non-interactive JSON event stream."""

    engine_name = "opencode_cli"

    def __init__(
        self,
        runner: Callable[..., Any] | None = None,
        *,
        binary: str = "opencode",
        executable: str | None = None,
        opencode_bin: str | None = None,
    ) -> None:
        self._runner = runner
        self._binary = opencode_bin or executable or binary

    def build_command(self, *, prompt: str, model: str) -> list[str]:
        return [
            self._binary,
            "run",
            "--auto",
            "--format",
            "json",
            "-m",
            model,
            prompt,
        ]

    def invoke(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str,
        effort: str,
        read_only: bool = False,
        timeout_seconds: float = 600.0,
    ) -> EngineInvocationResult:
        del effort, read_only
        cmd = self.build_command(prompt=prompt, model=model)
        raw = call_runner(self._runner, cmd, cwd=cwd, timeout_seconds=timeout_seconds, env=None)
        events = parse_json_events(raw.stdout)
        if events:
            actual_model, session_id, usage = extract_metadata_from_events(events)
            aggregated = _aggregate_event_text(events)
            stdout = aggregated if aggregated else raw.stdout
        else:
            actual_model, session_id, usage = extract_metadata_from_text(raw.stdout)
            stdout = raw.stdout
        return EngineInvocationResult(
            exit_code=raw.exit_code,
            stdout=stdout,
            stderr=raw.stderr,
            declared_model=model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            timed_out=raw.timed_out,
            exit_reason=raw.exit_reason,
            cleanup_receipt=raw.cleanup_receipt,
        )


def _event_text_fragment(event: dict[str, Any]) -> str:
    event_type = str(event.get("type", "")).lower()
    part = event.get("part")
    if isinstance(part, dict):
        part_type = str(part.get("type", "")).lower()
        if event_type in {"text", "delta", "output_text"} or part_type in {"text", "output_text", "delta"}:
            for key in ("text", "delta", "content"):
                value = part.get(key)
                if isinstance(value, str):
                    return value
            return ""

    if event_type in {"text", "delta", "output_text"}:
        for key in ("text", "delta", "content"):
            value = event.get(key)
            if isinstance(value, str):
                return value

    if event_type in {"message", "assistant", "response"}:
        for key in ("text", "content", "delta"):
            value = event.get(key)
            if isinstance(value, str):
                return value

    item = event.get("item")
    if isinstance(item, dict):
        item_type = str(item.get("type", "")).lower()
        if item_type in {"agent_message", "assistant_message", "message", "text"}:
            for key in ("text", "content"):
                value = item.get(key)
                if isinstance(value, str):
                    return value

    if event_type in {"result", "final"}:
        for key in ("result", "text", "output", "content"):
            value = event.get(key)
            if isinstance(value, str):
                return value

    return ""


def _aggregate_event_text(events: list[dict[str, Any]]) -> str:
    pieces: list[str] = []
    for event in events:
        fragment = _event_text_fragment(event)
        if fragment:
            pieces.append(fragment)
    return "".join(pieces)
