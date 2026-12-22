"""Container-isolated counterexample verification sandbox and Crossproof validator.

The sandbox command is hardened: no network, read-only root filesystem,
all Linux capabilities dropped, no privilege escalation, bounded pids/memory/cpu,
read-only bind mounts for the snapshot and script, and a writable tmpfs for
``/tmp``.  No host environment variables or credentials are forwarded.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

CONTAINER_SNAPSHOT_TARGET = "/sandbox/snapshot"
CONTAINER_SCRIPT_TARGET = "/sandbox/script.py"


def build_isolated_docker_command(
    *,
    image: str,
    snapshot_dir: Path,
    script_path: Path,
    runtime: str = "python",
    memory_limit: str = "256m",
    cpus: str = "1",
    pids_limit: int = 64,
) -> list[str]:
    """Build a hardened, network-free, read-only container invocation."""
    if not isinstance(image, str) or not image.strip():
        raise ValueError("image must be a non-empty string")
    if not isinstance(runtime, str) or not runtime.strip():
        raise ValueError("runtime must be a non-empty string")
    snapshot = Path(snapshot_dir)
    script = Path(script_path)
    return [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit",
        str(int(pids_limit)),
        "--memory",
        str(memory_limit),
        "--cpus",
        str(cpus),
        "--user",
        "65534:65534",
        "--tmpfs",
        "/tmp:rw,size=64m,nosuid,nodev",
        "-v",
        f"{snapshot}:{CONTAINER_SNAPSHOT_TARGET}:ro",
        "-v",
        f"{script}:{CONTAINER_SCRIPT_TARGET}:ro",
        "--workdir",
        CONTAINER_SNAPSHOT_TARGET,
        image,
        runtime,
        CONTAINER_SCRIPT_TARGET,
    ]


def _exit_code(run: dict[str, Any]) -> int | None:
    code = run.get("exit_code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return code


def validate_counterexample(
    *,
    base_run: dict,
    head_run: dict,
    script_cas_sha256: str,
    stdout_cas_sha256: str,
) -> dict[str, Any]:
    """Enforce the strict Crossproof invariant: base PASS -> head FAIL only.

    Any timeout, base failure, or head success makes the counterexample invalid
    and strips veto power (fail-closed).
    """
    base_code = _exit_code(base_run or {})
    head_code = _exit_code(head_run or {})
    base_timed_out = bool((base_run or {}).get("timed_out"))
    head_timed_out = bool((head_run or {}).get("timed_out"))

    reasons: list[str] = []
    if base_timed_out:
        reasons.append("base run timed out")
    if head_timed_out:
        reasons.append("head run timed out")
    if base_code is None:
        reasons.append("base run has missing or invalid exit_code")
    elif base_code != 0:
        reasons.append(f"base run did not pass (exit_code={base_code})")
    if head_code is None:
        reasons.append("head run has missing or invalid exit_code")
    elif head_code == 0:
        reasons.append("head run passed (exit_code=0)")

    valid = not reasons
    return {
        "verdict": "VALIDATED_COUNTEREXAMPLE" if valid else "INVALID_COUNTEREXAMPLE",
        "veto_power": valid,
        "reason": (
            "base passed and head failed without timeouts"
            if valid
            else "; ".join(reasons)
        ),
        "script_cas_sha256": script_cas_sha256,
        "stdout_cas_sha256": stdout_cas_sha256,
        "base_exit_code": base_code,
        "head_exit_code": head_code,
        "base_timed_out": base_timed_out,
        "head_timed_out": head_timed_out,
    }
