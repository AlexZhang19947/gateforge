"""SQLite single-transaction control-plane store.

Uses Python standard library sqlite3 only. Stores runs, audit events,
versioned contracts, external WAL operations, ordered short-lease locks,
soft domain claims, receipts, and quota cooldown state in one transactional DB.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from gateforge.core.redactor import redact_obj


class EpochConflictError(RuntimeError):
    """Raised when a CAS write fails due to stale owner_epoch."""


class PhaseConflictError(RuntimeError):
    """Raised when a CAS write fails due to concurrent phase mutation."""


class BlockingWALError(RuntimeError):
    """Raised when an atomic closeout CAS sees pending or manual-required WAL operations."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    status TEXT NOT NULL,
    track TEXT NOT NULL,
    task_kind TEXT NOT NULL DEFAULT 'feature',
    owner_epoch INTEGER NOT NULL DEFAULT 1,
    round INTEGER NOT NULL DEFAULT 0,
    pre_handoff_retries INTEGER NOT NULL DEFAULT 0,
    active_candidate_id TEXT,
    routing_snapshot_json TEXT NOT NULL DEFAULT '{}',
    phase_results_json TEXT NOT NULL DEFAULT '{}',
    external_pr_number INTEGER,
    worktree_path TEXT,
    branch_name TEXT,
    active_executor_pid INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_invocations (
    request_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    owner_epoch INTEGER NOT NULL,
    phase TEXT NOT NULL,
    role TEXT NOT NULL,
    round INTEGER NOT NULL,
    candidate TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'PREPARED','DISPATCHED','UNKNOWN','FAILED_CONFIRMED','REJECTED',
        'RESULT','COMMITTING','COMMITTED','CHECKING','CHECKED','APPLIED'
    )),
    checkpoint TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS model_single_pending ON model_invocations(run_id)
    WHERE state NOT IN ('APPLIED','FAILED_CONFIRMED','REJECTED');

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS contracts (
    contract_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    candidate_id TEXT,
    round INTEGER,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS wal_ops (
    op_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL,
    op_type TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    request_json TEXT NOT NULL,
    result_json TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS locks (
    lock_key TEXT PRIMARY KEY,
    lock_level INTEGER NOT NULL,
    owner_run_id TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL,
    acquired_mono REAL NOT NULL,
    expires_mono REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS domain_claims (
    claim_key TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    domain_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    receipt_type TEXT NOT NULL,
    candidate_id TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS quota_state (
    pool_name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    reason TEXT,
    cooldown_until_mono REAL,
    hint_pct REAL,
    updated_at TEXT NOT NULL
);
"""


class ControlPlaneStore:
    """Transactional SQLite store with owner_epoch CAS guards."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.read_only = bool(read_only)
        if not self.read_only:
            self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._init_schema()

    @classmethod
    def preview(cls, path):
        """Read an isolated static image, including on WAL-mode databases."""
        import os
        from gateforge.core.snapshot import pinned_connection, portable_business_reader
        reader = pinned_connection if os.name == "posix" else portable_business_reader
        result = cls(path, read_only=True)
        with reader(path) as view:
            db = view[0] if isinstance(view, tuple) else view
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise ValueError("Manual review required for this state version")
            result._image = sqlite3.connect(":memory:")
            db.backup(result._image)
        return result

    def _connect(self) -> sqlite3.Connection:
        if hasattr(self, "_image"):
            conn = sqlite3.connect(":memory:")
            self._image.backup(conn)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA query_only=ON")
            return conn
        if self.read_only:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            return conn
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if conn.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            conn.close()
            raise RuntimeError("Unsupported GateForge state version, use the matching release")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 1:
                return
            if version != 0:
                raise RuntimeError("Unsupported GateForge state version, use the matching release")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 1:
                return  # Another initializer won. Closing releases the transaction.
            if version != 0:
                raise RuntimeError("Unsupported GateForge state version")
            legacy = conn.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone()
            if legacy:
                # Freeze writers, then use a separate reader so WAL frames are included.
                with tempfile.NamedTemporaryFile(prefix=self.db_path.name + ".pre-invocations-",
                                                 dir=self.db_path.parent, delete=False) as tmp:
                    backup = tmp.name
                with closing(self._connect()) as source, closing(sqlite3.connect(backup)) as target:
                    target.execute("PRAGMA locking_mode=EXCLUSIVE")
                    source.backup(target)
                    target.execute("PRAGMA journal_mode=DELETE")
                    if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("State backup integrity check failed")
            for statement in SCHEMA_SQL.split(";"):
                if statement.strip():
                    conn.execute(statement)
            if legacy:
                # Absence of a receipt in v0 cannot prove that a model was never called.
                # A distinct operation type keeps this barrier visible to BOTH binaries.
                now = utc_now_iso()
                conn.execute(
                    "INSERT INTO wal_ops(run_id,owner_epoch,op_type,idempotency_key,state,request_json,"
                    "created_at,updated_at) SELECT run_id,owner_epoch,'legacy_model_v0','legacy-model:'||run_id,"
                    "'MANUAL_REQUIRED','{}',?,? FROM runs WHERE phase IN ('IMPLEMENT','VERIFY') "
                    "AND status NOT IN ('CANCELLED','SUPERSEDED','COMPLETED')", (now, now))
            conn.execute("PRAGMA user_version=1")
            conn.execute("COMMIT")

    def _guard_writes(self, db, run_id):
        from gateforge.core.probe_guard import guard_writes, ordinary
        if run_id is not None:
            ordinary(db, run_id)
        guard_writes(db)

    @contextmanager
    def transaction(self, *, run_id=None) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            raise PermissionError("ControlPlaneStore is opened in read-only mode")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            # A pre-existing v1 handle must not become a writer after an upgrade.
            if conn.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise RuntimeError("Unsupported GateForge state version, use the matching release")
            self._guard_writes(conn, run_id)
            yield conn
            conn.execute("COMMIT;")
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            if isinstance(exc, sqlite3.IntegrityError) and str(exc) == "PROBE_RUN_RESERVED":
                from gateforge.core.probe_guard import refuse
                refuse()
            raise
        finally:
            conn.close()

    def create_run(
        self,
        *,
        run_id: str,
        project_id: str,
        repo_id: str,
        phase: str,
        status: str,
        track: str,
        task_kind: str = "feature",
        routing_snapshot: dict[str, Any] | None = None,
        branch_name: str | None = None,
        worktree_path: str | None = None,
        pre_insert_check: Callable[[sqlite3.Connection], None] | None = None,
    ) -> dict[str, Any]:
        if (repo_id == "synthetic:probe" and not run_id.startswith("probe_")) or status == "SEALED":
            from gateforge.core.probe_guard import refuse
            refuse()
        now = utc_now_iso()
        snap = json.dumps(redact_obj(routing_snapshot or {}), sort_keys=True)
        with self.transaction(run_id=run_id) as conn:
            if pre_insert_check is not None:
                pre_insert_check(conn)
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, project_id, repo_id, phase, status, track, task_kind,
                    owner_epoch, round, pre_handoff_retries, routing_snapshot_json,
                    phase_results_json, branch_name, worktree_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?, '{}', ?, ?, ?, ?)
                """,
                (run_id, project_id, repo_id, phase, status, track, task_kind, snap, branch_name, worktree_path, now, now),
            )
            self._append_event_tx(conn, run_id, 1, "RUN_CREATED", {"phase": phase, "status": status, "track": track})
            # Return only the row observed in this transaction. A later owner
            # must not lend its epoch to the caller by winning a second read.
            return self.decode_runs(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)))[0]

    def get_run(self, run_id: str) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        data = dict(row)
        data["routing_snapshot"] = json.loads(data.pop("routing_snapshot_json"))
        data["phase_results"] = json.loads(data.pop("phase_results_json"))
        return data

    def business_run(self, run_id: str):
        """Reject reserved work before a callback, lease or resource change."""
        from gateforge.core.probe_guard import reserved, refuse
        if reserved(run_id):
            refuse()
        run = self.get_run(run_id)
        if reserved(run_id, run["repo_id"], run["status"]):
            refuse()
        return run

    def list_runs(self, project_id: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if project_id is not None:
                rows = conn.execute("SELECT * FROM runs WHERE project_id = ? ORDER BY created_at DESC", (project_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
        return self.decode_runs(rows)

    @staticmethod
    def decode_runs(rows):
        out = []
        for row in rows:
            data = dict(row)
            data["routing_snapshot"] = json.loads(data.pop("routing_snapshot_json"))
            data["phase_results"] = json.loads(data.pop("phase_results_json"))
            out.append(data)
        return out

    def update_run_cas(
        self,
        run_id: str,
        expected_epoch: int,
        *,
        increment_epoch: bool = False,
        expected_phase: str | None = None,
        expected_status: str | None = None,
        require_no_blocking_wal: bool = False,
        pre_commit_check: Any = None,
        event_type: str | None = None,
        event_payload: dict[str, Any] | None = None,
        include_result: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        if fields.get("status") == "SEALED":
            from gateforge.core.probe_guard import refuse
            refuse()
        allowed = {
            "phase",
            "status",
            "track",
            "round",
            "pre_handoff_retries",
            "active_candidate_id",
            "routing_snapshot",
            "phase_results",
            "external_pr_number",
            "worktree_path",
            "branch_name",
            "active_executor_pid",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unsupported run update fields: {sorted(unknown)}")

        set_clauses: list[str] = ["updated_at = ?"]
        params: list[Any] = [utc_now_iso()]

        for key, value in fields.items():
            if key == "routing_snapshot":
                set_clauses.append("routing_snapshot_json = ?")
                params.append(json.dumps(redact_obj(value), sort_keys=True))
            elif key == "phase_results":
                set_clauses.append("phase_results_json = ?")
                params.append(json.dumps(redact_obj(value), sort_keys=True))
            else:
                set_clauses.append(f"{key} = ?")
                params.append(value)

        relinquish = fields.get("status") in ("CANCELLED", "SUPERSEDED", "TAKEN_OVER")
        increment_epoch = increment_epoch or relinquish
        new_epoch = expected_epoch + 1 if increment_epoch else expected_epoch
        if increment_epoch:
            set_clauses.append("owner_epoch = ?")
            params.append(new_epoch)

        where_clauses = ["run_id = ?", "owner_epoch = ?"]
        params.extend([run_id, expected_epoch])
        if expected_phase is not None:
            where_clauses.append("phase = ?")
            params.append(expected_phase)

        if expected_status is not None:
            where_clauses.append("status = ?")
            params.append(expected_status)

        enforce_wal_clean = bool(require_no_blocking_wal) or (fields.get("phase") == "CLOSED")
        with self.transaction(run_id=run_id) as conn:
            # Check the full reservation under the write lock, before callbacks
            # or releasing anything owned by the current controller.
            current = conn.execute("SELECT owner_epoch,phase,status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not current or current["owner_epoch"] != expected_epoch:
                raise EpochConflictError("Stale run owner")
            if current["status"] in ("CANCELLED", "SUPERSEDED", "COMPLETED"):
                raise PhaseConflictError("Terminal run cannot transition")
            if ((expected_phase is not None and current["phase"] != expected_phase)
                    or (expected_status is not None and current["status"] != expected_status)):
                raise PhaseConflictError("Run phase or status changed")
            if pre_commit_check is not None:
                pre_commit_check(conn)
            if enforce_wal_clean:
                blocking = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM wal_ops
                    WHERE run_id = ? AND state IN ('INTENT_RECORDED', 'DISPATCHED', 'UNKNOWN', 'RECONCILE', 'MANUAL_REQUIRED')
                    """,
                    (run_id,),
                ).fetchone()
                if blocking is not None and int(blocking["cnt"]) > 0:
                    raise BlockingWALError(
                        f"Run {run_id} has {int(blocking['cnt'])} pending or MANUAL_REQUIRED WAL op(s)"
                    )
            cur = conn.execute(
                f"UPDATE runs SET {', '.join(set_clauses)} WHERE {' AND '.join(where_clauses)}",
                params,
            )
            if cur.rowcount != 1:
                current = conn.execute(
                    "SELECT owner_epoch, phase FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if current is not None and int(current["owner_epoch"]) == expected_epoch and expected_phase is not None:
                    raise PhaseConflictError(
                        f"Concurrent phase change for run {run_id}: expected {expected_phase!r}, actual {current['phase']!r}"
                    )
                raise EpochConflictError(f"Stale owner_epoch={expected_epoch} for run {run_id}")
            if relinquish:
                conn.execute("DELETE FROM locks WHERE owner_epoch=? AND (owner_run_id=? OR "
                             "(lock_key=? AND instr(owner_run_id,?)=1))",
                             (expected_epoch, run_id, "drive:" + run_id, run_id + ":drv:"))
                if fields["status"] != "TAKEN_OVER":
                    conn.execute("DELETE FROM domain_claims WHERE run_id=?", (run_id,))
            # Freeze the response before releasing the transaction.
            result = self.decode_runs(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)))[0]
            if event_type:
                payload = event_payload or {}
                if include_result:
                    payload = {**payload, "result": result}
                self._append_event_tx(conn, run_id, new_epoch, event_type, payload)
            return result

    def assert_epoch(self, run_id: str, expected_epoch: int) -> None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        if int(row["owner_epoch"]) != expected_epoch:
            raise EpochConflictError(
                f"Epoch mismatch for {run_id}: expected {expected_epoch}, actual {row['owner_epoch']}"
            )

    def _append_event_tx(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        owner_epoch: int,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO events (run_id, owner_epoch, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, owner_epoch, event_type, json.dumps(redact_obj(payload), sort_keys=True), utc_now_iso()),
        )

    def append_event(self, run_id: str, expected_epoch: int, event_type: str, payload: dict[str, Any]) -> None:
        with self.transaction(run_id=run_id) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            if int(row["owner_epoch"]) != expected_epoch:
                raise EpochConflictError(f"Stale owner_epoch={expected_epoch} for run {run_id}")
            self._append_event_tx(conn, run_id, expected_epoch, event_type, payload)

    def list_events(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM events WHERE run_id = ? ORDER BY event_id ASC", (run_id,)).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "run_id": r["run_id"],
                "owner_epoch": r["owner_epoch"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def _save_contract_tx(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        schema_version: str,
        payload: dict[str, Any],
        *,
        candidate_id: str | None = None,
        round_num: int | None = None,
    ) -> int:
        sanitized = redact_obj(payload)
        cur = conn.execute(
            """
            INSERT INTO contracts (run_id, schema_version, candidate_id, round, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, schema_version, candidate_id, round_num, json.dumps(sanitized, sort_keys=True), utc_now_iso()),
        )
        return int(cur.lastrowid)

    def save_contract(
        self,
        run_id: str,
        expected_epoch: int,
        schema_version: str,
        payload: dict[str, Any],
        *,
        candidate_id: str | None = None,
        round_num: int | None = None,
    ) -> int:
        with self.transaction(run_id=run_id) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["owner_epoch"]) != expected_epoch:
                raise EpochConflictError(f"Stale owner_epoch={expected_epoch} for run {run_id}")
            return self._save_contract_tx(
                conn,
                run_id,
                schema_version,
                payload,
                candidate_id=candidate_id,
                round_num=round_num,
            )

    def get_contracts(self, run_id: str, schema_version: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if schema_version:
                rows = conn.execute(
                    "SELECT * FROM contracts WHERE run_id = ? AND schema_version = ? ORDER BY contract_id ASC",
                    (run_id, schema_version),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM contracts WHERE run_id = ? ORDER BY contract_id ASC",
                    (run_id,),
                ).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    def add_receipt(
        self,
        run_id: str,
        expected_epoch: int,
        receipt_type: str,
        payload: dict[str, Any],
        *,
        candidate_id: str | None = None,
    ) -> int:
        with self.transaction(run_id=run_id) as conn:
            row = conn.execute("SELECT owner_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["owner_epoch"]) != expected_epoch:
                raise EpochConflictError(f"Stale owner_epoch={expected_epoch} for run {run_id}")
            cur = conn.execute(
                """
                INSERT INTO receipts (run_id, receipt_type, candidate_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, receipt_type, candidate_id, json.dumps(redact_obj(payload), sort_keys=True), utc_now_iso()),
            )
            return int(cur.lastrowid)

    def list_receipts(self, run_id: str, receipt_type: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if receipt_type:
                rows = conn.execute(
                    "SELECT * FROM receipts WHERE run_id = ? AND receipt_type = ? ORDER BY receipt_id ASC",
                    (run_id, receipt_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM receipts WHERE run_id = ? ORDER BY receipt_id ASC",
                    (run_id,),
                ).fetchall()
        return self.decode_receipts(rows)

    @staticmethod
    def decode_receipts(rows):
        return [
            {
                "receipt_id": r["receipt_id"],
                "receipt_type": r["receipt_type"],
                "candidate_id": r["candidate_id"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
