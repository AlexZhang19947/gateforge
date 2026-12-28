"""Bind user-declared scope and the project's two Crossproof stages."""
from __future__ import annotations

import os

from gateforge.core.fsm import match_high_risk_paths
from gateforge.core.model_invocation import digest
from gateforge.routing.config import ConfigError, resolve_crossproof_policy, validate_crossproof_policy


def local_actor():
    if hasattr(os, "getuid"):
        return f"local-uid:{os.getuid()}"
    if os.name == "nt":
        # Do not derive an approval identity from mutable environment variables.
        import ctypes
        name = ctypes.create_unicode_buffer(257)
        size = ctypes.c_ulong(len(name))
        if ctypes.windll.advapi32.GetUserNameW(name, ctypes.byref(size)) and name.value:
            return f"local-user:{name.value}"
    raise ConfigError("Cannot identify local approver")


def _paths(layer, key):
    values = layer.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ConfigError(f"Invalid {key}")
    return values


def high_risk_scope(profile, paths):
    return bool(match_high_risk_paths(paths, _paths(profile or {}, "high_risk_paths")))


def verification_fingerprint(profile):
    return digest(validate_crossproof_policy((profile or {}).get("crossproof")))


def require_assignment_policy(contract, profile, *, heavy=False, cli_verifier=None, cli_bin=None):
    """Check discussion provenance if applicable, and return effective verification policy."""
    policy = contract.get("rfc_policy")
    required_paths = contract.get("must_change_paths", [])
    if "approval" in contract or policy is not None:
        if not isinstance(policy, dict) or not profile or profile.get("project_id") != contract["project_id"]:
            raise ConfigError("RFC_TARGET_PROFILE_REQUIRED")
        if (policy.get("tier") not in ("S", "M", "L") or policy.get("risk") not in ("normal", "high")
                or type(policy.get("heavy")) is not bool):
            raise ConfigError("Invalid original RFC scope")
        if policy.get("target_policy_sha256") != verification_fingerprint(profile):
            raise ConfigError("RFC_VERIFICATION_POLICY_CHANGED")
    if required_paths or policy:
        repos = [r for r in (profile or {}).get("repos", {}).values() if r.get("repo_id") == contract["repo_id"]]
        if len(repos) != 1:
            raise ConfigError("RFC_TARGET_REPOSITORY_REQUIRED")
        for layer in (profile, profile.get("verification") or {}, repos[0], repos[0].get("verification") or {}):
            if match_high_risk_paths(required_paths, _paths(layer, "protected_test_paths")):
                raise ConfigError("REQUIRED_CHANGE_PROTECTED")
    original = policy or {}
    escalated = (heavy or contract.get("track") == "heavy" or original.get("heavy", False)
                 or high_risk_scope(profile, contract.get("expected_paths", [])))
    scope = dict(profile=profile, tier=contract.get("tier"), risk=contract.get("risk"), heavy=escalated,
                 original_tier=original.get("tier"), original_risk=original.get("risk"))
    if policy:
        discussion = resolve_crossproof_policy(stage="discuss", **scope)
        if discussion["verifier"] == "crossproof" and profile["crossproof"].get("required", True):
            evidence = contract.get("decision_evidence") or {}
            if (policy.get("discuss_bin_sha256") != digest(discussion["bin"])
                    or evidence.get("engine") != "crossproof" or evidence.get("ok") is not True
                    or type(evidence.get("exit_code")) is not int or evidence["exit_code"] != 0
                    or evidence.get("disposition") != "ADOPT" or evidence.get("is_winner") is not True
                    or not evidence.get("run_id") or not evidence.get("winner_cid")
                    or evidence["winner_cid"] != evidence.get("candidate_cid")):
                raise ConfigError("CROSSPROOF_REQUIRED: missing approved discussion for target policy")
    return resolve_crossproof_policy(stage="verify", **scope, cli_verifier=cli_verifier, cli_bin=cli_bin)
