"""Headless Codex CLI execution adapter."""

from __future__ import annotations

from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.process_utils import call_runner, parse_json_events


class CodexCliAdapter:
    """ExecutorAdapter implementation for the headless Codex CLI."""

    engine_name = "codex_cli"

    def __init__(
        self,
        runner: Callable[..., Any] | None = None,
        *,
        binary: str = "codex",
        executable: str | None = None,
    ) -> None:
        self._runner = runner
        self._binary = executable or binary

    def build_command(self, *, prompt: str, model: str, effort: str, read_only: bool = False) -> list[str]:
        cmd = [
            self._binary,
            "exec",
            "--ephemeral",
            "--json",
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={effort}",
        ]
        if read_only:
            cmd.extend(["-s", "read-only"])
        cmd.append(prompt)
        return cmd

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
        cmd = self.build_command(prompt=prompt, model=model, effort=effort, read_only=read_only)
        raw = call_runner(self._runner, cmd, cwd=cwd, timeout_seconds=timeout_seconds, env=None)
        # The assistant can print JSON or "model: ...". Never interpret its payload as metadata.
        events = parse_json_events(raw.stdout)
        threads = [e.get("thread_id") for e in events if e.get("type") == "thread.started"]
        turns = [e for e in events if e.get("type") == "turn.completed"]
        session_id = threads[0] if len(threads) == 1 else None
        turn = turns[0] if (session_id and len(turns) == 1 and events[-1] is turns[0]
                             and not any(e.get("type") in ("error", "turn.failed") for e in events)) else {}
        actual_model = turn.get("model") if isinstance(turn.get("model"), str) else None
        usage = turn.get("usage")
        messages = [e["item"].get("text", "") for e in events if e.get("type") == "item.completed"
                    and isinstance(e.get("item"), dict) and e["item"].get("type") == "agent_message"]
        return EngineInvocationResult(
            exit_code=raw.exit_code,
            stdout=messages[-1] if messages else "",
            evidence_source="codex_turn" if actual_model else "unknown",
            stderr=raw.stderr,
            declared_model=model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            timed_out=raw.timed_out,
            exit_reason=raw.exit_reason,
            cleanup_receipt=raw.cleanup_receipt,
        )
