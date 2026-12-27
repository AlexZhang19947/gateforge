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


def require_capacity(conn, policy: dict) -> None:
    """Run inside the dispatch transaction. Aliases and projects share one workspace allowance."""
    import json
    from gateforge.core.fsm import TransitionError

    if not policy:
        return
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_invocations'").fetchone():
        return
    cap = policy["max_in_flight"]
    active = 0
    for state, checkpoint in conn.execute(
        "SELECT state, checkpoint FROM model_invocations WHERE state IN ('DISPATCHED','UNKNOWN')"
    ):
        scope = json.loads(checkpoint).get("allowance")
        if not scope or scope["workspace_ref"] != policy["workspace_ref"]:
            continue
        if state == "UNKNOWN":
            raise TransitionError("GO_ALLOWANCE_UNRESOLVED")
        active += 1
        cap = min(cap, scope["max_in_flight"])
    if active >= cap:
        raise TransitionError("GO_CONCURRENCY_LIMIT")


def check_capacity(state_root, policy: dict) -> None:
    path = state_root / "state.db"
    if path.is_file():
        with closing(ControlPlaneStore(path, read_only=True)._connect()) as conn:
            require_capacity(conn, policy)
