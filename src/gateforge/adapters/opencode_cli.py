"""Headless OpenCode CLI execution adapter."""

from __future__ import annotations

import time
from typing import Any, Callable

from gateforge.core.metering import stream_meter, tokens
from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.process_utils import call_runner
from gateforge.adapters.opencode_runtime import observed_events, parse_stream, read_steps, selector


# Set before first prompt admission. A default or empty title starts a second
# model preparation in OpenCode 2.6.7 even with a fixed title hook result.
GO_TITLE = "GateForge"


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
        # An arbitrary callable is not evidence of a bound native target.
        self._runner = runner
        self._binary = opencode_bin or executable or binary

    def build_command(self, *, prompt: str, model: str, effort: str, read_only: bool = False) -> list[str]:
        if read_only:
            raise RuntimeError("UNSUPPORTED: OpenCode read-only isolation is not established")
        name, variant = selector(model, effort)
        args = [self._binary, "run", "--standalone", "--format", "json",
                "--model", f"{name}#{variant}"]
        if name.startswith("opencode-go/"):
            args.extend(["--title", GO_TITLE])
        return [*args, "--", prompt]

    def invoke(
        self, *, prompt: str, cwd: str, model: str, effort: str,
        read_only: bool = False, timeout_seconds: float = 600.0,
    ) -> EngineInvocationResult:
        self.build_command(prompt=prompt, model=model, effort=effort, read_only=read_only)
        # Unscoped OpenCode inherits HOME, OPENCODE_DB and potentially a live
        # service. Do not fall back to a personal store or trust a caller runner.
        if model.startswith("opencode-go/"):
            raise RuntimeError("GO_BINDING_REQUIRED")
        raise RuntimeError("OPENCODE_ISOLATION_REQUIRED")

    def _exchange(self, transport, *, prompt: str, cwd: str, model: str, effort: str,
                  timeout_seconds: float = 600.0) -> EngineInvocationResult:
        """Protocol codec for the bound runtime and hermetic recorded fixtures."""
        if not callable(transport):
            raise RuntimeError("OPENCODE_ISOLATION_REQUIRED")
        cmd = self.build_command(prompt=prompt, model=model, effort=effort)
        deadline = time.monotonic() + timeout_seconds
        raw = call_runner(transport, cmd, cwd=cwd, timeout_seconds=timeout_seconds)
        counts = observed_events(raw.stdout)
        costs = {}
        session = actual = None
        text, steps = "", ()
        if not raw.timed_out and raw.exit_code == 0:
            try:
                session, ids, text = parse_stream(raw.stdout)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                lookup = [self._binary, "api", "--standalone", "--log-level", "none",
                          "session.message.list", "--param", "sessionID=" + session,
                          "--param", "type=assistant", "--param", "order=asc"]
                page = call_runner(transport, lookup, cwd=cwd, timeout_seconds=min(30, remaining))
                if page.exit_code or page.timed_out:
                    raise ValueError("native lookup incomplete")
                steps = read_steps(page.stdout, session, ids, text, counts, costs)
                actual = steps[-1]["provider"] + "/" + steps[-1]["model"]
            except (ValueError, TypeError, KeyError, AttributeError, OSError):
                # Never upgrade stdout, tool input or selected defaults to identity proof.
                steps, text = (), ""
        meter = stream_meter(raw.stdout, costs if steps else None)
        return EngineInvocationResult(
            exit_code=raw.exit_code, stdout=text, stderr=raw.stderr,
            declared_model=model, actual_model=actual, session_id=session, usage=tokens(meter) or None, meter=meter,
            timed_out=raw.timed_out, exit_reason=raw.exit_reason, cleanup_receipt=raw.cleanup_receipt,
            observed_events=counts,
            native_steps=steps, evidence_source="native_assistant_message" if steps else "unknown",
        )
