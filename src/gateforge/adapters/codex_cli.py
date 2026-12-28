"""Headless Codex CLI execution adapter."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from typing import Any, Callable

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.isolation import clean_env, sandbox
from gateforge.core.metering import unique_fields
from gateforge.adapters.process_utils import call_runner


def _dedicated_login() -> Path:
    from gateforge.routing.config import default_config_root
    directory = default_config_root() / "codex"
    return directory / "auth.json"


def _approved_digest(login):
    """A private operator pin is provisioned separately from the executable."""
    pin = login.parent / "codex.sha256"
    try:
        info = pin.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size not in (64, 65)):
            return None
        return pin.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _matches_pin(target, login):
    expected = _approved_digest(login)
    if not expected:
        return False
    checksum = hashlib.sha256()
    with target.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest() == expected


def codex_preflight(binary="codex") -> str | None:
    """Static capabilities only. Never open authentication files or start a client."""
    executable = shutil.which(binary)
    if not executable:
        return "CODEX_NOT_INSTALLED"
    if sys.platform != "darwin" or not os.access("/usr/bin/sandbox-exec", os.X_OK):
        return "CODEX_SANDBOX_UNAVAILABLE"
    try:
        target = Path(executable).resolve(strict=True)
        if not target.is_file() or target.stat().st_mode & 0o022:
            return "CODEX_NATIVE_BINARY_REQUIRED"
        with target.open("rb") as stream:
            if stream.read(4) not in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                                      b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
                return "CODEX_NATIVE_BINARY_REQUIRED"
    except (OSError, RuntimeError):
        return "CODEX_NATIVE_BINARY_REQUIRED"
    try:
        login = _dedicated_login()
        directory = login.parent
        if (directory.resolve(strict=True) != directory or directory.stat().st_uid != os.getuid()
                or directory.stat().st_mode & 0o077 or set(directory.iterdir()) - {login, directory / "codex.sha256"}):
            return "CODEX_DEDICATED_LOGIN_REQUIRED"
        info = login.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not info.st_size):
            return "CODEX_DEDICATED_LOGIN_REQUIRED"
        if not _matches_pin(target, login):
            return "CODEX_BINARY_NOT_APPROVED"
    except (OSError, RuntimeError):
        return "CODEX_DEDICATED_LOGIN_REQUIRED"
    return None


def _one_turn(stdout: str) -> tuple[str, dict[str, Any], str]:
    """Decode exactly one CLI thread and completed turn. No recovery from broken JSONL."""
    events = [json.loads(line, object_pairs_hook=unique_fields) for line in stdout.splitlines() if line.strip()]
    if len(events) < 3 or not all(isinstance(event, dict) for event in events):
        raise ValueError("Missing turn")
    if (events[0]["type"] != "thread.started" or events[1]["type"] != "turn.started"
            or events[-1]["type"] != "turn.completed"):
        raise ValueError("Unexpected lifecycle")
    thread = events[0]["thread_id"]
    if not isinstance(thread, str) or not thread.strip():
        raise ValueError("Missing thread")
    model = events[-1].get("model")
    for event in events:
        if (event.get("thread_id", thread) != thread or event.get("error") is not None
                or event.get("model", model) != model):
            raise ValueError("Inconsistent thread or model")
    answer = ""
    final_seen = False
    for event in events[2:-1]:
        if event["type"] not in ("item.started", "item.updated", "item.completed"):
            raise ValueError("Unknown or incomplete turn")
        item = event["item"]
        if not isinstance(item, dict) or item["type"] == "error":
            raise ValueError("Invalid item")
        if event["type"] == "item.completed" and item["type"] == "agent_message":
            if item.get("phase") == "commentary":
                continue
            if final_seen or item.get("phase") not in (None, "final_answer"):
                raise ValueError("Ambiguous final message")
            final_seen = True
            answer = item["text"]
            if not isinstance(answer, str):
                raise ValueError("Invalid answer")
    return thread, events[-1], answer


class CodexCliAdapter:
    """ExecutorAdapter implementation for the headless Codex CLI."""

    engine_name = "codex_cli"

    def __init__(
        self,
        runner: Callable[..., Any] | None = None,
        *,
        binary: str = "codex",
        executable: str | None = None,
    ) -> None:
        self._runner = runner
        self._binary = executable or binary

    def is_available(self) -> bool:
        return self._runner is not None or codex_preflight(self._binary) is None

    def build_command(self, *, prompt: str, model: str, effort: str, read_only: bool = False) -> list[str]:
        cmd = [
            self._binary,
            "exec",
            "--ephemeral",
            "--json",
            "-s", "read-only" if read_only else "workspace-write",
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={effort}",
        ]
        cmd.extend(["--", prompt])
        return cmd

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
        if self._runner is None:
            from gateforge.routing.readiness import codex_incompatibility
            if reason := codex_incompatibility(self._binary):
                raise RuntimeError(reason)
        cmd = self.build_command(prompt=prompt, model=model, effort=effort, read_only=read_only)
        with tempfile.TemporaryDirectory(prefix="gf-codex-") as root:
            home = Path(root).resolve()
            env = {**clean_env(home), "CODEX_HOME": str(home)}
            if self._runner is None:
                executable = shutil.which(self._binary)
                if not executable:
                    raise RuntimeError("CODEX_NOT_INSTALLED")
                binary = Path(executable).resolve(strict=True)
                if reason := codex_preflight(str(binary)):
                    raise RuntimeError(reason)
                login, work = _dedicated_login(), Path(cwd).resolve(strict=True)
                if (login.is_relative_to(work) or work.is_relative_to(login.parent)
                        or binary.is_relative_to(work)):
                    raise RuntimeError("CODEX_UNSAFE_WORKSPACE")
                # The client receives a private scratch home. Its only persistent
                # input is a read-only link to a separately provisioned login.
                if not _matches_pin(binary, login):
                    raise RuntimeError("CODEX_BINARY_NOT_APPROVED")
                (home / "auth.json").symlink_to(login)
                cmd[0] = str(binary)
                cmd = sandbox(cmd, home=home, work=work, mode="review" if read_only else "implement",
                              login=login)
            raw = call_runner(self._runner, cmd, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
        # The assistant can print JSON or "model: ...". Never interpret its payload as metadata.
        try:
            session_id, turn, answer = _one_turn(raw.stdout)
        except (ValueError, KeyError, TypeError):
            session_id, turn, answer = None, {}, ""
        actual_model = turn.get("model") if isinstance(turn.get("model"), str) else None
        usage = turn.get("usage")
        return EngineInvocationResult(
            exit_code=raw.exit_code,
            stdout=answer,
            evidence_source="codex_turn" if actual_model else "unknown",
            stderr=raw.stderr,
            declared_model=model,
            actual_model=actual_model,
            session_id=session_id,
            usage=usage,
            timed_out=raw.timed_out,
            exit_reason=raw.exit_reason,
            cleanup_receipt=raw.cleanup_receipt,
        )
