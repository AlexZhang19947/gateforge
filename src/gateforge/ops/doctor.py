"""Environment and configuration self-check (`gateforge doctor`)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from gateforge.routing.config import ConfigError, load_models_config, load_project_profile


def run_doctor(
    *,
    project_id: str | None = None,
    config_root: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    ok = True

    py_ok = sys.version_info >= (3, 10)
    checks.append({"name": "python_version", "ok": py_ok, "detail": sys.version.split()[0]})
    ok = ok and py_ok

    for tool in ("git", "gh", "codex", "opencode", "orca", "dsh", "pi", "claude"):
        found = shutil.which(tool)
        required = tool == "git"
        tool_ok = (found is not None) if required else True
        checks.append({"name": f"cli:{tool}", "ok": tool_ok, "detail": found or "not_in_path", "required": required})
        ok = ok and tool_ok

    try:
        models_cfg = load_models_config(config_root=config_root)
        checks.append(
            {
                "name": "config:models.json",
                "ok": True,
                "detail": f"pools={len(models_cfg.get('pools', {}))}, slots={len(models_cfg.get('slots', {}))}",
            }
        )
    except ConfigError as exc:
        checks.append({"name": "config:models.json", "ok": False, "detail": str(exc)})
        ok = False

    if project_id:
        try:
            prof = load_project_profile(project_id, repo_root=repo_root, config_root=config_root)
            checks.append(
                {
                    "name": f"profile:{project_id}",
                    "ok": True,
                    "detail": f"mode={prof.get('release_topology', {}).get('mode')}, repos={list(prof.get('repos', {}).keys())}",
                }
            )
        except ConfigError as exc:
            checks.append({"name": f"profile:{project_id}", "ok": False, "detail": str(exc)})
            ok = False

    return {"ok": ok, "checks": checks}
