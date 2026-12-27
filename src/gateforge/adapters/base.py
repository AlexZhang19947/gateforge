"""Execution engine and host adapter protocols (dual-engine: Headless CLI + Optional Host)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class EngineInvocationResult:
    exit_code: int
    stdout: str
    stderr: str
    declared_model: str
    actual_model: str | None
    session_id: str | None = None
    usage: dict[str, Any] | None = None
    timed_out: bool = False
    exit_reason: str = "completed"
    cleanup_receipt: dict[str, Any] | None = None
    native_steps: tuple[dict[str, str], ...] = ()
    evidence_source: str = "adapter_metadata"
    observed_events: dict[str, int] | None = None
    meter: dict[str, Any] | None = None


class ExecutorAdapter(Protocol):
    engine_name: str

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
        ...


class HostAdapter(Protocol):
    host_name: str

    def is_available(self) -> bool:
        ...

    def launch_agent(
        self,
        *,
        agent_id: str,
        model: str,
        prompt: str,
        workspace: str,
    ) -> EngineInvocationResult:
        ...
