"""Environment and configuration self-check (`gateforge doctor`)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from gateforge.routing.config import ConfigError, load_models_config, load_project_profile

LEGACY_DELIVERY_MATRIX_NOTE = (
    "delivery_matrix evaluates retired v2 orchestration slots and stays fail-closed. "
    "GO_BINDING_REQUIRED, GO_HOST_CUSTODY_UNAVAILABLE, and CROSSPROOF_ISOLATION_REQUIRED "
    "do NOT mean the M3 `gateforge agents` (opencode / opencode-go) adapter or the "
    "v3.1.0 standalone scripts/crossproof_bridge.py are unavailable. "
    "Verify active adapters with `gateforge agents check --agent opencode` and see docs/LOCAL.md."
)

LEGACY_CROSSPROOF_NOTE = (
    "Evaluates retired v2 automatic crossproof orchestration and stays fail-closed; "
    "does NOT mean the v3.1.0 standalone scripts/crossproof_bridge.py is unavailable. "
    "See docs/LOCAL.md."
)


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

    for tool in ("git", "gh", "codex", "opencode", "orca", "dsh", "pi", "claude", "crossproof"):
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
            if any(row["name"] == "config:models.json" and row["ok"] for row in checks):
                from gateforge.routing.policy import build_frozen_routing_snapshot
                from gateforge.routing.readiness import route_readiness
                route = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=prof, track="standard")
                matrix = {f"{tier}/{risk}": route_readiness(route, prof, tier, risk)
                          for tier in ("S", "M", "L") for risk in ("normal", "high")}
                delivery_ok = not any(x["blockers"] for x in matrix.values())
                checks.append({
                    "name": "delivery_matrix",
                    "ok": delivery_ok,
                    "detail": matrix,
                    "note": LEGACY_DELIVERY_MATRIX_NOTE,
                })
                ok = ok and delivery_ok
            cp_cfg = prof.get("crossproof")
            if isinstance(cp_cfg, dict) and cp_cfg:
                cp_bin = str(cp_cfg.get("bin") or "crossproof")
                cp_found = shutil.which(cp_bin) or (cp_bin if Path(cp_bin).is_file() else None)
                requires_cp = (
                    cp_cfg.get("discuss_verifier") == "crossproof"
                    or cp_cfg.get("verify_verifier") == "crossproof"
                )
                cp_ok = not requires_cp
                checks.append(
                    {
                        "name": f"crossproof:{project_id}",
                        "ok": cp_ok,
                        "detail": (
                            "CROSSPROOF_ISOLATION_REQUIRED "
                            f"tiers={cp_cfg.get('enabled_tiers')}, risks={cp_cfg.get('enabled_risks')}, "
                            f"discuss={cp_cfg.get('discuss_verifier')}, verify={cp_cfg.get('verify_verifier')}, "
                            f"bin={cp_found or 'not_in_path'}, auto_trace_dir={cp_cfg.get('auto_trace_dir')}"
                        ),
                        "note": LEGACY_CROSSPROOF_NOTE,
                    }
                )
                ok = ok and cp_ok
        except ConfigError as exc:
            checks.append({"name": f"profile:{project_id}", "ok": False, "detail": str(exc)})
            ok = False

    return {"ok": ok, "checks": checks}
