"""Optional Orca host runtime adapter (launch, wait, read)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import shutil
from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.isolation import clean_env
from gateforge.core.model_invocation import uncertain
from gateforge.adapters.process_utils import (
    call_runner,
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

        with tempfile.TemporaryDirectory(prefix="gf-orca-") as root:
            return self._launch(agent_id, model, prompt, workspace, effort, timeout_seconds, clean_env(Path(root)))

    def _launch(self, agent_id, model, prompt, workspace, effort, timeout_seconds, env):
        binary = self._binary if self._runner is not None else self._which_fn(self._binary)
        if not binary:
            raise HostUnavailableError("orca CLI is not available on PATH")
        launch_cmd = [
            binary,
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
            env=env,
        )
        session_id = _acknowledge(launch)

        send = call_runner(
            self._runner,
            [binary, "agent", "send", session_id, prompt, "--json"],
            cwd=workspace,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        request_id = _acknowledge(send, session=session_id)

        wait_budget = max(1, int(timeout_seconds))
        wait = call_runner(
            self._runner,
            [binary, "agent", "wait", request_id, "--timeout", str(wait_budget), "--json"],
            cwd=workspace,
            timeout_seconds=timeout_seconds + 10.0,
            env=env,
        )
        _acknowledge(wait, session=session_id, request=request_id)

        read = call_runner(
            self._runner,
            [binary, "agent", "read", session_id, "--json"],
            cwd=workspace,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        try:
            records = _records(read, terminal=True)
            if len(records) != 1:
                raise ValueError
            result = records[0].get("result", records[0])
            if not isinstance(result, dict) or not any(k in result for k in SESSION_KEYS):
                raise ValueError
            _identity([result], REQUEST_KEYS, expected=request_id)
            answers = [part[k] for part in _metadata(records[0])
                       for k in ("text", "answer", "stdout", "output") if k in part]
            answer = result.get("text")
            if not isinstance(answer, str) or not answer.strip() or answers != [answer]:
                raise ValueError
            if any(part.get("model", result.get("model")) != result.get("model")
                   for part in _metadata(records[0])):
                raise ValueError
            usage = result.get("usage")
            if isinstance(usage, dict):
                records.append(usage)
            _identity(records, SESSION_KEYS, expected=session_id)
            _identity(records, REQUEST_KEYS, expected=request_id)
            actual_model = result.get("model")
            attributable = True
        except (ValueError, TypeError, RecursionError):
            actual_model, usage, attributable = None, None, False
        return EngineInvocationResult(
            exit_code=read.exit_code,
            evidence_source="orca_read" if actual_model else "unknown",
            stdout=answer if attributable else "",
            stderr=read.stderr,
            declared_model=model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage if isinstance(usage, dict) else None,
            timed_out=read.timed_out,
            cleanup_receipt=read.cleanup_receipt,
            exit_reason=read.exit_reason if attributable else "unknown",
        )


SESSION_KEYS = ("session_id", "sessionId", "sessionID", "orcaSessionId", "thread_id", "threadId",
                "conversation_id", "conversationId")
REQUEST_KEYS = ("request_id", "requestId", "requestID")


def _metadata(record):
    """Only traverse transport wrappers, never assistant text or arbitrary payloads."""
    yield record
    for key in ("result", "outcome", "session", "request"):
        nested = record.get(key)
        if isinstance(nested, dict):
            if key in ("session", "request") and "id" in nested:
                yield {key + "_id": nested["id"]}
            yield from _metadata(nested)


_DONE = {"done","completed","success","succeeded","ok","idle","finished"}
_ACTIVE = {"running","accepted","created","active","started","queued","in_progress","pending",
           "sent","submitted","journaled"}


def _records(response, *, terminal=False):
    from gateforge.core.metering import unique_fields
    if response.exit_code != 0 or uncertain(response):
        raise ValueError
    data = json.loads(response.stdout, object_pairs_hook=unique_fields)
    rows = data if isinstance(data, list) else [data]
    if not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError
    for row in rows:
        for part in _metadata(row):
            if (part.get("ok",True) is not True or part.get("success",True) is not True
                    or part.get("error") is not None):
                raise ValueError
            statuses = {str(part[k]).lower() for k in ("state","status") if k in part}
            if not statuses <= _DONE and (terminal or not statuses <= _ACTIVE):
                raise ValueError
    return rows


def _identity(rows, keys, *, expected=None):
    ids = [part[k] for row in rows for part in _metadata(row) for k in keys if k in part]
    if expected is not None:
        if (keys == REQUEST_KEYS and not ids) or any(item != expected for item in ids):
            raise ValueError
        return expected
    if not ids and len(rows) == 1 and "result" not in rows[0]:
        ids = [rows[0].get("id")]
    if (not ids or not isinstance(ids[0], str) or not ids[0].strip()
            or any(item != ids[0] for item in ids)):
        raise ValueError
    return ids[0]


def _acknowledge(response, *, session=None, request=None):
    try:
        rows = _records(response, terminal=request is not None)
        sid = _identity(rows, SESSION_KEYS, expected=session)
        if session is None:
            return sid
        rid = _identity(rows, REQUEST_KEYS, expected=request)
        if request is not None:
            if len(rows) != 1:
                raise ValueError
            states = [str(part[k]).lower() for row in rows for part in _metadata(row)
                      for k in ("state","status") if k in part]
            if not states or any(s not in _DONE for s in states):
                raise ValueError
        return rid
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError("ORCA_ACKNOWLEDGEMENT_UNVERIFIED") from None
