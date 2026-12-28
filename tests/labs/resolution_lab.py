"""Offline v2 transaction rehearsal. No CLI entry, supplied database path or release.

The only writable target is a fresh private disposable ledger. Test doubles for
the independent verifier and witness live outside the installed package.
"""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from threading import Lock
import time
from typing import Callable, ContextManager, Protocol

from gateforge.core.model_invocation import digest
from labs.probe_plan import require_unused
from gateforge.core.probe_origin import CustodyView, Origin
from gateforge.core.resolution import (
    Approval, DECISIONS, RISK, Verifier, classify, evidence,
    reference, require, validate_approval,
)
from gateforge.core.resolution_audit import _chain, _event, _seal_ref
from labs.resolution_schema import VERSION, _install
from gateforge.core.snapshot import UnstableSnapshot, _exclude_local_handles, pinned_connection
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.resolution import Target, target


class Witness(Protocol):
    """External monotonic state. Reserve freezes the root until commit or review.

    A reservation must exclude concurrent owners and bind the current isolation
    generation. For migration (generation zero) it must first attest that old
    controllers, including other processes, are excluded through confirmation.
    Commit is idempotent only for the exact same operation and head.
    """
    def origin(self, root: str, attempt: str) -> Origin: ...
    def pin(self, root: str, attempt: str, origin_ref: str, operation: str, custody: str) -> Callable[[], bool]:
        """Return a local validity check under the same exclusion as protect()."""
        ...
    def view(self, root: str, attempt: str) -> CustodyView: ...
    def pin_scope(self, plan, controller: str, pending: tuple) -> bool:
        """Bind all unresolved historical peers through the last handoff."""
        ...
    def observe_time(self, root: str, stamp: int) -> int:
        """Atomic local witness clock read. Must never block on a service or acquire a DB handle."""
        ...
    def session(self, plan, controller: str, deadline: int) -> ContextManager[None]: ...
    def close_transport(self, plan, controller: str) -> str:
        """Permanently end the controller before certifying the independent handoff count."""
        ...
    def responses(self, plan, controller: str, transport: str) -> tuple: ...
    def reserve_step(self, plan, controller: str, head: str, operation: str, stage: str, deadline: int, peers: frozenset) -> str: ...
    def simulate(self, plan, controller: str, head: str, purpose: str, deadline: int, peers: frozenset) -> str: ...
    def recoverable(self, root: str, operation: str) -> str: ...
    def reserve(self, root: str, previous: str, operation: str, generation: int) -> str: ...
    def protect(self, root: str, ticket: str, operation: str, generation: int) -> ContextManager[Callable[[], bool]]:
        """Hold exclusion through commit. Yield a strictly local, nonblocking validity check."""
        ...
    def confirmed(self, root: str, ticket: str, operation: str, head: str) -> bool: ...
    def commit(self, root: str, ticket: str, operation: str, head: str) -> str: ...
    def current(self, root: str, head: str) -> bool: ...
    def settle_frozen(self, root: str, stopping: str, stop_ref: str,
                      ticket: str, operation: str, head: str) -> str: ...
    def record_stop(self, root: str, operation: str, stop_ref: str, previous: str, head: str) -> str: ...
    def freeze(self, root: str, operation: str, stop_ref: str) -> str: ...


@dataclass(frozen=True)
class Submission:
    subject: Target
    decision: str
    manifest: bytes
    attestation: Approval
    approval: Approval
    risk: Approval | None = None

    def review_ref(self):
        return digest(["review.v2", self.subject.target_ref, self.decision, digest(self.facts()),
                       self.subject.view_ref])

    def facts(self):
        return evidence(self.manifest, target=self.subject.target_ref,
                        start_ms=self.subject.start_ms, end_ms=self.subject.end_ms)

    def authorizations(self):
        refs = [("ATTEST_EVIDENCE", self.attestation, digest(self.facts())),
                ("SEAL_HISTORY", self.approval, self.review_ref())]
        if self.decision == RISK:
            refs.append(("ACCEPT_UNATTRIBUTED_RISK", self.risk, self.review_ref()))
        else:
            require(self.risk is None, "UNEXPECTED_RISK_APPROVAL")
        return refs

    def operation(self):
        approvals = []
        for purpose, item, _ in self.authorizations():
            require(type(item) is Approval and type(item.signature) is bytes, "APPROVAL_REQUIRED")
            approvals.append([purpose, item.claims(), hashlib.sha256(item.signature).hexdigest()])
        return digest(["seal.v1", asdict(self.subject), self.review_ref(), approvals])


