"""Offline route diagnostics. Never acquire credentials or launch a provider."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

from gateforge.routing.config import resolve_crossproof_policy
from gateforge.routing.policy import RoutingPolicyError


def codex_incompatibility(binary="codex"):
    """Recognize the npm distribution without invoking an untrusted executable.

    Absence of a known incompatibility is not positive identity evidence.
    """
    executable = shutil.which(binary)
    if not executable:
        return None
    try:
        target = Path(executable).resolve(strict=True)
        if target.name != "codex.js" or target.parent.name != "bin":
            return None
        manifest = target.parent.parent / "package.json"
        if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 65536:
            return None
        package = json.loads(manifest.read_bytes())
    except (OSError, ValueError, RuntimeError, RecursionError):
        return None
    if (isinstance(package, dict) and package.get("name") == "@openai/codex"
            and package.get("version") == "0.180.0"):
        return "CODEX_TURN_MODEL_UNAVAILABLE"
    return None


def route_readiness(route, profile, tier, risk, *, heavy=False):
    """Report all known blockers without implying runtime or billing authorization."""
    from gateforge.routing.identity import resolve_adapter
    from gateforge.adapters.codex_cli import codex_preflight
    roles = {}
    blockers = []
    for role in ("slot:coordinator", "slot:coder", "slot:auditor"):
        slot = route["frozen_slots"].get(role, {})
        try:
            adapter = resolve_adapter(slot) if slot else None
        except ValueError:
            adapter = None
        problems = []
        if role == "slot:coordinator":
            roles[role] = {"adapter": adapter, "state": "COORDINATION_ONLY", "reasons": []}
            continue
        if not slot:
            problems.append("SLOT_REQUIRED")
        elif adapter == "opencode_cli":
            if slot.get("provider_id") == "opencode-go":
                if not slot.get("subscription_policy"):
                    problems.append("GO_BINDING_REQUIRED")
                problems.append("GO_HOST_CUSTODY_UNAVAILABLE")
            else:
                problems.append("OPENCODE_ISOLATION_REQUIRED")
        elif not hasattr(os, "killpg"):
            problems.append("PROCESS_GROUP_PROOF_UNAVAILABLE")
        elif adapter == "codex_cli":
            if problem := codex_incompatibility():
                problems.append(problem)
            elif problem := codex_preflight():
                problems.append(problem)
        elif adapter == "orca_host":
            if role == "slot:auditor":
                problems.append("ORCA_READ_ONLY_AUTHORITY_REQUIRED")
            if not shutil.which("orca"):
                problems.append("ORCA_NOT_INSTALLED")
        else:
            problems.append("UNSUPPORTED_ADAPTER")
        roles[role] = {"adapter": adapter, "state": "BLOCKED" if problems else "NOT_CHECKED",
                       "reasons": problems}
        blockers.extend(problems)
    check = resolve_crossproof_policy(profile=profile, stage="verify", tier=tier, risk=risk, heavy=heavy)
    if check["verifier"] == "crossproof" or (check["verifier"] == "auto" and shutil.which(check["bin"])):
        blockers.append("CROSSPROOF_ISOLATION_REQUIRED")
    return {"roles": roles, "status": "BLOCKED" if blockers else "NOT_CHECKED",
            "blockers": list(dict.fromkeys(blockers)), "authorized": False}


def require_roles(route, *, rehearsal=False, roles=("slot:coder", "slot:auditor")):
    report = route_readiness(route, {}, "S", "normal")
    for role in roles:
        for problem in report["roles"][role]["reasons"]:
            if rehearsal and problem in {"CODEX_NOT_INSTALLED", "CODEX_TURN_MODEL_UNAVAILABLE",
                                         "CODEX_BINARY_NOT_APPROVED", "CODEX_NATIVE_BINARY_REQUIRED", "CODEX_SANDBOX_UNAVAILABLE",
                                         "CODEX_DEDICATED_LOGIN_REQUIRED", "PROCESS_GROUP_PROOF_UNAVAILABLE",
                                         "ORCA_NOT_INSTALLED"}:
                continue
            raise RoutingPolicyError(problem)


def check_codex_route(route):
    require_roles(route, roles=tuple(role for role in ("slot:coder", "slot:auditor")
                                     if role in route["frozen_slots"]))


def check_frozen_policy(run, profile):
    from gateforge.routing.config import validate_crossproof_policy
    frozen = (run.get("routing_snapshot") or {}).get("verification_policy")
    if ("verification_policy" in run.get("routing_snapshot", {})
            and validate_crossproof_policy(frozen) != validate_crossproof_policy((profile or {}).get("crossproof"))):
        raise RoutingPolicyError("VERIFICATION_POLICY_CHANGED")
