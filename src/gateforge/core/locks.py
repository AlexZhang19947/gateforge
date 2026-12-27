"""Soft domain claims, strictly ordered short-lease critical-section locks, and legacy PR guard.

Lock ordering invariant (merge critical section only):
    LEVEL_REPO (1) -> LEVEL_DOMAIN (2) -> LEVEL_MERGE (3)
Standalone local DB verification lock:
    LEVEL_LOCAL_DB (10)
"""

from __future__ import annotations

from contextlib import closing
import json
import time
from pathlib import Path
from typing import Callable

from gateforge.core.store import ControlPlaneStore, EpochConflictError, utc_now_iso

LEVEL_REPO = 1
LEVEL_DOMAIN = 2
LEVEL_MERGE = 3
LEVEL_LOCAL_DB = 10


class LockOrderError(RuntimeError):
    """Raised when attempting to acquire a lock out of global lock order."""


class LockContentionError(RuntimeError):
    """Raised when a live, non-expired lock is held by another run or epoch."""


class LockExpiredError(LockContentionError):
    """Raised when a previously acquired lock has expired or been lost before critical-section completion."""


class LegacyOwnershipConflictError(RuntimeError):
    """Raised when a PR/branch is still actively owned by the legacy autopilot."""


def _owned(db, run_id: str, epoch: int, *, acquiring=False):
    row = db.execute("SELECT owner_epoch,status FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not row or row["owner_epoch"] != epoch:
        raise EpochConflictError("Stale resource owner")
    if acquiring and row["status"] in ("CANCELLED", "SUPERSEDED", "COMPLETED", "TAKEN_OVER"):
        raise EpochConflictError("Inactive resource owner")


class DomainClaimRegistry:
    """Non-blocking soft domain claims for scheduling awareness during development."""

    def __init__(self, store: ControlPlaneStore) -> None:
        self.store = store

    def claim(self, *, repo_id: str, domain_id: str, run_id: str, owner_epoch: int = 1) -> list[str]:
        """Record a soft domain claim and return any other runs currently claiming the same domain."""
        claim_key = f"{repo_id}:{domain_id}:{run_id}"
        with self.store.transaction(run_id=run_id) as conn:
            _owned(conn, run_id, owner_epoch, acquiring=True)
            others = [
                r["run_id"]
                for r in conn.execute(
                    "SELECT run_id FROM domain_claims WHERE repo_id = ? AND domain_id = ? AND run_id != ?",
                    (repo_id, domain_id, run_id),
                ).fetchall()
            ]
            conn.execute(
                """
                INSERT OR REPLACE INTO domain_claims (claim_key, repo_id, domain_id, run_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (claim_key, repo_id, domain_id, run_id, utc_now_iso()),
            )
        return others

    def release_all(self, run_id: str, *, owner_epoch: int = 1) -> None:
        with self.store.transaction(run_id=run_id) as conn:
            _owned(conn, run_id, owner_epoch)
            conn.execute("DELETE FROM domain_claims WHERE run_id = ?", (run_id,))

    def list_claims(self, repo_id: str, domain_id: str) -> list[str]:
        with closing(self.store._connect()) as conn:
            rows = conn.execute(
                "SELECT run_id FROM domain_claims WHERE repo_id = ? AND domain_id = ? ORDER BY created_at ASC",
                (repo_id, domain_id),
            ).fetchall()
        return [r["run_id"] for r in rows]


class OrderedLockManager:
    """Short-lease SQLite lock manager enforcing monotonic TTLs and strict acquisition order."""

    def __init__(
        self,
        store: ControlPlaneStore,
        *,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self._clock = clock_fn

    def acquire(
        self,
        *,
        lock_key: str,
        lock_level: int,
        run_id: str,
        owner_epoch: int,
        ttl_seconds: float = 30.0,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = self._clock()
        expires = now + ttl_seconds

        with self.store.transaction(run_id=run_id) as conn:
            _owned(conn, run_id, owner_epoch, acquiring=True)

            # Prune expired locks using monotonic clock.
            conn.execute("DELETE FROM locks WHERE expires_mono <= ? AND (lock_key=? OR owner_run_id=?)",
                         (now, lock_key, run_id))

            # Enforce strict total order: cannot acquire a level <= max level currently held by this run.
            held = conn.execute(
                "SELECT lock_key, lock_level FROM locks WHERE owner_run_id = ? AND owner_epoch = ?",
                (run_id, owner_epoch),
            ).fetchall()
            for h in held:
                if h["lock_key"] == lock_key:
                    conn.execute(
                        "UPDATE locks SET expires_mono = ? WHERE lock_key = ?",
                        (expires, lock_key),
                    )
                    return
                h_level = int(h["lock_level"])
                if lock_level != LEVEL_LOCAL_DB and h_level != LEVEL_LOCAL_DB:
                    if lock_level < h_level or (lock_level == h_level and lock_key <= str(h["lock_key"])):
                        raise LockOrderError(
                            f"Lock order violation: run {run_id} already holds {h['lock_key']} "
                            f"(level {h_level}), cannot acquire {lock_key} (level {lock_level})"
                        )

            existing = conn.execute("SELECT * FROM locks WHERE lock_key = ?", (lock_key,)).fetchone()
            if existing is not None:
                raise LockContentionError(
                    f"Lock {lock_key} held by {existing['owner_run_id']} (epoch {existing['owner_epoch']})"
                )

            conn.execute(
                """
                INSERT INTO locks (lock_key, lock_level, owner_run_id, owner_epoch, acquired_mono, expires_mono)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (lock_key, lock_level, run_id, owner_epoch, now, expires),
            )

    def release(self, *, lock_key: str, run_id: str, owner_epoch: int) -> bool:
        with self.store.transaction(run_id=run_id) as conn:
            cur = conn.execute(
                "DELETE FROM locks WHERE lock_key = ? AND owner_run_id = ? AND owner_epoch = ?",
                (lock_key, run_id, owner_epoch),
            )
            return cur.rowcount == 1

    def release_all_for_run(self, run_id: str, *, owner_epoch: int = 1) -> int:
        with self.store.transaction(run_id=run_id) as conn:
            _owned(conn, run_id, owner_epoch)
            cur = conn.execute("DELETE FROM locks WHERE owner_run_id=? AND owner_epoch=?", (run_id,owner_epoch))
            return cur.rowcount

    def assert_locks_valid_in_tx(
        self,
        conn: Any,
        *,
        lock_keys: list[str],
        run_id: str,
        owner_epoch: int,
    ) -> None:
        """Verify all specified locks inside an existing SQLite transaction."""
        now = self._clock()
        for key in lock_keys:
            row = conn.execute(
                "SELECT owner_run_id, owner_epoch, expires_mono FROM locks WHERE lock_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                raise LockExpiredError(f"Lock {key} is no longer held")
            if row["owner_run_id"] != run_id or int(row["owner_epoch"]) != owner_epoch:
                raise LockExpiredError(
                    f"Lock {key} ownership changed to {row['owner_run_id']} (epoch {row['owner_epoch']})"
                )
            if float(row["expires_mono"]) <= now:
                raise LockExpiredError(f"Lock {key} expired at {row['expires_mono']} (now={now})")

    def assert_locks_valid(
        self,
        *,
        lock_keys: list[str],
        run_id: str,
        owner_epoch: int,
    ) -> None:
        """Verify all specified locks are still held by (run_id, owner_epoch) and not expired."""
        with closing(self.store._connect()) as conn:
            self.assert_locks_valid_in_tx(
                conn,
                lock_keys=lock_keys,
                run_id=run_id,
                owner_epoch=owner_epoch,
            )

    def acquire_merge_bundle(
        self,
        *,
        repo_id: str,
        domain_ids: list[str],
        run_id: str,
        owner_epoch: int,
        ttl_seconds: float = 30.0,
    ) -> list[str]:
        """Acquire merge critical-section locks in canonical order: repo -> sorted(domains) -> merge."""
        acquired: list[str] = []
        try:
            repo_key = f"repo:{repo_id}"
            self.acquire(lock_key=repo_key, lock_level=LEVEL_REPO, run_id=run_id, owner_epoch=owner_epoch, ttl_seconds=ttl_seconds)
            acquired.append(repo_key)

            for dom in sorted(set(domain_ids)):
                dom_key = f"domain:{repo_id}:{dom}"
                self.acquire(lock_key=dom_key, lock_level=LEVEL_DOMAIN, run_id=run_id, owner_epoch=owner_epoch, ttl_seconds=ttl_seconds)
                acquired.append(dom_key)

            merge_key = f"merge:{repo_id}"
            self.acquire(lock_key=merge_key, lock_level=LEVEL_MERGE, run_id=run_id, owner_epoch=owner_epoch, ttl_seconds=ttl_seconds)
            acquired.append(merge_key)
            return acquired
        except Exception:
            for key in reversed(acquired):
                self.release(lock_key=key, run_id=run_id, owner_epoch=owner_epoch)
            raise


class LegacyOwnershipGuard:
    """Prevents gateforge from taking over a PR actively owned by a legacy orchestrator."""

    def __init__(self, legacy_lock_dir: Path | None = None, legacy_runs_jsonl: Path | None = None) -> None:
        self.legacy_lock_dir = legacy_lock_dir
        self.legacy_runs_jsonl = legacy_runs_jsonl

    def assert_not_legacy_owned(self, *, repo_id: str, pr_number: int | None = None, branch_name: str | None = None) -> None:
        if self.legacy_lock_dir and self.legacy_lock_dir.exists():
            for lock_file in self.legacy_lock_dir.glob("*.lock"):
                name = lock_file.name
                if pr_number is not None and f"pr_{pr_number}" in name:
                    raise LegacyOwnershipConflictError(f"Legacy lock active for PR #{pr_number}: {lock_file.name}")
                if branch_name and branch_name.replace("/", "_") in name:
                    raise LegacyOwnershipConflictError(f"Legacy lock active for branch {branch_name}: {lock_file.name}")

        if self.legacy_runs_jsonl and self.legacy_runs_jsonl.exists():
            active_states = {"in_progress", "reviewing", "merging", "verifying"}
            for line in self.legacy_runs_jsonl.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("status") not in active_states:
                    continue
                if pr_number is not None and rec.get("pr_number") == pr_number and rec.get("repo_id", repo_id) == repo_id:
                    raise LegacyOwnershipConflictError(f"Legacy run {rec.get('run_id')} still owns PR #{pr_number}")
                if branch_name and rec.get("branch") == branch_name:
                    raise LegacyOwnershipConflictError(f"Legacy run {rec.get('run_id')} still owns branch {branch_name}")
