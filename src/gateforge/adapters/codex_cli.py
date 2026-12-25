"""Headless Codex CLI execution adapter."""

from __future__ import annotations

from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.process_utils import call_runner, extract_metadata_from_text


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
        actual_model, session_id, usage = extract_metadata_from_text(raw.stdout)
        return EngineInvocationResult(
            exit_code=raw.exit_code,
            stdout=raw.stdout,
            stderr=raw.stderr,
            declared_model=model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            timed_out=raw.timed_out,
            exit_reason=raw.exit_reason,
            cleanup_receipt=raw.cleanup_receipt,
        )
