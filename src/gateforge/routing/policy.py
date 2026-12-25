"""Logical slot routing, frozen per-run snapshots, provider whitelist, and fail-closed actual_model verification."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from gateforge.core.store import ControlPlaneStore, utc_now_iso


class RoutingPolicyError(RuntimeError):
    """Raised when a model route violates provider whitelist, data tier, or model verification."""


class PoolSwitchDeniedError(RoutingPolicyError):
    """Raised when an automatic pool switch violates safety, eligibility, or limit invariants."""


MAX_AUTO_SWITCHES_PER_SCOPE = 1

FORBIDDEN_SWITCH_REASONS = frozenset(
    {
        "auth_failed",
        "permission_denied",
        "test_failed",
        "unknown_external_side_effect",
        "model_mismatch",
        "secret_scan_failed",
    }
)

ALLOWED_SWITCH_REASONS = frozenset(
    {
        "timeout",
        "quota_exhausted",
        "rate_limit",
        "transient_infra",
        "executor_unavailable",
    }
)


@dataclass(frozen=True)
class ModelVerificationResult:
    verified: bool
    declared_model: str
    actual_model: str | None
    reason: str


def _resolve_pool_slot(
    *,
    slot_name: str,
    pool_name: str,
    model: str,
    effort: str,
    pools: dict[str, Any],
    allowed_providers: set[str],
    data_tier: str,
    project_id: str,
) -> dict[str, Any]:
    pool = pools.get(pool_name)
    if pool is None:
        raise RoutingPolicyError(f"Slot {slot_name} references unknown pool {pool_name!r}")
    provider = pool.get("provider", "")
    if allowed_providers and provider not in allowed_providers:
        raise RoutingPolicyError(
            f"Provider {provider!r} for slot {slot_name} is not allowed by project {project_id!r}"
        )
    allowed_tiers = set(pool.get("allowed_data_tiers", ["public"]))
    if data_tier not in allowed_tiers:
        raise RoutingPolicyError(
            f"Pool {pool_name!r} does not allow data_tier={data_tier!r} for project {project_id!r}"
        )
    return {
        "pool": pool_name,
        "engine": pool.get("engine", "cli"),
        "provider": provider,
        "family": pool.get("family", "unknown"),
        "model": model,
        "effort": effort,
    }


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
    top_fallbacks = models_cfg.get("fallbacks", {})
    project_id = str(profile["project_id"])

    resolved: dict[str, Any] = {}
    for slot_name in ("slot:coordinator", "slot:coder", "slot:auditor"):
        if slot_name not in slots:
            continue
        spec = slots[slot_name]
        primary = _resolve_pool_slot(
            slot_name=slot_name,
            pool_name=spec["pool"],
            model=spec["model"],
            effort=spec.get("effort", "medium"),
            pools=pools,
            allowed_providers=allowed_providers,
            data_tier=data_tier,
            project_id=project_id,
        )

        raw_fallbacks: list[Any] = []
        if isinstance(spec.get("fallback_pools"), list):
            raw_fallbacks.extend(spec["fallback_pools"])
        elif isinstance(spec.get("fallback_pool"), (str, dict)):
            raw_fallbacks.append(spec["fallback_pool"])
        if isinstance(top_fallbacks, dict) and isinstance(top_fallbacks.get(slot_name), list):
            raw_fallbacks.extend(top_fallbacks[slot_name])

        frozen_fallbacks: list[dict[str, Any]] = []
        seen_pools = {primary["pool"]}
        for fb in raw_fallbacks:
            if isinstance(fb, str):
                fb_pool = fb
                fb_model = spec["model"]
                fb_effort = spec.get("effort", "medium")
            elif isinstance(fb, dict) and fb.get("pool"):
                fb_pool = str(fb["pool"])
                fb_model = str(fb.get("model") or spec["model"])
                fb_effort = str(fb.get("effort") or spec.get("effort", "medium"))
            else:
                continue
            if fb_pool in seen_pools:
                continue
            seen_pools.add(fb_pool)
            frozen_fallbacks.append(
                _resolve_pool_slot(
                    slot_name=f"{slot_name}:fallback",
                    pool_name=fb_pool,
                    model=fb_model,
                    effort=fb_effort,
                    pools=pools,
                    allowed_providers=allowed_providers,
                    data_tier=data_tier,
                    project_id=project_id,
                )
            )
        if frozen_fallbacks:
            primary["fallback_pools"] = frozen_fallbacks
        resolved[slot_name] = primary

    return {
        "schema_version": "routing_snapshot.v1",
        "track": track,
        "frozen_slots": resolved,
        "switch_history": [],
    }


def switch_scope_key(*, run_id: str, candidate_id: str | None, phase: str) -> str:
    return f"{run_id}:{candidate_id or 'pre_candidate'}:{phase}"


def evaluate_and_record_pool_switch(
    *,
    store: ControlPlaneStore,
    run_id: str,
    owner_epoch: int,
    slot_name: str,
    phase: str,
    candidate_id: str | None,
    failure_reason: str,
    original_executor_stopped: bool,
    partial_changed_files: list[str] | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Enforce persistent, non-resettable bounded pool switching (max 1 per run/candidate/phase)."""
    norm_reason = str(failure_reason or "").strip().lower()
    if norm_reason in FORBIDDEN_SWITCH_REASONS:
        raise PoolSwitchDeniedError(f"Automatic pool switch forbidden for failure_reason={norm_reason!r}")
    if norm_reason not in ALLOWED_SWITCH_REASONS:
        raise PoolSwitchDeniedError(
            f"Automatic pool switch denied for unapproved failure_reason={norm_reason!r}"
        )
    if original_executor_stopped is not True:
        raise PoolSwitchDeniedError("Automatic pool switch requires confirmed stop of original executor")
    if partial_changed_files is None:
        raise PoolSwitchDeniedError("Automatic pool switch requires inventoried partial_changed_files")

    run = store.get_run(run_id)
    snapshot = copy.deepcopy(run.get("routing_snapshot") or {})
    switch_history = list(snapshot.get("switch_history") or [])
    scope_key = switch_scope_key(run_id=run_id, candidate_id=candidate_id, phase=phase)
    prior_switches = [
        item for item in switch_history
        if isinstance(item, dict) and item.get("scope_key") == scope_key
    ]
    if len(prior_switches) >= MAX_AUTO_SWITCHES_PER_SCOPE:
        raise PoolSwitchDeniedError(
            f"Automatic pool switch limit ({MAX_AUTO_SWITCHES_PER_SCOPE}) already exhausted for {scope_key}"
        )

    frozen_slots = snapshot.get("frozen_slots") or {}
    slot_cfg = frozen_slots.get(slot_name)
    if not isinstance(slot_cfg, dict):
        raise PoolSwitchDeniedError(f"Frozen routing snapshot missing slot {slot_name!r}")

    fallbacks = list(slot_cfg.get("fallback_pools") or [])
    used_pools = {slot_cfg.get("pool")} | {
        item.get("from_pool") for item in switch_history if isinstance(item, dict)
    } | {
        item.get("to_pool") for item in switch_history if isinstance(item, dict)
    }
    chosen: dict[str, Any] | None = None
    remaining_fallbacks: list[dict[str, Any]] = []
    for fb in fallbacks:
        if chosen is None and isinstance(fb, dict) and fb.get("pool") and fb.get("pool") not in used_pools:
            chosen = dict(fb)
        else:
            remaining_fallbacks.append(fb)
    if chosen is None:
        raise PoolSwitchDeniedError(f"No frozen same-tier fallback pool available for slot {slot_name!r}")

    from_pool = str(slot_cfg.get("pool") or "")
    new_slot_cfg = dict(chosen)
    if remaining_fallbacks:
        new_slot_cfg["fallback_pools"] = remaining_fallbacks
    frozen_slots[slot_name] = new_slot_cfg
    snapshot["frozen_slots"] = frozen_slots

    record = {
        "scope_key": scope_key,
        "run_id": run_id,
        "candidate_id": candidate_id,
        "phase": phase,
        "slot": slot_name,
        "from_pool": from_pool,
        "to_pool": str(chosen["pool"]),
        "from_model": slot_cfg.get("model"),
        "to_model": chosen.get("model"),
        "reason": norm_reason,
        "partial_changed_files": list(partial_changed_files),
        "switched_at": utc_now_iso(),
    }
    switch_history.append(record)
    snapshot["switch_history"] = switch_history

    updated_run = store.update_run_cas(
        run_id,
        owner_epoch,
        routing_snapshot=snapshot,
        event_type="POOL_SWITCHED",
        event_payload=record,
    )
    return updated_run, new_slot_cfg, record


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
