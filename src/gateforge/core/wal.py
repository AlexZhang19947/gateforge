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
import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from gateforge.core.redactor import redact_obj, redact_text
from gateforge.core.store import ControlPlaneStore, EpochConflictError, utc_now_iso

WAL_NON_TERMINAL_FOR_RESUME = frozenset({"INTENT_RECORDED", "DISPATCHED", "UNKNOWN", "RECONCILE"})
WAL_RECONCILE_TERMINALS = frozenset({"CONFIRMED", "FAILED_SAFE", "MANUAL_REQUIRED"})
WAL_DISPATCH_FORBIDDEN_STATES = frozenset({"DISPATCHED", "UNKNOWN", "RECONCILE", "MANUAL_REQUIRED", "FAILED_SAFE"})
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


def validate_external_result(op_type: str, result: Any) -> None:
    """A normal return can still be a negative acknowledgement or an unknown outcome."""
    if isinstance(result, dict) and any(result.get(key, True) is not True for key in ("ok", "success")):
        raise WALReconcileRequiredError("Negative acknowledgement: " + op_type)
    if isinstance(result, dict) and (result.get("error") or str(result.get("status", "")).lower() in
                                     {"failed", "error", "cancelled", "pending", "rejected"}):
        raise WALReconcileRequiredError("Unconfirmed remote operation: " + op_type)
    if op_type == "pr_merge":
        if not isinstance(result, dict) or result.get("merged") is not True:
            raise WALReconcileRequiredError("Missing positive merge receipt")
        sha = result.get("merge_sha") or result.get("merge_commit_sha") or result.get("sha")
        if not isinstance(sha, str) or not sha.strip():
            raise WALReconcileRequiredError("Missing merged revision")
    if op_type == "pr_create":
        number = result
        if isinstance(result, dict):
            number = result.get("number", result.get("pr_number"))
        if isinstance(number, str) and number.isascii() and number.isdecimal():
            number = int(number)
        if type(number) is not int or number < 1:
            raise WALReconcileRequiredError("Missing PR number")
    if result is None or result is False or result == {}:
        raise WALReconcileRequiredError("Empty remote acknowledgement")


class WALIdempotencyConflictError(RuntimeError):
    """Raised when an idempotency_key is reused with a different request fingerprint."""


class WALReconcileRequiredError(RuntimeError):
    """Raised when an external WAL op must be reconciled before any further dispatch."""


class WALManualRequiredError(WALReconcileRequiredError):
    """Raised when a WAL op is in MANUAL_REQUIRED and blocks automatic progression."""


class WALStateConflictError(RuntimeError):
    """Raised when a conditional WAL state transition fails expected_state verification."""


