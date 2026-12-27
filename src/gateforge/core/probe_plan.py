"""Typed, paired authorities and scope accounting for the offline rehearsal."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re

from gateforge.core.invocation_facts import conflicting_runs
from gateforge.core.metering import unique_fields
from gateforge.core.model_invocation import TERMINAL, digest
from gateforge.core.resolution import Approval, number, reference, require, validate_approval
from gateforge.core.resolution_audit import sealed_index


@dataclass(frozen=True)
class ProbePlan:
    root: str
    build: str
    anchor: str
    custody: str
    project: str
    workspace: str
    account: str
    native: str
    binary: str
    runtime: str
    generation: int
    cap: int
    permit_serial: str
    limit_serial: str

    @property
    def ref(self):
        return digest(["go-rehearsal.v1", asdict(self), "GO_HIGH", "FIXED_OK", "NO_BALANCE",
                       "NO_RECHARGE", "NO_FALLBACK", "USD", 0, 1])

    @property
    def rid(self):
        return "probe_" + digest(["single-use.v2", self.root, self.permit_serial])


@dataclass(frozen=True)
class PairedGrant:
    plan: ProbePlan
    permit: Approval
    limit: Approval

    def verify(self, lab, now):
        p = self.plan
        require(type(p) is ProbePlan and (p.root, p.build) == (lab._root_id, lab._build), "SCOPE_MISMATCH")
        for key, value in asdict(p).items():
            if key not in ("generation", "cap", "runtime", "custody"):
                reference(value)
        require(p.custody in ("CLEAN_NATIVE","SEALED_NATIVE") and number(p.generation) > 0 and 1 <= number(p.cap) <= 32
                and isinstance(p.runtime, str) and re.fullmatch("[a-z0-9_-]{1,64}", p.runtime))
        limit_ref = validate_approval(self.limit, "LIMIT_PROOF", p.ref, lab._verifier, now)
        validate_approval(self.permit, "NEW_PROBE", digest([p.ref, limit_ref]), lab._verifier, now)
        require(self.permit.serial == p.permit_serial != p.limit_serial == self.limit.serial
                and self.permit.issuer != self.limit.issuer, "PAIR_MISMATCH")
        return min(self.permit.expires_at, self.limit.expires_at)

    def identity(self):
        return digest([self.plan.ref, self.permit.claims(), self.limit.claims()])


def _policy(slot):
    policy = slot["subscription_policy"]
    reference(policy["workspace_ref"])
    reference(policy["account_ref"])
    require(re.fullmatch("[a-z0-9_-]{1,64}", policy["runtime_id"])
            and 1 <= number(policy["max_in_flight"]) <= 32, "INVALID_SCOPE")
    return policy


def require_unused(db, serials, reason="SERIAL_USED"):
    """All five purposes share a serial namespace, in both directions."""
    for serial in serials:
        used = db.execute(
            "SELECT 1 FROM resolution_consumptions WHERE serial=? UNION ALL "
            "SELECT 1 FROM probe_grants WHERE permit_serial=? OR limit_serial=? LIMIT 1",
            (serial, serial, serial)).fetchone()
        require(not used, reason)


def eligible(db, grant, controller, previous):
    """Only this transaction's exact controller may exclude its own live row."""
    p = grant.plan
    require(not conflicting_runs(db), "INCONSISTENT_HISTORY")
    seals = sealed_index(db)
    anchor = db.execute("SELECT * FROM invocation_resolutions WHERE operation_ref=?", (p.anchor,)).fetchone()
    require(anchor and seals[anchor["run_id"]]["audit_state"] == "CONFIRMED"
            and anchor["custody"] == p.custody and anchor["generation"] == p.generation, "ANCHOR_UNAVAILABLE")
    require(min(grant.limit.issued_at, grant.permit.issued_at) > anchor["committed_at"], "OLD_AUTHORITY")
    serials = (p.permit_serial, p.limit_serial)
    if not previous:
        require_unused(db, serials)
    peers = set()
    cap, owned, matched = p.cap, False, False
    rows = db.execute("""
        SELECT r.run_id,r.repo_id,r.routing_snapshot_json,m.role,m.state,r.project_id
        FROM runs r LEFT JOIN model_invocations m ON m.run_id=r.run_id
        WHERE r.repo_id='synthetic:probe' OR substr(r.run_id,1,6)='probe_'
           OR m.state IN ('DISPATCHED','UNKNOWN')""")
    for rid, repo, raw, role, state, project in rows:
        if state in TERMINAL:
            continue
        try:
            slots = json.loads(raw, object_pairs_hook=unique_fields)["frozen_slots"]
            candidates = [slots[role]] if role else list(slots.values())
            require(candidates, "INVALID_SCOPE")
            if repo != "synthetic:probe" and not rid.startswith("probe_") and role:
                slot = candidates[0]
                from gateforge.routing.quota import independent_slot
                if independent_slot(slot):
                    payload = db.execute("SELECT checkpoint FROM model_invocations WHERE run_id=? "
                                         "AND state IN ('DISPATCHED','UNKNOWN')", (rid,)).fetchall()
                    if len(payload) == 1 and json.loads(payload[0][0], object_pairs_hook=unique_fields).get("allowance") is None:
                        continue
            policies = [_policy(s) for s in candidates]
        except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
            require(False, "INVALID_SCOPE")
        row = db.execute("SELECT * FROM probe_grants WHERE run_id=?", (rid,)).fetchone()
        historical = db.execute("SELECT native_ref,custody FROM invocation_resolutions WHERE run_id=?",
                                (rid,)).fetchone()
        if historical and historical["native_ref"] == p.native:
            require(rid == anchor["run_id"] and historical["custody"] == "CLEAN_NATIVE", "NATIVE_SCOPE_CONFLICT")
        if rid == anchor["run_id"]:
            policy = policies[0]
            # B can rotate credentials only with continuous, independent
            # principal mapping at each witness handoff. A retains the exact ID.
            require(policy["workspace_ref"] == p.workspace and
                    ((anchor["custody"] == "CLEAN_NATIVE" and policy["account_ref"] == p.account)
                     or (anchor["custody"] == "SEALED_NATIVE" and policy["runtime_id"] != p.runtime
                         and anchor["native_ref"] != p.native)), "SCOPE_MISMATCH")
            cap = min(cap, policy["max_in_flight"])
            matched = True
        if rid == p.rid:
            require(previous and row and row["controller"] == controller and row["plan_ref"] == p.ref,
                    "CONTROLLER_MISMATCH")
            latest = db.execute(
                "SELECT s.stage,e.kind FROM probe_steps s JOIN resolution_events e "
                "ON e.operation_ref=s.operation_ref WHERE s.run_id=? ORDER BY e.seq DESC LIMIT 1", (rid,)).fetchone()
            require(latest and tuple(latest) == (previous, "CONFIRMED"), "STALE_AUTHORITY")
            owned = True
            continue
        for policy in policies:
            same_native = policy["runtime_id"] == p.runtime or (row and row["native"] == p.native)
            if policy["workspace_ref"] != p.workspace:
                require(not same_native, "NATIVE_SCOPE_CONFLICT")
                continue
            # Other unresolved rows never acquire an exemption through this seal.
            if rid == anchor["run_id"]:
                continue
            require(policy["account_ref"] == p.account, "SCOPE_MISMATCH")
            require(row and not same_native and state != "UNKNOWN", "SCOPE_HELD")
            cap = min(cap, policy["max_in_flight"])
            peers.add(row['controller'])
    require(matched and owned == bool(previous), "CONTROLLER_MISMATCH")
    require(len(peers) < cap, "CAPACITY_FULL")
    return frozenset(peers)
