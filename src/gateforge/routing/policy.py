"""Logical slot routing, frozen per-run snapshots, provider whitelist, and fail-closed actual_model verification."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any
import re
import shutil

from gateforge.routing.identity import resolve_adapter
from gateforge.core.redactor import redact_obj
from gateforge.core.store import ControlPlaneStore, EpochConflictError, utc_now_iso


class RoutingPolicyError(RuntimeError):
    """Raised when a model route violates provider whitelist, data tier, or model verification."""


class PoolSwitchDeniedError(RoutingPolicyError):
    """Raised when an automatic pool switch violates safety, eligibility, or limit invariants."""


MAX_AUTO_SWITCHES_PER_SCOPE = 1
UNSUPPORTED_POLICIES = ("subscription_policy", "billing_policy", "permission_profile",
                        "execution_policy", "identity_policy")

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


def freeze_go_policy(slot, pool, spec, role):
    """Compile the only supported strict billing contract. Never accept an implicit fallback."""
    raw = {}
    for field in UNSUPPORTED_POLICIES:
        if field in spec and field in pool and pool[field] != spec[field]:
            raise RoutingPolicyError(f"Conflicting pool and slot {field}")
        if field in pool or field in spec:
            raw[field] = copy.deepcopy(spec.get(field, pool.get(field)))
    if not raw:
        return
    if slot.get("provider_id") != "opencode-go" or role not in ("slot:coder", "slot:auditor"):
        raise RoutingPolicyError("UNSUPPORTED: explicit policies require a primary OpenCode Go slot")
    sub = raw.get("subscription_policy")
    required = {"workspace_ref", "account_ref", "runtime_id"}
    optional = {"max_in_flight", "min_remaining_pct", "required_provider", "allow_paid_fallback", "billing_mode"}
    if not isinstance(sub, dict) or not required <= sub.keys() or sub.keys() - required - optional:
        raise RoutingPolicyError("Incomplete or unsupported subscription policy")
    if (not all(isinstance(sub[k], str) and re.fullmatch("[a-f0-9]{64}", sub[k])
                for k in ("account_ref", "workspace_ref"))
            or not isinstance(sub["runtime_id"], str) or not re.fullmatch("[a-z0-9_-]{1,64}", sub["runtime_id"])
            or sub.get("required_provider", "opencode-go") != "opencode-go"
            or sub.get("allow_paid_fallback", False) is not False
            or sub.get("billing_mode", "subscription_only") != "subscription_only"):
        raise RoutingPolicyError("Invalid Go identity or billing policy")
    sub.setdefault("max_in_flight", 1)
    sub.setdefault("min_remaining_pct", 1)
    if (type(sub["max_in_flight"]) is not int or not 1 <= sub["max_in_flight"] <= 32
            or type(sub["min_remaining_pct"]) is not int or not 1 <= sub["min_remaining_pct"] <= 100):
        raise RoutingPolicyError("Invalid concurrency or remaining allowance")
    fixed = {
        "billing_policy": {"mode": "subscription_only", "allow_paid_fallback": False},
        "execution_policy": {"allow_model_substitution": False, "allow_auxiliary_models": False,
                             "allow_automatic_retry": False},
        "permission_profile": "restricted_implementation" if role == "slot:coder" else "read_only",
        "identity_policy": {"minimum_evidence": "native_message", "require_exact_provider": True,
                            "require_exact_model": True, "require_exact_variant": True},
    }
    for key, expected in fixed.items():
        if key in raw and json.dumps(raw[key], sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise RoutingPolicyError(f"UNSUPPORTED: cannot enforce {key}")
    slot.update(fixed, subscription_policy=sub)


def _resolve_pool_slot(
    *,
    slot_name: str,
    pool_name: str,
    spec: dict[str, Any],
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
    slot = {
        "pool": pool_name,
        "engine": pool.get("engine", "cli"),
        "provider": provider,
        "family": pool.get("family", "unknown"),
        "model": model,
        "effort": effort,
    }
    for field in ("adapter", "provider_id", "model_id", "variant", "provider", "engine"):
        if field in spec and field in pool and spec[field] != pool[field]:
            raise RoutingPolicyError(f"Conflicting pool and slot {field}")
        if field in spec or field in pool:
            slot[field] = spec.get(field, pool.get(field))
    if slot["provider"] != provider:
        raise RoutingPolicyError("Cannot replace pool provider")
    if slot.get("variant", effort) != effort:
        raise RoutingPolicyError("Conflicting variant")
    if slot.get("model_id", model.split("/", 1)[-1].split("#")[0]) != model.split("/", 1)[-1].split("#")[0]:
        raise RoutingPolicyError("Conflicting model_id")
    if provider in {"openai", "opencode", "opencode-go", "deepseek", "host_runtime"} or "adapter" in slot:
        try:
            slot["adapter"] = resolve_adapter(slot)
        except ValueError as exc:
            raise RoutingPolicyError(str(exc)) from exc
    if slot.get("adapter") == "opencode_cli":
        slot["provider_id"], slot["model_id"] = model.split("#", 1)[0].split("/", 1)
        slot["variant"] = effort
    freeze_go_policy(slot, pool, spec, slot_name)
    return slot


def build_frozen_routing_snapshot(
    *,
    models_cfg: dict[str, Any],
    profile: dict[str, Any],
    track: str,
) -> dict[str, Any]:
    """Freeze the effective routing snapshot at run creation so hot-reloading models.json never mutates in-flight runs."""
    if any(k in profile or k in models_cfg for k in UNSUPPORTED_POLICIES):
        raise RoutingPolicyError("UNSUPPORTED: runtime policies require capability verification")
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
            spec=spec,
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
                    spec=fb if isinstance(fb, dict) else {},
                    model=fb_model,
                    effort=fb_effort,
                    pools=pools,
                    allowed_providers=allowed_providers,
                    data_tier=data_tier,
                    project_id=project_id,
                )
            )
        if frozen_fallbacks and primary.get("provider_id") == "opencode":
            raise RoutingPolicyError("OpenCode cannot switch execution channels")
        if frozen_fallbacks and primary.get("subscription_policy"):
            raise RoutingPolicyError("Subscription-only slots cannot switch pools")
        if frozen_fallbacks:
            primary["fallback_pools"] = frozen_fallbacks
        resolved[slot_name] = primary

    return {
        "schema_version": "routing_snapshot.v2" if any(s.get("subscription_policy") for s in resolved.values()) else "routing_snapshot.v1",
        "track": track,
        "frozen_slots": resolved,
        **({"verification_policy": copy.deepcopy(profile["crossproof"])} if profile.get("crossproof") else {}),
        "switch_history": [],
    }


def switch_scope_key(*, run_id: str, candidate_id: str | None, phase: str) -> str:
    return f"{run_id}:{candidate_id or 'pre_candidate'}:{phase}"


def select_fallback(snapshot: dict[str, Any], slot_name: str) -> dict[str, Any]:
    """Resolve the first unused fallback without changing policy or budget."""
    switch_history = snapshot.get("switch_history") or []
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

    # Resolve the exact frozen candidate before spending the one switch.
    # An override cannot turn a blocked channel into an eligible fallback.
    try:
        kind = resolve_adapter(chosen)
    except (ValueError, TypeError, AttributeError):
        raise PoolSwitchDeniedError("FALLBACK_ROUTE_UNAVAILABLE") from None
    if (not chosen.get("model") or kind not in ("codex_cli", "orca_host")
            or any(key in chosen for key in UNSUPPORTED_POLICIES)):
        raise PoolSwitchDeniedError("FALLBACK_ROUTE_UNAVAILABLE")
    if remaining_fallbacks:
        chosen["fallback_pools"] = remaining_fallbacks
    return chosen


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
    expected_slot: dict[str, Any] | None = None,
    prepared_adapter: Any = None,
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

    from gateforge.core.fsm import TransitionError
    from gateforge.routing.quota import check_store_launch, require_capacity

    initial = store.business_run(run_id)
    if initial["owner_epoch"] != owner_epoch:
        raise EpochConflictError("Stale fallback owner")
    if (initial["status"] not in ("READY", "RUNNING") or initial["phase"] != phase
            or initial["active_candidate_id"] != candidate_id):
        raise PoolSwitchDeniedError("Inactive fallback scope")
    candidate = select_fallback(initial["routing_snapshot"], slot_name)
    if expected_slot is not None and candidate != expected_slot:
        raise PoolSwitchDeniedError("Frozen fallback changed before selection")
    try:
        check_store_launch(store)
        if prepared_adapter is None:
            program = {"codex_cli":"codex","orca_host":"orca"}[resolve_adapter(candidate)]
            if not shutil.which(program):
                raise PoolSwitchDeniedError("FALLBACK_EXECUTABLE_UNAVAILABLE")
        else:
            available = getattr(prepared_adapter, "is_available", None)
            if callable(available) and available() is not True:
                raise PoolSwitchDeniedError("FALLBACK_EXECUTABLE_UNAVAILABLE")
            if not any(callable(getattr(prepared_adapter, method, None)) for method in ("invoke", "launch_agent")):
                raise PoolSwitchDeniedError("FALLBACK_EXECUTOR_UNAVAILABLE")
    except PoolSwitchDeniedError:
        raise
    except (RuntimeError, OSError, ValueError, TypeError) as exc:
        raise PoolSwitchDeniedError("FALLBACK_UNAVAILABLE") from exc

    with store.transaction(run_id=run_id) as conn:
        try:
            require_capacity(conn, None)
        except TransitionError as exc:
            raise PoolSwitchDeniedError("FALLBACK_SCOPE_CHANGED") from exc
        row = conn.execute(
            "SELECT owner_epoch, phase, status, active_candidate_id, routing_snapshot_json FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        if int(row["owner_epoch"]) != owner_epoch:
            raise EpochConflictError(f"Stale owner_epoch={owner_epoch} for run {run_id}")
        if row["status"] != initial["status"]:
            raise PoolSwitchDeniedError("Run is not active")
        db_phase = str(row["phase"])
        db_candidate_id = row["active_candidate_id"]
        if phase != db_phase:
            raise PoolSwitchDeniedError(
                f"Pool switch scope mismatch: phase={phase!r} != DB phase={db_phase!r}"
            )
        if candidate_id != db_candidate_id:
            raise PoolSwitchDeniedError(
                f"Pool switch scope mismatch: candidate_id={candidate_id!r} != DB active_candidate_id={db_candidate_id!r}"
            )

        # Independence from Go does not authorize replacing this run's own
        # unresolved controller. Preserve the frozen route of every live attempt.
        if (conn.execute("SELECT 1 FROM model_invocations WHERE run_id=? "
                         "AND state NOT IN ('FAILED_CONFIRMED','REJECTED','APPLIED')", (run_id,)).fetchone()
                or conn.execute("SELECT 1 FROM wal_ops WHERE run_id=? AND state NOT IN "
                                "('CONFIRMED','FAILED_SAFE')", (run_id,)).fetchone()):
            raise PoolSwitchDeniedError("FALLBACK_PENDING_OPERATION")
        snapshot = copy.deepcopy(json.loads(row["routing_snapshot_json"]) or {})
        switch_history = list(snapshot.get("switch_history") or [])
        scope_key = switch_scope_key(run_id=run_id, candidate_id=db_candidate_id, phase=db_phase)
        prior_switches = [
            item for item in switch_history
            if isinstance(item, dict) and item.get("scope_key") == scope_key
        ]
        if len(prior_switches) >= MAX_AUTO_SWITCHES_PER_SCOPE:
            raise PoolSwitchDeniedError(
                f"Automatic pool switch limit ({MAX_AUTO_SWITCHES_PER_SCOPE}) already exhausted for {scope_key}"
            )

        frozen_slots = snapshot.get("frozen_slots") or {}
        new_slot_cfg = select_fallback(snapshot, slot_name)
        if candidate != new_slot_cfg or snapshot != initial["routing_snapshot"]:
            raise PoolSwitchDeniedError("Frozen fallback changed before commit")
        slot_cfg = frozen_slots[slot_name]
        from_pool = str(slot_cfg.get("pool") or "")
        frozen_slots[slot_name] = new_slot_cfg
        snapshot["frozen_slots"] = frozen_slots

        now = utc_now_iso()
        record = {
            "scope_key": scope_key,
            "run_id": run_id,
            "candidate_id": db_candidate_id,
            "phase": db_phase,
            "slot": slot_name,
            "from_pool": from_pool,
            "to_pool": str(new_slot_cfg["pool"]),
            "from_model": slot_cfg.get("model"),
            "to_model": new_slot_cfg.get("model"),
            "reason": norm_reason,
            "partial_changed_files": list(partial_changed_files),
            "switched_at": now,
        }
        switch_history.append(record)
        snapshot["switch_history"] = switch_history

        cur = conn.execute(
            """
            UPDATE runs
            SET routing_snapshot_json = ?, updated_at = ?
            WHERE run_id = ? AND owner_epoch = ? AND phase = ?
            """,
            (json.dumps(redact_obj(snapshot), sort_keys=True), now, run_id, owner_epoch, db_phase),
        )
        if cur.rowcount != 1:
            raise EpochConflictError(f"Concurrent run modification for {run_id} during pool switch")
        store._append_event_tx(conn, run_id, owner_epoch, "POOL_SWITCHED", record)

    updated_run = store.get_run(run_id)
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

    norm_decl = declared_model.strip()
    norm_act = actual_model.strip()
    if norm_act != norm_decl:
        msg = f"actual_model mismatch: declared={declared_model!r}, actual={actual_model!r}"
        if track == "heavy" or require_cross_family:
            raise RoutingPolicyError(f"MODEL_VERIFICATION_FAILED_CLOSED: {msg}")
        return ModelVerificationResult(False, declared_model, actual_model, msg)

    return ModelVerificationResult(True, declared_model, actual_model, "ok")