def _ack(pending):
    operation = pending["operation_ref"]
    return _event(pending["event_ref"], pending["seq"]+1, operation, "CONFIRMED",
                  digest(["ack", operation, pending["proof_ref"]]), pending["recorded_at"])


def _append(db, row):
    db.execute("INSERT INTO resolution_events(seq,previous_ref,operation_ref,kind,proof_ref,recorded_at,"
               "event_ref) VALUES (?,?,?,?,?,?,?)", row)


class OfflineLedger:
    """Rehearse a state change against a generated synthetic v1 fixture."""

    def __init__(self, verifier: Verifier, witness: Witness):
        self._tmp = tempfile.TemporaryDirectory(prefix="gf-resolution-lab-")
        self._root = Path(self._tmp.name).resolve()
        self._path = self._root / "state.db"
        self._origin = self._path
        self._root_id = secrets.token_hex(32)
        from gateforge.core import resolution, resolution_audit, probe_origin
        from gateforge.ops import resolution as review
        from labs import resolution_schema, probe_plan, probe_lab
        self._build = digest([hashlib.sha256(Path(name).read_bytes()).hexdigest()
                              for name in (__file__, resolution.__file__, resolution_schema.__file__, review.__file__,
                                           resolution_audit.__file__, probe_plan.__file__, probe_origin.__file__,
                                           probe_lab.__file__)])
        self._verifier, self._witness = verifier, witness
        self.fixture = ControlPlaneStore(self._path)
        self._file = self._path.stat()
        self._parent = self._root.stat()
        self.backup = None
        self._migration = Lock()
        self._access = Lock()
        self._step = Lock()

    def close(self):
        self._tmp.cleanup()

    def _owned(self):
        require(self._path == self._origin and not self._path.is_symlink() and self._root.resolve(strict=True) == self._root
                and self._root.samefile(self._path.parent)
                and os.path.samestat(self._parent, self._root.stat())
                and os.path.samestat(self._file, self._path.stat()) and self._path.stat().st_nlink == 1,
                "LAB_IDENTITY_CHANGED")
        for suffix in ("-wal", "-shm", "-journal"):
            other = Path(str(self._path) + suffix)
            require(not other.is_symlink() and (not other.exists() or other.stat().st_nlink == 1),
                    "LAB_IDENTITY_CHANGED")

    @contextmanager
    def _transaction(self, *, write=False, version=VERSION, valid=None):
        # Serialize our own handles. A static receipt may never use SQLite
        # recovery or update the shared-memory index, even on replay.
        with self._access, ExitStack() as stack:
            self._owned()
            if not write and version == VERSION:
                db, _, _ = stack.enter_context(pinned_connection(self._path))
            else:
                uri = self._path.as_uri() + ("?mode=rw" if write else "?mode=ro")
                db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=3, isolation_level=None)))
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA recursive_triggers=ON")

            def guard(action, table, column, schema, source):
                if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
                    return sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_UPDATE and table == "runs" and source not in ("seal_target", "finish_probe"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(guard)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                require(db.execute("PRAGMA user_version").fetchone()[0] == version, "VERSION_MISMATCH")
                if version == VERSION:
                    row = db.execute("SELECT root_ref,build_ref FROM resolution_root").fetchone()
                    require(row and tuple(row) == (self._root_id, self._build), "LAB_IDENTITY_CHANGED")
                if valid is not None:
                    require(valid() is True, "CUSTODY_LOST")
                yield db
                self._owned()
                if valid is not None:
                    require(valid() is True, "CUSTODY_LOST")
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    @contextmanager
    def _protected_transaction(self, ticket, op, generation, *, version=VERSION):
        with self._witness.protect(self._root_id, ticket, op, generation) as valid:
            require(callable(valid), "CUSTODY_LOST")
            with self._transaction(write=True, version=version, valid=valid) as db:
                yield db

    def _backup(self):
        # A second reader sees committed WAL frames while the writer is frozen.
        fd, name = tempfile.mkstemp(dir=self._root, prefix="v1-backup-")
        os.close(fd)
        path = Path(name)
        with closing(sqlite3.connect(self._path.as_uri()+"?mode=ro", uri=True)) as source, \
             closing(sqlite3.connect(path)) as dest:
            dest.execute("PRAGMA locking_mode=EXCLUSIVE")
            source.backup(dest)
            require(dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete", "INVALID_BACKUP")
            require(dest.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                    and not dest.execute("PRAGMA foreign_key_check").fetchone()
                    and dest.execute("PRAGMA user_version").fetchone()[0] == 1, "INVALID_BACKUP")
        self.backup = path
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _exclude_handles(self):
        # A write transaction alone would allow stale idle v1 readers.
        # This local check supplements the external controller exclusion.
        self._owned()
        try:
            _exclude_local_handles({"": (self._file.st_dev, self._file.st_ino)})
        except (OSError, UnstableSnapshot):
            require(False, "OLD_WRITER_NOT_EXCLUDED")

    def migrate(self):
        """Explicit v1 -> v2 only. No recovery or silent retry on interrupted migration."""
        require(self._migration.acquire(blocking=False), "MIGRATION_BUSY")
        try:
            return self._migrate()
        finally:
            self._migration.release()

    def _migrate(self):
        self._exclude_handles()
        with self._transaction(version=1):
            pass
        op = digest(["migrate.v2", self._root_id, self._build])
        ticket = reference(self._witness.reserve(self._root_id, self._root_id, op, 0))
        self._exclude_handles()
        with self._protected_transaction(ticket, op, 0, version=1) as db:
            backup = self._backup()
            _install(db, self, backup)
            now = self._observe_time()
            first = _event(self._root_id, 1, op, "MIGRATED", backup, now)
            _append(db, first)
            _append(db, _event(first[-1], 2, op, "PENDING_CONFIRM", ticket, now))
        return self.confirm(op)

    def _review(self, key):
        with self._transaction() as db:
            events = _chain(db, self._root_id)
            subject, slot = target(db, key, self._root_id, self._build)
            require(not db.execute("SELECT 1 FROM probe_grants WHERE run_id=?", (subject.run,)).fetchone(),
                    "HISTORICAL_PROBE_ONLY")
        now = self._check_head(events)
        history = self._witness.origin(self._root_id, subject.attempt)
        require(type(history) is Origin, "ORIGIN_UNVERIFIED")
        return history.verify(subject, slot, self._root_id, now), history

    def review(self, key):
        return self._review(key)[0]

    def custody_view(self, attempt):
        """The only post-seal native observation in the lab. Takes no paths."""
        with self._transaction() as db:
            events = _chain(db, self._root_id)
            row = db.execute("SELECT * FROM invocation_resolutions WHERE attempt_id=?", (attempt,)).fetchone()
            require(row and row["custody"] == "SEALED_NATIVE" and next(
                e["kind"] for e in reversed(events) if e["operation_ref"] == row["operation_ref"]
            ) == "CONFIRMED", "CUSTODY_LOST")
        now = self._check_head(events)
        view = self._witness.view(self._root_id, attempt)
        require(type(view) is CustodyView, "CUSTODY_LOST")
        view.check(self._root_id, attempt, now)
        require(view.native == row["native_ref"] and view.generation == row["generation"]
                and row["subject_ref"] == digest(["review.v2", row["target_ref"], row["decision"],
                                                 row["evidence_ref"], view.ref]), "CUSTODY_LOST")
        view.check(self._root_id, attempt, self._check_head(events))
        return view

    def _observe_time(self, *, stopping=False):
        now = int(time.time())
        floor = self._witness.observe_time(self._root_id, now)
        require(type(floor) is int and floor >= now and (stopping or floor == now), "CLOCK_ROLLBACK")
        return floor

    def _check_head(self, events):
        head = events[-1]
        require(head["kind"] in ("CONFIRMED", "REVOKED", "CONFLICT")
                and self._witness.current(self._root_id, head["event_ref"]) is True, "WITNESS_UNAVAILABLE")
        now = self._observe_time()
        require(head["recorded_at"] <= now, "CLOCK_ROLLBACK")
        return now

    def recover_audit(self, operation):
        """Explicit lab-only crash recovery. Permit SQLite to replay a real WAL.

        Never checkpoint an input snapshot. Only the owning lab may open this
        generated ledger for recovery, with an exact independently held ticket.
        """
        reference(operation)
        self._exclude_handles()
        ticket = reference(self._witness.recoverable(self._root_id, operation))
        with self._transaction(write=True) as db:
            last = _chain(db, self._root_id)[-1]
            require(last["kind"] == "PENDING_CONFIRM" and last["operation_ref"] == operation
                    and last["proof_ref"] == ticket, "AUDIT_CONFLICT")
            require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                    and not db.execute("PRAGMA foreign_key_check").fetchone(), "AUDIT_CONFLICT")
        return self.confirm(operation)

    def confirm(self, operation):
        """Recover confirmation from an exact durable pending event only. Never dispatch."""
        reference(operation)
        with self._transaction() as db:
            history = _chain(db, self._root_id)
            pending = history[-1]
            require(not any(e["operation_ref"] == operation and e["kind"] in ("REVOKED", "CONFLICT")
                            for e in history), "ALREADY_BLOCKED")
            if pending["operation_ref"] != operation or pending["kind"] != "PENDING_CONFIRM":
                prior = [e for e in history if e["operation_ref"] == operation and e["kind"] == "CONFIRMED"]
                require(len(prior) == 1, "NO_PENDING_CONFIRMATION")
                ticket = history[prior[0]["seq"]-2]["proof_ref"]
                confirmed = prior[0]["event_ref"]
            else:
                confirmed = None
                # Same deterministic commit reference after response loss.
                ticket = pending["proof_ref"]
                event = _ack(pending)
        if confirmed:
            require(self._witness.confirmed(self._root_id, ticket, operation, confirmed) is True
                    and self._witness.current(self._root_id, pending["event_ref"]) is True,
                    "WITNESS_UNAVAILABLE")
            return confirmed
        require(self._witness.commit(self._root_id, ticket, operation, event[-1]) == event[-1],
                "WITNESS_UNAVAILABLE")
        with self._transaction(write=True) as db:
            current = _chain(db, self._root_id)[-1]
            if current["event_ref"] != event[-1]:
                require(current["event_ref"] == pending["event_ref"], "AUDIT_CONFLICT")
                _append(db, event)
                _chain(db, self._root_id)
        return event[-1]

    def _validate(self, request, now):
        facts = request.facts()
        require(request.decision in DECISIONS and request.decision == classify(facts), "EVIDENCE_INSUFFICIENT")
        require(facts["observed_at"] <= now < facts["expires_at"], "STALE_EVIDENCE")
        s = request.subject
        require((facts["origin"], facts["session"], facts["native"], facts["isolation"],
                 facts["provider"], facts["generation"]) ==
                (s.origin, s.session, s.native, s.view_ref, s.provider, s.generation), "ORIGIN_MISMATCH")
        require((facts["send"] != "ONE_CONFIRMED" or s.matches == 1)
                and (facts["send"] != "NONE_CONFIRMED" or s.matches == 0), "REQUEST_MISMATCH")
        grants = request.authorizations()
        seen = set()
        for purpose, item, subject in grants:
            validate_approval(item, purpose, subject, self._verifier, now)
            require(item.serial not in seen and item.issued_at >= facts["observed_at"], "APPROVAL_MISMATCH")
            seen.add(item.serial)
        require(request.attestation.issuer != request.approval.issuer and
                (not request.risk or request.risk.issuer != request.attestation.issuer),
                "INDEPENDENT_ISSUER_REQUIRED")
        return facts, min([facts["expires_at"]] + [item.expires_at for _, item, _ in grants])

    def seal(self, request: Submission):
        """Append a historical disposition. There is no grant or capacity state change."""
        require(type(request) is Submission and type(request.subject) is Target)
        op = request.operation()
        subject = request.subject
        old = self.receipt(subject.attempt)
        if old:
            require(old["operation_ref"] == op, "DECISION_CONFLICT")
            return old
        actual, history = self._review(subject.attempt)
        require(actual == subject, "STALE_TARGET")
        now, tick = self._observe_time(), time.monotonic()
        facts, deadline = self._validate(request, now)
        with self._transaction() as db:
            previous = _chain(db, self._root_id)[-1]
            serials = tuple(item.serial for _, item, _ in request.authorizations())
            require_unused(db, serials, "APPROVAL_ALREADY_USED")
        require(previous["kind"] in ("CONFIRMED", "REVOKED", "CONFLICT") and previous["recorded_at"] <= now, "AUDIT_CONFLICT")
        intact = self._witness.pin(self._root_id, subject.attempt, history.ref, op, facts["custody"])
        require(callable(intact) and intact() is True, "ORIGIN_UNVERIFIED")
        ticket = reference(self._witness.reserve(self._root_id, previous["event_ref"], op, facts["generation"]))
        with self._protected_transaction(ticket, op, facts["generation"]) as db:
            head = _chain(db, self._root_id)[-1]
            require(head["event_ref"] == previous["event_ref"], "AUDIT_CONFLICT")
            require_unused(db, serials, "APPROVAL_ALREADY_USED")
            actual, slot = target(db, subject.attempt, self._root_id, self._build)
            require(intact() is True and history.verify(actual, slot, self._root_id, now) == subject,
                    "STALE_TARGET")
            stamp = self._observe_time()
            elapsed = time.monotonic() - tick
            require(now <= stamp < deadline and 0 <= elapsed < deadline-now, "APPROVAL_EXPIRED")
            history.view.check(self._root_id, subject.attempt, stamp)
            self._seal_tx(db, request, facts, op, ticket, head, stamp)
            require(intact() is True, "CUSTODY_LOST")
            deadline = min(deadline, history.view.expires)
            require(stamp <= self._observe_time() < deadline and elapsed <= time.monotonic()-tick < deadline-now,
                    "APPROVAL_EXPIRED")
        self.confirm(op)
        return self.receipt(subject.attempt)

    def _seal_tx(self, db, request, facts, op, ticket, head, stamp):
        s = request.subject
        db.execute("INSERT INTO invocation_resolutions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (s.attempt, s.request, s.run, op, s.target_ref, s.epoch, s.epoch+1, request.decision,
                    facts["custody"], facts["native"], digest(facts), request.review_ref(), facts["generation"], stamp))
        for purpose, item, _ in request.authorizations():
            db.execute("INSERT INTO resolution_consumptions VALUES (?,?,?,?,?)",
                       (item.serial, purpose, op, digest(item.claims()), item.issuer))
        event = _event(head["event_ref"], head["seq"]+1, op, "SEALED", _seal_ref(db, op), stamp)
        _append(db, event)
        _append(db, _event(event[-1], event[0]+1, op, "PENDING_CONFIRM", ticket, stamp))

    def receipt(self, attempt):
        with self._transaction() as db:
            history = _chain(db, self._root_id)
            row = db.execute("SELECT * FROM invocation_resolutions WHERE attempt_id=?", (attempt,)).fetchone()
            if not row:
                return None
            events = [e for e in history if e["operation_ref"] == row["operation_ref"]]
            require(events and events[0]["kind"] == "SEALED",
                    "AUDIT_CONFLICT")
            last = events[-1]
            run = db.execute("SELECT status,owner_epoch FROM runs WHERE run_id=?", (row["run_id"],)).fetchone()
            require(run and tuple(run) == ("SEALED",row["sealed_epoch"]), "AUDIT_CONFLICT")
            result = {"operation_ref": row["operation_ref"], "decision": row["decision"],
                      "audit_state": last["kind"], "audit_ref": last["event_ref"], "run_state": "SEALED",
                      "execution_state": "UNKNOWN", "capacity_released": False, "may_redispatch": False,
                      "incremental_cash_usd": None}
        try:
            result["witness_current"] = (last["kind"] == "CONFIRMED" and
                                         self._witness.current(self._root_id, history[-1]["event_ref"]) is True)
        except Exception:
            result["witness_current"] = False
        return result

    def stop(self, attempt, kind, evidence_ref):
        """A synthetic control-side freeze precedes the permanent local stop."""
        require(kind in ("REVOKED", "CONFLICT"), "INVALID_STOP")
        reference(evidence_ref)
        receipt = self.receipt(attempt)
        require(receipt is not None, "NO_DECISION")
        op = receipt["operation_ref"]
        with self._transaction() as db:
            history = _chain(db, self._root_id)
            prior = [e for e in history if e["operation_ref"] == op and e["kind"] == kind]
            head = history[-1]
            if prior:
                require(prior[0]["proof_ref"] == evidence_ref, "AUDIT_CONFLICT")
            else:
                require(receipt["audit_state"] in ("PENDING_CONFIRM", "CONFIRMED"), "ALREADY_BLOCKED")
                require(receipt["audit_ref"] == next(e["event_ref"] for e in reversed(history)
                                                     if e["operation_ref"] == op), "AUDIT_CONFLICT")
        # Revoke at the witness first, even if confirmation is still pending.
        # A failed local write leaves a permanent external freeze.
        stop_ref = digest(["stop.v1", self._root_id, op, kind, evidence_ref])
        if prior:
            row = prior[0]
            require(self._witness.record_stop(self._root_id, op, stop_ref, row["previous_ref"],
                                              row["event_ref"]) == row["event_ref"], "WITNESS_UNAVAILABLE")
            return row["event_ref"]
        require(self._witness.freeze(self._root_id, op, stop_ref) == stop_ref, "WITNESS_UNAVAILABLE")
        # Never bury an unrelated pending record under the stop. Freeze first,
        # then finish only its exact audit acknowledgement before appending.
        ack = None
        if head["kind"] == "PENDING_CONFIRM" and head["operation_ref"] != op:
            ack = _ack(head)
            require(self._witness.settle_frozen(self._root_id, op, stop_ref, head["proof_ref"],
                                                head["operation_ref"], ack[-1]) == ack[-1], "AUDIT_CONFLICT")
        previous = ack[-1] if ack else head["event_ref"]
        # A stop can only remove authority. It never moves the ledger clock backwards.
        stamp = max(head["recorded_at"], self._observe_time(stopping=True))
        event = _event(previous, head["seq"] + (2 if ack else 1), op, kind, evidence_ref, stamp)
        with self._transaction(write=True) as db:
            current = _chain(db, self._root_id)[-1]
            if current["event_ref"] != event[-1]:
                require(current["event_ref"] == head["event_ref"], "AUDIT_CONFLICT")
                if ack:
                    _append(db, ack)
                _append(db, event)
                _chain(db, self._root_id)
        require(self._witness.record_stop(self._root_id, op, stop_ref, previous,
                                          event[-1]) == event[-1], "WITNESS_UNAVAILABLE")
        return event[-1]
