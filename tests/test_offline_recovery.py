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
        # Computed independently from each archived _binding and _probe expression.
        self.clock = 1700000060
        vectors = {
            C8: ("98630465bcb4928b324d20bbb8427eb589a9ce261ba6950bf55217e32f5f1703",
                 "98630465bcb4928b324d20bbb8427eb589a9ce261ba6950bf55217e32f5f1703"),
            V769: ("4b44ebb03e717ce26950f6aa7ededd2c25de0a4f964c53c1da106b40a5abaae2",
                   "b9cb36f64e34d303f96a37a24d39ec418790c7a891fa22ab25c157b0a6c932e2"),
        }
        for revision in (C8, V769):
            with self.subTest(revision=revision):
                self.fresh()
                a = historical(self.lab, revision=revision, matches=1, neighbors=19)
                self.lab.migrate()
                subject = self.lab.review(a.attempt_id)
                self.assertEqual(subject.matches, 1)
                self.assertEqual((subject.binding, a.run_id[6:]), vectors[revision])
                self.assertEqual(subject.route_ref, "002b29889c528d8c34404b77ff1b144dedd298ca8e001cb6eca63b711344ac88")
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

    def test_r47_view_only_can_follow_handoff_with_same_identity(self):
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

    def test_r45_slot_and_route_rewrite_cannot_rebind_archived_origin(self):
        for revision in (C8,V769):
            for field in ("cap","slot","policy","version"):
                with self.subTest(revision=revision, field=field):
                    self.fresh()
                    old = historical(self.lab,revision=revision)
                    archive = self.witness.archive[self.lab._root_id,old.attempt_id]
                    route = old.store.get_run(old.run_id)["routing_snapshot"]
                    slot = route["frozen_slots"]["slot:coder"]
                    ck = old.read()[1]
                    if field == "cap":
                        slot["subscription_policy"]["max_in_flight"] = 2
                        ck["allowance"]["max_in_flight"] = 2
                    elif field == "slot":
                        slot["family"] = "other"
                    elif field == "policy":
                        slot["subscription_policy"]["min_remaining_pct"] = 9
                    else:
                        route["schema_version"] = "routing_snapshot.v1"
                    _, binding = archive.reconstruct(slot)
                    ck["input"]["binding"] = binding
                    with old.store.transaction() as db:
                        db.execute("UPDATE runs SET routing_snapshot_json=?", (json.dumps(route),))
                        db.execute("UPDATE model_invocations SET checkpoint=?, fingerprint=?",
                                   (json.dumps(ck), digest([route,"synthetic:probe",None,None,ck["input"]])))
                    self.lab.migrate()
                    with self.assertRaisesRegex(Refused,"FROZEN_ROUTE_MISMATCH"):
                        self.lab.review(old.attempt_id)
                    self.assertEqual(self.count("resolution_consumptions"),0)
                    self.assertIsNone(self.witness.pending)

    def test_r45_even_pinned_route_requires_complete_historical_policy(self):
        from gateforge.core.probe_origin import _verify_policy
        old = historical(self.lab)
        for field in ("min_remaining_pct","allow_paid_fallback","permission_profile","identity_policy",
                      "execution_policy","billing_policy"):
            slot = old.store.get_run(old.run_id)["routing_snapshot"]["frozen_slots"]["slot:coder"]
            if field == "min_remaining_pct":
                del slot["subscription_policy"][field]
            elif field == "allow_paid_fallback":
                slot["subscription_policy"][field] = True
            else:
                del slot[field]
            with self.subTest(field=field), self.assertRaisesRegex(Refused,"HISTORICAL_POLICY_INVALID"):
                _verify_policy(slot,"slot:coder")

    def test_r06_time_jump_during_approval_is_retained_before_preflight(self):
        grant = self.prepare()
        initial = self.clock
        samples = iter((initial, initial+200))
        with patch("time.time",side_effect=lambda:next(samples, initial+200)), self.assertRaises(Refused):
            rehearse(self.lab,grant)
        self.assertEqual(self.witness.floors[self.lab._root_id], initial+200)
        self.clock += 6
        with self.assertRaisesRegex(Refused,"CLOCK_ROLLBACK"):
            rehearse(self.lab,grant)
        self.assertEqual(self.count("probe_grants"),0)
        self.assertEqual(self.witness.actions,[])

    def test_r06_expiration_at_simulated_action_cannot_be_rolled_back(self):
        grant = self.prepare()
        simulate = self.witness.simulate
        original = self.clock

        def expire(*args):
            self.clock += 200
            return simulate(*args)
        with patch.object(self.witness,"simulate",side_effect=expire), self.assertRaises(Refused):
            rehearse(self.lab,grant)
        self.clock = original+2
        with self.assertRaisesRegex(Refused,"CLOCK_ROLLBACK"):
            rehearse(self.lab,grant)
        self.assertEqual(self.witness.actions,[])
        self.assertEqual(self.count("probe_grants"),0)

    def test_r44_r51_lost_http_confirmation_leaves_durable_unknown(self):
        for committed in (False,True):
            with self.subTest(committed=committed):
                self.fresh()
                grant = self.prepare()
                confirm = self.lab.confirm
                lost = []
                def interrupt(op):
                    with self.lab._transaction() as db:
                        stage = db.execute("SELECT stage FROM probe_steps WHERE operation_ref=?", (op,)).fetchone()[0]
                    if stage == "HTTP":
                        lost.append(op)
                        if committed:
                            confirm(op)
                        raise OSError("ack lost")
                    return confirm(op)
                with patch.object(self.lab,"confirm",side_effect=interrupt), self.assertRaises(OSError):
                    rehearse(self.lab,grant)
                self.assertEqual(len(lost),1)
                for _ in range(2):
                    status = probe_index(self.root)[0][grant.plan.rid]
                    self.assertEqual(status["transport_outcome"],"UNKNOWN")
                    self.assertTrue(status["capacity_held"])
                    with self.lab._transaction() as db:
                        row = db.execute("SELECT checkpoint FROM model_invocations WHERE run_id=?",
                                         (grant.plan.rid,)).fetchone()
                        self.assertEqual(json.loads(row[0])["transport_outcome"],"UNKNOWN")
                    confirm(lost[0])
                self.assertEqual(self.count("wal_ops"),2)
                self.assertEqual(self.count("probe_grants"),1)
                self.assertEqual(self.count("receipts"),0)
                with self.assertRaisesRegex(Refused,"SERIAL_USED"):
                    rehearse(self.lab,grant)
                self.assertEqual([x for _,x in self.witness.actions].count("HTTP"),1)

    def test_r47_last_control_point_requires_both_pins_even_after_restart(self):
        for point in ("METADATA","HTTP"):
            for missing in ("views", "sealed_views", "custody", "all"):
                with self.subTest(point=point,missing=missing):
                    self.fresh()
                    grant = self.prepare(sealed=True)
                    simulate = self.witness.simulate
                    seen = []
                    def lose(*args):
                        if args[3] == point:
                            seen.append(point)
                            for field in ("views","sealed_views","custody"):
                                if missing in (field,"all"):
                                    getattr(self.witness,field).clear()
                        return simulate(*args)
                    with patch.object(self.witness,"simulate",side_effect=lose), self.assertRaises(Refused):
                        rehearse(self.lab,grant)
                    self.assertEqual(seen,[point])
                    self.assertNotIn(point,[p for _,p in self.witness.actions])
                    self.assertNotIn("HTTP",[p for _,p in self.witness.actions])

    def test_r47_changed_credential_requires_current_principal_and_workspace(self):
        for mapping in ("missing","principal","workspace","revoked","valid"):
            with self.subTest(mapping=mapping):
                self.fresh()
                self.prepare(sealed=True)
                new = digest("second-credential")
                grant = paired(self.lab,self.keys,self.anchor,account=new)
                p = grant.plan
                self.witness.mappings[p.native] = (p.workspace,new,p.runtime,p.binary)
                if mapping != "missing":
                    self.witness.identities[new,p.workspace] = (
                        digest("other" if mapping == "principal" else "principal"),
                        digest("foreign") if mapping == "workspace" else p.workspace)
                if mapping == "revoked":
                    simulate = self.witness.simulate
                    def revoke(*args):
                        del self.witness.identities[new,p.workspace]
                        return simulate(*args)
                    self.witness.simulate = revoke
                with patch("gateforge.ops.inspection._native_evidence") as native_read:
                    if mapping == "valid":
                        self.assertEqual(rehearse(self.lab,grant)["state"],"APPLIED")
                        self.assertEqual([p for _,p in self.witness.actions].count("HTTP"),1)
                    else:
                        with self.assertRaises(Refused):
                            rehearse(self.lab,grant)
                        self.assertEqual(self.witness.actions,[])
                        self.assertEqual(self.count("probe_grants"),0)
                    native_read.assert_not_called()

    def test_r50_risk_serial_is_shared_in_both_directions(self):
        from gateforge.core.resolution import RISK
        grant = self.prepare(sibling=True)
        rehearse(self.lab,grant)
        req = proposal(self.lab.review(self.other.attempt_id),self.keys,RISK)
        with patch.object(self.witness,"reserve",wraps=self.witness.reserve) as reserve:
            for serial in (grant.permit.serial,grant.limit.serial):
                risk = self.keys.sign(req.risk.purpose,req.risk.subject,serial=serial)
                with self.assertRaisesRegex(Refused,"APPROVAL_ALREADY_USED"):
                    self.lab.seal(replace(req,risk=risk))
            reserve.assert_not_called()
        self.lab.seal(req)
        before = list(self.witness.actions)
        for key in ("permit_serial","limit_serial"):
            duplicate = paired(self.lab,self.keys,self.anchor,**{key:req.risk.serial})
            with self.assertRaisesRegex(Refused,"SERIAL_USED"):
                rehearse(self.lab,duplicate)
        self.assertEqual(self.witness.actions,before)
        self.assertIsNone(self.witness.pending)

    def test_r33_r52_unsealed_other_workspace_cannot_alias_native(self):
        grant = self.prepare(sibling=True)
        key = (self.lab._root_id,self.other.attempt_id)
        archive = self.witness.archive[key]
        overlap = paired(self.lab,self.keys,self.anchor,native=archive.view.native,runtime="aliased")
        p = overlap.plan
        self.witness.mappings[p.native] = (p.workspace,p.account,p.runtime,p.binary)
        with self.assertRaisesRegex(Refused,"NATIVE_SCOPE_CONFLICT"):
            rehearse(self.lab,overlap)
        self.witness.archive.pop(key)
        with self.assertRaisesRegex(Refused,"ORIGIN_UNVERIFIED"):
            rehearse(self.lab,grant)
        self.assertEqual(self.witness.actions,[])
        self.assertEqual(self.count("probe_grants"),0)
        self.witness.archive[key] = archive
        self.assertEqual(rehearse(self.lab,grant)["state"],"APPLIED")

    def test_r33_pending_sibling_view_changes_at_handoff(self):
        grant = self.prepare(sibling=True)
        real = self.witness.simulate
        def lose(*args):
            self.witness.views.pop((self.lab._root_id,self.other.attempt_id))
            return real(*args)
        with patch.object(self.witness,"simulate",side_effect=lose), self.assertRaisesRegex(Refused,"CONTROL_LOST"):
            rehearse(self.lab,grant)
        self.assertEqual(self.witness.actions,[])
        self.assertEqual(self.count("probe_grants"),0)
