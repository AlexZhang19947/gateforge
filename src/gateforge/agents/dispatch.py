"""Single-flight guarded dispatch boundary for pluggable native agents (M3a).

Enforces:
- explicit authorization (no implicit dispatch from status/query/receive)
- capability matching (read_only, launch, resume, stop)
- unique permit idempotency (at most one live dispatch per permit_id)
- single active writer lease per normalized workspace path
- owner_epoch fencing & revocation checks
- cancelled permits reject late completion writes
- uncertain/crash outcomes stay UNKNOWN and retain capacity until reconciled
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable

from gateforge.agents.protocol import (
    AGENT_RESULT_STATUSES,
    AgentAdapter,
    AgentRequest,
    AgentResult,
    evaluate_review_attestation,
)
from gateforge.agents.registry import AgentRegistry

DISPATCH_SCHEMA_VERSION = 1


class DispatchDeniedError(RuntimeError):
    """Raised when dispatch authorization, capability, lease, or epoch checks fail."""


@dataclass(frozen=True)
class DispatchRecord:
    permit_id: str
    task_id: str
    revision: int
    agent: str
    role: str
    action: str
    workspace: str
    owner_epoch: int
    read_only: bool
    state: str
    session_id: str | None
    actual_model: str | None
    result_json: str | None
    error: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "task_id": self.task_id,
            "revision": self.revision,
            "agent": self.agent,
            "role": self.role,
            "action": self.action,
            "workspace": self.workspace,
            "owner_epoch": self.owner_epoch,
            "read_only": self.read_only,
            "state": self.state,
            "session_id": self.session_id,
            "actual_model": self.actual_model,
            "result": json.loads(self.result_json) if self.result_json else None,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_workspace(cwd: str) -> str:
    return os.path.realpath(os.path.abspath(cwd))


class DispatchGuard:
    """SQLite-backed guarded dispatcher independent of vendor implementations."""

    def __init__(self, db_path: Path, registry: AgentRegistry) -> None:
        self.db_path = Path(db_path)
        self.registry = registry
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_dispatches (
                    permit_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    agent TEXT NOT NULL,
                    role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    owner_epoch INTEGER NOT NULL,
                    read_only INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    session_id TEXT,
                    actual_model TEXT,
                    result_json TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_dispatches_workspace_state
                ON agent_dispatches (workspace, state)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_dispatches_task
                ON agent_dispatches (task_id, owner_epoch)
                """
            )
            conn.execute(f"PRAGMA user_version={DISPATCH_SCHEMA_VERSION}")
            conn.execute("COMMIT")

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> DispatchRecord:
        return DispatchRecord(
            permit_id=row["permit_id"],
            task_id=row["task_id"],
            revision=int(row["revision"]),
            agent=row["agent"],
            role=row["role"],
            action=row["action"],
            workspace=row["workspace"],
            owner_epoch=int(row["owner_epoch"]),
            read_only=bool(row["read_only"]),
            state=row["state"],
            session_id=row["session_id"],
            actual_model=row["actual_model"],
            result_json=row["result_json"],
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get(self, permit_id: str) -> DispatchRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM agent_dispatches WHERE permit_id = ?", (permit_id,)
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def dispatch(
        self,
        agent_name: str,
        request: AgentRequest,
        *,
        authorized: bool = False,
        action: str | None = None,
        current_epoch_fn: Callable[[str], int] | None = None,
        invoke_fn: Callable[[AgentAdapter, AgentRequest], AgentResult] | None = None,
    ) -> DispatchRecord:
        """Reserve and execute exactly one authorized invocation for request.permit_id."""
        if authorized is not True:
            raise DispatchDeniedError("AUTHORIZATION_REQUIRED: explicit authorized=True is required")

        resolved_action = action or ("resume" if request.session_id else "launch")
        if resolved_action not in ("launch", "resume"):
            raise DispatchDeniedError(f"UNSUPPORTED_DISPATCH_ACTION: {resolved_action!r}")

        adapter = self.registry.get(agent_name)
        cap = adapter.capability
        if not cap.supports(resolved_action):
            raise DispatchDeniedError(
                f"CAPABILITY_MISSING: agent {cap.name!r} does not support {resolved_action!r}"
            )
        if request.read_only and not cap.supports_read_only:
            raise DispatchDeniedError(
                f"READ_ONLY_UNSUPPORTED: agent {cap.name!r} cannot enforce read-only isolation"
            )
        if request.json_schema and not cap.supports_structured_output:
            raise DispatchDeniedError(
                f"STRUCTURED_OUTPUT_UNSUPPORTED: agent {cap.name!r} does not support json_schema"
            )

        if invoke_fn is None:
            ok, reason = adapter.available()
            if not ok:
                raise DispatchDeniedError(
                    f"AGENT_UNAVAILABLE: {cap.name} ({reason or 'unavailable'})"
                )

        if current_epoch_fn is not None:
            live_epoch = current_epoch_fn(request.task_id)
            if live_epoch != request.owner_epoch:
                raise DispatchDeniedError(
                    f"EPOCH_CONFLICT: task {request.task_id!r} epoch is {live_epoch}, got {request.owner_epoch}"
                )

        workspace = _norm_workspace(request.cwd)
        now = _utc_now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT permit_id, state FROM agent_dispatches WHERE permit_id = ?",
                    (request.permit_id,),
                ).fetchone()
                if existing is not None:
                    raise DispatchDeniedError(
                        f"PERMIT_ALREADY_USED: permit {request.permit_id!r} already in state {existing['state']}"
                    )

                if not request.read_only:
                    conflict = conn.execute(
                        """
                        SELECT permit_id, agent, state FROM agent_dispatches
                        WHERE workspace = ? AND read_only = 0
                          AND state IN ('DISPATCHING', 'UNKNOWN')
                        LIMIT 1
                        """,
                        (workspace,),
                    ).fetchone()
                    if conflict is not None:
                        raise DispatchDeniedError(
                            f"WORKSPACE_BUSY: {workspace} held by permit {conflict['permit_id']!r} "
                            f"({conflict['agent']}, state={conflict['state']})"
                        )

                conn.execute(
                    """
                    INSERT INTO agent_dispatches (
                        permit_id, task_id, revision, agent, role, action,
                        workspace, owner_epoch, read_only, state,
                        session_id, actual_model, result_json, error,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', ?, NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        request.permit_id,
                        request.task_id,
                        request.revision,
                        cap.name,
                        request.role,
                        resolved_action,
                        workspace,
                        request.owner_epoch,
                        1 if request.read_only else 0,
                        request.session_id,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        try:
            result = invoke_fn(adapter, request) if invoke_fn is not None else adapter.invoke(request)
        except Exception as exc:
            self._finalize_if_dispatching(
                request.permit_id,
                state="UNKNOWN",
                session_id=request.session_id,
                actual_model=None,
                result_json=None,
                error=str(exc),
            )
            return self.get(request.permit_id)  # type: ignore[return-value]

        final_state = {
            "completed": "COMPLETED",
            "failed": "FAILED",
            "timeout": "UNKNOWN",
            "unknown": "UNKNOWN",
            "cancelled": "CANCELLED",
        }[result.status]
        result_payload = result.to_dict()
        if request.role == "review":
            meta = dict(result_payload.get("raw_metadata") or {})
            meta["review_signoff"] = evaluate_review_attestation(result, request)
            result_payload["raw_metadata"] = meta
        self._finalize_if_dispatching(
            request.permit_id,
            state=final_state,
            session_id=result.session_id or request.session_id,
            actual_model=result.actual_model,
            result_json=json.dumps(result_payload, sort_keys=True),
            error=None if final_state == "COMPLETED" else (result.stderr or result.status),
        )
        return self.get(request.permit_id)  # type: ignore[return-value]

    def _finalize_if_dispatching(
        self,
        permit_id: str,
        *,
        state: str,
        session_id: str | None,
        actual_model: str | None,
        result_json: str | None,
        error: str | None,
    ) -> bool:
        """Only transition from DISPATCHING. A CANCELLED permit ignores late writes."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE agent_dispatches
                SET state = ?, session_id = ?, actual_model = ?,
                    result_json = ?, error = ?, updated_at = ?
                WHERE permit_id = ? AND state = 'DISPATCHING'
                """,
                (state, session_id, actual_model, result_json, error, _utc_now(), permit_id),
            )
            conn.execute("COMMIT")
            return cur.rowcount == 1

    def cancel(self, permit_id: str, *, reason: str = "cancelled_by_operator") -> DispatchRecord:
        """Cancel a DISPATCHING permit so late callbacks cannot mark it COMPLETED."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM agent_dispatches WHERE permit_id = ?", (permit_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise DispatchDeniedError(f"PERMIT_NOT_FOUND: {permit_id!r}")
            if row["state"] == "DISPATCHING":
                conn.execute(
                    """
                    UPDATE agent_dispatches
                    SET state = 'CANCELLED', error = ?, updated_at = ?
                    WHERE permit_id = ? AND state = 'DISPATCHING'
                    """,
                    (reason, _utc_now(), permit_id),
                )
            conn.execute("COMMIT")
        return self.get(permit_id)  # type: ignore[return-value]

    @staticmethod
    def verify_review_record(
        record: DispatchRecord,
        *,
        expected_candidate: str,
        expected_round: int,
        expected_model: str | None = None,
    ) -> dict[str, Any]:
        return verify_review_record(
            record,
            expected_candidate=expected_candidate,
            expected_round=expected_round,
            expected_model=expected_model,
        )


def verify_review_record(
    record: DispatchRecord,
    *,
    expected_candidate: str,
    expected_round: int,
    expected_model: str | None = None,
) -> dict[str, Any]:
    """Verify whether a persisted DispatchRecord carries verifiable review identity.

    Fail-closed: never uses declared_model, exit_code == 0 alone, or assistant output
    prose (such as 'PASS') as sign-off evidence.
    """
    def _unsigned(
        reason: str,
        *,
        identity_status: str = "UNVERIFIED",
        missing_identity_fields: list[str] | None = None,
        candidate: str | None = None,
        review_round: int | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
        actual_model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "eligible": False,
            "mode": "unsigned_reference",
            "identity_status": identity_status,
            "missing_identity_fields": list(missing_identity_fields or []),
            "reason": reason,
            "permit_id": record.permit_id,
            "task_id": record.task_id,
            "revision": record.revision,
            "candidate": candidate,
            "round": review_round,
            "session_id": session_id,
            "turn_id": turn_id,
            "actual_model": actual_model,
        }

    if record.role != "review":
        return _unsigned(
            "NOT_A_REVIEW_DISPATCH",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )
    if record.state != "COMPLETED":
        return _unsigned(
            "NON_COMPLETED_STATUS",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )
    if record.read_only is not True:
        return _unsigned(
            "READ_ONLY_NOT_ENFORCED",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )
    if not record.result_json:
        return _unsigned(
            "MISSING_RESULT_PAYLOAD",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )
    try:
        payload = json.loads(record.result_json)
    except (TypeError, ValueError):
        return _unsigned(
            "INVALID_RESULT_PAYLOAD",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )
    if not isinstance(payload, dict):
        return _unsigned(
            "INVALID_RESULT_PAYLOAD",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )

    status = payload.get("status")
    if status not in AGENT_RESULT_STATUSES:
        return _unsigned(
            "INVALID_RESULT_PAYLOAD",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )

    res_session = payload.get("session_id")
    res_model = payload.get("actual_model")
    if record.session_id is not None and res_session is not None and record.session_id != res_session:
        return _unsigned(
            "INCONSISTENT_RECORD_IDENTITY",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )
    if record.actual_model is not None and res_model is not None and record.actual_model != res_model:
        return _unsigned(
            "INCONSISTENT_RECORD_IDENTITY",
            session_id=record.session_id,
            actual_model=record.actual_model,
        )

    raw_meta = payload.get("raw_metadata") if isinstance(payload.get("raw_metadata"), dict) else {}
    signoff_meta = raw_meta.get("review_signoff") if isinstance(raw_meta.get("review_signoff"), dict) else {}
    options: dict[str, Any] = {}
    if "candidate" in signoff_meta:
        options["candidate"] = signoff_meta.get("candidate")
    if "round" in signoff_meta:
        options["review_round"] = signoff_meta.get("round")

    result = AgentResult(
        agent=str(payload.get("agent") or record.agent),
        status=status,
        exit_code=payload.get("exit_code") if type(payload.get("exit_code")) is int else None,
        output=payload.get("output") if isinstance(payload.get("output"), str) else "",
        stderr=payload.get("stderr") if isinstance(payload.get("stderr"), str) else "",
        declared_model=payload.get("declared_model") if isinstance(payload.get("declared_model"), str) else None,
        actual_model=res_model if isinstance(res_model, str) else record.actual_model,
        session_id=res_session if isinstance(res_session, str) else record.session_id,
        turn_id=payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None,
        usage=payload.get("usage") if isinstance(payload.get("usage"), dict) else None,
        raw_metadata=raw_meta,
    )
    req = AgentRequest(
        task_id=record.task_id,
        role=record.role,
        prompt="",
        cwd=record.workspace,
        permit_id=record.permit_id,
        owner_epoch=record.owner_epoch,
        revision=record.revision,
        model=result.declared_model,
        read_only=record.read_only,
        session_id=record.session_id,
        options=options,
    )
    verdict = evaluate_review_attestation(
        result,
        req,
        expected_candidate=expected_candidate,
        expected_round=expected_round,
        expected_model=expected_model,
    )
    verdict["permit_id"] = record.permit_id
    return verdict
