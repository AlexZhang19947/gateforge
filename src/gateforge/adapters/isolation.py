"""Small, explicit environments. Containment is mandatory for the Go runtime."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


class IsolationError(RuntimeError):
    pass


def clean_env(home: Path) -> dict[str, str]:
    home = home.resolve()
    return {
        "HOME": str(home), "TMPDIR": str(home), "TMP": str(home), "TEMP": str(home),
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"), "XDG_STATE_HOME": str(home / "state"),
        "GH_CONFIG_DIR": str(home / "gh"), "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0",
    }


def sandbox(command: list[str], *, home: Path, work: Path, mode: str, db: Path | None = None,
            login: Path | None = None) -> list[str]:
    """Deny by default. Only the dedicated provider binary needs outbound access."""
    launcher = "/usr/bin/sandbox-exec"
    if sys.platform != "darwin" or not os.access(launcher, os.X_OK):
        raise IsolationError("UNSUPPORTED: required process isolation unavailable")
    if mode not in {"probe", "metadata", "review", "implement", "check"}:
        raise IsolationError("Unsupported permission profile")
    home, work = home.resolve(), work.resolve()
    binary = Path(command[0]).resolve(strict=True)

    def path(p: Path) -> str:
        return json.dumps(str(p), ensure_ascii=False)

    rules = [
        '''(version 1)(deny default)(import "dyld-support.sb")''',
        "(allow sysctl-read mach-lookup)(allow signal (target self))",
        "(allow file-read-metadata)",
        '(allow file-read* (subpath "/System/Library") (subpath "/usr/lib") (subpath "/usr/share")'
        ' (subpath "/opt/homebrew/Cellar") (subpath "/opt/homebrew/opt") (subpath "/usr/bin") (subpath "/bin") (subpath "/dev") (subpath "/private/etc/ssl")'
        ' (literal "/private/etc/localtime") (literal "/private/etc/hosts") (literal "/private/etc/resolv.conf"))',
        '(allow file-write* (literal "/dev/null"))',
        f"(allow file-read* (literal {path(binary)}))",
        f"(allow file-read* file-write* (subpath {path(home)}))",
    ]
    if mode in {"review", "implement", "check"}:
        access = "file-read* file-write*" if mode == "implement" else "file-read*"
        rules.append(f"(allow {access} (subpath {path(work)}))")
        for name in (".git", ".opencode", ".env", ".env.local", "opencode.json", "opencode.jsonc"):
            rules.append(f"(deny file-read* file-write* (subpath {path(work / name)}))")
    if login is not None:
        if mode not in {"review", "implement"} or db is not None or login.resolve(strict=True) != login:
            raise IsolationError("Invalid managed login")
        rules.extend([f"(allow file-read* (literal {path(login)}))",
                      f"(deny file-write* (subpath {path(login.parent)}))",
                      f'(deny file-read* file-write* (subpath {path(work / ".codex")}))'])
    if mode == "check":
        rules.extend(["(allow process-fork process-exec)",
                      f"(allow file-read* (subpath {path(Path(sys.base_prefix).resolve(strict=True))})"
                      f" (subpath {path(Path(sys.prefix).resolve())}) (subpath {path(Path(sys.executable).parent.resolve())}))"])
    else:
        rules.extend([f"(allow process-exec (literal {path(binary)}))", "(allow network-outbound)"])
        if db is not None:
            # OpenCode --standalone forks this exact binary and binds an ephemeral
            # loopback server. Bun also needs the system timezone database.
            rules.extend(["(allow process-fork)",
                          '(allow network-bind network-inbound (local ip "localhost:*"))',
                          '(allow file-read* (subpath "/private/var/db/timezone"))'])
            rules.append(f"(allow file-read* (literal {path(db.parent / 'billing.json')}))")
            for suffix in ("", "-journal", "-wal", "-shm"):
                rules.append(f"(allow file-read* file-write* (literal {path(Path(str(db) + suffix))}))")
    return [launcher, "-p", "\n".join(rules), *command]
