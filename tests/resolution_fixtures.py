"""Synthetic trust boundaries only. Nothing in this module ships with GateForge."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import hmac
import json
import secrets
from threading import RLock
import time

from gateforge.core.model_invocation import digest
from gateforge.core.resolution import Approval, NOT_SENT, RISK, TERMINAL, require
from gateforge.ops.resolution_lab import Submission


class Authorities:
    def __init__(self):
        self.keys = {k: secrets.token_bytes(32) for k in (
            "ATTEST_EVIDENCE", "SEAL_HISTORY", "ACCEPT_UNATTRIBUTED_RISK", "NEW_PROBE", "LIMIT_PROOF")}

    def sign(self, purpose, subject, *, issued=None, serial=None, ttl=180):
        now = int(time.time()) if issued is None else issued
        unsigned = Approval(purpose, serial or secrets.token_hex(32), subject,
                            digest(["fixture", purpose]), now, now+ttl, b"")
        tag = hmac.digest(self.keys[purpose], digest(unsigned.claims()).encode(), hashlib.sha256)
        return replace(unsigned, signature=tag)

    def verify(self, issuer, purpose, claims_ref, signature):
        if issuer != digest(["fixture", purpose]):
            return False
        return hmac.compare_digest(hmac.digest(self.keys[purpose], claims_ref.encode(), hashlib.sha256), signature)


class Witness:
    def __init__(self):
        self.lock = RLock()
        self.head = self.pending = self.last = None
        self.online = True
        self._old_controller = False
        self.generation = 1
        self.reserved_generation = None
        self.stops = {}
        self.recorded = {}
        self.confirmations = set()
        self.actions = []
        # Pinned independently of any submitted grant. No trust on first use.
        self.mappings = {digest("new"): ("a"*64, "b"*64, "new", digest("version"))}
        self.controllers = {}
        self.sessions = {}
        self.transitions = {}
        self.committed = {}
        self.replies = {}
        self.used_sessions = set()

    @contextmanager
    def session(self, plan, controller, deadline):
        with self.lock:
            keys = {plan.native, plan.runtime, plan.permit_serial, plan.limit_serial}
            require(self._intact() and plan.anchor not in self.stops, "WITNESS_UNAVAILABLE")
            require(all(not keys.intersection(other[0]) for other in self.sessions.values()), "SCOPE_BUSY")
            require(controller not in self.used_sessions, "SESSION_ENDED")
            require(self.mappings.get(plan.native) == (plan.workspace,plan.account,plan.runtime,plan.binary),
                    "UNTRUSTED_NATIVE")
            self.used_sessions.add(controller)
            self.sessions[controller] = (keys, plan, deadline, time.monotonic(), time.time())
        try:
            yield
        finally:
            with self.lock:
                self.sessions.pop(controller)


    def _held(self, controller, expected=None):
        if controller not in self.sessions:
            return False
        _, plan, deadline, tick, started = self.sessions[controller]
        return ((expected is None or expected == plan) and plan.anchor not in self.stops
                and self.generation == plan.generation and started <= time.time() < deadline
                and 0 <= time.monotonic()-tick < deadline-started
                and self.mappings.get(plan.native) == (plan.workspace, plan.account, plan.runtime, plan.binary))

    def reserve_step(self, plan, controller, head, operation, stage, deadline, peers):
        # A local state transition cannot substitute for a missing handoff.
        counts = {"REGISTERED":3, "PREPARED":3, "DISPATCHED":3, "PRIMARY":4, "HTTP":5,
                  "RESULT":8, "APPLIED":8, "UNKNOWN":6}
        with self.lock:
            previous = {"REGISTERED":None, "PREPARED":"REGISTERED", "DISPATCHED":"PREPARED",
                        "PRIMARY":"DISPATCHED", "HTTP":"PRIMARY", "RESULT":"HTTP",
                        "APPLIED":"RESULT", "UNKNOWN":"HTTP"}
            require(stage in previous and self.committed.get(controller) == previous[stage], "INVALID_STEP")
            trail = self.controllers.get(controller)
            require(self.current(plan.root, head) and self._held(controller, plan)
                    and time.time() < deadline and trail and trail[0] == plan.ref
                    and len(trail[1]) == counts[stage]
                    and self.mappings.get(plan.native) == (plan.workspace, plan.account, plan.runtime, plan.binary),
                    "CONTROL_LOST")
            require(all(self._held(peer) for peer in peers), "ORPHANED_PROBE")
            ticket = self.reserve(plan.root, head, operation, plan.generation)
            self.transitions[operation] = (controller, stage, peers)
            return ticket

    def simulate(self, plan, controller, head, purpose, deadline, peers):
        with self.lock:
            require(self._held(controller, plan)
                    and self.current(plan.root, head) and self.generation == plan.generation
                    and time.time() < deadline, "CONTROL_LOST")
            require(all(self._held(peer) for peer in peers), "ORPHANED_PROBE")
            stages = {"METADATA":None, "CATALOG":None, "QUOTA":None, "FIXED_TITLE":"DISPATCHED",
                      "PRIMARY":"PRIMARY", "HTTP":"HTTP", "READBACK":"HTTP", "REAPED":"HTTP"}
            require(purpose in stages and self.committed.get(controller) == stages[purpose], "WRONG_HANDOFF")
            scope = (plan.workspace, plan.account, plan.runtime, plan.binary)
            require(self.mappings.get(plan.native) == scope, "UNTRUSTED_NATIVE")
            order = ("METADATA", "CATALOG", "QUOTA", "FIXED_TITLE", "PRIMARY", "HTTP", "READBACK", "REAPED")
            previous = self.controllers.setdefault(controller, (plan.ref, []))
            require(previous[0] == plan.ref and len(previous[1]) < len(order)
                    and order[len(previous[1])] == purpose, "WRONG_HANDOFF")
            previous[1].append(purpose)
            self.actions.append((plan.rid, purpose))
            ref = digest(["handoff.v1", plan.ref, controller, head, purpose])
            if purpose == "HTTP":
                self.replies[controller] = {"title":"GateForge", "prompt":"Reply with OK only.", "result":"OK",
                                            "model":"opencode-go/deepseek-v4.1-flash", "variant":"high",
                                            "input":4, "output":1, "transport":ref, "plan":plan.ref, "native":plan.native}
            return ref

    def responses(self, plan, controller, transport):
        with self.lock:
            row = self.replies.get(controller)
            require(self._intact() and controller in self.sessions and row and row["transport"] == transport
                    and row["plan"] == plan.ref and plan.anchor not in self.stops, "CONTROL_LOST")
            return (dict(row),)

    @property
    def old_controller(self):
        return self._old_controller

    @old_controller.setter
    def old_controller(self, present):
        with self.lock:
            if present and not self._old_controller:
                # Seeing an old controller breaks continuity. Its disappearance
                # cannot reinstate a reservation from a previous generation.
                self.generation += 1
            self._old_controller = present

    def _intact(self):
        return (self.online and not self.old_controller and self.stops.keys() == self.recorded.keys()
                and self.reserved_generation == self.generation)

    def current(self, root, head):
        with self.lock:
            return self._intact() and self.pending is None and self.head == (root, head)

    def recoverable(self, root, operation):
        with self.lock:
            require(self._intact(), "WITNESS_UNAVAILABLE")
            candidate = self.pending or self.last
            require(candidate and candidate[0] == root and candidate[2] == operation, "WITNESS_CONFLICT")
            return candidate[1]

    def reserve(self, root, previous, operation, generation):
        with self.lock:
            require(self.online and self.stops.keys() == self.recorded.keys() and (self.head == (root, previous) or
                    (self.head is None and root == previous)), "WITNESS_UNAVAILABLE")
            require(not self.old_controller, "OLD_WRITER_NOT_EXCLUDED")
            require(self.head is None or self._intact(), "GENERATION_MISMATCH")
            expected = 0 if self.head is None else self.generation
            require(self.pending is None and generation == expected, "GENERATION_MISMATCH")
            self.reserved_generation = self.generation
            ticket = secrets.token_hex(32)
            self.pending = (root, ticket, operation)
            return ticket

    @contextmanager
    def protect(self, root, ticket, operation, generation):
        # This test-only mutex models a control plane that holds custody.
        # The callback reads memory only, never a service from a DB transaction.
        with self.lock:
            def valid():
                step = self.transitions.get(operation)
                return (self._intact() and self.pending == (root, ticket, operation)
                        and (not step or (self._held(step[0]) and all(self._held(peer) for peer in step[2])))
                        and generation == (0 if self.head is None else self.generation))
            require(valid(), "CUSTODY_LOST")
            yield valid

    def confirmed(self, root, ticket, operation, head):
        with self.lock:
            return self._intact() and (root, ticket, operation, head) in self.confirmations

    def commit(self, root, ticket, operation, head):
        with self.lock:
            require(self.online and self.stops.keys() == self.recorded.keys(), "WITNESS_UNAVAILABLE")
            require(not self.old_controller, "OLD_WRITER_NOT_EXCLUDED")
            require(self._intact(), "GENERATION_MISMATCH")
            if self.last == (root, ticket, operation, head):
                return head
            require(self.pending == (root, ticket, operation), "WITNESS_CONFLICT")
            self.pending = None
            self.head = (root, head)
            self.last = (root, ticket, operation, head)
            self.confirmations.add(self.last)
            if operation in self.transitions:
                controller, stage, _ = self.transitions[operation]
                self.committed[controller] = stage
            return head


    def settle_frozen(self, root, stopping, stop_ref, ticket, operation, head):
        with self.lock:
            require(self.online and not self.old_controller and self.generation == self.reserved_generation
                    and self.stops.get(stopping) == stop_ref and operation != stopping, "WITNESS_CONFLICT")
            if self.last == (root, ticket, operation, head):
                return head
            require(self.pending == (root, ticket, operation), "WITNESS_CONFLICT")
            self.pending = None
            self.head = (root, head)
            self.last = (root, ticket, operation, head)
            self.confirmations.add(self.last)
            return head

    def record_stop(self, root, operation, stop_ref, previous, head):
        with self.lock:
            require(self.online and self.stops.get(operation) == stop_ref, "WITNESS_CONFLICT")
            if operation in self.recorded:
                return self.recorded[operation]
            if self.pending and self.pending[2] == operation:
                self.pending = None
            else:
                require(self.head == (root, previous) or
                        (self.last and self.last[2] == operation and self.head == (root, self.last[3])),
                        "WITNESS_CONFLICT")
            self.head = (root, head)
            self.recorded[operation] = head
            return head

    def freeze(self, root, operation, stop_ref):
        with self.lock:
            require(self.online and self.head and self.head[0] == root, "WITNESS_UNAVAILABLE")
            return self.stops.setdefault(operation, stop_ref)


def manifest(target, start, end, *, decision=NOT_SENT, **changes):
    now = max(int(time.time()), end//1000)
    data = dict(schema="probe-evidence.v1", target=target, attribution="CONTINUOUS", execution="STOPPED",
                native_state="IDLE", custody="CLEAN_NATIVE", coverage="COMPLETE", remote_queue="SETTLED",
                billing="UNKNOWN", policy="CLEAR", generation=1, observed_at=now, expires_at=now+180,
                window_start_ms=start, window_end_ms=end,
                send={NOT_SENT:"NONE_CONFIRMED", TERMINAL:"ONE_CONFIRMED", RISK:"AT_MOST_ONE"}[decision],
                outcome={NOT_SENT:"NOT_RECEIVED", TERMINAL:"TERMINAL", RISK:"UNATTRIBUTED"}[decision])
    for k in ("origin", "session", "native", "provider", "transport", "isolation", "process"):
        data[k] = digest(["synthetic", target, k])
    data.update(changes)
    return json.dumps(data).encode()


def proposal(subject, authorities, decision=NOT_SENT, **changes):
    raw = manifest(subject.target_ref, subject.start_ms, subject.end_ms, decision=decision, **changes)
    attestation = authorities.sign("ATTEST_EVIDENCE", digest(json.loads(raw)))
    draft = Submission(subject, decision, raw, attestation, attestation)
    review = draft.review_ref()
    risk = authorities.sign("ACCEPT_UNATTRIBUTED_RISK", review) if decision == RISK else None
    return replace(draft, approval=authorities.sign("SEAL_HISTORY", review), risk=risk)


def paired(lab, keys, anchor, **changes):
    from gateforge.core.probe_plan import ProbePlan, PairedGrant
    facts = dict(root=lab._root_id, build=lab._build, anchor=anchor, project=digest("project"),
                 account="b"*64, workspace="a"*64, runtime="new", native=digest("new"), binary=digest("version"),
                 generation=1, cap=1, permit_serial=secrets.token_hex(32), limit_serial=secrets.token_hex(32))
    plan = ProbePlan(**{**facts, **changes})
    limit = keys.sign("LIMIT_PROOF", plan.ref, serial=plan.limit_serial)
    subject = digest([plan.ref, digest(limit.claims())])
    return PairedGrant(plan, keys.sign("NEW_PROBE", subject, serial=plan.permit_serial), limit)
