"""Pragmatic quota cooldown registry: classified 429 cooldown + manual reset/hint."""

from __future__ import annotations

from contextlib import closing
import time
import os
from typing import Any, Callable

from gateforge.core.store import ControlPlaneStore, utc_now_iso

VALID_RATE_ERROR_KINDS = frozenset(
    {"quota_exhausted", "rate_limit", "concurrency_limit", "transient_network", "unknown"}
)


class QuotaManager:
    """Tracks pool cooldowns and manual hints inside SQLite state.db."""

    def __init__(
        self,
        store: ControlPlaneStore,
        *,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self._clock = clock_fn

    def record_error(
        self,
        pool_name: str,
        *,
        error_kind: str,
        cooldown_seconds: float = 1800.0,
    ) -> dict[str, Any]:
        if error_kind not in VALID_RATE_ERROR_KINDS:
            raise ValueError(f"Unknown error_kind: {error_kind!r}")
        now = self._clock()
        # Only confirmed quota exhaustion puts a pool into cooling_down.
        if error_kind == "quota_exhausted":
            status = "cooling_down"
            until = now + cooldown_seconds
        else:
            status = "healthy"
            until = None
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO quota_state (pool_name, status, reason, cooldown_until_mono, hint_pct, updated_at)
                VALUES (?, ?, ?, ?, NULL, ?)
                ON CONFLICT(pool_name) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    cooldown_until_mono = excluded.cooldown_until_mono,
                    updated_at = excluded.updated_at
                """,
                (pool_name, status, error_kind, until, utc_now_iso()),
            )
        return self.get_pool(pool_name)

    def reset_pool(self, pool_name: str) -> dict[str, Any]:
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO quota_state (pool_name, status, reason, cooldown_until_mono, hint_pct, updated_at)
                VALUES (?, 'healthy', 'manual_reset', NULL, 100.0, ?)
                ON CONFLICT(pool_name) DO UPDATE SET
                    status = 'healthy',
                    reason = 'manual_reset',
                    cooldown_until_mono = NULL,
                    hint_pct = 100.0,
                    updated_at = excluded.updated_at
                """,
                (pool_name, utc_now_iso()),
            )
        return self.get_pool(pool_name)

    def set_hint(self, pool_name: str, remaining_pct: float) -> dict[str, Any]:
        if not (0.0 <= remaining_pct <= 100.0):
            raise ValueError("remaining_pct must be between 0 and 100")
        status = "low" if remaining_pct <= 10.0 else "healthy"
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO quota_state (pool_name, status, reason, cooldown_until_mono, hint_pct, updated_at)
                VALUES (?, ?, 'manual_hint', NULL, ?, ?)
                ON CONFLICT(pool_name) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    hint_pct = excluded.hint_pct,
                    updated_at = excluded.updated_at
                """,
                (pool_name, status, remaining_pct, utc_now_iso()),
            )
        return self.get_pool(pool_name)

    def get_pool(self, pool_name: str) -> dict[str, Any]:
        now = self._clock()
        with closing(self.store._connect()) as conn:
            row = conn.execute("SELECT * FROM quota_state WHERE pool_name = ?", (pool_name,)).fetchone()
        if row is None:
            return {"pool_name": pool_name, "status": "healthy", "reason": None, "hint_pct": None}
        data = dict(row)
        if data["status"] == "cooling_down" and data["cooldown_until_mono"] is not None and now >= data["cooldown_until_mono"]:
            data["status"] = "healthy"
        return data


def independent_slot(slot):
    from gateforge.routing.identity import resolve_adapter
    from gateforge.routing.policy import UNSUPPORTED_POLICIES
    model = slot.get("model")
    if (not isinstance(model, str) or not model.strip() or any(k in slot for k in UNSUPPORTED_POLICIES)
            or slot.get("variant",slot.get("effort")) != slot.get("effort")
            or slot.get("model_id", model.split("/",1)[-1].split("#")[0]) != model.split("/",1)[-1].split("#")[0]):
        return False
    try:
        return resolve_adapter(slot) in ("codex_cli", "orca_host")
    except (TypeError, ValueError, AttributeError):
        return False


def require_capacity(conn, policy: dict, *, owner=None, preparing=None, returning=None) -> None:
    """Check the frozen route as well as the checkpoint, including legacy rows."""
    import json
    import re
    from gateforge.core.fsm import TransitionError
    from gateforge.core.metering import unique_fields

    from gateforge.core.invocation_facts import conflicting_runs
    external = policy is None
    if conn.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise TransitionError("GO_SCOPE_UNVERIFIED")
    if conflicting_runs(conn):
        raise TransitionError("GO_SCOPE_UNVERIFIED")
    cap = 1 if external else policy["max_in_flight"]
    active = 0
    owned = False
    # v1 may have crashed between registration and preparation. A missing
    # attempt is not a free slot. Only the transaction dispatching its own
    # exact PREPARED row can cross this barrier.
    pending = conn.execute(
        "SELECT r.routing_snapshot_json,m.role,m.state,m.attempt_id,r.run_id "
        "FROM runs r LEFT JOIN model_invocations m ON m.run_id=r.run_id "
        "WHERE (r.repo_id='synthetic:probe' OR r.run_id GLOB 'probe_*') AND (m.state IS NULL OR m.state NOT IN "
        "('DISPATCHED','UNKNOWN','APPLIED','FAILED_CONFIRMED','REJECTED'))")
    for route, role, state, aid, rid in pending:
        if (preparing and state == "PREPARED" and preparing.attempt_id == aid and preparing.run_id == rid):
            continue
        try:
            slots = json.loads(route, object_pairs_hook=unique_fields)["frozen_slots"]
            prior = [slots[role]] if role else slots.values()
            scopes = [s.get("subscription_policy") or {} for s in prior]
            if external or not scopes or any(not s.get("workspace_ref") or not s.get("runtime_id")
                                 or s["workspace_ref"] == policy["workspace_ref"]
                                 or s["runtime_id"] == policy["runtime_id"] for s in scopes):
                raise TransitionError("PROBE_ALREADY_REGISTERED")
        except (KeyError, ValueError, AttributeError, TypeError, RecursionError):
            raise TransitionError("GO_SCOPE_UNVERIFIED") from None
    rows = conn.execute(
        "SELECT m.state,m.checkpoint,m.role,m.attempt_id,m.owner_epoch,r.owner_epoch,"
        "r.routing_snapshot_json,r.repo_id,m.run_id,m.request_id "
        "FROM model_invocations m LEFT JOIN runs r ON m.run_id=r.run_id "
        "WHERE m.state IN ('DISPATCHED','UNKNOWN')")
    for record in rows:
        state, raw, role, aid, epoch, current, route, repo, rid, request = record
        try:
            frozen_route = json.loads(route, object_pairs_hook=unique_fields)
            slot = frozen_route["frozen_slots"][role]
            checkpoint = json.loads(raw, object_pairs_hook=unique_fields)
            scope = checkpoint.get("allowance")
            frozen = slot.get("subscription_policy")
            if (external and returning is not None and state == "DISPATCHED" and repo != "synthetic:probe"
                    and not rid.startswith("probe_") and aid == returning.attempt_id and rid == returning.run_id
                    and request == returning.request_id and epoch == current == returning.epoch):
                continue  # Only this exact delivery result can be recorded.
            if scope is None and repo != "synthetic:probe" and not rid.startswith("probe_") and independent_slot(slot):
                continue
            if (not frozen or not scope or not re.fullmatch("[a-z0-9_-]{1,64}", frozen.get("runtime_id", ""))
                    or not re.fullmatch("[a-f0-9]{64}", frozen.get("workspace_ref", ""))
                    or type(frozen["max_in_flight"]) is not int or frozen["max_in_flight"] > 32
                    or type(scope["max_in_flight"]) is not int or scope["max_in_flight"] < 1
                    or any(scope[k] != frozen[k] for k in ("workspace_ref", "max_in_flight"))):
                raise TransitionError("GO_SCOPE_UNVERIFIED")
            if external:
                raise TransitionError("GO_ALLOWANCE_UNRESOLVED" if state == "UNKNOWN" else "GO_CONCURRENCY_LIMIT")
            if scope["workspace_ref"] != policy["workspace_ref"]:
                if frozen["runtime_id"] == policy["runtime_id"]:
                    raise TransitionError("GO_RUNTIME_SCOPE_CONFLICT")
                continue
            if state == "UNKNOWN":
                raise TransitionError("GO_ALLOWANCE_UNRESOLVED")
            if owner and aid == owner.attempt_id:
                if (epoch != current or epoch != owner.epoch or rid != owner.run_id
                        or request != owner.request_id or frozen != policy):
                    raise TransitionError("GO_DISPATCH_NOT_BOUND")
                owned = True
                continue
            if repo == "synthetic:probe":
                raise TransitionError("PROBE_ALREADY_REGISTERED")
            active += 1
            cap = min(cap, scope["max_in_flight"])
        except (KeyError, ValueError, AttributeError, TypeError, RecursionError):
            raise TransitionError("GO_SCOPE_UNVERIFIED") from None
    if owner and not owned:
        raise TransitionError("GO_DISPATCH_NOT_BOUND")
    if active >= cap:
        raise TransitionError("GO_CONCURRENCY_LIMIT")


def check_unscoped_preview(state_root):
    """Use a pinned read for issue lookups. Never create SQLite sidecars."""
    import sqlite3
    from gateforge.core.fsm import TransitionError
    from gateforge.ops.inspection import ledger_snapshot

    if os.name != "posix":
        return check_unscoped_launch(state_root)
    path = state_root / "state.db"
    if not path.exists() and not path.is_symlink():
        return check_unscoped_launch(state_root)
    try:
        with ledger_snapshot(path, legacy=True) as (db, _):
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                if (db.execute("SELECT 1 FROM runs WHERE repo_id='synthetic:probe' OR run_id GLOB 'probe_*'").fetchone()
                        or db.execute("SELECT 1 FROM wal_ops WHERE op_type='model_invocation_v1'").fetchone()):
                    raise TransitionError("GO_SCOPE_UNVERIFIED")
                try:
                    db.execute("SELECT attempt_id FROM model_invocations LIMIT 0")
                except sqlite3.OperationalError as exc:
                    if str(exc) == "no such table: model_invocations":
                        return
                raise TransitionError("GO_SCOPE_UNVERIFIED")
            require_capacity(db, None)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError):
        raise TransitionError("GO_SCOPE_UNVERIFIED") from None


def check_unscoped_launch(state_root):
    """External scripts/callbacks have no proof of separation from this root."""
    check_capacity(state_root, None)


def check_store_launch(store):
    _check_path(store.db_path, None, owner=None, allow_missing=False)


def check_capacity(state_root, policy: dict | None, *, owner=None) -> None:
    _check_path(state_root / "state.db", policy, owner=owner, allow_missing=owner is None)


def _check_path(path, policy, *, owner, allow_missing):

    import sqlite3
    from gateforge.core.fsm import TransitionError
    from gateforge.core.snapshot import ledger_path, portable_business_reader

    if not path.exists() and not path.is_symlink() and allow_missing:
        if os.name == "posix":
            import stat
            try:
                parent = path.parent.lstat()
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
                raise TransitionError("GO_SCOPE_UNVERIFIED")
        return
    try:
        path = ledger_path(path)
        posix = os.name == "posix"
        reader = closing(ControlPlaneStore(path, read_only=True)._connect()) if posix else portable_business_reader(path)
        with reader as conn:
            if posix:
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.execute("BEGIN")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and external_legacy_only(conn, policy):
                return  # Existing v0 migration creates the legacy manual fence.
            if version != 1:
                raise TransitionError("GO_SCOPE_UNVERIFIED")
            require_capacity(conn, policy, owner=owner)
    except (OSError, ValueError, sqlite3.Error):
        raise TransitionError("GO_SCOPE_UNVERIFIED") from None

def external_legacy_only(conn, policy):
    """Only truly pre-invocation state can enter the existing migration path."""
    return (policy is None
            and not conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_invocations'").fetchone()
            and not conn.execute("SELECT 1 FROM runs WHERE repo_id='synthetic:probe' "
                                 "OR substr(run_id,1,6)='probe_'").fetchone()
            and not conn.execute("SELECT 1 FROM wal_ops WHERE op_type='model_invocation_v1'").fetchone())
