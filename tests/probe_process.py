"""Standalone, single-threaded test process. Fork only disposable fixtures."""
from contextlib import closing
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
from resolution_fixtures import Authorities, Witness, paired, proposal
from test_invocation_inspection import seed_ledger


def fixture():
    keys = Authorities()
    lab = OfflineLedger(keys, Witness())
    attempt = seed_ledger(lab.fixture.db_path.parent)
    return lab, keys, attempt


def race(migrate):
    """Contend at BEGIN IMMEDIATE even if both workers got a reservation.

    The forked test doubles intentionally have independent memory. The test
    therefore exercises the SQLite fence independently of witness exclusion.
    """
    lab, keys, attempt = fixture()
    if not migrate:
        lab.migrate()
        anchor = lab.seal(proposal(lab.review(attempt.attempt_id), keys))["operation_ref"]
        now = int(time.time())+5
        time.time = lambda: now
        grant = paired(lab, keys, anchor)
    ready, announce = os.pipe()
    wait, release = os.pipe()
    workers = []
    for _ in range(2):
        pid = os.fork()
        if pid:
            workers.append(pid)
            continue
        os.close(ready)
        os.close(release)
        original = lab._witness.reserve

        def synchronize(*args):
            ticket = original(*args)
            os.write(announce,b"r")
            assert os.read(wait,1) == b"g"
            return ticket

        lab._witness.reserve = synchronize
        try:
            if migrate:
                lab.migrate()
            else:
                control = _Controller(lab, grant)
                with lab._witness.session(grant.plan, control.controller):
                    for action in ("METADATA", "CATALOG", "QUOTA"):
                        control.handoff(action)
                    control.transition("REGISTERED")
        except (Refused, UnstableSnapshot):
            os._exit(3)
        except Exception:
            import traceback
            traceback.print_exc()
            os._exit(4)
        os._exit(0)
    os.close(announce)
    os.close(wait)
    assert os.read(ready,1)+os.read(ready,1) == b"rr"
    os.write(release,b"gg")
    os.close(ready)
    os.close(release)
    statuses = [os.waitstatus_to_exitcode(os.waitpid(pid,0)[1]) for pid in workers]
    assert 3 in statuses and set(statuses) <= {0,3}, statuses
    with lab._transaction(write=True) as db:
        events = _chain(db, lab._root_id)
        assert sum(e["kind"] == "MIGRATED" for e in events) == 1
        assert db.execute("SELECT count(*) FROM probe_grants").fetchone()[0] == int(not migrate)
        assert db.execute("SELECT count(*) FROM probe_steps").fetchone()[0] == int(not migrate)
        assert db.execute("SELECT count(*) FROM model_invocations").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
    lab.close()
    print("migration" if migrate else "registration", "writers", sorted(statuses), "single durable row", flush=True)


def crash():
    lab, keys, attempt = fixture()
    lab.migrate()
    req = proposal(lab.review(attempt.attempt_id), keys)
    # Keep the external reservation in the parent. Exit the worker immediately
    # after local COMMIT with a read connection still pinning the old WAL.
    original = lab._witness.reserve
    pending, send = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(pending)

        def reserve(*args):
            ticket = original(*args)
            os.write(send, ticket.encode())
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
        try:
            lab.seal(req)
        finally:
            os._exit(4)
    os.close(send)
    code = os.waitstatus_to_exitcode(os.waitpid(pid,0)[1])
    ticket = os.read(pending,64).decode()
    os.close(pending)
    assert code == 11 and len(ticket) == 64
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
