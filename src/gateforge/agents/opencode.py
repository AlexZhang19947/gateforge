"""Native OpenCode CLI adapter (M3c). Self-contained, stdlib only.

Supports both `opencode-go/` and standard OpenCode channels without blocking
Go by default at the pluggable adapter boundary; callers still pass an explicit
permit via DispatchGuard. Honestly reports `supports_read_only=False` because
OpenCode CLI does not expose an OS-enforced read-only sandbox flag.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from gateforge.agents.protocol import AgentCapability, AgentRequest, AgentResult

DEFAULT_GO_TITLE = "GateForge"


def _format_model_selector(model: str | None, effort: str | None) -> str | None:
    if not model:
        return None
    base, sep, existing_variant = model.partition("#")
    if sep and existing_variant:
        if effort and effort != existing_variant:
            raise ValueError(f"Conflicting model variant {existing_variant!r} and effort {effort!r}")
        return f"{base}#{existing_variant}"
    if effort:
        return f"{base}#{effort}"
    return base


def _channel_of(model: str | None) -> str | None:
    if not model or "/" not in model:
        return None
    return model.split("/", 1)[0]


def _parse_opencode_stream(
    stdout: str,
) -> tuple[str | None, str | None, dict[str, Any] | None, str, dict[str, int]]:
    session_id: str | None = None
    actual_model: str | None = None
    usage: dict[str, Any] | None = None
    text_parts: list[str] = []
    counts: dict[str, int] = {}

    saw_json = False
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Expected JSON object event in OpenCode stream")
        saw_json = True
        etype = str(event.get("type") or "unknown")
        counts[etype] = counts.get(etype, 0) + 1

        sid = event.get("sessionID") or event.get("session_id")
        if isinstance(sid, str) and sid.strip():
            if session_id is not None and sid != session_id:
                raise ValueError("Mixed sessionID in OpenCode stream")
            session_id = sid

        if etype == "error" or event.get("error") is not None:
            raise ValueError("Error event in OpenCode stream")

        part = event.get("part") if isinstance(event.get("part"), dict) else event
        if etype == "text" and isinstance(part.get("text"), str):
            text_parts.append(part["text"])

        model_info = event.get("model")
        if isinstance(model_info, str) and model_info.strip():
            actual_model = model_info.strip()
        elif isinstance(model_info, dict) and model_info.get("providerID") and model_info.get("id"):
            actual_model = f"{model_info['providerID']}/{model_info['id']}"
        elif isinstance(part.get("providerID"), str) and isinstance(part.get("modelID"), str):
            actual_model = f"{part['providerID']}/{part['modelID']}"

        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        elif isinstance(part.get("tokens"), dict):
            usage = part["tokens"]

    if not saw_json:
        raise ValueError("Empty OpenCode JSON event stream")
    return session_id, actual_model, usage, "".join(text_parts), counts


class OpenCodeAgentAdapter:
    """Adapter for `opencode run --standalone --format json`."""

    capability = AgentCapability(
        name="opencode",
        display_name="OpenCode CLI",
        roles=("implement", "plan"),
        supports_register=True,
        supports_receive=True,
        supports_query=False,
        supports_launch=True,
        supports_resume=True,
        supports_stop=False,
        supports_read_only=False,
        supports_structured_output=False,
        supports_ephemeral=False,
        notes="Supports opencode and opencode-go channels; does not enforce read-only sandboxing.",
    )

    def __init__(self, *, binary: str = "opencode") -> None:
        self._binary = binary

    def available(self) -> tuple[bool, str | None]:
        found = shutil.which(self._binary)
        if not found:
            return False, "OPENCODE_NOT_INSTALLED"
        return True, None

    def build_command(self, request: AgentRequest) -> list[str]:
        if request.read_only:
            raise ValueError("OpenCodeAgentAdapter does not support enforced read-only mode")
        if request.json_schema:
            raise ValueError("OpenCodeAgentAdapter does not advertise json_schema support")
        cmd = [self._binary, "run", "--standalone", "--format", "json"]
        selector = _format_model_selector(request.model, request.effort)
        if selector:
            cmd.extend(["--model", selector])
        if _channel_of(request.model) == "opencode-go":
            cmd.extend(["--title", str(request.options.get("title") or DEFAULT_GO_TITLE)])
        if request.session_id:
            cmd.extend(["--session", request.session_id])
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
                raw_metadata={"channel": _channel_of(request.model)},
            )
        try:
            session_id, actual_model, usage, text, counts = _parse_opencode_stream(stdout)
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
                raw_metadata={"channel": _channel_of(request.model), "parse_error": str(exc)},
            )
        status = "completed" if exit_code == 0 else "failed"
        return AgentResult(
            agent=self.capability.name,
            status=status,
            exit_code=exit_code,
            output=text,
            stderr=stderr,
            declared_model=request.model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            raw_metadata={"channel": _channel_of(request.model), "event_counts": counts},
        )

    def invoke(self, request: AgentRequest) -> AgentResult:
        ok, reason = self.available()
        if not ok:
            raise RuntimeError(reason or "OPENCODE_NOT_INSTALLED")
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


def create_adapter() -> OpenCodeAgentAdapter:
    return OpenCodeAgentAdapter()
