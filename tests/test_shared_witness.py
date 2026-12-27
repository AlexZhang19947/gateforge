"""Two spawned controllers, one parent-owned synthetic witness. Local pipes only."""
from contextlib import contextmanager, ExitStack
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch

from gateforge.core.resolution import Refused, TERMINAL
from gateforge.core.model_invocation import digest
from gateforge.ops.probe_lab import rehearse
from gateforge.ops.resolution_lab import OfflineLedger
from probe_process import CTX, _open, _transfer
from resolution_fixtures import Authorities, Witness, historical, paired, proposal


class _Client:
    def __init__(self, channel, floor, live):
        self.live = live
        self.channel = channel
        self.floor = floor

    def observe_time(self, root, stamp):
        with self.floor.get_lock():
            self.floor.value = max(stamp, self.floor.value)
            return self.floor.value

    def call(self, method, *args):
        self.channel.send((method, args))
        assert self.channel.poll(15), method
        ok, value = self.channel.recv()
        if not ok:
            raise Refused(value)
        return value

    @contextmanager
    def session(self, *args):
        self.call("session", *args)
        try:
            yield
        finally:
            self.call("end_session")

    @contextmanager
    def protect(self, *args):
        # The parent holds the witness lock throughout this transaction.
        generation = self.call("protect", *args)
        try:
            yield lambda: self.live[0] == generation and self.live[2] == 1
        finally:
            self.call("end_protect")

    def pin(self, *args):
        generation = self.call("pin", *args)
        return lambda: self.live[0] == generation and self.live[1] == 1

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args: self.call(name,*args)


def _serve(witness, channel, boundary, ready, released, hits, live):
    pin = None
    live[0] = witness.generation
    # One thread per pipe so lock ownership stays on the same thread.
    with channel, ExitStack() as sessions, ExitStack() as protection:
        while True:
            try:
                method, args = channel.recv()
            except EOFError:
                return
            try:
                at_cut = (method == boundary or
                          (boundary == "HTTP" and method == "simulate" and args[3] == "HTTP"))
                if at_cut:
                    hits.append(boundary)
                    ready.wait(10)
                    if boundary == "HTTP":
                        assert released.wait(10)
                if method == "session":
                    value = sessions.enter_context(witness.session(*args))
                elif method == "end_session":
                    value = sessions.close()
                elif method == "protect":
                    valid = protection.enter_context(witness.protect(*args))
                    # Refresh under exclusion, after reserve and before the local
                    # transaction. A revocation flag invalidates the lease locally.
                    live[0] = witness.generation
                    live[1] = int(pin is None or pin())
                    live[2] = int(valid())
                    value = live[0]
                elif method == "end_protect":
                    live[2] = 0
                    value = protection.close()
                elif method == "pin":
                    pin = witness.pin(*args)
                    live[1] = int(pin())
                    value = live[0]
                else:
                    value = getattr(witness,method)(*args)
                if method == "reserve" and boundary == "archive":
                    witness.archive.clear()
                    hits.append(boundary)
                if method == boundary:
                    assert released.wait(10)
                channel.send((True,value))
            except Refused as exc:
                if method == boundary:
                    released.set()
                channel.send((False,str(exc)))


def _controller(lab, channel, floor, boundary, request, now, live):
    _open(lab)
    time.time = lambda:now
    lab._witness = _Client(channel,floor,live)
    with channel:
        try:
            if boundary in ("reserve","archive"):
                lab.seal(request)
            else:
                rehearse(lab,request)
        except Refused as exc:
            expected = {"archive":("STALE_TARGET",),"expiry":("APPROVAL_EXPIRED",),
                        "rollback":("CLOCK_ROLLBACK",),"reserve":("WITNESS_UNAVAILABLE","GENERATION_MISMATCH"),
                        "session":("SCOPE_BUSY",),"HTTP":("CONTROL_LOST",)}
            assert str(exc) in expected[boundary], str(exc)
            raise SystemExit(3)


