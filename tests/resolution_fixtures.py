"""Synthetic trust boundaries only. Nothing in this module ships with GateForge."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import hmac
import json
import secrets
from threading import Lock
import time

from gateforge.core.model_invocation import digest
from gateforge.core.resolution import Approval, NOT_SENT, RISK, TERMINAL, require
from gateforge.ops.resolution_lab import Submission


class Authorities:
    def __init__(self):
        self.keys = {k: secrets.token_bytes(32) for k in (
            "ATTEST_EVIDENCE", "SEAL_HISTORY", "ACCEPT_UNATTRIBUTED_RISK", "NEW_PROBE")}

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
        self.lock = Lock()
        self.head = self.pending = self.last = None
        self.online = True
        self.old_controller = False
        self.generation = 1
        self.reserved_generation = None
        self.stops = {}
        self.confirmations = set()

    def current(self, root, head):
        with self.lock:
            return self.online and not self.stops and self.pending is None and self.head == (root, head) \
                and self.reserved_generation == self.generation

    def reserve(self, root, previous, operation, generation):
        with self.lock:
            require(self.online and not self.stops and (self.head == (root, previous) or
                    (self.head is None and root == previous)), "WITNESS_UNAVAILABLE")
            require(not self.old_controller, "OLD_WRITER_NOT_EXCLUDED")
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
                return (self.online and not self.old_controller and not self.stops
                        and self.pending == (root, ticket, operation)
                        and self.generation == self.reserved_generation
                        and generation == (0 if self.head is None else self.generation))
            require(valid(), "CUSTODY_LOST")
            yield valid

    def confirmed(self, root, ticket, operation, head):
        with self.lock:
            return (self.online and not self.stops
                    and (root, ticket, operation, head) in self.confirmations)

    def commit(self, root, ticket, operation, head):
        with self.lock:
            require(self.online and not self.stops, "WITNESS_UNAVAILABLE")
            require(self.reserved_generation == self.generation, "GENERATION_MISMATCH")
            if self.last == (root, ticket, operation, head):
                return head
            require(self.pending == (root, ticket, operation), "WITNESS_CONFLICT")
            self.pending = None
            self.head = (root, head)
            self.last = (root, ticket, operation, head)
            self.confirmations.add(self.last)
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
