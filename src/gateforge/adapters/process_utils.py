"""Process-group execution helpers and best-effort CLI output metadata parsing."""

from __future__ import annotations

import inspect
import json
import os
import re
import signal
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    exit_reason: str = "completed"
    cleanup_receipt: dict[str, Any] | None = None


def _default_exit_reason(exit_code: int, timed_out: bool) -> str:
    if timed_out:
        return "timeout"
    if exit_code == 0:
        return "completed"
    if exit_code < 0:
        return "signal"
    return "nonzero_exit"


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _signal_process_group(pid: int, sig: int) -> bool:
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _is_process_group_alive(pid: int) -> bool:
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(
    proc: subprocess.Popen[str],
    exc: subprocess.TimeoutExpired,
) -> tuple[str, str, dict[str, Any]]:
    """Terminate the whole process group on POSIX, or the child process on Windows, and reap."""
    signals_sent: list[str] = []
    if hasattr(os, "killpg"):
        if _signal_process_group(proc.pid, signal.SIGTERM):
            signals_sent.append("SIGTERM")
    else:
        try:
            proc.terminate()
            signals_sent.append("SIGTERM")
        except OSError:
            pass
    try:
        out, err = proc.communicate(timeout=1.0)
        out_text = _as_text(out) or _as_text(exc.stdout)
        err_text = _as_text(err) or _as_text(exc.stderr)
    except subprocess.TimeoutExpired:
        if hasattr(os, "killpg"):
            if _signal_process_group(proc.pid, signal.SIGKILL):
                signals_sent.append("SIGKILL")
        else:
            try:
                proc.kill()
                signals_sent.append("SIGKILL")
            except OSError:
                pass
        try:
            out, err = proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
            out, err = proc.communicate()
        out_text = _as_text(out) or _as_text(exc.stdout)
        err_text = _as_text(err) or _as_text(exc.stderr)

    # Ensure no lingering process group member survives after reap.
    if hasattr(os, "killpg") and _is_process_group_alive(proc.pid):
        if _signal_process_group(proc.pid, signal.SIGKILL):
            signals_sent.append("SIGKILL_SWEEP")

    pg_terminated = (not _is_process_group_alive(proc.pid)) if hasattr(os, "killpg") else (proc.poll() is not None)
    receipt = {
        "pgid": proc.pid,
        "signals_sent": signals_sent,
        "reaped": proc.returncode is not None,
        "final_returncode": proc.returncode,
        "process_group_terminated": bool(pg_terminated),
    }
    return out_text, err_text, receipt


def run_in_process_group(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout_seconds: float = 600.0,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> ProcessResult:
    """Run a command in its own process group (POSIX) or subprocess (Windows) and reap on wall-clock timeout.

    Wall-clock timeout enforces a hard total ceiling: normal silent execution is allowed until
    timeout_seconds expires, and noisy stdout/stderr cannot extend the deadline.
    """
    if not cmd:
        raise ValueError("cmd must not be empty")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout_seconds)
        exit_code = int(proc.returncode if proc.returncode is not None else -1)
        pg_terminated = (not _is_process_group_alive(proc.pid)) if hasattr(os, "killpg") else (proc.poll() is not None)
        receipt = {
            "pgid": proc.pid,
            "signals_sent": [],
            "reaped": proc.returncode is not None,
            "final_returncode": exit_code,
            "process_group_terminated": bool(pg_terminated),
        }
        return ProcessResult(
            exit_code=exit_code,
            stdout=_as_text(out),
            stderr=_as_text(err),
            timed_out=False,
            exit_reason=_default_exit_reason(exit_code, False),
            cleanup_receipt=receipt,
        )
    except subprocess.TimeoutExpired as exc:
        out_text, err_text, receipt = _terminate_process_group(proc, exc)
        exit_code = int(proc.returncode if proc.returncode is not None else -1)
        return ProcessResult(
            exit_code=exit_code,
            stdout=out_text,
            stderr=err_text,
            timed_out=True,
            exit_reason="timeout",
            cleanup_receipt=receipt,
        )


def _coerce_process_result(raw: Any) -> ProcessResult:
    if isinstance(raw, ProcessResult):
        return raw
    if isinstance(raw, Mapping):
        code = int(raw.get("exit_code", raw.get("returncode", 0)))
        timed_out = bool(raw.get("timed_out", False))
        exit_reason = str(raw.get("exit_reason") or _default_exit_reason(code, timed_out))
        cleanup_receipt = raw.get("cleanup_receipt")
        return ProcessResult(
            code,
            _as_text(raw.get("stdout")),
            _as_text(raw.get("stderr")),
            timed_out,
            exit_reason,
            dict(cleanup_receipt) if isinstance(cleanup_receipt, Mapping) else None,
        )
    if isinstance(raw, tuple):
        if len(raw) >= 4:
            code = int(raw[0])
            timed_out = bool(raw[3])
            return ProcessResult(
                code,
                _as_text(raw[1]),
                _as_text(raw[2]),
                timed_out,
                _default_exit_reason(code, timed_out),
            )
        if len(raw) == 3:
            code = int(raw[0])
            return ProcessResult(
                code,
                _as_text(raw[1]),
                _as_text(raw[2]),
                False,
                _default_exit_reason(code, False),
            )
        raise TypeError(f"Unsupported runner tuple result of length {len(raw)}")
    exit_code = getattr(raw, "exit_code", getattr(raw, "returncode", None))
    if exit_code is None:
        raise TypeError(f"Runner returned unsupported result object: {type(raw).__name__}")
    code = int(exit_code)
    timed_out = bool(getattr(raw, "timed_out", False))
    exit_reason = str(getattr(raw, "exit_reason", None) or _default_exit_reason(code, timed_out))
    cleanup_receipt = getattr(raw, "cleanup_receipt", None)
    return ProcessResult(
        code,
        _as_text(getattr(raw, "stdout", "")),
        _as_text(getattr(raw, "stderr", "")),
        timed_out,
        exit_reason,
        dict(cleanup_receipt) if isinstance(cleanup_receipt, Mapping) else None,
    )


