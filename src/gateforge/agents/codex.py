"""Native Codex CLI adapter (M3b). Self-contained, stdlib only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from gateforge.agents.protocol import (
    AgentCapability,
    AgentRequest,
    AgentResult,
    evaluate_review_attestation,
)


def _codex_cli_incompatibility(binary: str = "codex") -> str | None:
    """Offline check for known Codex CLI versions that omit turn model/turn_id."""
    executable = shutil.which(binary)
    if not executable:
        return None
    try:
        target = Path(executable).resolve(strict=True)
        if target.name != "codex.js" or target.parent.name != "bin":
            return None
        manifest = target.parent.parent / "package.json"
        if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 65536:
            return None
        package = json.loads(manifest.read_bytes())
    except (OSError, ValueError, RuntimeError, RecursionError):
        return None
    if (
        isinstance(package, dict)
        and package.get("name") == "@openai/codex"
        and package.get("version") == "0.180.0"
    ):
        return "CODEX_TURN_MODEL_UNAVAILABLE"
    return None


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


def _parse_codex_stream(
    stdout: str,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None, str]:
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
    thread_id = thread_id.strip()

    raw_model = events[-1].get("model")
    if raw_model is not None:
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise ValueError("Invalid model field in turn.completed")
        actual_model: str | None = raw_model.strip()
    else:
        actual_model = None

    turn_id: str | None = None
    for event in events:
        if event.get("thread_id", thread_id) != thread_id:
            raise ValueError("Mixed thread_id in Codex stream")
        if event.get("error") is not None:
            raise ValueError("Error event in Codex stream")
        if "model" in event and event["model"] is not None:
            ev_model = event["model"]
            if not isinstance(ev_model, str) or not ev_model.strip():
                raise ValueError("Invalid model field in Codex stream")
            if ev_model.strip() != actual_model:
                raise ValueError("Inconsistent model in Codex stream")
        if "turn_id" in event and event["turn_id"] is not None:
            ev_turn = event["turn_id"]
            if not isinstance(ev_turn, str) or not ev_turn.strip():
                raise ValueError("Invalid turn_id in Codex stream")
            cleaned_turn = ev_turn.strip()
            if turn_id is not None and cleaned_turn != turn_id:
                raise ValueError("Inconsistent turn_id in Codex stream")
            turn_id = cleaned_turn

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
    return thread_id, turn_id, actual_model, usage if isinstance(usage, dict) else None, answer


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
        notes=(
            "Uses `codex exec --ephemeral --json -s read-only|workspace-write`; "
            "`--ephemeral` sessions are not persisted for resume, `exec resume` cannot enforce "
            "`-s read-only`, and M2 review sign-off requires native `actual_model` and `turn_id` "
            "(omitted by codex-cli 0.180.0, which remains unsigned reference only)."
        ),
    )

    def __init__(self, *, binary: str = "codex") -> None:
        self._binary = binary

    def available(self) -> tuple[bool, str | None]:
        found = shutil.which(self._binary)
        if not found:
            return False, "CODEX_NOT_INSTALLED"
        return True, None

    def advisories(self) -> list[dict[str, Any]]:
        """Report offline compatibility caveats without blocking basic availability."""
        code = _codex_cli_incompatibility(self._binary)
        if not code:
            return []
        return [
            {
                "code": code,
                "severity": "warning",
                "review_attestable": False,
                "message": (
                    "codex-cli 0.180.0 `codex exec --json` omits `model` and `turn_id` on "
                    "`turn.completed`; read-only ephemeral reviews remain unsigned references "
                    "and cannot satisfy M2 review sign-off."
                ),
            }
        ]

    def build_command(self, request: AgentRequest) -> list[str]:
        if request.json_schema:
            raise ValueError("CodexAgentAdapter does not advertise json_schema support")
        if request.session_id and request.read_only:
            raise ValueError(
                "CodexAgentAdapter cannot enforce read-only sandboxing on resume "
                "(`codex exec resume` has no -s/--sandbox flag, and --ephemeral sessions are not persisted)"
            )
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
            base = AgentResult(
                agent=self.capability.name,
                status="timeout",
                exit_code=exit_code,
                output="",
                stderr=stderr,
                declared_model=request.model,
                session_id=request.session_id,
            )
            meta: dict[str, Any] = {
                "identity_status": "UNVERIFIED",
                "missing_identity_fields": [
                    f
                    for f, v in (
                        ("session_id", base.session_id),
                        ("actual_model", base.actual_model),
                        ("turn_id", base.turn_id),
                    )
                    if not v
                ],
            }
            if request.role == "review":
                meta["review_signoff"] = evaluate_review_attestation(base, request)
            return AgentResult(
                agent=base.agent,
                status=base.status,
                exit_code=base.exit_code,
                output=base.output,
                stderr=base.stderr,
                declared_model=base.declared_model,
                actual_model=base.actual_model,
                session_id=base.session_id,
                turn_id=base.turn_id,
                usage=base.usage,
                raw_metadata=meta,
            )
        try:
            session_id, turn_id, actual_model, usage, answer = _parse_codex_stream(stdout)
        except (ValueError, json.JSONDecodeError) as exc:
            status = "failed" if (exit_code not in (None, 0)) else "unknown"
            base = AgentResult(
                agent=self.capability.name,
                status=status,
                exit_code=exit_code,
                output="",
                stderr=stderr or str(exc),
                declared_model=request.model,
                session_id=request.session_id,
            )
            meta = {
                "parse_error": str(exc),
                "identity_status": "UNVERIFIED",
                "missing_identity_fields": [
                    f
                    for f, v in (
                        ("session_id", base.session_id),
                        ("actual_model", base.actual_model),
                        ("turn_id", base.turn_id),
                    )
                    if not v
                ],
            }
            if request.role == "review":
                meta["review_signoff"] = evaluate_review_attestation(base, request)
            return AgentResult(
                agent=base.agent,
                status=base.status,
                exit_code=base.exit_code,
                output=base.output,
                stderr=base.stderr,
                declared_model=base.declared_model,
                actual_model=base.actual_model,
                session_id=base.session_id,
                turn_id=base.turn_id,
                usage=base.usage,
                raw_metadata=meta,
            )
        status = "completed" if exit_code == 0 else "failed"
        missing_identity_fields: list[str] = []
        if not session_id:
            missing_identity_fields.append("session_id")
        if not actual_model:
            missing_identity_fields.append("actual_model")
        if not turn_id:
            missing_identity_fields.append("turn_id")
        if actual_model is not None and request.model and actual_model != request.model:
            identity_status = "MISMATCH"
        elif not missing_identity_fields:
            identity_status = "VERIFIED"
        else:
            identity_status = "UNVERIFIED"
        meta = {
            "source": "codex_turn" if (actual_model and turn_id) else "codex_turn_incomplete_identity",
            "identity_status": identity_status,
            "missing_identity_fields": missing_identity_fields,
        }
        base = AgentResult(
            agent=self.capability.name,
            status=status,
            exit_code=exit_code,
            output=answer,
            stderr=stderr,
            declared_model=request.model,
            actual_model=actual_model,
            session_id=session_id,
            turn_id=turn_id,
            usage=usage,
            raw_metadata=meta,
        )
        if request.role == "review":
            meta["review_signoff"] = evaluate_review_attestation(base, request)
            return AgentResult(
                agent=base.agent,
                status=base.status,
                exit_code=base.exit_code,
                output=base.output,
                stderr=base.stderr,
                declared_model=base.declared_model,
                actual_model=base.actual_model,
                session_id=base.session_id,
                turn_id=base.turn_id,
                usage=base.usage,
                raw_metadata=meta,
            )
        return base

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