def compute_request_fingerprint(*, run_id: str, op_type: str, request_json: str) -> str:
    payload = f"{run_id}:{op_type}:{request_json}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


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
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("Nonempty idempotency key required")
        if op_type not in WAL_ALLOWED_OP_TYPES:
            raise ValueError(f"Unsupported WAL op_type: {op_type!r}")
        now = utc_now_iso()
        req_json = json.dumps(redact_obj(request), sort_keys=True)
        expected_fp = compute_request_fingerprint(run_id=run_id, op_type=op_type, request_json=req_json)
        with self.store.transaction(run_id=run_id) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["owner_epoch"]) != owner_epoch:
                raise EpochConflictError(f"Stale owner_epoch={owner_epoch} for run {run_id}")

            existing = conn.execute(
                "SELECT * FROM wal_ops WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                existing_fp = compute_request_fingerprint(
                    run_id=str(existing["run_id"]),
                    op_type=str(existing["op_type"]),
                    request_json=str(existing["request_json"]),
                )
                if existing_fp != expected_fp:
                    raise WALIdempotencyConflictError(
                        f"Idempotency key {idempotency_key!r} already bound to a different request "
                        f"(existing run_id={existing['run_id']!r}, op_type={existing['op_type']!r})"
                    )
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

    def _handoff(self, operation, epoch, state, check):
        # Revalidate after committing the claim and before invoking client code.
        # No database transaction is held across external I/O.
        run_id = operation["run_id"]
        with self.store.transaction(run_id=run_id) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row or row[0] != epoch:
                raise EpochConflictError("Stale WAL controller")
            claim = conn.execute("SELECT owner_epoch,state FROM wal_ops WHERE op_id=? AND run_id=?",
                                 (operation["op_id"],run_id)).fetchone()
            if not claim or tuple(claim) != (epoch,state):
                raise WALStateConflictError("WAL dispatch claim changed")
            check(conn)

    def execute_with_wal(
        self,
        *,
        run_id: str,
        owner_epoch: int,
        op_type: str,
        idempotency_key: str,
        request: dict[str, Any],
        dispatch_fn: Callable[[dict[str, Any]], dict[str, Any]],
        pre_dispatch_tx_check: Callable[[Any], None] | None = None,
    ) -> dict[str, Any]:
        """Claim and revalidate before dispatch. Transaction checks must be repeatable and free of external effects."""
        from gateforge.routing.quota import check_store_launch, require_capacity
        check_store_launch(self.store)
        op = self.plan_and_record_intent(
            run_id=run_id,
            owner_epoch=owner_epoch,
            op_type=op_type,
            idempotency_key=idempotency_key,
            request=request,
        )
        state = str(op["state"])
        if state == "CONFIRMED":
            validate_external_result(op_type, op.get("result"))
            return op
        if state == "MANUAL_REQUIRED":
            raise WALManualRequiredError(
                f"WAL op {idempotency_key!r} is in MANUAL_REQUIRED and blocks automatic progression"
            )
        if state in WAL_DISPATCH_FORBIDDEN_STATES:
            raise WALReconcileRequiredError(
                f"WAL op {idempotency_key!r} is in state {state!r}; reconcile remote truth before re-dispatching"
            )

        def check_dispatch(db):
            require_capacity(db, None)
            if pre_dispatch_tx_check is not None:
                pre_dispatch_tx_check(db)
                require_capacity(db, None)

        # Atomically verify any caller-supplied in-tx guard (e.g. merge lock TTL) and claim dispatch ownership.
        self._transition_state(
            op["op_id"],
            run_id,
            owner_epoch,
            "DISPATCHED",
            expected_state="INTENT_RECORDED",
            pre_commit_check=check_dispatch,
        )
        try:
            check_store_launch(self.store)
            self._handoff(op, owner_epoch, "DISPATCHED", check_dispatch)
            result = dispatch_fn(request)
            validate_external_result(op_type, result)
        except Exception as exc:
            self._transition_state(
                op["op_id"],
                run_id,
                owner_epoch,
                "UNKNOWN",
                expected_state="DISPATCHED",
                error_text=redact_text(str(exc)),
            )
            raise
        return self._transition_state(
            op["op_id"],
            run_id,
            owner_epoch,
            "CONFIRMED",
            expected_state="DISPATCHED",
            result=result,
        )

    def list_pending_reconcile(self, run_id: str) -> list[dict[str, Any]]:
        """Return all non-terminal WAL ops that must be reconciled on resume (including RECONCILE)."""
        placeholders = ",".join("?" for _ in WAL_NON_TERMINAL_FOR_RESUME)
        with closing(self.store._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM wal_ops WHERE run_id = ? AND state IN ({placeholders}) ORDER BY op_id ASC",
                [run_id, *sorted(WAL_NON_TERMINAL_FOR_RESUME)],
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def list_manual_required(self, run_id: str) -> list[dict[str, Any]]:
        """Return all WAL ops in MANUAL_REQUIRED state that continue to block automatic progression."""
        with closing(self.store._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM wal_ops WHERE run_id = ? AND state = 'MANUAL_REQUIRED' ORDER BY op_id ASC",
                (run_id,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def list_ops(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self.store._connect()) as conn:
            rows = conn.execute("SELECT * FROM wal_ops WHERE run_id = ? ORDER BY op_id ASC", (run_id,)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_op_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with closing(self.store._connect()) as conn:
            row = conn.execute("SELECT * FROM wal_ops WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def reconcile_pending(
        self,
        *,
        run_id: str,
        owner_epoch: int,
        probe_fn: Callable[[dict[str, Any]], ReconcileOutcome],
        reconcile_lease_seconds: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Reconcile all non-terminal WAL operations by probing remote truth.

        Never preempts an in-flight DISPATCHED op under the same owner_epoch, and
        serializes concurrent reconcile attempts per op via an exclusive lease lock
        re-verified before committing the terminal state.
        """
        from gateforge.routing.quota import check_store_launch, require_capacity
        check_store_launch(self.store)
        reconciled: list[dict[str, Any]] = []
        for op in self.list_pending_reconcile(run_id):
            op_id = int(op["op_id"])
            if op["state"] == "DISPATCHED" and int(op["owner_epoch"]) == owner_epoch:
                raise WALStateConflictError(
                    f"WAL op {op_id} is actively DISPATCHED under current owner_epoch={owner_epoch}; "
                    "cannot preempt in-flight dispatch without epoch takeover"
                )
            lock_key = f"wal_reconcile:{run_id}:{op_id}"
            lease_acquired_mono = time.monotonic()
            lease_expires_mono = lease_acquired_mono + reconcile_lease_seconds

            def _claim_reconcile_lock(conn: Any) -> None:
                require_capacity(conn, None)
                now_m = time.monotonic()
                conn.execute("DELETE FROM locks WHERE lock_key = ? AND expires_mono <= ?", (lock_key, now_m))
                existing = conn.execute("SELECT owner_run_id FROM locks WHERE lock_key = ?", (lock_key,)).fetchone()
                if existing is not None:
                    raise WALStateConflictError(
                        f"WAL op {op_id} is already being reconciled (active lock {lock_key!r})"
                    )
                conn.execute(
                    """
                    INSERT INTO locks (lock_key, lock_level, owner_run_id, owner_epoch, acquired_mono, expires_mono)
                    VALUES (?, 99, ?, ?, ?, ?)
                    """,
                    (lock_key, run_id, owner_epoch, lease_acquired_mono, lease_expires_mono),
                )

            def _verify_reconcile_lock(conn: Any) -> None:
                require_capacity(conn, None)
                now_m = time.monotonic()
                row = conn.execute(
                    "SELECT owner_run_id, owner_epoch, acquired_mono, expires_mono FROM locks WHERE lock_key = ?",
                    (lock_key,),
                ).fetchone()
                if row is None:
                    raise WALStateConflictError(f"Reconcile lease {lock_key!r} lost before commit")
                if (
                    row["owner_run_id"] != run_id
                    or int(row["owner_epoch"]) != owner_epoch
                    or float(row["acquired_mono"]) != lease_acquired_mono
                ):
                    raise WALStateConflictError(f"Reconcile lease {lock_key!r} was superseded by another reconciler")
                if float(row["expires_mono"]) <= now_m:
                    raise WALStateConflictError(f"Reconcile lease {lock_key!r} expired before commit")

            self._transition_state(
                op_id,
                run_id,
                owner_epoch,
                "RECONCILE",
                expected_state=op["state"],
                pre_commit_check=_claim_reconcile_lock,
            )
            try:
                check_store_launch(self.store)
                self._handoff(op, owner_epoch, "RECONCILE", _verify_reconcile_lock)
                outcome = probe_fn(op)
                if outcome.terminal_state == "CONFIRMED":
                    validate_external_result(op["op_type"], outcome.result)
                updated = self._transition_state(
                    op_id,
                    run_id,
                    owner_epoch,
                    outcome.terminal_state,
                    expected_state="RECONCILE",
                    result=outcome.result,
                    error_text=outcome.error_text,
                    pre_commit_check=_verify_reconcile_lock,
                )
                reconciled.append(updated)
            finally:
                with self.store.transaction(run_id=run_id) as conn:
                    conn.execute(
                        """
                        DELETE FROM locks
                        WHERE lock_key = ? AND owner_run_id = ? AND owner_epoch = ? AND acquired_mono = ?
                        """,
                        (lock_key, run_id, owner_epoch, lease_acquired_mono),
                    )
        return reconciled

    def _transition_state(
        self,
        op_id: int,
        run_id: str,
        owner_epoch: int,
        new_state: str,
        *,
        expected_state: str | set[str] | frozenset[str] | None = None,
        result: dict[str, Any] | None = None,
        error_text: str | None = None,
        pre_commit_check: Callable[[Any], None] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        res_json = json.dumps(redact_obj(result), sort_keys=True) if result is not None else None
        err = redact_text(error_text) if error_text is not None else None
        with self.store.transaction(run_id=run_id) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["owner_epoch"]) != owner_epoch:
                raise EpochConflictError(f"Stale owner_epoch={owner_epoch} for run {run_id}")

            if pre_commit_check is not None:
                pre_commit_check(conn)

            params: list[Any] = [new_state, owner_epoch, res_json, err, now, op_id, run_id]
            where_sql = "WHERE op_id = ? AND run_id = ?"
            if expected_state is not None:
                if isinstance(expected_state, str):
                    where_sql += " AND state = ?"
                    params.append(expected_state)
                else:
                    allowed_states = sorted(expected_state)
                    if not allowed_states:
                        raise ValueError("expected_state collection must not be empty")
                    placeholders = ",".join("?" for _ in allowed_states)
                    where_sql += f" AND state IN ({placeholders})"
                    params.extend(allowed_states)

            cur = conn.execute(
                f"""
                UPDATE wal_ops
                SET state = ?, owner_epoch = ?, result_json = COALESCE(?, result_json),
                    error_text = COALESCE(?, error_text), updated_at = ?
                {where_sql}
                """,
                params,
            )
            if cur.rowcount != 1:
                current = conn.execute("SELECT state FROM wal_ops WHERE op_id = ? AND run_id = ?", (op_id, run_id)).fetchone()
                actual = current["state"] if current is not None else "<missing>"
                raise WALStateConflictError(
                    f"WAL op {op_id} transition to {new_state!r} rejected: expected_state={expected_state!r}, actual={actual!r}"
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