def call_runner(
    runner: Callable[..., Any] | None,
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout_seconds: float = 600.0,
    env: dict[str, str] | None = None,
) -> ProcessResult:
    """Invoke an injected runner (or the default process-group runner) with compatible kwargs."""
    fn = runner if runner is not None else run_in_process_group
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        raw = fn(cmd, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
        return _coerce_process_result(raw)

    params = sig.parameters
    has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    for name, value in (("cwd", cwd), ("timeout_seconds", timeout_seconds), ("env", env)):
        param = params.get(name)
        if has_varkw or (
            param is not None
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            kwargs[name] = value
    raw = fn(cmd, **kwargs)
    return _coerce_process_result(raw)


def parse_json_events(text: str) -> list[dict[str, Any]]:
    """Parse JSONL output, falling back to a single pretty-printed JSON document."""
    stripped = text.strip()
    if not stripped:
        return []
    events: list[dict[str, Any]] = []
    for line in stripped.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
        elif isinstance(parsed, list):
            events.extend(item for item in parsed if isinstance(item, dict))
    if events:
        return events
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _walk_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _normalize_key(key: Any) -> str:
    return str(key).replace("_", "").replace("-", "").lower()


_SESSION_KEYS = {"sessionid", "threadid", "conversationid", "session"}
_MODEL_KEYS = {"model", "modelid", "modelname"}
_USAGE_KEYS = {"usage", "tokenusage", "tokens"}


def _nested_string(value: Any, keys: set[str]) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            if _normalize_key(child_key) in keys and isinstance(child_value, str) and child_value.strip():
                return child_value.strip()
    return None


def extract_metadata_from_events(events: list[dict[str, Any]]) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Best-effort extraction of (actual_model, session_id, usage) from parsed JSON events."""
    explicit_model: str | None = None
    generic_model: str | None = None
    session_id: str | None = None
    usage: dict[str, Any] | None = None

    for event in events:
        for node in _walk_dicts(event):
            for key, value in node.items():
                nk = _normalize_key(key)
                if nk == "actualmodel":
                    candidate = _nested_string(value, {"id", "modelid", "name", "model"})
                    if candidate and explicit_model is None:
                        explicit_model = candidate
                elif nk in _MODEL_KEYS:
                    candidate = _nested_string(value, {"id", "modelid", "name", "model"})
                    if candidate and generic_model is None:
                        generic_model = candidate
                if nk in _SESSION_KEYS:
                    candidate = _nested_string(value, {"id", "sessionid", "threadid"})
                    if candidate and session_id is None:
                        session_id = candidate
                if nk in _USAGE_KEYS and isinstance(value, dict) and value:
                    if usage is None:
                        usage = {}
                    for usage_key, usage_value in value.items():
                        usage[usage_key] = usage_value

    return explicit_model or generic_model, session_id, usage


_PLAIN_SESSION_RE = re.compile(
    r"(?im)\b(?:session[_-]?id|thread[_-]?id|conversation[_-]?id)\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200})"
)
_PLAIN_ACTUAL_MODEL_RE = re.compile(
    r"(?im)\bactual[_-]?model\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200})"
)
_PLAIN_MODEL_RE = re.compile(
    r"(?im)^\s*model\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,200})"
)
_PLAIN_USAGE_RE = re.compile(r"(?im)^\s*usage\s*[:=]\s*(\{.*\})\s*$")


def extract_metadata_from_text(text: str) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Extract metadata from JSONL output, or conservative key/value lines in plain text."""
    events = parse_json_events(text)
    if events:
        return extract_metadata_from_events(events)

    model: str | None = None
    match = _PLAIN_ACTUAL_MODEL_RE.search(text)
    if match:
        model = match.group(1).rstrip(".,;")
    else:
        match = _PLAIN_MODEL_RE.search(text)
        if match:
            model = match.group(1).rstrip(".,;")

    session_id: str | None = None
    match = _PLAIN_SESSION_RE.search(text)
    if match:
        session_id = match.group(1).rstrip(".,;")

    usage: dict[str, Any] | None = None
    match = _PLAIN_USAGE_RE.search(text)
    if match:
        try:
            parsed = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed:
            usage = parsed

    return model, session_id, usage