class SharedWitnessTests(unittest.TestCase):
    def setUp(self):
        self.keys,self.witness = Authorities(),Witness()
        self.lab = OfflineLedger(self.keys,self.witness)
        self.addCleanup(self.lab.close)
        self.old = historical(self.lab,matches=1)
        self.lab.migrate()
        target = self.lab.review(self.old.attempt_id)
        self.req = proposal(target,self.keys,TERMINAL)

        self.now = int(time.time())+5
        root = self.lab._root_id
        self.floor = CTX.Value("q",self.witness.floors[root])

        def observe(key, stamp):
            self.assertEqual(key,root)
            with self.floor.get_lock():
                self.floor.value = max(stamp,self.floor.value)
                return self.floor.value
        self.witness.observe_time = observe

    def race(self,boundary,requests):
        with patch("time.time",side_effect=lambda:self.now):
            self._race(boundary,requests)

    def _race(self,boundary,requests):
        ready, released = Barrier(2), Event()
        hits, workers, services = [], [], []
        with ThreadPoolExecutor(max_workers=2) as pool:
            for request in requests:
                live = CTX.RawArray("q",3)
                reader,writer = CTX.Pipe()
                child = _transfer(self.lab)
                child._witness = Witness.__new__(Witness)
                worker = CTX.Process(target=_controller,args=(child,writer,self.floor,boundary,request,self.now,live))
                services.append(pool.submit(_serve,self.witness,reader,boundary,ready,released,hits,live))
                worker.start()
                writer.close()
                workers.append(worker)
            if boundary == "HTTP":
                ready.wait(10)
                try:
                    self.lab.stop(self.old.attempt_id,"REVOKED",digest("stop"))
                finally:
                    released.set()
            for worker in workers:
                worker.join(20)
            for service in services:
                service.result(timeout=5)
        self.assertEqual(hits,[] if boundary in ("expiry","rollback") else [boundary]*len(requests))
        self.assertEqual(sorted(w.exitcode for w in workers),[3] if len(requests)==1 else [0,3])
        self.assertEqual(self.witness.pending is not None,boundary=="archive")

    def grant(self):
        anchor = self.lab.seal(self.req)["operation_ref"]
        with patch("time.time",return_value=int(time.time())+2):
            return paired(self.lab,self.keys,anchor)

    def test_r10_two_processes_compete_for_one_historical_reservation(self):
        other = proposal(self.req.subject,self.keys,send="AT_MOST_ONE")
        self.race("reserve",[self.req,other])
        self.assertEqual(self.lab.receipt(self.old.attempt_id)["audit_state"],"CONFIRMED")
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0],2)
        self.assertEqual(self.witness.actions,[])

    def test_r50_two_processes_one_pair_one_transport(self):
        grant = self.grant()
        self.race("session",[grant,grant])
        self.assertEqual([p for _,p in self.witness.actions].count("HTTP"),1)
        self.assertEqual([p for _,p in self.witness.actions].count("METADATA"),1)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM probe_grants").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0],1)

    def test_r43_revocation_between_processes_before_transport(self):
        grant = self.grant()
        self.race("HTTP",[grant])
        self.assertEqual(self.witness.actions[-1][1],"PRIMARY")
        self.assertNotIn("HTTP",[p for _,p in self.witness.actions])
        self.assertEqual(self.lab.receipt(self.old.attempt_id)["audit_state"],"REVOKED")
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM probe_grants").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0],0)

    def test_r46_cross_process_archive_change_during_reservation(self):
        self.race("archive",[self.req])
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT state FROM wal_ops").fetchone()[0],"MANUAL_REQUIRED")
        self.assertEqual(self.witness.pending[2],self.req.operation())

    def test_r06_parent_and_next_worker_retain_expiry_after_rollback(self):
        grant = self.grant()
        self.now += 200
        self.race("expiry",[grant])
        self.assertEqual(self.floor.value,self.now)
        self.now -= 190
        self.race("rollback",[grant])
        with patch("time.time",return_value=self.now):
            with self.assertRaisesRegex(Refused,"CLOCK_ROLLBACK"):
                rehearse(self.lab,grant)
            self.lab.stop(self.old.attempt_id,"REVOKED",digest("stop"))
        self.assertEqual(self.witness.actions,[])
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT max(recorded_at) FROM resolution_events").fetchone()[0],
                             self.now+190)
            self.assertEqual(db.execute("SELECT count(*) FROM probe_grants").fetchone()[0],0)
