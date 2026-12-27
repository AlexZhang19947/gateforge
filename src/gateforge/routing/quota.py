"""Pragmatic quota cooldown registry: classified 429 cooldown + manual reset/hint."""

from __future__ import annotations

from contextlib import closing
import time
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


def require_capacity(conn, policy: dict, *, owner=None) -> None:
    """Check the frozen route as well as the checkpoint, including legacy rows."""
    import json
    import re
    from gateforge.core.fsm import TransitionError
    from gateforge.core.metering import unique_fields

    if not policy:
        return
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_invocations'").fetchone():
        raise TransitionError("GO_SCOPE_UNVERIFIED")
    cap = policy["max_in_flight"]
    active = 0
    owned = False
    rows = conn.execute(
        "SELECT m.state,m.checkpoint,m.role,m.attempt_id,m.owner_epoch,r.owner_epoch,"
        "r.routing_snapshot_json,r.project_id,r.repo_id,m.run_id,m.request_id "
        "FROM model_invocations m LEFT JOIN runs r ON m.run_id=r.run_id "
        "WHERE m.state IN ('DISPATCHED','UNKNOWN')")
    for state, raw, role, aid, epoch, current, route, project, repo, rid, request in rows:
        try:
            slot = json.loads(route, object_pairs_hook=unique_fields)["frozen_slots"][role]
            checkpoint = json.loads(raw, object_pairs_hook=unique_fields)
            scope = checkpoint.get("allowance")
            frozen = slot.get("subscription_policy")
            if (frozen is None and scope is None and repo != "synthetic:probe"
                    and slot.get("model") and not slot["model"].startswith("opencode-go/")
                    and slot.get("provider_id") != "opencode-go"):
                continue
            if (not frozen or not scope or not re.fullmatch("[a-z0-9_-]{1,64}", frozen.get("runtime_id", ""))
                    or not re.fullmatch("[a-f0-9]{64}", frozen.get("workspace_ref", ""))
                    or type(frozen["max_in_flight"]) is not int or frozen["max_in_flight"] > 32
                    or type(scope["max_in_flight"]) is not int or scope["max_in_flight"] < 1
                    or any(scope[k] != frozen[k] for k in ("workspace_ref", "max_in_flight"))):
                raise TransitionError("GO_SCOPE_UNVERIFIED")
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


def check_capacity(state_root, policy: dict, *, owner=None) -> None:
    import sqlite3
    from gateforge.core.fsm import TransitionError
    from gateforge.core.snapshot import local_file

    path = state_root / "state.db"
    if not path.exists() and not path.is_symlink() and owner is None:
        return
    try:
        path = local_file(path)
        with closing(ControlPlaneStore(path, read_only=True)._connect()) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN")
            if conn.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise TransitionError("GO_SCOPE_UNVERIFIED")
            require_capacity(conn, policy, owner=owner)
    except (OSError, ValueError, sqlite3.Error):
        raise TransitionError("GO_SCOPE_UNVERIFIED") from None
