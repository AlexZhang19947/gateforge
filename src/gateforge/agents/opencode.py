"""Native OpenCode CLI adapter (M3c). Self-contained, stdlib only.

Supports both `opencode-go/` and standard OpenCode channels without blocking
Go by default at the pluggable adapter boundary; callers still pass an explicit
permit via DispatchGuard. Honestly reports `supports_read_only=False` because
OpenCode CLI does not expose an OS-enforced read-only sandbox flag.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, Mapping

from gateforge.agents.protocol import AgentCapability, AgentRequest, AgentResult

DEFAULT_GO_TITLE = "GateForge"
_SESSION_ID_RE = re.compile(r"ses_[\w-]+")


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


def _safe_error_kind(event: dict[str, Any]) -> str:
    err = event.get("error")
    if isinstance(err, dict):
        name = err.get("name") or err.get("type") or err.get("code")
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            return name
    return str(event.get("type") or "error")


def _parse_opencode_stream(
    stdout: str,
) -> tuple[str | None, str | None, dict[str, Any] | None, str, dict[str, int], dict[str, Any]]:
    """Parse OpenCode JSONL events while preserving partial observability on error/retry.

    Returns (session_id, actual_model, usage, text, counts, diagnostics).
    Never emits raw error payload text to avoid leaking provider secrets.
    """
    session_id: str | None = None
    mixed_session = False
    actual_model: str | None = None
    usage: dict[str, Any] | None = None
    text_parts: list[str] = []
    counts: dict[str, int] = {}
    error_kinds: list[str] = []
    saw_json = False
    parse_error: str | None = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            parse_error = f"JSONDecodeError: {exc.msg}"
            break
        if not isinstance(event, dict):
            parse_error = "Expected JSON object event in OpenCode stream"
            break
        saw_json = True
        etype = str(event.get("type") or "unknown")
        counts[etype] = counts.get(etype, 0) + 1

        sid = event.get("sessionID") or event.get("session_id")
        if isinstance(sid, str) and sid.strip():
            if session_id is not None and sid != session_id:
                mixed_session = True
                parse_error = "Mixed sessionID in OpenCode stream"
            elif not mixed_session:
                session_id = sid

        if etype == "error" or event.get("error") is not None:
            kind = _safe_error_kind(event)
            if kind not in error_kinds:
                error_kinds.append(kind)
            if parse_error is None:
                parse_error = "Error event in OpenCode stream"
            continue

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

    if not saw_json and parse_error is None:
        parse_error = "Empty OpenCode JSON event stream"

    diagnostics: dict[str, Any] = {
        "had_retry": counts.get("retry", 0) > 0,
        "error_kinds": error_kinds,
        "parse_error": parse_error,
    }
    return (None if mixed_session else session_id), actual_model, usage, "".join(text_parts), counts, diagnostics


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
        session_id, actual_model, usage, text, counts, diag = _parse_opencode_stream(stdout)
        meta: dict[str, Any] = {
            "channel": _channel_of(request.model),
            "event_counts": counts,
            "had_retry": diag["had_retry"],
        }
        if diag["error_kinds"]:
            meta["error_kinds"] = diag["error_kinds"]
        if diag["parse_error"]:
            meta["parse_error"] = diag["parse_error"]
            status = "failed" if (exit_code not in (None, 0)) else "unknown"
            return AgentResult(
                agent=self.capability.name,
                status=status,
                exit_code=exit_code,
                output="",
                stderr=stderr or diag["parse_error"],
                declared_model=request.model,
                session_id=session_id or request.session_id,
                raw_metadata=meta,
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
            raw_metadata=meta,
        )

    def build_session_lookup_command(self, session_id: str, *, limit: int = 100) -> list[str]:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            raise ValueError(f"Invalid OpenCode session_id: {session_id!r}")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError(f"Invalid session lookup limit: {limit!r}")
        return [
            self._binary,
            "api",
            "--standalone",
            "--log-level",
            "none",
            "session.message.list",
            "--param",
            f"sessionID={session_id}",
            "--param",
            "type=assistant",
            "--param",
            "order=asc",
            "--param",
            f"limit={limit}",
        ]

    @staticmethod
    def parse_session_messages(
        payload: str,
        *,
        session_id: str,
        limit: int = 100,
    ) -> tuple[str | None, str | None, list[dict[str, Any]]]:
        """Extract verified model/variant identity from OpenCode 2.x `session.message.list`.

        OpenCode 2.6.7 returns non-null boundary cursors (`previous`/`next`) even on
        single-row pages and omits `sessionID` on rows returned for a session query.
        Fail closed only when the returned page fills `limit` with a `next` cursor
        or when an explicit `sessionID` disagrees with the requested session.
        """
        page = json.loads(payload)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise ValueError("Unexpected session.message.list payload")
        rows = page["data"]
        cursor = page.get("cursor")
        if isinstance(cursor, dict) and cursor.get("next") is not None and len(rows) >= limit:
            raise ValueError("Incomplete paginated session.message.list response")

        steps: list[dict[str, Any]] = []
        identities: set[tuple[str, str | None]] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid message row in session.message.list")
            row_session = row.get("sessionID")
            if row_session is not None and row_session != session_id:
                raise ValueError("Unrelated message row in session.message.list")
            if row.get("type") != "assistant":
                raise ValueError("Unrelated message row in session.message.list")
            if row.get("retry") is not None or row.get("error") is not None:
                raise ValueError("Native assistant step reported retry or error")
            model_obj = row.get("model")
            if not isinstance(model_obj, dict):
                continue
            provider_id = model_obj.get("providerID")
            model_id = model_obj.get("id")
            variant = model_obj.get("variant")
            if isinstance(provider_id, str) and provider_id.strip() and isinstance(model_id, str) and model_id.strip():
                full_model = f"{provider_id}/{model_id}"
                clean_variant = variant if isinstance(variant, str) and variant.strip() else None
                identities.add((full_model, clean_variant))
                steps.append(
                    {
                        "message_id": row.get("id"),
                        "model": full_model,
                        "variant": clean_variant,
                        "finish": row.get("finish"),
                    }
                )
        if not identities:
            return None, None, steps
        if len(identities) != 1:
            raise ValueError(f"Mixed model identities in session {session_id}: {sorted(identities)}")
        actual_model, actual_variant = next(iter(identities))
        return actual_model, actual_variant, steps

    def lookup_session_model(
        self,
        session_id: str,
        *,
        cwd: str,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ) -> tuple[str | None, str | None, list[dict[str, Any]]]:
        """Read back actual model/variant from persisted OpenCode 2.x assistant messages."""
        cmd = self.build_session_lookup_command(session_id)
        proc_env = dict(os.environ)
        if env:
            proc_env.update(env)
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=proc_env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"session.message.list exited {proc.returncode}")
        return self.parse_session_messages(proc.stdout, session_id=session_id)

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
        result = self.parse_output(
            stdout=proc.stdout,
            stderr=proc.stderr,
            exit_code=proc.returncode,
            request=request,
        )
        if result.status == "completed" and result.session_id and not result.actual_model:
            meta = dict(result.raw_metadata)
            try:
                actual_model, actual_variant, steps = self.lookup_session_model(
                    result.session_id,
                    cwd=request.cwd,
                    env=request.env,
                    timeout_seconds=min(30.0, request.timeout_seconds),
                )
            except (OSError, RuntimeError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
                meta["model_lookup_error"] = str(exc)
                return AgentResult(
                    agent=result.agent,
                    status=result.status,
                    exit_code=result.exit_code,
                    output=result.output,
                    stderr=result.stderr,
                    declared_model=result.declared_model,
                    actual_model=None,
                    session_id=result.session_id,
                    usage=result.usage,
                    raw_metadata=meta,
                )
            if actual_model:
                meta["model_source"] = "session.message.list"
                meta["actual_variant"] = actual_variant
                meta["native_steps"] = steps
                return AgentResult(
                    agent=result.agent,
                    status=result.status,
                    exit_code=result.exit_code,
                    output=result.output,
                    stderr=result.stderr,
                    declared_model=result.declared_model,
                    actual_model=actual_model,
                    session_id=result.session_id,
                    usage=result.usage,
                    raw_metadata=meta,
                )
        return result


def create_adapter() -> OpenCodeAgentAdapter:
    return OpenCodeAgentAdapter()
