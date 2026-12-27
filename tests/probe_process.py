"""Standalone, single-threaded test process. Spawn workers for disposable fixtures only."""
from copy import copy
import multiprocessing
from threading import Lock, RLock
import os
from pathlib import Path
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parent / "src")]

from gateforge.core.resolution import Refused
from gateforge.core.resolution_audit import _chain
from gateforge.core.snapshot import UnstableSnapshot
from gateforge.ops.probe_lab import _Controller, rehearse
from gateforge.ops.resolution_lab import OfflineLedger
from resolution_fixtures import Authorities, Witness, historical, paired, proposal


def fixture():
    keys = Authorities()
    lab = OfflineLedger(keys, Witness())
    attempt = historical(lab)
    return lab, keys, attempt


CTX = multiprocessing.get_context("spawn")


def _transfer(lab):
    # Only the owner keeps the TemporaryDirectory. No handle, connection or
    # inherited interpreter lock crosses the process boundary.
    child = copy(lab)
    child._witness = copy(lab._witness)
    del child._tmp, child._migration, child._access, child._step, child._witness.lock, child._witness.clock_lock
    return child


def _open(lab):
    lab._migration, lab._access, lab._step = Lock(), Lock(), Lock()
    lab._witness.lock = RLock()
    lab._witness.clock_lock = RLock()
    lab._owned()


def _worker(lab, grant, now, gate, loser):
    _open(lab)
    time.time = lambda: now
    original = lab._witness.reserve
    confirm = lab.confirm

    def synchronize(*args):
        ticket = original(*args)
        gate.wait(timeout=8)
        return ticket

    def settle(op):
        # Wait until the losing worker has closed its last SQLite handle.
        assert loser.wait(8)
        lab.confirm = confirm
        try:
            return confirm(op)
        except UnstableSnapshot:
            return lab.recover_audit(op)

    lab._witness.reserve = synchronize
    lab.confirm = settle
    try:
        if grant is None:
            lab.migrate()
        else:
            control = _Controller(lab, grant)
            with lab._witness.session(grant.plan, control.controller, control.deadline):
                for action in ("METADATA", "CATALOG", "QUOTA"):
                    control.handoff(action)
                control.transition("REGISTERED")
    except Refused as exc:
        assert str(exc) == ("VERSION_MISMATCH" if grant is None else "SERIAL_USED"), str(exc)
        loser.set()
        raise SystemExit(3)


def race(migrate):
    """Contend at BEGIN IMMEDIATE even if both workers got a reservation.

    The synthetic witnesses have independent memory. The test therefore
    exercises SQLite exclusion independently of witness exclusion.
    """
    lab, keys, attempt = fixture()
    grant = None
    if not migrate:
        lab.migrate()
        anchor = lab.seal(proposal(lab.review(attempt.attempt_id), keys))["operation_ref"]
    now = int(time.time())+5
    time.time = lambda: now
    if not migrate:
        grant = paired(lab, keys, anchor)
    args = (_transfer(lab), grant, now, CTX.Barrier(2), CTX.Event())
    workers = [CTX.Process(target=_worker, args=args) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(12)
    statuses = [worker.exitcode for worker in workers]
    assert sorted(statuses) == [0, 3], statuses
    with lab._transaction(write=True) as db:
        events = _chain(db, lab._root_id)
        assert sum(e["kind"] == "MIGRATED" for e in events) == 1
        assert db.execute("SELECT count(*) FROM probe_grants").fetchone()[0] == int(not migrate)
        assert db.execute("SELECT count(*) FROM probe_steps").fetchone()[0] == int(not migrate)
        assert db.execute("SELECT count(*) FROM model_invocations").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
    lab.close()
    print("migration" if migrate else "registration", "writers", sorted(statuses), "single durable row", flush=True)


def _crash_worker(lab, req, send):
    _open(lab)
    original = lab._witness.reserve

    def reserve(*args):
        ticket = original(*args)
        send.send(ticket)
        return ticket

    def interrupt(*args):
        os._exit(11)

    lab._witness.reserve = reserve
    lab.confirm = interrupt
    write = lab._seal_tx
    readers = []

    def hold(*args):
        db = sqlite3.connect(lab.fixture.db_path)
        readers.append(db)
        db.execute("BEGIN")
        db.execute("SELECT status FROM runs").fetchall()
        write(*args)

    lab._seal_tx = hold
    lab.seal(req)


def crash():
    lab, keys, attempt = fixture()
    lab.migrate()
    req = proposal(lab.review(attempt.attempt_id), keys)
    # Preserve the external ticket in this process when the worker exits
    # just after local COMMIT with a reader still pinning the WAL.
    pending, send = CTX.Pipe(duplex=False)
    child = CTX.Process(target=_crash_worker, args=(_transfer(lab),req,send))
    child.start()
    send.close()
    child.join(10)
    assert child.exitcode == 11
    ticket = pending.recv()
    pending.close()
    assert len(ticket) == 64
    lab._witness.pending = (lab._root_id, ticket, req.operation())
    path = Path(str(lab.fixture.db_path)+"-wal")
    assert path.stat().st_size > 0
    before = path.read_bytes()
    try:
        lab.receipt(attempt.attempt_id)
        raise AssertionError("dirty WAL treated as static")
    except UnstableSnapshot:
        assert path.read_bytes() == before
    lab.recover_audit(req.operation())
    receipt = lab.seal(req)
    assert receipt["audit_state"] == "CONFIRMED" and not receipt["capacity_released"]
    with lab._transaction() as db:
        assert db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM resolution_events").fetchone()[0] == 6
        assert db.execute("SELECT state FROM model_invocations").fetchone()[0] == "UNKNOWN"
    lab.close()
    print("crash: nonempty WAL, audit recovered, one seal", flush=True)


if __name__ == "__main__":
    {"migration": lambda:race(True), "registration":lambda:race(False), "crash":crash}[sys.argv[1]]()
