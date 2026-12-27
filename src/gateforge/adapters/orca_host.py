"""Optional Orca host runtime adapter (launch, wait, read)."""

from __future__ import annotations

import json
import re
import shutil
from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.process_utils import (
    call_runner,
    extract_metadata_from_text,
    parse_json_events,
)


class HostUnavailableError(RuntimeError):
    """Raised when the optional host CLI is not installed or not on PATH."""


class OrcaHostAdapter:
    """HostAdapter implementation that drives the Orca CLI agent lifecycle."""

    host_name = "orca"

    def __init__(
        self,
        runner: Callable[..., Any] | None = None,
        *,
        which_fn: Callable[[str], str | None] | None = None,
        binary: str = "orca",
        executable: str | None = None,
    ) -> None:
        self._runner = runner
        self._which_fn = which_fn if which_fn is not None else shutil.which
        self._binary = executable or binary

    def is_available(self) -> bool:
        # Availability must describe the exact executable used by launch_agent.
        return bool(self._which_fn(self._binary))

    def _require_available(self) -> None:
        if not self.is_available():
            raise HostUnavailableError("orca CLI is not available on PATH")

    def launch_agent(
        self,
        *,
        agent_id: str,
        model: str,
        prompt: str,
        workspace: str,
        effort: str | None = None,
        timeout_seconds: float = 600.0,
    ) -> EngineInvocationResult:
        self._require_available()

        launch_cmd = [
            self._binary,
            "agent",
            "launch",
            "--agent",
            agent_id,
            "--model",
            model,
            "--worktree",
            f"path:{workspace}",
            "--surface",
            "chat",
            "--json",
        ]
        if effort:
            launch_cmd.extend(["--effort", effort])

        launch = call_runner(
            self._runner,
            launch_cmd,
            cwd=workspace,
            timeout_seconds=timeout_seconds,
            env=None,
        )
        if launch.exit_code != 0:
            raise RuntimeError(f"orca agent launch failed (exit={launch.exit_code}): {launch.stderr or launch.stdout}")
        session_id = _parse_session_id(launch.stdout)
        if not session_id:
            raise RuntimeError(f"orca agent launch did not report a session_id: {launch.stdout!r}")

        send = call_runner(
            self._runner,
            [self._binary, "agent", "send", session_id, prompt, "--json"],
            cwd=workspace,
            timeout_seconds=timeout_seconds,
            env=None,
        )
        if send.exit_code != 0:
            raise RuntimeError(f"orca agent send failed (exit={send.exit_code}): {send.stderr or send.stdout}")
        request_id = _parse_request_id(send.stdout)
        if not request_id:
            raise RuntimeError(f"orca agent send did not report a request_id: {send.stdout!r}")

        wait_budget = max(1, int(timeout_seconds))
        wait = call_runner(
            self._runner,
            [self._binary, "agent", "wait", request_id, "--timeout", str(wait_budget), "--json"],
            cwd=workspace,
            timeout_seconds=timeout_seconds + 10.0,
            env=None,
        )
        if wait.exit_code != 0:
            raise RuntimeError(
                f"orca agent wait failed (exit={wait.exit_code}): {wait.stderr or wait.stdout}"
            )

        read = call_runner(
            self._runner,
            [self._binary, "agent", "read", session_id, "--json"],
            cwd=workspace,
            timeout_seconds=timeout_seconds,
            env=None,
        )
        from gateforge.core.metering import unique_fields
        try:
            envelope = json.loads(read.stdout, object_pairs_hook=unique_fields)
        except ValueError:
            envelope = {}
        if not isinstance(envelope, dict) or envelope.get("ok") is False:
            envelope = {}
        result = envelope.get("result", envelope)
        if not isinstance(result, dict) or result.get("ok") is False:
            result = {}
        # A result from another session cannot supply even a usage snapshot.
        # A verified session may still provide counters without a verified model.
        usage = result.get("usage")
        sources = [result, envelope]
        # Explicit identifiers on the preceding acknowledgements must agree
        # too. Their generic envelope id need not be the message request id.
        for response in (send, wait):
            if not response.stdout.lstrip().startswith("{"):
                continue
            try:
                ack = json.loads(response.stdout, object_pairs_hook=unique_fields)
            except ValueError:
                ack = None
            if not isinstance(ack, dict) or ack.get("ok") is False:
                result = {}
                break
            sources.append(ack)
            if isinstance(ack.get("result"), dict):
                sources.append(ack["result"])
        if isinstance(usage, dict):
            sources.append(usage)
        session_keys = ("session_id", "sessionId", "sessionID", "orcaSessionId")
        request_keys = ("request_id", "requestId", "requestID")
        matches = (read.exit_code == 0 and not any(r.timed_out for r in (launch,send,wait,read))
                   and any(k in result for k in session_keys)
                   and all(obj[k] == session_id for obj in sources for k in session_keys if k in obj)
                   and all(obj[k] == request_id for obj in sources for k in request_keys if k in obj))
        actual_model = result.get("model") if matches else None
        return EngineInvocationResult(
            exit_code=read.exit_code,
            evidence_source="orca_read" if actual_model else "unknown",
            stdout=read.stdout if matches else "",
            stderr=read.stderr,
            declared_model=model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage if matches and isinstance(usage, dict) else None,
        )


_REQUEST_ID_RE = re.compile(
    r"(?im)\brequest[_-]?id\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200})"
)


def _parse_request_id(text: str) -> str | None:
    stripped = text.strip()
    if not stripped:
        return None
    for event in parse_json_events(stripped):
        for key in ("request_id", "requestId", "requestID", "id"):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    match = _REQUEST_ID_RE.search(stripped)
    if match:
        return match.group(1).rstrip(".,;")
    if "\n" not in stripped and " " not in stripped:
        candidate = stripped.strip("\"'")
        if candidate and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200}", candidate):
            return candidate
    return None


_SESSION_ID_RE = re.compile(
    r"(?im)\b(?:session[_-]?id|thread[_-]?id|conversation[_-]?id)\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200})"
)


_PLAIN_SESSION_WORD_RE = re.compile(
    r"(?im)\bsession\s+([A-Za-z0-9][A-Za-z0-9_.:/@+-]{2,})"
)


def _parse_session_id(text: str) -> str | None:
    stripped = text.strip()
    if not stripped:
        return None
    _, session_id, _ = extract_metadata_from_text(stripped)
    if session_id:
        return session_id

    events = parse_json_events(stripped)
    if events:
        for event in events:
            value = event.get("id")
            if isinstance(value, str) and value.strip():
                return value.strip()

    match = _SESSION_ID_RE.search(stripped)
    if match:
        return match.group(1).rstrip(".,;")

    match = _PLAIN_SESSION_WORD_RE.search(stripped)
    if match:
        return match.group(1).rstrip(".,;")

    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("session_id", "sessionID", "sessionId", "thread_id", "id"):
                value = parsed.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()

    if "\n" not in stripped and " " not in stripped:
        candidate = stripped.strip("\"'")
        if candidate and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200}", candidate):
            return candidate
    return None
