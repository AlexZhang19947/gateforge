"""Auxiliary misoperation guard (NOT a security sandbox).

Intercepts obvious destructive commands before shell execution. Untrusted or
model-generated code must still run in an isolated network-free container/sandbox.
"""

from __future__ import annotations

import re

_DENY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dropdb", re.compile(r"\bdropdb\b", re.I)),
    ("alembic_downgrade", re.compile(r"\balembic\s+downgrade\b", re.I)),
    ("docker_buildx_rm", re.compile(r"\bdocker\s+buildx\s+rm\b", re.I)),
    ("git_force_push", re.compile(r"\bgit\s+push\b[^\n]*(?:--force|-f\b)", re.I)),
    ("git_reset_hard", re.compile(r"\bgit\s+reset\s+--hard\b", re.I)),
    ("rm_rf_root", re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$)")),
)


class CommandBlockedError(PermissionError):
    """Raised when a command hits the auxiliary CommandDenyGuard."""


def assert_command_allowed(command: str) -> None:
    for rule_name, pattern in _DENY_PATTERNS:
        if pattern.search(command):
            raise CommandBlockedError(f"Command blocked by auxiliary guard ({rule_name}): {command!r}")
