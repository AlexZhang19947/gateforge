"""Synthetic, offline resolution tests. No account, provider, or real state."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from dataclasses import replace
import sqlite3
import time
import unittest
from unittest.mock import patch

from gateforge.cli import main
from gateforge.core.store import ControlPlaneStore
from gateforge.core.resolution import BLOCKED, NOT_SENT, RISK, TERMINAL, Refused
from resolution_fixtures import manifest, proposal
from test_invocation_inspection import native, seed_ledger


class PreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.attempt = seed_ledger(self.root)
        self.native = self.root / "native.db"
        native(self.native)

    def view(self, *options, code=0, key=None):
        def files():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir() if p.is_file()}
        before = files()
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output), patch("subprocess.Popen") as process, \
             patch("socket.socket") as network, patch.object(ControlPlaneStore, "_init_schema") as migration:
            rc = main(["--state-root", str(self.root), "invocation", "resolve",
                       key or self.attempt.attempt_id, *map(str, options)])
        self.assertEqual(rc, code, output.getvalue()[:120])
        self.assertEqual(before, files())
        for spy in (process, network, migration):
            spy.assert_not_called()
        for secret in ("PRIVATE_MARKER", "PRIVATE_BODY", self.attempt.attempt_id, self.attempt.run_id, str(self.root)):
            self.assertNotIn(secret, output.getvalue())
        report = json.loads(output.getvalue())
        for field in ("can_apply", "capacity_released", "may_redispatch"):
            self.assertIs(report[field], False)
        return report

    def test_preview_never_upgrades_an_unresolved_observation(self):
        result = self.view("--native-snapshot", self.native, "--decision", "CONFIRMED_NOT_SENT")
        self.assertEqual(result["resolution_state"], "STILL_UNRESOLVED")
        self.assertIn("NATIVE_CLAIM_PRESENT", result["gaps"])
        self.assertIn("SESSION_BINDING_UNVERIFIED", result["gaps"])
        self.assertIn("NO_RELEASE_AUTHORITY", result["gaps"])
        self.assertIsNone(result["incremental_cash_usd"])

    def test_apply_stops_before_accessing_any_path(self):
        with patch("sqlite3.connect", side_effect=AssertionError("opened a database")):
            result = self.view("--apply", "--evidence", self.root / "no-such-file", code=1)
        self.assertEqual(result["reason"], "PRODUCTION_RESOLUTION_DISABLED")


    def test_preview_manifest_cannot_self_authorize(self):
        key = self.view()["target_ref"]
        payload = manifest(key, 1, int(time.time())*1000 + 999)
        path = self.root / "manifest"
        path.touch(mode=0o600)
        path.write_bytes(payload)
        result = self.view("--evidence", path, "--decision", RISK)
        self.assertIn("DECISION_CONFLICT", result["gaps"])
        self.assertIn("UNAUTHENTICATED_MANIFEST", result["gaps"])
        self.assertIn("SEPARATE_RISK_ACCEPTANCE_REQUIRED", result["gaps"])
        self.assertEqual(result["resolution_state"], BLOCKED)
        with self.attempt.store.transaction() as db:
            db.execute("UPDATE wal_ops SET updated_at='changed'")
        self.assertEqual(self.view("--evidence", path, code=1)["reason"], "EVIDENCE_TARGET_MISMATCH")

    def test_reject_invalid_manifest_and_secret_inputs(self):
        path = self.root / "manifest"
        path.touch(mode=0o600)
        key = self.view()["target_ref"]
        now = int(time.time())*1000 + 999
        for data in (b'{"schema":"PRIVATE_BODY"}', b"["*1500, b"x"*17000, b"{}", b"not-json",
                     manifest(key,1,now,extra="private"), manifest(key,1,now,generation=True), manifest(key,1,now,generation=0),
                     manifest(key,1,now,execution="freeform"), manifest(key,1,now,window_start_ms=now+1),
                     b'{"schema":"PRIVATE_BODY",'+manifest(key,1,now)[1:]):
            path.write_bytes(data)
            self.view("--evidence", path, code=1)
        path.chmod(0o644)
        self.view("--evidence", path, code=1)
        alias = self.root / "alias"
        alias.symlink_to(path)
        self.view("--evidence", alias, code=1)
        self.view("--decision", "PRIVATE_BODY", code=1)
        self.view("--approval", path, code=1)

    def test_native_session_change_invalidates_manifest(self):
        from contextlib import closing
        opts = ("--native-snapshot", self.native)
        before = self.view(*opts)["target_ref"]
        path = self.root / "manifest"
        path.touch(mode=0o600)
        path.write_bytes(manifest(before, 1, int(time.time())*1000+999))
        with closing(sqlite3.connect(self.native, isolation_level=None)) as db:
            db.execute("UPDATE session_v2 SET id='different'")
            db.execute("UPDATE session_message SET session_id='different'")
        self.assertNotEqual(self.view(*opts)["target_ref"], before)
        self.assertEqual(self.view(*opts, "--evidence", path, code=1)["reason"], "EVIDENCE_TARGET_MISMATCH")

    def test_no_business_or_dispatched_target(self):
        with self.attempt.store.transaction() as db:
            db.execute("UPDATE runs SET repo_id='business'")
        self.assertEqual(self.view(code=1)["reason"], "INELIGIBLE_INVOCATION")
        self.view(key="PRIVATE_MARKER", code=1)


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        from gateforge.ops.resolution_lab import OfflineLedger
        from resolution_fixtures import Authorities, Witness
        self.keys, self.witness = Authorities(), Witness()
        self.lab = OfflineLedger(self.keys, self.witness)
        self.addCleanup(self.lab.close)
        self.attempt = seed_ledger(self.lab.fixture.db_path.parent)
        self.key = self.attempt.attempt_id
        self.original = self.attempt.read()

    def prepare(self, *args, **kwargs):
        self.lab.migrate()
        return proposal(self.lab.review(self.key), self.keys, *args, **kwargs)

    def test_r37_seal_unknown_once(self):
        request = self.prepare()
        receipt = self.lab.seal(request)
        self.assertEqual(receipt["audit_state"], "CONFIRMED")
        self.assertEqual(receipt["decision"], "CONFIRMED_NOT_SENT")
        self.assertFalse(receipt["capacity_released"])
        self.assertFalse(receipt["may_redispatch"])
        self.assertEqual(receipt, self.lab.seal(request))
        with self.lab._transaction() as db:
            self.assertEqual(tuple(db.execute("SELECT status,owner_epoch FROM runs").fetchone()), ("SEALED", 2))
            state,raw = db.execute("SELECT state,checkpoint FROM model_invocations").fetchone()
            self.assertEqual((state,json.loads(raw)),self.original)
            self.assertEqual(db.execute("SELECT state FROM wal_ops").fetchone()[0], "MANUAL_REQUIRED")
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0], 6)

    def test_terminal_unknown_amount_is_not_risk(self):
        request = self.prepare(TERMINAL)
        result = self.lab.seal(request)
        self.assertEqual(result["decision"], TERMINAL)
        self.assertIsNone(result["incremental_cash_usd"])
        with self.assertRaisesRegex(Refused, "DECISION_CONFLICT"):
            self.lab.seal(replace(request, decision=NOT_SENT))

    def test_risk_requires_separate_approval_and_valid_custody(self):
        request = self.prepare(RISK, native_state="SUSPENDED", custody="SEALED_NATIVE")
        for risk in (None, request.approval, replace(request.risk, subject="a"*64),
                     replace(request.risk, signature=b"bad")):
            with self.assertRaises(Refused):
                self.lab.seal(replace(request, risk=risk))
        self.assertIsNone(self.lab.receipt(self.key))
        self.assertEqual(self.lab.seal(request)["decision"], RISK)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0], 3)

    def test_r01_r05_r25_r48_no_evidence_or_hard_gap_cannot_be_waived(self):
        self.lab.migrate()
        anchor = self.lab.review(self.key)
        cases = ({"execution":"LIVE"}, {"execution":"UNKNOWN"}, {"native_state":"UNKNOWN"},
                 {"native_state":"SUSPENDED"}, {"custody":"UNVERIFIED"}, {"attribution":"UNVERIFIED"},
                 {"remote_queue":"ACTIVE"}, {"remote_queue":"UNKNOWN"}, {"send":"MULTIPLE"},
                 {"outcome":"PENDING"}, {"outcome":"CONFLICT"}, {"policy":"VIOLATION"},
                 {"billing":"PAID_FALLBACK"}, {"billing":"DISPUTED"}, {"send":"UNKNOWN"},
                 *({"coverage":v} for v in ("TRUNCATED","DELAYED","EXPIRED","AGGREGATE")))
        for change in cases:
            with self.subTest(change=change), self.assertRaisesRegex(Refused, "EVIDENCE_INSUFFICIENT"):
                self.lab.seal(proposal(anchor, self.keys, RISK, **change))
        with self.assertRaises(Refused):
            self.lab.seal(replace(proposal(anchor,self.keys),manifest=b"{}"))
        self.assertIsNone(self.lab.receipt(self.key))
        self.assertIsNone(self.witness.pending)

    def test_purpose_identity_time_and_signature_binding(self):
        from resolution_fixtures import Authorities
        req = self.prepare()
        now = int(time.time())
        other = Authorities()
        for altered in (
            replace(req, approval=None), replace(req, attestation=None),
            replace(req, approval=other.sign("SEAL_HISTORY", req.review_ref())),
            replace(req, approval=self.keys.sign("NEW_PROBE", req.review_ref())),
            replace(req, approval=self.keys.sign("SEAL_HISTORY", req.review_ref(), issued=now-900)),
            replace(req, approval=self.keys.sign("SEAL_HISTORY", req.review_ref(), issued=now+50)),
            replace(req, approval=self.keys.sign("SEAL_HISTORY", req.review_ref(), ttl=901)),
            replace(req, approval=self.keys.sign("SEAL_HISTORY", req.review_ref(), serial=req.attestation.serial)),
            replace(req, approval=replace(req.approval, signature=b"bad")),
            replace(req, attestation=replace(req.attestation, signature=b"bad")),
            replace(req, subject=replace(req.subject,epoch=9)),
            replace(req, subject=replace(req.subject,request="f"*64)),
            replace(req, subject=replace(req.subject,run="unrelated")),
            replace(req, risk=req.approval),
        ):
            with self.assertRaises(Refused):
                self.lab.seal(altered)
        self.assertIsNone(self.witness.pending)
        self.assertIsNone(self.lab.receipt(self.key))

    def test_r03_r04_change_after_reservation_is_fenced(self):
        req = self.prepare()
        original = self.witness.reserve

        def race(*args):
            token = original(*args)
            with self.lab._transaction(write=True) as db:
                db.execute("UPDATE wal_ops SET updated_at='changed'")
            return token

        with patch.object(self.witness, "reserve", side_effect=race), self.assertRaisesRegex(Refused, "STALE_TARGET"):
            self.lab.seal(req)
        self.assertIsNotNone(self.witness.pending)
        self.assertIsNone(self.lab.receipt(self.key))
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT status FROM runs").fetchone()[0], "RUNNING")
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0], 0)

    def test_r06_expiry_and_rollback_in_transaction(self):
        req = self.prepare()
        now = req.approval.issued_at
        with patch("gateforge.ops.resolution_lab.time.time", side_effect=[now, now, now+300]), \
             self.assertRaisesRegex(Refused, "APPROVAL_EXPIRED"):
            self.lab.seal(req)
        self.assertIsNone(self.lab.receipt(self.key))

    def test_generation_drift_fails_to_reserve(self):
        request = self.prepare()
        self.witness.generation += 1
        with self.assertRaisesRegex(Refused, "WITNESS_UNAVAILABLE"):
            self.lab.seal(request)
        self.assertIsNone(self.lab.receipt(self.key))

    def test_pending_after_lost_confirmation_and_block_replay(self):
        req = self.prepare()
        commit = self.witness.commit

        def lost(*args):
            commit(*args)
            raise OSError("lost acknowledgement")

        with patch.object(self.witness, "commit", side_effect=lost), self.assertRaises(OSError):
            self.lab.seal(req)
        pending = self.lab.receipt(self.key)
        self.assertEqual(pending["audit_state"], "PENDING_CONFIRM")
        self.assertFalse(pending["witness_current"])
        self.assertEqual(self.lab.seal(req), pending)
        self.lab.confirm(req.operation())
        receipt = self.lab.receipt(self.key)
        self.assertTrue(receipt["witness_current"])
        self.assertEqual(receipt["audit_state"], "CONFIRMED")
        self.assertEqual(self.lab.confirm(req.operation()), receipt["audit_ref"])
        with patch("time.time", return_value=req.approval.expires_at + 1):
            self.assertEqual(self.lab.seal(req), receipt)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0], 6)

    def test_pending_revoke_precedes_confirmation(self):
        req = self.prepare()
        with patch.object(self.witness, "commit", side_effect=OSError), self.assertRaises(OSError):
            self.lab.seal(req)
        stop = self.lab.stop(self.key, "REVOKED", "a"*64)
        with self.assertRaisesRegex(Refused, "ALREADY_BLOCKED"):
            self.lab.confirm(req.operation())
        self.assertEqual(self.lab.stop(self.key, "REVOKED", "a"*64), stop)
        self.assertEqual(self.lab.seal(req)["audit_state"], "REVOKED")

    def test_late_conflict_is_permanent(self):
        req = self.prepare()
        self.lab.seal(req)
        ref = self.lab.stop(self.key, "CONFLICT", "b"*64)
        self.assertEqual(self.lab.stop(self.key, "CONFLICT", "b"*64), ref)
        with self.assertRaises(Refused):
            self.lab.stop(self.key, "CONFLICT", "c"*64)
        self.assertEqual(self.lab.seal(req)["audit_state"], "CONFLICT")
        with self.assertRaises(Refused):
            self.lab.confirm(req.operation())

    def test_v1_backup_integrity_old_writer_and_no_second_migration(self):
        from contextlib import closing
        self.lab.migrate()
        self.assertEqual(self.lab.backup.stat().st_mode & 0o077, 0)
        with closing(sqlite3.connect(self.lab.backup.as_uri()+"?mode=ro&immutable=1", uri=True)) as old:
            self.assertEqual(old.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(old.execute("SELECT state FROM model_invocations").fetchone()[0], "UNKNOWN")
            self.assertEqual(old.execute("SELECT state FROM wal_ops").fetchone()[0], "MANUAL_REQUIRED")
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            ControlPlaneStore(self.lab.fixture.db_path)
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            with self.lab.fixture.transaction():
                self.fail("stale v1 store granted a write transaction")
        with self.assertRaisesRegex(Refused, "VERSION_MISMATCH"):
            self.lab.migrate()

    def test_migration_crash_rolls_back_schema_and_version(self):
        with patch("gateforge.ops.resolution_lab._append", side_effect=OSError), self.assertRaises(OSError):
            self.lab.migrate()
        with self.lab._transaction(version=1) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='invocation_resolutions'").fetchone())
            self.assertEqual(db.execute("SELECT state FROM model_invocations").fetchone()[0], "UNKNOWN")
        self.assertIsNotNone(self.witness.pending)
        self.assertTrue(self.lab.backup.exists())
        with self.assertRaises(Refused):
            self.lab.migrate()

    def test_version_zero_not_upgraded(self):
        with self.lab.fixture.transaction() as db:
            db.execute("PRAGMA user_version=0")
        with self.assertRaisesRegex(Refused, "VERSION_MISMATCH"):
            self.lab.migrate()
        self.assertIsNone(self.lab.backup)

    def test_migration_response_loss_only_recovers_audit(self):
        with patch.object(self.witness,"commit",side_effect=OSError), self.assertRaises(OSError):
            self.lab.migrate()
        with self.lab._transaction() as db:
            op = db.execute("SELECT operation_ref FROM resolution_events WHERE kind='MIGRATED'").fetchone()[0]
        with self.assertRaises(Refused):
            self.lab.review(self.key)
        self.lab.confirm(op)
        self.lab.review(self.key)
        self.assertIsNone(self.lab.receipt(self.key))

    def test_freeze_rollback_after_each_write(self):
        from gateforge.ops.resolution_lab import OfflineLedger
        from resolution_fixtures import Witness
        # Resolution insert includes the trigger's run CAS. Then three
        # independent approval rows, SEALED, and PENDING_CONFIRM.
        for injected in range(1,7):
            with self.subTest(after=injected):
                witness = Witness()
                lab = OfflineLedger(self.keys,witness)
                self.addCleanup(lab.close)
                key = seed_ledger(lab.fixture.db_path.parent).attempt_id
                lab.migrate()
                req = proposal(lab.review(key),self.keys,RISK)
                class Interrupted(sqlite3.Connection):
                    writes = 0

                    def execute(self, sql, *args, **kwargs):
                        result = super().execute(sql,*args,**kwargs)
                        if sql.startswith("INSERT INTO "):
                            self.writes += 1
                            if self.writes == injected:
                                raise sqlite3.OperationalError("simulated full disk")
                        return result

                original = sqlite3.connect
                def connect(*args, **kwargs):
                    return original(*args,**kwargs,factory=Interrupted)

                with patch("sqlite3.connect",side_effect=connect), self.assertRaises(sqlite3.OperationalError):
                    lab.seal(req)
                with lab._transaction() as db:
                    self.assertEqual(tuple(db.execute("SELECT status,owner_epoch FROM runs").fetchone()),("RUNNING",1))
                    self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0],3)
                    for table in ("invocation_resolutions","resolution_consumptions"):
                        self.assertEqual(db.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
                self.assertIsNotNone(witness.pending)
                with self.assertRaises(Refused):
                    lab.seal(req)

    def test_r10_conflicting_submissions_can_commit_only_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        req = self.prepare()
        other = proposal(req.subject, self.keys, TERMINAL)
        barrier = Barrier(2)

        def submit(one):
            barrier.wait(timeout=5)
            try:
                return self.lab.seal(one)["operation_ref"]
            except Refused:
                return None

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(submit, (req,other)))
        self.assertEqual(sum(r is not None for r in results),1)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT owner_epoch FROM runs").fetchone()[0],2)

    def test_seal_history_and_resources_immutable(self):
        req = self.prepare()
        self.lab.seal(req)
        statements = (
            "DELETE FROM runs", "UPDATE runs SET status='COMPLETED'",
            "UPDATE model_invocations SET state='APPLIED'", "DELETE FROM wal_ops", "DELETE FROM events",
            "INSERT INTO locks SELECT 'x',1,run_id,2,1,2 FROM runs",
            "INSERT INTO domain_claims SELECT 'x','test','test',run_id,'time' FROM runs",
            "INSERT INTO receipts(run_id,receipt_type,payload_json,created_at) SELECT run_id,'x','{}','time' FROM runs",
            "UPDATE invocation_resolutions SET custody='SEALED_NATIVE'",
            "DELETE FROM resolution_consumptions", "DELETE FROM resolution_events",
            "INSERT OR REPLACE INTO resolution_events SELECT * FROM resolution_events",
            "UPDATE resolution_root SET root_ref='new'", "ATTACH ':memory:' AS other",
        )
        for sql in statements:
            with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                with self.lab._transaction(write=True) as db:
                    db.execute(sql)
        self.assertEqual(self.lab.receipt(self.key)["audit_state"],"CONFIRMED")

    def test_missing_witness_never_releases(self):
        req = self.prepare()
        self.witness.online = False
        with self.assertRaisesRegex(Refused,"WITNESS_UNAVAILABLE"):
            self.lab.seal(req)
        self.assertIsNone(self.lab.receipt(self.key))
        self.witness.online = True
        self.lab.seal(req)
        self.witness.online = False
        self.assertFalse(self.lab.seal(req)["witness_current"])
        self.assertFalse(self.lab.receipt(self.key)["capacity_released"])

    def test_same_file_rollback_detected_by_external_head(self):
        req = self.prepare()
        # Two in-memory snapshots of the disposable ledger. Restore the older
        # logical contents at the same path without touching any user database.
        from contextlib import closing
        with closing(sqlite3.connect(":memory:")) as copy:
            with closing(sqlite3.connect(self.lab.fixture.db_path)) as db:
                db.backup(copy)
            self.lab.seal(req)
            with closing(sqlite3.connect(self.lab.fixture.db_path)) as db:
                copy.backup(db)
        with self.assertRaisesRegex(Refused, "WITNESS_UNAVAILABLE"):
            self.lab.seal(req)
        self.assertIsNone(self.lab.receipt(self.key))

    def test_mismatched_root_signature_and_tampered_slot(self):
        from gateforge.ops.resolution_lab import OfflineLedger
        from resolution_fixtures import Witness
        request = self.prepare()
        other = OfflineLedger(self.keys, Witness())
        self.addCleanup(other.close)
        attempt = seed_ledger(other.fixture.db_path.parent)
        other.migrate()
        with self.assertRaises(Refused):
            other.seal(replace(request, subject=other.review(attempt.attempt_id)))
        with self.lab._transaction(write=True) as db:
            db.execute("UPDATE model_invocations SET fingerprint='bad'")
        with self.assertRaises(Refused):
            self.lab.seal(request)

    def add_sibling(self):
        from gateforge.core.model_invocation import Attempt
        run = self.lab.fixture.get_run(self.attempt.run_id)
        route = run["routing_snapshot"]
        route["frozen_slots"]["slot:coder"]["subscription_policy"].update(
            workspace_ref="e"*64, runtime_id="other")
        from legacy_probe import LegacyStore
        fixture = LegacyStore(self.lab.fixture.db_path)
        sibling = fixture.create_run(run_id="probe_"+"b"*64, project_id="second",
                                             repo_id="synthetic:probe", phase="IMPLEMENT", track="standard",
                                             status="RUNNING", routing_snapshot=route)
        other = Attempt.prepare(fixture, sibling, "slot:coder", {"binding":"b"*64}, lambda c: None)
        other.advance("PREPARED", "DISPATCHED")
        other.advance("DISPATCHED", "UNKNOWN")
        return other

    def test_no_approval_reuse_across_attempts(self):
        other = self.add_sibling()
        first = self.prepare()
        self.lab.seal(first)
        second = proposal(self.lab.review(other.attempt_id), self.keys)
        with self.assertRaisesRegex(Refused, "APPROVAL_MISMATCH"):
            self.lab.seal(replace(second, approval=first.approval))
        duplicate = self.keys.sign("SEAL_HISTORY", second.review_ref(), serial=first.approval.serial)
        with self.assertRaisesRegex(Refused, "APPROVAL_ALREADY_USED"):
            self.lab.seal(replace(second, approval=duplicate))
        self.assertIsNone(self.witness.pending)
        self.assertIsNone(self.lab.receipt(other.attempt_id))
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM runs WHERE status='SEALED'").fetchone()[0], 1)

    def test_migration_contenders_share_one_reservation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        gate = Barrier(2)

        def migrate(_):
            gate.wait(timeout=5)
            try:
                self.lab.migrate()
                return True
            except Refused:
                return False

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(migrate, range(2))), [False,True])
        self.assertEqual(len(list(self.lab.fixture.db_path.parent.glob("v1-backup-*"))), 1)

    def test_repeated_identical_competition_is_idempotent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        request = self.prepare()
        gate = Barrier(2)

        def seal(_):
            gate.wait(timeout=5)
            try:
                return self.lab.seal(request)
            except Refused:
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(seal, range(2)))
        self.assertIn(self.lab.receipt(self.key), results)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0], 1)

    def test_unrelated_work_or_late_lock_before_commit_blocks(self):
        self.lab.migrate()
        with self.lab._transaction(write=True) as db:
            db.execute("INSERT INTO locks SELECT 'unexpected',1,run_id,1,0,10 FROM runs")
        with self.assertRaisesRegex(Refused,"INELIGIBLE_INVOCATION"):
            self.lab.review(self.key)

    def test_no_filesystem_target_switch(self):
        import os
        from pathlib import Path
        with tempfile.TemporaryDirectory() as another:
            old = self.lab.fixture.db_path
            foreign = seed_ledger(Path(another)).store.db_path
            before = foreign.read_bytes()
            os.replace(old, old.with_name("old.db"))
            old.symlink_to(foreign)
            with self.assertRaisesRegex(Refused, "LAB_IDENTITY_CHANGED"):
                self.lab.migrate()
            self.assertEqual(foreign.read_bytes(), before)
            self.assertIsNone(self.lab.backup)

    def test_stop_lost_local_write_keeps_independent_freeze(self):
        req = self.prepare()
        self.lab.seal(req)
        with patch("gateforge.ops.resolution_lab._append", side_effect=OSError), self.assertRaises(OSError):
            self.lab.stop(self.key, "REVOKED", "a"*64)
        self.assertFalse(self.lab.receipt(self.key)["witness_current"])
        with patch("time.time", return_value=time.time()+5):
            self.lab.stop(self.key, "REVOKED", "a"*64)
        self.assertEqual(self.lab.receipt(self.key)["audit_state"], "REVOKED")

    def test_history_integrity_checked_before_projection(self):
        req = self.prepare()
        self.lab.seal(req)
        # Deliberately corrupt a disposable fixture outside the guarded API.
        with self.lab._transaction(write=True) as db:
            db.execute("DROP TRIGGER protect_resolution_consumptions_DELETE")
            db.execute("DELETE FROM resolution_consumptions")
        with self.assertRaisesRegex(Refused, "AUDIT_CONFLICT"):
            self.lab.receipt(self.key)

    def test_cross_root_migration_rejected(self):
        from contextlib import closing
        from gateforge.core.resolution_schema import _install
        with tempfile.TemporaryDirectory() as tmp:
            other = seed_ledger(Path(tmp))
            with closing(other.store._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(Refused,"LAB_ONLY"):
                    _install(db, self.lab, "a"*64)
                db.rollback()
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],1)

    def test_generic_fsm_cannot_choose_sealed(self):
        from gateforge.core.fsm import RunStateMachine, TransitionError
        with self.assertRaises(TransitionError):
            RunStateMachine(self.lab.fixture).transition(self.attempt.run_id,1,status="SEALED")

    def test_generation_change_after_local_commit_cannot_confirm(self):
        req = self.prepare()
        with patch.object(self.witness, "commit", side_effect=OSError), self.assertRaises(OSError):
            self.lab.seal(req)
        self.witness.generation += 1
        with self.assertRaisesRegex(Refused, "GENERATION_MISMATCH"):
            self.lab.confirm(req.operation())
        result = self.lab.seal(req)
        self.assertEqual(result["audit_state"], "PENDING_CONFIRM")
        self.assertFalse(result["witness_current"])
        self.assertFalse(result["capacity_released"])

    def test_validly_linked_fabricated_confirmation_is_rejected(self):
        from gateforge.ops.resolution_lab import _append, _event
        req = self.prepare()
        with patch.object(self.witness, "commit", side_effect=OSError), self.assertRaises(OSError):
            self.lab.seal(req)
        pending = self.lab.receipt(self.key)
        with self.lab._transaction(write=True) as db:
            _append(db, _event(pending["audit_ref"], 6, req.operation(), "CONFIRMED", "f"*64, int(time.time())))
        with self.assertRaisesRegex(Refused, "AUDIT_CONFLICT"):
            self.lab.receipt(self.key)

    def test_process_writer_excluded_during_migration_and_seal(self):
        import subprocess
        import sys
        # The other process knows only this disposable fixture. It must
        # observe the prior committed state and cannot upgrade to a writer.
        contender = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
print(db.execute('PRAGMA user_version').fetchone()[0],
      *db.execute('SELECT status,owner_epoch FROM runs').fetchone())
try:
    db.execute('BEGIN IMMEDIATE')
except sqlite3.OperationalError as exc:
    if str(exc) != 'database is locked':
        raise
    print('LOCKED')
else:
    raise AssertionError('concurrent writer')
"""

        def check(version):
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", contender, str(self.lab.fixture.db_path)],
                env={}, capture_output=True, text=True, check=True, timeout=10,
            )
            self.assertEqual(result.stdout.splitlines(), [f"{version} RUNNING 1", "LOCKED"])

        from gateforge.ops import resolution_lab
        append = resolution_lab._append

        def inspect_write(db, event):
            append(db, event)
            if event[3] in ("MIGRATED", "SEALED"):
                check(1 if event[3] == "MIGRATED" else 2)

        with patch.object(resolution_lab, "_append", side_effect=inspect_write):
            result = self.lab.seal(self.prepare())
        self.assertEqual(result["audit_state"], "CONFIRMED")
        self.assertEqual(result["run_state"], "SEALED")

    def test_replay_after_expiry_is_read_only(self):
        req = self.prepare()
        original = self.lab.seal(req)
        with patch("time.time", return_value=req.approval.expires_at+1), \
             patch.object(self.witness, "reserve", side_effect=AssertionError), \
             patch.object(self.witness, "commit", side_effect=AssertionError):
            self.assertEqual(self.lab.seal(req), original)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0], 6)

    def test_migration_stops_with_old_handle_or_controller(self):
        from contextlib import closing
        with closing(self.lab.fixture._connect()) as old:
            with self.assertRaisesRegex(Refused, "OLD_WRITER_NOT_EXCLUDED"):
                self.lab.migrate()
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 1)
        self.witness.old_controller = True
        with self.assertRaisesRegex(Refused, "OLD_WRITER_NOT_EXCLUDED"):
            self.lab.migrate()
        self.assertIsNone(self.lab.backup)
        self.assertIsNone(self.witness.pending)

    def test_legacy_replace_cannot_displace_sealed_rows_via_other_run_or_rowid(self):
        from contextlib import closing
        req = self.prepare()
        expected = self.lab.seal(req)
        with closing(sqlite3.connect(self.lab.fixture.db_path, isolation_level=None)) as db:
            db.execute("PRAGMA recursive_triggers=OFF")
            db.execute("PRAGMA foreign_keys=OFF")
            # INSERT OR REPLACE can silently delete a different row, even
            # without a DELETE trigger. Exercise the implicit rowid as well.
            for table, key in (("events", "run_id"), ("wal_ops", "run_id"),
                               ("model_invocations", "run_id"), ("runs", "run_id"),
                               ("resolution_consumptions", "serial")):
                cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
                projection = ["'other'" if c == key else c for c in cols]
                with self.subTest(table=table), self.assertRaisesRegex(sqlite3.IntegrityError, "IMMUTABLE"):
                    db.execute(f"INSERT OR REPLACE INTO {table}(rowid,{','.join(cols)}) "
                               f"SELECT rowid,{','.join(projection)} FROM {table} LIMIT 1")
        self.assertEqual(self.lab.receipt(self.key), expected)

    def test_independent_stops_keep_both_audits_readable(self):
        sibling = self.add_sibling()
        first = self.prepare()
        self.lab.seal(first)
        second = proposal(self.lab.review(sibling.attempt_id), self.keys)
        self.lab.seal(second)
        one = self.lab.stop(self.key, "REVOKED", "a"*64)
        two = self.lab.stop(sibling.attempt_id, "CONFLICT", "b"*64)
        self.assertEqual(self.lab.stop(self.key, "REVOKED", "a"*64), one)
        self.assertEqual(self.lab.stop(sibling.attempt_id, "CONFLICT", "b"*64), two)
        for req, expected in ((first, "REVOKED"), (second, "CONFLICT")):
            self.assertEqual(self.lab.seal(req)["audit_state"], expected)
            with self.assertRaisesRegex(Refused, "ALREADY_BLOCKED"):
                self.lab.confirm(req.operation())
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0], 11)

    def test_repeated_confirmation_needs_current_witness(self):
        req = self.prepare()
        original = self.lab.seal(req)
        self.witness.online = False
        with self.assertRaisesRegex(Refused, "WITNESS_UNAVAILABLE"):
            self.lab.confirm(req.operation())
        replay = self.lab.seal(req)
        self.assertEqual(replay["audit_ref"], original["audit_ref"])
        self.assertFalse(replay["witness_current"])

    def test_pre_commit_custody_loss_cannot_consume(self):
        req = self.prepare()
        reserve = self.witness.reserve

        def drift(*args):
            ticket = reserve(*args)
            self.witness.generation += 1
            return ticket

        with patch.object(self.witness, "reserve", side_effect=drift), self.assertRaises(Refused):
            self.lab.seal(req)
        self.assertIsNotNone(self.witness.pending)
        with self.lab._transaction() as db:
            self.assertEqual(tuple(db.execute("SELECT status,owner_epoch FROM runs").fetchone()), ("RUNNING", 1))
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0], 0)

    def test_local_ack_without_external_confirmation_never_replays_as_success(self):
        from gateforge.ops.resolution_lab import _append, _event, digest
        req = self.prepare()
        with patch.object(self.witness, "commit", side_effect=OSError), self.assertRaises(OSError):
            self.lab.seal(req)
        with self.lab._transaction(write=True) as db:
            last = db.execute("SELECT * FROM resolution_events ORDER BY seq DESC LIMIT 1").fetchone()
            op = req.operation()
            ack = _event(last["event_ref"], last["seq"]+1, op, "CONFIRMED",
                         digest(["ack", op, last["proof_ref"]]), last["recorded_at"])
            _append(db, ack)
        with self.assertRaisesRegex(Refused, "WITNESS_UNAVAILABLE"):
            self.lab.confirm(op)
        self.assertFalse(self.lab.receipt(self.key)["witness_current"])
        self.assertIsNotNone(self.witness.pending)

    def test_replay_preserves_quiescent_ledger_and_sidecars(self):
        req = self.prepare()
        self.lab.seal(req)
        root = self.lab.fixture.db_path.parent

        def files():
            return {p.name:(p.stat().st_mtime_ns, p.read_bytes()) for p in root.iterdir()}

        before = files()
        self.lab.seal(req)
        self.lab.confirm(req.operation())
        self.assertEqual(before, files())

    def test_custody_loss_after_seal_insert_rolls_back_local_transaction(self):
        req = self.prepare()
        write = self.lab._seal_tx

        def drift(*args):
            write(*args)
            self.witness.generation += 1

        with patch.object(self.lab, "_seal_tx", side_effect=drift), self.assertRaisesRegex(Refused, "CUSTODY_LOST"):
            self.lab.seal(req)
        self.assertIsNone(self.lab.receipt(self.key))
        self.assertIsNotNone(self.witness.pending)
        with self.lab._transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_consumptions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0], 3)
            self.assertEqual(tuple(db.execute("SELECT status,owner_epoch FROM runs").fetchone()), ("RUNNING", 1))

    def test_old_controller_on_pending_migration_blocks_recovery(self):
        with patch.object(self.witness, "commit", side_effect=OSError), self.assertRaises(OSError):
            self.lab.migrate()
        with self.lab._transaction() as db:
            op = db.execute("SELECT operation_ref FROM resolution_events WHERE kind='MIGRATED'").fetchone()[0]
        for present in (True, False):
            self.witness.old_controller = present
            with self.assertRaises(Refused):
                self.lab.confirm(op)
            with self.assertRaises(Refused):
                self.lab.review(self.key)
            with self.lab._transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM resolution_events").fetchone()[0], 2)
        self.assertIsNotNone(self.witness.pending)

    def test_old_controller_after_confirmation_invalidates_generation(self):
        req = self.prepare()
        original = self.lab.seal(req)
        for present in (True, False):
            self.witness.old_controller = present
            self.assertFalse(self.witness.confirmed(*self.witness.last))
            with self.assertRaisesRegex(Refused, "WITNESS_UNAVAILABLE"):
                self.lab.confirm(req.operation())
            receipt = self.lab.seal(req)
            self.assertFalse(receipt["witness_current"])
            self.assertEqual(receipt["audit_ref"], original["audit_ref"])
            self.assertFalse(receipt["capacity_released"])

    def test_old_controller_during_local_migration_rolls_back(self):
        backup = self.lab._backup

        def interrupt():
            ref = backup()
            self.witness.old_controller = True
            return ref

        with patch.object(self.lab, "_backup", side_effect=interrupt), self.assertRaisesRegex(Refused, "CUSTODY_LOST"):
            self.lab.migrate()
        self.assertIsNotNone(self.witness.pending)
        with self.lab._transaction(version=1) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='resolution_events'").fetchone())
            self.assertEqual(db.execute("SELECT state FROM model_invocations").fetchone()[0], "UNKNOWN")
