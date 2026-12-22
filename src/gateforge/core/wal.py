"""External side-effect Write-Ahead Log (WAL) with crash reconciliation.

Lifecycle:
    PLANNED -> INTENT_RECORDED -> DISPATCHED -> CONFIRMED | UNKNOWN
    -> RECONCILE -> CONFIRMED | FAILED_SAFE | MANUAL_REQUIRED

Covers all external mutations: PR create/update, approval, squash merge,
promote-release, production deploy, GitHub/Linear issue updates, Slack alerts,
and remote branch cleanup.
"""

from __future__ import annotations

from contextlib import closing
import json
from dataclasses import dataclass
from typing import Any, Callable

from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.store import ControlPlaneStore, EpochConflictError, utc_now_iso

WAL_NON_TERMINAL_FOR_RESUME = frozenset({"INTENT_RECORDED", "DISPATCHED", "UNKNOWN", "RECONCILE"})
WAL_RECONCILE_TERMINALS = frozenset({"CONFIRMED", "FAILED_SAFE", "MANUAL_REQUIRED"})
WAL_ALLOWED_OP_TYPES = frozenset(
    {
        "pr_create",
        "pr_update",
        "pr_approve",
        "pr_merge",
        "promote_release",
        "prod_deploy",
        "github_issue_sync",
        "linear_issue_sync",
        "slack_notify",
        "remote_branch_cleanup",
    }
)


@dataclass(frozen=True)
class ReconcileOutcome:
    terminal_state: str  # CONFIRMED | FAILED_SAFE | MANUAL_REQUIRED
    result: dict[str, Any] | None = None
    error_text: str | None = None

    def __post_init__(self) -> None:
        if self.terminal_state not in WAL_RECONCILE_TERMINALS:
            raise ValueError(f"Invalid reconcile terminal state: {self.terminal_state!r}")


class ExternalWAL:
    """Idempotent external mutation coordinator backed by ControlPlaneStore."""

    def __init__(self, store: ControlPlaneStore) -> None:
        self.store = store

    def plan_and_record_intent(
        self,
        *,
        run_id: str,
        owner_epoch: int,
        op_type: str,
        idempotency_key: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        if op_type not in WAL_ALLOWED_OP_TYPES:
            raise ValueError(f"Unsupported WAL op_type: {op_type!r}")
        now = utc_now_iso()
        req_json = json.dumps(redact_obj(request), sort_keys=True)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["owner_epoch"]) != owner_epoch:
                raise EpochConflictError(f"Stale owner_epoch={owner_epoch} for run {run_id}")

            existing = conn.execute(
                "SELECT * FROM wal_ops WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                return self._row_to_dict(existing)

            conn.execute(
                """
                INSERT INTO wal_ops (
                    run_id, owner_epoch, op_type, idempotency_key, state,
                    request_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'INTENT_RECORDED', ?, ?, ?)
                """,
                (run_id, owner_epoch, op_type, idempotency_key, req_json, now, now),
            )
            created = conn.execute(
                "SELECT * FROM wal_ops WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return self._row_to_dict(created)

    def execute_with_wal(
        self,
        *,
        run_id: str,
        owner_epoch: int,
        op_type: str,
        idempotency_key: str,
        request: dict[str, Any],
        dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Record intent, CAS-verify owner_epoch, dispatch, and record CONFIRMED or UNKNOWN."""
        op = self.plan_and_record_intent(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type=op_type,
            idempotency_key=idempotency_key,
            request=request,
        )
        if op["state"] == "CONFIRMED":
            return op

        # Re-verify owner_epoch via SQLite CAS right before external dispatch.
        self._transition_state(op["op_id"], run_id, owner_epoch, "DISPATCHED")
        try:
            result = dispatch_fn(request)
        except Exception as exc:
            self._transition_state(
                op["op_id"],
                run_id,
                owner_epoch,
                "UNKNOWN",
                error_text=redact_text(str(exc)),
            )
            raise
        return self._transition_state(op["op_id"], run_id, owner_epoch, "CONFIRMED", result=result)

    def list_pending_reconcile(self, run_id: str) -> list[dict[str, Any]]:
        """Return all non-terminal WAL ops that must be reconciled on resume (including RECONCILE)."""
        placeholders = ",".join("?" for _ in WAL_NON_TERMINAL_FOR_RESUME)
        with closing(self.store._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM wal_ops WHERE run_id = ? AND state IN ({placeholders}) ORDER BY op_id ASC",
                [run_id, *sorted(WAL_NON_TERMINAL_FOR_RESUME)],
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def list_ops(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self.store._connect()) as conn:
            rows = conn.execute("SELECT * FROM wal_ops WHERE run_id = ? ORDER BY op_id ASC", (run_id,)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def reconcile_pending(
        self,
        *,
        run_id: str,
        owner_epoch: int,
        probe_fn: Callable[[dict[str, Any]], ReconcileOutcome],
    ) -> list[dict[str, Any]]:
        """Reconcile all non-terminal WAL operations by probing remote truth."""
        reconciled: list[dict[str, Any]] = []
        for op in self.list_pending_reconcile(run_id):
            self._transition_state(op["op_id"], run_id, owner_epoch, "RECONCILE")
            outcome = probe_fn(op)
            updated = self._transition_state(
                op["op_id"],
                run_id,
                owner_epoch,
                outcome.terminal_state,
                result=outcome.result,
                error_text=outcome.error_text,
            )
            reconciled.append(updated)
        return reconciled

    def _transition_state(
        self,
        op_id: int,
        run_id: str,
        owner_epoch: int,
        new_state: str,
        *,
        result: dict[str, Any] | None = None,
        error_text: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        res_json = json.dumps(redact_obj(result), sort_keys=True) if result is not None else None
        err = redact_text(error_text) if error_text is not None else None
        with self.store.transaction() as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["owner_epoch"]) != owner_epoch:
                raise EpochConflictError(f"Stale owner_epoch={owner_epoch} for run {run_id}")
            conn.execute(
                """
                UPDATE wal_ops
                SET state = ?, owner_epoch = ?, result_json = COALESCE(?, result_json),
                    error_text = COALESCE(?, error_text), updated_at = ?
                WHERE op_id = ? AND run_id = ?
                """,
                (new_state, owner_epoch, res_json, err, now, op_id, run_id),
            )
            updated = conn.execute("SELECT * FROM wal_ops WHERE op_id = ?", (op_id,)).fetchone()
            return self._row_to_dict(updated)

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "op_id": row["op_id"],
            "run_id": row["run_id"],
            "owner_epoch": row["owner_epoch"],
            "op_type": row["op_type"],
            "idempotency_key": row["idempotency_key"],
            "state": row["state"],
            "request": json.loads(row["request_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error_text": row["error_text"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
