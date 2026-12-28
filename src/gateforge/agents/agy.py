"""Native Antigravity `agy` CLI adapter (M3d). Independent of Orca, stdlib only.

Uses `agy --print --output-format json` directly. Honestly declares
`supports_read_only=False`: `--mode plan` is advisory planning rather than an
OS-enforced read-only sandbox, so enforced `read_only=True` is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from gateforge.agents.protocol import AgentCapability, AgentRequest, AgentResult

ALLOWED_AGY_MODES: frozenset[str] = frozenset({"plan", "accept-edits", "auto"})
ALLOWED_AGY_EFFORTS: frozenset[str] = frozenset({"none", "low", "medium", "high", "xhigh", "max"})


def _parse_agy_json(stdout: str) -> tuple[str | None, str | None, dict[str, Any] | None, str]:
    text = stdout.strip()
    if not text:
        raise ValueError("Empty agy output")
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("Expected JSON object from agy --output-format json")
    if payload.get("error") is not None or payload.get("is_error") is True:
        raise ValueError(f"agy reported error: {payload.get('error') or 'is_error'}")

    session_id = payload.get("conversation_id") or payload.get("session_id")
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise ValueError("Invalid agy conversation_id")

    actual_model = payload.get("model")
    if actual_model is not None and not isinstance(actual_model, str):
        raise ValueError("Invalid agy model field")

    usage = payload.get("usage")
    if usage is not None and not isinstance(usage, dict):
        usage = None

    output = payload.get("result")
    if output is None:
        output = payload.get("response")
    if output is None:
        output = payload.get("output")
    if isinstance(output, (dict, list)):
        output_text = json.dumps(output, ensure_ascii=False, sort_keys=True)
    elif isinstance(output, str):
        output_text = output
    else:
        raise ValueError("Missing result/response text in agy output")

    return session_id, actual_model, usage, output_text


class AgyAgentAdapter:
    """Direct adapter for the Antigravity `agy` CLI (no Orca dependency)."""

    capability = AgentCapability(
        name="agy",
        display_name="Antigravity CLI (agy)",
        roles=("plan", "implement"),
        supports_register=True,
        supports_receive=True,
        supports_query=False,
        supports_launch=True,
        supports_resume=True,
        supports_stop=False,
        supports_read_only=False,
        supports_structured_output=True,
        supports_ephemeral=False,
        notes="Direct agy --print adapter (independent of Orca). `--mode plan` is not enforced read-only.",
    )

    def __init__(self, *, binary: str = "agy") -> None:
        self._binary = binary

    def available(self) -> tuple[bool, str | None]:
        found = shutil.which(self._binary)
        if not found:
            return False, "AGY_NOT_INSTALLED"
        return True, None

    def build_command(self, request: AgentRequest) -> list[str]:
        if request.read_only:
            raise ValueError(
                "AgyAgentAdapter cannot enforce read-only sandboxing (--mode plan is advisory only)"
            )
        cmd = [self._binary, "--print", "--output-format", "json"]
        mode = request.options.get("mode")
        if mode is not None:
            if mode not in ALLOWED_AGY_MODES:
                raise ValueError(f"Unsupported agy mode: {mode!r}")
            cmd.extend(["--mode", str(mode)])
        elif request.role == "plan":
            cmd.extend(["--mode", "plan"])
        if request.model:
            cmd.extend(["--model", request.model])
        if request.effort:
            if request.effort not in ALLOWED_AGY_EFFORTS:
                raise ValueError(f"Unsupported agy effort: {request.effort!r}")
            cmd.extend(["--effort", request.effort])
        if request.session_id:
            cmd.extend(["--conversation", request.session_id])
        if request.options.get("sandbox") is True:
            cmd.append("--sandbox")
        if request.json_schema:
            cmd.extend(["--json-schema", request.json_schema])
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
            session_id, actual_model, usage, output_text = _parse_agy_json(stdout)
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
            output=output_text,
            stderr=stderr,
            declared_model=request.model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            raw_metadata={"source": "agy_json"},
        )

    def invoke(self, request: AgentRequest) -> AgentResult:
        ok, reason = self.available()
        if not ok:
            raise RuntimeError(reason or "AGY_NOT_INSTALLED")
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


def create_adapter() -> AgyAgentAdapter:
    return AgyAgentAdapter()
