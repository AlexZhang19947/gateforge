"""Restricted environment and checks for local control-plane Git operations."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

from gateforge.core.fsm import TransitionError


def local_git_env():
    # Preserve identity and applicable Git policy. Never pass arbitrary client
    # secrets, index overrides or injected configuration to Git children.
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "XDG_CONFIG_HOME", "SystemRoot",
            "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
    return {**{k: os.environ[k] for k in keep if k in os.environ},
            "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}


def check_local_git(repo: Path, *, observer=None):
    """Do not silently suppress a required hook, signing program or filter."""
    if any(name in os.environ for name in (
            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG",
            "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")):
        raise TransitionError("GIT_POLICY_SOURCE_REVIEW_REQUIRED")

    def read(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              stdin=subprocess.DEVNULL, env=local_git_env(), check=True).stdout

    if observer:
        read = observer
    keys = read("config", "--name-only", "--list", "--null",
                "--no-includes" if observer else "--includes").lower().split(b"\0")
    if observer and b"include.path" in keys:
        raise TransitionError("GIT_INCLUDED_POLICY_REVIEW_REQUIRED")
    if b"commit.gpgsign" in keys and read("config", "--bool", "commit.gpgsign").strip() != b"false":
        raise TransitionError("GIT_SIGNING_REVIEW_REQUIRED")
    for key in keys:
        if key.startswith(b"includeif."):
            raise TransitionError("GIT_CONDITIONAL_POLICY_REVIEW_REQUIRED")
        if key.startswith(b"gpg.") and key.endswith(b".program"):
            raise TransitionError("GIT_SIGNING_REVIEW_REQUIRED")
        if (key in (b"core.hookspath", b"core.fsmonitor", b"diff.external", b"core.sshcommand")
                or key.startswith(b"filter.") or
                (key.startswith(b"diff.") and key.endswith((b".command", b".textconv")))):
            raise TransitionError("GIT_HELPER_REVIEW_REQUIRED")
    hooks = Path(os.fsdecode(read("rev-parse", "--git-path", "hooks").rstrip(b"\n")))
    if not hooks.is_absolute():
        hooks = repo / hooks
    if hooks.is_symlink() or (hooks.exists() and any(
            not hook.name.endswith(".sample") and os.access(hook, os.X_OK) for hook in hooks.iterdir())):
        raise TransitionError("GIT_HOOK_REVIEW_REQUIRED")
