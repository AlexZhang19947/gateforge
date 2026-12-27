"""Synthetic witnesses, clocks and archives only. Never call a live client."""
from dataclasses import replace
import json
import time
import unittest
from unittest.mock import Mock, patch

from gateforge.core.model_invocation import digest
from gateforge.core.probe_origin import C8, V769
from gateforge.core.resolution import Refused, TERMINAL
from gateforge.core.resolution_audit import _chain, _event
from gateforge.ops.inspection import inspect_invocation, probe_index
from gateforge.ops.probe_lab import rehearse
from gateforge.ops.resolution_lab import OfflineLedger
from resolution_fixtures import Authorities, Witness, historical, paired, proposal
from test_invocation_inspection import native, seed_ledger


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.clock = int(time.time())
        for name, scale in (("time.time", 1), ("time.time_ns", 10**9)):
            clock = patch(name, side_effect=lambda scale=scale: self.clock * scale)
            clock.start()
            self.addCleanup(clock.stop)
        self.keys = Authorities()
        self.fresh()

    def fresh(self):
        self.witness = Witness()
        self.lab = OfflineLedger(self.keys, self.witness)
        self.addCleanup(self.lab.close)
        self.root = self.lab.fixture.db_path.parent

    def prepare(self, *, sealed=False, sibling=False):
        self.old = historical(self.lab)
        if sibling:
            self.other = historical(self.lab, workspace="e"*64, runtime="other", project="second")
        self.lab.migrate()
        self.request = proposal(self.lab.review(self.old.attempt_id), self.keys,
                                custody="SEALED_NATIVE" if sealed else "CLEAN_NATIVE")
        self.anchor = self.lab.seal(self.request)["operation_ref"]
        self.clock += 4
        return paired(self.lab, self.keys, self.anchor)

    def count(self, table):
        with self.lab._transaction() as db:
            return db.execute("SELECT count(*) FROM "+table).fetchone()[0]

    def test_r45_r26_both_source_versions_and_exact_session_among_twenty(self):
        for revision in (C8, V769):
            with self.subTest(revision=revision):
                self.fresh()
                a = historical(self.lab, revision=revision, matches=1, neighbors=19)
                self.lab.migrate()
                subject = self.lab.review(a.attempt_id)
                self.assertEqual(subject.matches, 1)
                self.assertEqual(a.run_id == "probe_"+subject.binding, revision == C8)
                self.assertEqual(len(self.witness.archive[self.lab._root_id, a.attempt_id].candidates), 20)
                receipt = self.lab.seal(proposal(subject, self.keys, TERMINAL))
                self.assertEqual(receipt["decision"], TERMINAL)
                self.assertIsNone(receipt["incremental_cash_usd"])
                self.assertEqual(inspect_invocation(self.root, a.attempt_id)["execution_state"], "UNKNOWN")

    def test_r45_internally_consistent_fingerprint_cannot_replace_runtime(self):
        for revision in (C8, V769):
            self.fresh()
            a = historical(self.lab, revision=revision)
            route = a.store.get_run(a.run_id)["routing_snapshot"]
            ck = a.read()[1]
            ck["input"]["binding"] = digest("other")
            with a.store.transaction() as db:
                db.execute("UPDATE model_invocations SET checkpoint=?, fingerprint=?",
                           (json.dumps(ck), digest([route, "synthetic:probe", None, None, ck["input"]])))
            self.lab.migrate()
            with self.assertRaisesRegex(Refused, "ORIGIN_MISMATCH"):
                self.lab.review(a.attempt_id)
            self.assertEqual(self.count("invocation_resolutions"), 0)
            self.assertIsNone(self.witness.pending)

    def test_r45_no_trust_on_first_read_or_post_hoc_manifest(self):
        a = seed_ledger(self.root)
        self.lab.migrate()
        with self.assertRaisesRegex(Refused, "ORIGIN_UNVERIFIED"):
            self.lab.review(a.attempt_id)
        self.assertEqual(inspect_invocation(self.root,a.attempt_id)["resolution_state"], "STILL_UNRESOLVED")
        self.assertEqual(self.count("resolution_consumptions"), 0)

    def test_r45_r46_archive_gaps_and_session_or_database_substitution(self):
        a = historical(self.lab)
        self.lab.migrate()
        key = (self.lab._root_id, a.attempt_id)
        original = self.witness.archive[key]
        for change in (dict(revision="0"*40), dict(revision=V769), dict(plugin=""), dict(claim_sha256=None),
                       dict(proof="{}"), dict(directory=""), dict(binary_sha256="e"*64),
                       dict(inode=original.inode+1), dict(request="f"*64), dict(unique_roots=2),
                       dict(snapshot=digest("recreated")), dict(session=digest("other")),
                       dict(captured_ms=original.captured_ms-10000)):
            with self.subTest(field=next(iter(change))):
                altered = replace(original, **change)
                self.witness.archive[key] = altered
                self.witness.origins[key] = altered.ref  # even when archived by the synthetic authority
                with self.assertRaises(Refused):
                    self.lab.review(a.attempt_id)
        self.assertEqual(self.count("invocation_resolutions"), 0)
        self.assertIsNone(self.witness.pending)

    def test_r26_r48_neighbors_are_not_a_match_and_extra_send_is_blocking(self):
        for matches in (0, 2):
            self.fresh()
            a = historical(self.lab, revision=V769, matches=matches, neighbors=19)
            self.lab.migrate()
            with self.assertRaisesRegex(Refused, "MULTIPLE_REQUESTS" if matches else "REQUEST_MISMATCH"):
                self.lab.seal(proposal(self.lab.review(a.attempt_id), self.keys, TERMINAL))
            self.assertIsNone(self.witness.pending)

    def test_r45_attested_references_must_match_archive_even_with_fresh_signature(self):
        a = historical(self.lab)
        self.lab.migrate()
        s = self.lab.review(a.attempt_id)
        for key in ("origin","session","native","provider","isolation"):
            with self.subTest(key=key), self.assertRaisesRegex(Refused,"ORIGIN_MISMATCH"):
                self.lab.seal(proposal(s, self.keys, **{key:digest("drift")}))
        self.assertIsNone(self.witness.pending)
        self.assertEqual(self.count("resolution_consumptions"),0)

    def test_r46_archive_lost_after_reservation_rolls_back(self):
        a = historical(self.lab)
        self.lab.migrate()
        req = proposal(self.lab.review(a.attempt_id), self.keys)
        reserve = self.witness.reserve

        def drift(*args):
            ticket = reserve(*args)
            self.witness.archive.clear()
            return ticket
        with patch.object(self.witness,"reserve",side_effect=drift), self.assertRaisesRegex(Refused,"STALE_TARGET"):
            self.lab.seal(req)
        self.assertIsNotNone(self.witness.pending)
        self.assertEqual(self.count("resolution_consumptions"),0)

    def test_r06_stop_after_clock_reversal_never_restores_expired_permit(self):
        grant = self.prepare(sibling=True)
        self.clock += 196
        self.lab.seal(proposal(self.lab.review(self.other.attempt_id), self.keys))
        high = self.clock
        self.clock -= 190
        self.lab.stop(self.other.attempt_id, "REVOKED", digest("stop"))
        with self.lab._transaction() as db:
            self.assertEqual(_chain(db, self.lab._root_id)[-1]["recorded_at"], high)
        self.assertEqual(self.witness.floors[self.lab._root_id], high)
        for now in (self.clock, high):
            self.clock = now
            with self.assertRaisesRegex(Refused, "CLOCK_ROLLBACK|APPROVAL_EXPIRED"):
                rehearse(self.lab, grant)
        self.assertEqual(self.witness.actions, [])
        self.assertEqual(self.count("probe_grants"), 0)

    def test_r06_witness_remembers_expiry_even_without_new_event(self):
        grant = self.prepare()
        self.clock += 200
        with self.assertRaisesRegex(Refused, "APPROVAL_EXPIRED"):
            rehearse(self.lab, grant)
        self.clock -= 195
        with self.assertRaisesRegex(Refused, "CLOCK_ROLLBACK"):
            rehearse(self.lab, grant)
        self.assertEqual(self.witness.actions, [])

    def test_r06_rehashed_reverse_timestamp_fails_read(self):
        self.prepare()
        with self.lab._transaction(write=True) as db:
            row = _chain(db, self.lab._root_id)[-1]
            altered = _event(row["previous_ref"],row["seq"],row["operation_ref"],row["kind"],
                             row["proof_ref"],row["recorded_at"]-1)
            db.execute("DROP TRIGGER protect_resolution_events_UPDATE")
            db.execute("UPDATE resolution_events SET recorded_at=?,event_ref=? WHERE seq=?",
                       (altered[-2],altered[-1],row["seq"]))
            with self.assertRaisesRegex(Refused,"CLOCK_ROLLBACK"):
                _chain(db,self.lab._root_id)
        self.assertFalse(inspect_invocation(self.root,self.old.attempt_id)["ok"])

    def test_r43_r44_cutover_evidence_and_no_replay(self):
        for case in ("before", "after", "lost-handoff", "lost-reply", "missing", "offline"):
            with self.subTest(case=case):
                self.fresh()
                grant = self.prepare()
                simulate = self.witness.simulate
                sends = []

                def intercept(*args):
                    if args[3] != "HTTP":
                        return simulate(*args)
                    if case == "before":
                        self.lab.stop(self.old.attempt_id, "REVOKED", digest("stop"))
                    reply = simulate(*args)
                    sends.append(reply)
                    if case == "after":
                        self.lab.stop(self.old.attempt_id, "CONFLICT", digest("stop"))
                    if case == "offline":
                        self.witness.online = False
                    if case == "lost-handoff":
                        raise OSError("handoff response lost")
                    return reply

                self.witness.simulate = intercept
                if case == "missing":
                    self.witness.responses = Mock(return_value=())
                if case == "lost-reply":
                    self.witness.responses = Mock(side_effect=OSError("readback lost"))
                with self.assertRaises((Refused, OSError)):
                    rehearse(self.lab, grant)
                status = probe_index(self.root)[0][grant.plan.rid]
                self.assertEqual(len(sends), int(case != "before"))
                self.assertEqual(status["probe_stage"], "NOT_HANDED_OFF" if not sends else "UNKNOWN")
                self.assertEqual(status["execution_state"], "DISPATCHED" if not sends else "UNKNOWN")
                self.assertEqual(status["audit_state"], "PENDING_CONFIRM" if case == "offline" else "CONFIRMED")
                self.assertTrue(status["capacity_held"])
                self.assertFalse(status["may_redispatch"])
                self.assertEqual(self.count("receipts"), 0)
                self.assertEqual(self.count("wal_ops"), 2)
                self.assertEqual(self.count("probe_grants"), 1)
                self.witness.online = True
                before = list(self.witness.actions)
                with self.assertRaises(Refused):
                    rehearse(self.lab, grant)
                self.assertEqual(before, self.witness.actions)

    def test_r44_http_is_only_a_committed_step_after_witness_handoff(self):
        grant = self.prepare()
        simulate = self.witness.simulate
        seen = []

        def at_boundary(*args):
            if args[3] in ("HTTP", "READBACK"):
                seen.append(probe_index(self.root)[0][grant.plan.rid]["probe_stage"])
            return simulate(*args)
        with patch.object(self.witness, "simulate", side_effect=at_boundary):
            self.assertEqual(rehearse(self.lab, grant)["state"], "APPLIED")
        self.assertEqual(seen, ["HTTP_READY", "HTTP"])
        self.assertEqual(self.count("receipts"), 1)

    def test_r47_sealed_root_rejects_all_native_inputs_before_path_resolution(self):
        self.prepare(sealed=True, sibling=True)
        path = self.root/"native.db"
        native(path)
        alias = self.root/"renamed"
        path.rename(alias)
        view = self.lab.custody_view(self.old.attempt_id)
        self.assertEqual(view.ref, self.request.subject.view_ref)
        self.assertEqual(self.lab.receipt(self.old.attempt_id)["audit_state"], "CONFIRMED")
        from gateforge.ops import inspection
        snapshot = inspection.snapshot
        reads = []

        def count_snapshot(file, *args, **kwargs):
            reads.append(file)
            return snapshot(file, *args, **kwargs)
        with patch.object(inspection, "snapshot", side_effect=count_snapshot), \
                patch.object(inspection, "_native_evidence") as native_read:
            for key in (self.old.attempt_id, self.other.attempt_id):
                for file in (alias, path, self.lab._path):
                    result = inspect_invocation(self.root, key, native_snapshot=file)
                    self.assertEqual(result["reason"], "CUSTODIAN_VIEW_REQUIRED")
                    self.assertFalse(result["ok"])
            native_read.assert_not_called()
        self.assertEqual(reads, [self.lab._path]*6)
        self.assertEqual(inspect_invocation(self.root,self.old.attempt_id)["custody"], "SEALED_NATIVE")

    def test_r47_only_original_view_and_continuous_scope(self):
        grant = self.prepare(sealed=True)
        key = (self.lab._root_id, self.old.attempt_id)
        first = self.lab.custody_view(key[1])
        for k in ("account", "workspace", "snapshot", "session", "holder", "native", "root", "attempt"):
            self.witness.views[key] = replace(first, **{k:digest("other")})
            with self.subTest(k=k), self.assertRaises(Refused):
                self.lab.custody_view(key[1])
            with self.assertRaises(Refused):
                rehearse(self.lab, grant)
        self.witness.views[key] = replace(first, generation=2)
        with self.assertRaises(Refused):
            self.lab.custody_view(key[1])
        self.witness.views[key] = first
        self.witness.online = False
        with self.assertRaises(Refused):
            self.lab.custody_view(key[1])
        self.witness.online = True
        self.clock = first.expires
        with self.assertRaises(Refused):
            self.lab.custody_view(key[1])
        with self.assertRaises(Refused):
            rehearse(self.lab, paired(self.lab, self.keys, self.anchor))
        self.assertEqual(self.witness.actions, [])
        self.assertEqual(self.count("probe_grants"), 0)

    def test_r47_mapping_lost_at_last_boundary_stops_before_preflight(self):
        grant = self.prepare(sealed=True)
        simulate = self.witness.simulate

        def swap(*args):
            self.witness.views.clear()
            return simulate(*args)
        with patch.object(self.witness,"simulate",side_effect=swap), self.assertRaises(Refused):
            rehearse(self.lab,grant)
        self.assertEqual(self.witness.actions, [])

    def test_r47_view_only_can_follow_handoff_with_verified_new_identity(self):
        grant = self.prepare(sealed=True)
        with patch.object(self.witness, "origin", side_effect=AssertionError("archive reopened")):
            self.assertEqual(rehearse(self.lab, grant)["state"], "APPLIED")
        self.assertEqual([p for _,p in self.witness.actions].count("HTTP"),1)

    def test_r13_r50_reverse_reuse_never_reserves_or_mutates(self):
        grant = self.prepare(sibling=True)
        self.assertEqual(rehearse(self.lab, grant)["state"], "APPLIED")
        other = proposal(self.lab.review(self.other.attempt_id), self.keys)
        before = self.lab._path.read_bytes()
        with patch.object(self.witness, "reserve", wraps=self.witness.reserve) as reserve:
            for serial in (grant.permit.serial,grant.limit.serial):
                for field in ("approval","attestation"):
                    item = getattr(other,field)
                    duplicate = self.keys.sign(item.purpose,item.subject,serial=serial)
                    with self.assertRaisesRegex(Refused,"APPROVAL_ALREADY_USED"):
                        self.lab.seal(replace(other, **{field:duplicate}))
            reserve.assert_not_called()
        self.assertEqual(self.lab._path.read_bytes(), before)
        self.assertIsNone(self.witness.pending)
        self.assertEqual(self.lab.seal(other)["audit_state"],"CONFIRMED")

    def test_r35_uncommitted_reservation_cannot_be_cleared_or_used(self):
        self.prepare(sibling=True)
        other = proposal(self.lab.review(self.other.attempt_id), self.keys)
        with patch.object(self.lab, "_seal_tx", side_effect=OSError), self.assertRaises(OSError):
            self.lab.seal(other)
        reserved = self.witness.pending
        self.assertIsNotNone(reserved)
        for op in (other.operation(),digest("different")):
            with self.assertRaises(Refused):
                self.lab.recover_audit(op)
            self.assertEqual(reserved,self.witness.pending)
        self.assertIsNone(self.lab.receipt(self.other.attempt_id))
        self.assertEqual(self.count("resolution_consumptions"),2)
        self.assertEqual(self.witness.actions,[])
