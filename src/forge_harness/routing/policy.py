"""Logical slot routing, frozen per-run snapshots, provider whitelist, and fail-closed actual_model verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class RoutingPolicyError(RuntimeError):
    """Raised when a model route violates provider whitelist, data tier, or model verification."""


@dataclass(frozen=True)
class ModelVerificationResult:
    verified: bool
    declared_model: str
    actual_model: str | None
    reason: str


def build_frozen_routing_snapshot(
    *,
    models_cfg: dict[str, Any],
    profile: dict[str, Any],
    track: str,
) -> dict[str, Any]:
    """Freeze the effective routing snapshot at run creation so hot-reloading models.json never mutates in-flight runs."""
    allowed_providers = set(profile.get("allowed_providers", []))
    data_tier = profile.get("data_tier", "private")
    pools = models_cfg.get("pools", {})
    slots = models_cfg.get("slots", {})

    resolved: dict[str, Any] = {}
    for slot_name in ("slot:coordinator", "slot:coder", "slot:auditor"):
        if slot_name not in slots:
            continue
        spec = slots[slot_name]
        pool_name = spec["pool"]
        pool = pools.get(pool_name)
        if pool is None:
            raise RoutingPolicyError(f"Slot {slot_name} references unknown pool {pool_name!r}")
        provider = pool.get("provider", "")
        if allowed_providers and provider not in allowed_providers:
            raise RoutingPolicyError(
                f"Provider {provider!r} for slot {slot_name} is not allowed by project {profile['project_id']!r}"
            )
        allowed_tiers = set(pool.get("allowed_data_tiers", ["public"]))
        if data_tier not in allowed_tiers:
            raise RoutingPolicyError(
                f"Pool {pool_name!r} does not allow data_tier={data_tier!r} for project {profile['project_id']!r}"
            )
        resolved[slot_name] = {
            "pool": pool_name,
            "engine": pool.get("engine", "cli"),
            "provider": provider,
            "family": pool.get("family", "unknown"),
            "model": spec["model"],
            "effort": spec.get("effort", "medium"),
        }

    return {
        "schema_version": "routing_snapshot.v1",
        "track": track,
        "frozen_slots": resolved,
        "switch_history": [],
    }


def verify_actual_model(
    *,
    declared_model: str,
    actual_model: str | None,
    track: str,
    require_cross_family: bool = False,
) -> ModelVerificationResult:
    """Fail-closed response-level check against silent upstream model substitution."""
    if not actual_model or not actual_model.strip():
        msg = f"actual_model missing in response metadata (declared={declared_model!r})"
        if track == "heavy" or require_cross_family:
            raise RoutingPolicyError(f"MODEL_VERIFICATION_FAILED_CLOSED: {msg}")
        return ModelVerificationResult(False, declared_model, None, msg)

    norm_decl = declared_model.strip().lower()
    norm_act = actual_model.strip().lower()
    if norm_act != norm_decl and not norm_act.endswith("/" + norm_decl) and not norm_decl.endswith("/" + norm_act):
        msg = f"actual_model mismatch: declared={declared_model!r}, actual={actual_model!r}"
        if track == "heavy" or require_cross_family:
            raise RoutingPolicyError(f"MODEL_VERIFICATION_FAILED_CLOSED: {msg}")
        return ModelVerificationResult(False, declared_model, actual_model, msg)

    return ModelVerificationResult(True, declared_model, actual_model, "ok")
