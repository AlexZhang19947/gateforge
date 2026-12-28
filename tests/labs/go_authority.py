"""Offline host-side reservation protocol. Never a credential or a launch API.

One custodian owns this database for *all* client roots. Only the independent
custodian can supply the fenced history, provider and completion observations.
There is deliberately no link from this rehearsal to require_host_custody().
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
import secrets
import sqlite3
import tempfile
from typing import ContextManager, Protocol

from gateforge.core.model_invocation import digest
from gateforge.core.resolution import Approval, Verifier, number, reference, require, validate_approval


@dataclass(frozen=True)
class Scope:
    # Binding covers project, role, model, effort, executable and policy.
    binding: str
    workspace: str
    account: str
    native: str
    history: str
    controls: str
    generation: int
    max_requests: int

    @property
    def ref(self):
        for field in (self.binding, self.workspace, self.account, self.native, self.history, self.controls):
            reference(field)
        require(number(self.generation) > 0 and 1 <= number(self.max_requests) <= 128)
        return digest(["go-action.v1", asdict(self), "USD", 0, "NO_PAID_FALLBACK"])


@dataclass(frozen=True)
class Grant:
    scope: Scope
    permit: Approval
    limit: Approval

    def verify(self, host, now):
        require(type(self.scope) is Scope)
        limit = validate_approval(self.limit, "LIMIT_PROOF", self.scope.ref, host, now)
        permit = validate_approval(self.permit, "GO_EXECUTE", digest([self.scope.ref, limit]), host, now)
        require(self.limit.issuer != self.permit.issuer and self.limit.serial != self.permit.serial)
        return digest([permit, limit])


@dataclass(frozen=True)
class Observation:
    scope: Scope
    now: int
    unresolved: tuple[str, ...]
    # A completion is the independently observed operation ID, never a client flag.
    completed: str | None = None


class Custodian(Verifier, Protocol):
    def protect(self, scope: Scope, owner: str, action: str, operation: str) -> ContextManager[Observation]:
        """Fence revocation, generation, all prior occupancy and live controls
        through commit. Recheck signatures and independently observe completion.
        A real implementation must itself own each handoff and prevent rollback.
        """
        ...


@contextmanager
def offline_store():
    """Provision a disposable service, never accept a client-supplied state root."""
    with tempfile.TemporaryDirectory(prefix="gf-offline-host-") as directory:
        path = Path(directory).resolve() / "actions.db"
        path.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA application_id=1195781937;
                CREATE TABLE clock(stamp INTEGER NOT NULL);
                INSERT INTO clock VALUES(0);
                CREATE TABLE serials(serial TEXT PRIMARY KEY);
                CREATE TABLE claims(owner TEXT PRIMARY KEY, run_ref TEXT, grant_ref TEXT UNIQUE,
                    workspace TEXT, account TEXT, native TEXT, status TEXT, requests INTEGER, pending TEXT);
                CREATE TABLE actions(operation TEXT PRIMARY KEY, owner TEXT, action TEXT,
                    started INTEGER, finished INTEGER);
            """)
        yield path


class OfflineReservations:
    """Single in-flight action per claim. Lost acknowledgements retain capacity."""

    def __init__(self, path: Path, host: Custodian):
        self._uri = path.as_uri() + "?mode=rw"
        self._host = host

    @contextmanager
    def _transaction(self, grant, owner, action, operation):
        with closing(sqlite3.connect(self._uri, uri=True, isolation_level=None)) as db:
            require(db.execute("PRAGMA application_id").fetchone()[0] == 1195781937, "INVALID_HOST_STORE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            with self._host.protect(grant.scope, owner, action, operation) as view:
                require(type(view) is Observation and type(view.scope) is Scope)
                now = number(view.now)
                require(now >= db.execute("SELECT stamp FROM clock").fetchone()[0], "CLOCK_ROLLBACK")
                db.execute("UPDATE clock SET stamp=?", (now,))
                db.execute("SAVEPOINT request")
                try:
                    require(view.scope.ref == grant.scope.ref and view.unresolved == (), "SCOPE_HELD")
                    identity = grant.verify(self._host, now)
                    yield db, view, identity
                except Exception:
                    db.execute("ROLLBACK TO request")
                    db.commit()  # Keep the high-water mark even on expiry.
                    raise
                db.commit()

    def reserve(self, grant: Grant, *, run: str) -> str:
        require(type(grant) is Grant and type(grant.scope) is Scope)
        scope = grant.scope
        owner = digest([reference(run), secrets.token_hex(32)])
        with self._transaction(grant, owner, "RESERVE", "") as (db, _, identity):
            for approval in (grant.permit, grant.limit):
                require(db.execute("INSERT OR IGNORE INTO serials VALUES(?)", (approval.serial,)).rowcount == 1,
                        "SERIAL_USED")
            require(not db.execute("SELECT 1 FROM claims WHERE status!='VERIFIED' "
                                   "AND (workspace=? OR account=? OR native=?)",
                                   (scope.workspace, scope.account, scope.native)).fetchone(), "SCOPE_HELD")
            db.execute("INSERT INTO claims VALUES(?,?,?,?,?,?,'RESERVED',0,NULL)",
                       (owner, run, identity, scope.workspace, scope.account, scope.native))
        return owner

    def begin(self, grant: Grant, owner: str, action: str) -> str:
        operation = secrets.token_hex(32)
        with self._transaction(grant, owner, action, operation) as (db, view, identity):
            row = db.execute("SELECT status,requests,pending FROM claims WHERE owner=? AND grant_ref=?",
                             (reference(owner), identity)).fetchone()
            require(row and row[2] is None and view.completed is None, "ACTION_UNRESOLVED")
            previous, requests, _ = row
            allowed = {"RESERVED": ("METADATA",), "METADATA": ("LAUNCH",), "LAUNCH": ("PRIMARY",),
                       "PRIMARY": ("HTTP",), "HTTP": ("PRIMARY", "VERIFIED")}
            require(action in allowed.get(previous, ()), "ACTION_OUT_OF_ORDER")
            requests += int(action == "PRIMARY")
            require(requests <= grant.scope.max_requests, "REQUEST_LIMIT")
            db.execute("INSERT INTO actions VALUES(?,?,?,?,NULL)", (operation, owner, action, view.now))
            db.execute("UPDATE claims SET requests=?,pending=? WHERE owner=?", (requests, operation, owner))
        return operation

    def confirm(self, grant: Grant, owner: str, operation: str) -> None:
        with self._transaction(grant, owner, "CONFIRM", reference(operation)) as (db, view, identity):
            require(view.completed == operation, "ACTION_UNRESOLVED")
            row = db.execute("SELECT action FROM actions WHERE operation=? AND owner=? AND finished IS NULL",
                             (operation, reference(owner))).fetchone()
            require(row and db.execute("UPDATE claims SET status=?,pending=NULL "
                                       "WHERE owner=? AND grant_ref=? AND pending=?",
                                       (row[0], owner, identity, operation)).rowcount == 1, "ACTION_UNRESOLVED")
            db.execute("UPDATE actions SET finished=? WHERE operation=?", (view.now, operation))
