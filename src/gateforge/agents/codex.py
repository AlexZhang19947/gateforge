"""Native Codex CLI adapter (M3b). Self-contained, stdlib only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from gateforge.agents.protocol import AgentCapability, AgentRequest, AgentResult


def _decode_unique_object(raw: str) -> dict[str, Any]:
    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"Duplicate JSON key: {key!r}")
            obj[key] = value
        return obj

    parsed = json.loads(raw, object_pairs_hook=_pairs)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object line")
    return parsed


def _parse_codex_stream(stdout: str) -> tuple[str | None, str | None, dict[str, Any] | None, str]:
    """Decode one Codex JSONL thread/turn strictly. Reject mixed or broken streams."""
    events = [_decode_unique_object(line) for line in stdout.splitlines() if line.strip()]
    if len(events) < 3:
        raise ValueError("Incomplete Codex event stream")
    if (
        events[0].get("type") != "thread.started"
        or events[1].get("type") != "turn.started"
        or events[-1].get("type") != "turn.completed"
    ):
        raise ValueError("Unexpected Codex turn lifecycle")

    thread_id = events[0].get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ValueError("Missing Codex thread_id")

    actual_model = events[-1].get("model")
    if actual_model is not None and not isinstance(actual_model, str):
        raise ValueError("Invalid model field in turn.completed")

    for event in events:
        if event.get("thread_id", thread_id) != thread_id:
            raise ValueError("Mixed thread_id in Codex stream")
        if event.get("error") is not None:
            raise ValueError("Error event in Codex stream")
        if event.get("model", actual_model) != actual_model:
            raise ValueError("Inconsistent model in Codex stream")

    answer = ""
    final_seen = False
    for event in events[2:-1]:
        etype = event.get("type")
        if etype not in ("item.started", "item.updated", "item.completed"):
            raise ValueError(f"Unexpected Codex event type: {etype!r}")
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") == "error":
            raise ValueError("Invalid item in Codex stream")
        if etype == "item.completed" and item.get("type") == "agent_message":
            if item.get("phase") == "commentary":
                continue
            if final_seen or item.get("phase") not in (None, "final_answer"):
                raise ValueError("Ambiguous final answer in Codex stream")
            text = item.get("text")
            if not isinstance(text, str):
                raise ValueError("Invalid agent_message text")
            final_seen = True
            answer = text

    usage = events[-1].get("usage")
    return thread_id, actual_model, usage if isinstance(usage, dict) else None, answer


class CodexAgentAdapter:
    """Adapter for `codex exec` (headless JSONL mode)."""

    capability = AgentCapability(
        name="codex",
        display_name="Codex CLI",
        roles=("implement", "review", "plan"),
        supports_register=True,
        supports_receive=True,
        supports_query=False,
        supports_launch=True,
        supports_resume=True,
        supports_stop=False,
        supports_read_only=True,
        supports_structured_output=False,
        supports_ephemeral=True,
        notes="Uses `codex exec --json -s read-only|workspace-write`; resume requires an explicit session_id.",
    )

    def __init__(self, *, binary: str = "codex") -> None:
        self._binary = binary

    def available(self) -> tuple[bool, str | None]:
        found = shutil.which(self._binary)
        if not found:
            return False, "CODEX_NOT_INSTALLED"
        return True, None

    def build_command(self, request: AgentRequest) -> list[str]:
        if request.json_schema:
            raise ValueError("CodexAgentAdapter does not advertise json_schema support")
        sandbox_mode = "read-only" if request.read_only else "workspace-write"
        if request.session_id:
            cmd = [self._binary, "exec", "resume", request.session_id, "--json"]
        else:
            cmd = [self._binary, "exec", "--ephemeral", "--json", "-s", sandbox_mode]
        if request.model:
            cmd.extend(["-m", request.model])
        if request.effort:
            cmd.extend(["-c", f"model_reasoning_effort={request.effort}"])
        cmd.extend(["--", request.prompt])
        return cmd

    def parse_output(
        self,
        *,
        stdout: str,
        stderr: str,
        exit_code: int | None,
        request: AgentRequest,
        timed_out: bool = False,
    ) -> AgentResult:
        if timed_out:
            return AgentResult(
                agent=self.capability.name,
                status="timeout",
                exit_code=exit_code,
                output="",
                stderr=stderr,
                declared_model=request.model,
                session_id=request.session_id,
            )
        try:
            session_id, actual_model, usage, answer = _parse_codex_stream(stdout)
        except (ValueError, json.JSONDecodeError) as exc:
            status = "failed" if (exit_code not in (None, 0)) else "unknown"
            return AgentResult(
                agent=self.capability.name,
                status=status,
                exit_code=exit_code,
                output="",
                stderr=stderr or str(exc),
                declared_model=request.model,
                session_id=request.session_id,
                raw_metadata={"parse_error": str(exc)},
            )
        status = "completed" if exit_code == 0 else "failed"
        return AgentResult(
            agent=self.capability.name,
            status=status,
            exit_code=exit_code,
            output=answer,
            stderr=stderr,
            declared_model=request.model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            raw_metadata={"source": "codex_turn" if actual_model else "codex_turn_no_model"},
        )

    def invoke(self, request: AgentRequest) -> AgentResult:
        ok, reason = self.available()
        if not ok:
            raise RuntimeError(reason or "CODEX_NOT_INSTALLED")
        cmd = self.build_command(request)
        env = dict(os.environ)
        if request.env:
            env.update(request.env)
        try:
            proc = subprocess.run(
                cmd,
                cwd=request.cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=request.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return self.parse_output(
                stdout=exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                stderr=exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or ""),
                exit_code=None,
                request=request,
                timed_out=True,
            )
        return self.parse_output(
            stdout=proc.stdout,
            stderr=proc.stderr,
            exit_code=proc.returncode,
            request=request,
        )


def create_adapter() -> CodexAgentAdapter:
    return CodexAgentAdapter()
