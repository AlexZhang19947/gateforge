"""Offline-only C0–C5 protocol. No executable, provider, network or credential input."""
from __future__ import annotations

import json
import secrets
import time

from gateforge.adapters.opencode_cli import GO_TITLE
from gateforge.core.model_invocation import FENCE, digest
from gateforge.core.probe_plan import PairedGrant, eligible
from gateforge.core.resolution import reference, require
from gateforge.core.resolution_audit import STAGES, _chain, _event, step_snapshot
from gateforge.core.store import utc_now_iso
from gateforge.ops.resolution_lab import OfflineLedger, _append

_ROLE = "slot:coder"
_MODEL = "opencode-go/deepseek-v4.1-flash"


def _register(db, grant, controller, now):
    p = grant.plan
    slot = {"model": _MODEL, "provider_id": "opencode-go", "model_id": _MODEL.split("/")[1], "effort": "high",
            "subscription_policy": {"runtime_id": p.runtime, "workspace_ref": p.workspace,
                                    "account_ref": p.account, "max_in_flight": p.cap}}
    route = json.dumps({"frozen_slots": {_ROLE: slot}}, sort_keys=True)
    db.execute("INSERT INTO runs(run_id,project_id,repo_id,phase,status,track,routing_snapshot_json,created_at,"
               "updated_at) VALUES (?,?,'synthetic:probe','IMPLEMENT','RUNNING','standard',?,?,?)",
               (p.rid, p.project, route, now, now))
    db.execute("INSERT INTO events(run_id,owner_epoch,event_type,payload_json,created_at) "
               "VALUES (?,1,'RUN_CREATED',?,?)",
               (p.rid, json.dumps({"phase":"IMPLEMENT","track":"standard","status":"RUNNING"}), now))
    db.execute("INSERT INTO probe_grants VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (p.rid, p.anchor, p.ref, digest(grant.permit.claims()), digest(grant.limit.claims()),
                p.permit_serial, p.limit_serial, p.workspace, p.account, p.native, p.runtime,
                p.cap, p.generation, controller))


def _prepare(db, p, now):
    route = json.loads(db.execute("SELECT routing_snapshot_json FROM runs WHERE run_id=?", (p.rid,)).fetchone()[0])
    inputs = {"binding": p.ref}
    request = digest([p.rid, "IMPLEMENT", _ROLE, 1, "", 0])
    aid = secrets.token_hex(16)
    fingerprint = digest([route, "synthetic:probe", None, None, inputs])
    db.execute("INSERT INTO model_invocations(request_id,attempt_id,run_id,owner_epoch,phase,role,round,candidate,"
               "fingerprint,state,checkpoint,updated_at) VALUES (?,?,?,1,'IMPLEMENT',?,1,'',?,'PREPARED',?,?)",
               (request, aid, p.rid, _ROLE, fingerprint, json.dumps({"input": inputs}), now))
    db.execute("INSERT INTO wal_ops(run_id,owner_epoch,op_type,idempotency_key,state,request_json,created_at,"
               "updated_at) VALUES (?,1,?,?,'MANUAL_REQUIRED','{}',?,?)", (p.rid, FENCE, "model:"+aid, now, now))


def _verified_response(plan, transport, replies):
    """Accept only one distinct synthetic primary receipt for this transport."""
    require(type(replies) is tuple and 1 <= len(replies) <= 2, "MISSING_RECEIPT")
    row = replies[0]
    expected = {"plan":plan.ref, "transport":transport, "native":plan.native, "title":GO_TITLE,
                "model":_MODEL, "variant":"high", "result":"OK", "prompt":"Reply with OK only."}
    require(type(row) is dict and row.keys() == expected.keys() | {"input", "output"}
            and all(row[k] == v for k, v in expected.items())
            and all(type(row[k]) is int and 0 < row[k] < 2**31 for k in ("input","output"))
            and all(type(r) is dict and digest(r) == digest(row) for r in replies), "INVALID_RECEIPT")
    return {"receipt_ref":digest(row), "tokens":{"input":row["input"], "output":row["output"]}}


def _advance(db, p, stage, now, response):
    if stage in ("PRIMARY", "HTTP"):
        return  # Distinct handoffs, not extra model invocations.
    before = {"DISPATCHED": "PREPARED", "RESULT": "DISPATCHED", "UNKNOWN": "DISPATCHED", "APPLIED": "RESULT"}
    row = db.execute("SELECT * FROM model_invocations WHERE run_id=?", (p.rid,)).fetchone()
    require(row and row["state"] == before[stage], "INVALID_STEP")
    data = json.loads(row["checkpoint"])
    aid, request = row["attempt_id"], row["request_id"]
    if stage == "DISPATCHED":
        data.update(started_ns=time.time_ns(), allowance={"workspace_ref": p.workspace, "max_in_flight": p.cap})
    elif stage in ("RESULT", "UNKNOWN"):
        data["wall_ms"] = (time.time_ns()-data["started_ns"]) // 1_000_000
        if stage == "RESULT":
            require(response, "MISSING_RECEIPT")
            data["verification"] = {"invocation_id": aid, "request_id": request, "declared_model": _MODEL,
                                    "requested_variant": "high", "identity_status": "VERIFIED", "verified": True,
                                    "completed": True, "source": "simulated_probe",
                                    "meter": {"schema": "meter.v1", "status": "OBSERVED", "steps": 1,
                                              "tokens": response["tokens"]}}
    else:
        require(db.execute("DELETE FROM wal_ops WHERE run_id=? AND op_type=? AND idempotency_key=? "
                           "AND state='MANUAL_REQUIRED'", (p.rid, FENCE, "model:"+aid)).rowcount == 1)
        db.execute("INSERT INTO receipts(run_id,receipt_type,payload_json,created_at) VALUES (?,?,?,?)",
                   (p.rid, "simulated_probe", json.dumps({"attempt_ref": digest(aid), "receipt_ref":response["receipt_ref"]}), now))
    require(db.execute("UPDATE model_invocations SET state=?,checkpoint=?,updated_at=? WHERE attempt_id=? "
                       "AND state=? AND owner_epoch=1", (stage, json.dumps(data), now, aid, before[stage])).rowcount == 1)
    db.execute("INSERT INTO events(run_id,owner_epoch,event_type,payload_json,created_at) VALUES (?,1,?,?,?)",
               (p.rid, "MODEL_"+stage, json.dumps({"attempt_id": aid, "request_id": request}), now))


class _Controller:
    def __init__(self, lab, grant):
        require(type(lab) is OfflineLedger and type(grant) is PairedGrant)
        self.lab, self.grant = lab, grant
        self.controller = secrets.token_hex(32)
        self.started, self.tick = time.time(), time.monotonic()
        self.deadline = grant.verify(lab, int(self.started))
        self.previous = None
        self.response = self.transport = None

    def _fresh(self):
        require(self.started <= time.time() < self.deadline
                and 0 <= time.monotonic()-self.tick < self.deadline-self.started, "APPROVAL_EXPIRED")

    def _state(self, db):
        head = _chain(db, self.lab._root_id)[-1]
        peers = eligible(db, self.grant, self.controller, self.previous)
        self._fresh()
        return head, peers

    def _head(self):
        with self.lab._transaction() as db:
            head, peers = self._state(db)
        self.lab._check_head([head])
        return head, peers

    def handoff(self, purpose):
        # Only the independent simulation witness can acknowledge a handoff.
        # Receipt of permission and the simulated action are indivisible.
        with self.lab._step:
            expected = {"METADATA":None, "CATALOG":None, "QUOTA":None, "FIXED_TITLE":"DISPATCHED",
                        "PRIMARY":"PRIMARY", "HTTP":"HTTP", "READBACK":"HTTP", "REAPED":"HTTP"}
            require(purpose in expected and self.previous == expected[purpose], "WRONG_HANDOFF")
            head, peers = self._head()
            self._fresh()
            p = self.grant.plan
            receipt = self.lab._witness.simulate(p, self.controller, head["event_ref"], purpose, self.deadline, peers)
            require(receipt == digest(["handoff.v1", p.ref, self.controller, head["event_ref"], purpose]),
                    "HANDOFF_REFUSED")
            if purpose == "HTTP":
                self.transport = receipt
            if purpose == "READBACK":
                replies = self.lab._witness.responses(p, self.controller, reference(self.transport))
                self.response = _verified_response(p, self.transport, replies)

    def transition(self, stage):
        p, lab = self.grant.plan, self.lab
        with lab._step:
            expected = dict(zip(STAGES, (None, *STAGES)))
            expected["UNKNOWN"] = "HTTP"
            require(stage in expected and expected[stage] == self.previous, "INVALID_STEP")
            if stage in ("RESULT", "APPLIED"):
                require(self.response, "MISSING_RECEIPT")
            head, peers = self._head()
            op = digest(["step.v1", self.grant.identity(), self.controller, stage, head["event_ref"]])
            ticket = reference(lab._witness.reserve_step(p, self.controller, head["event_ref"], op,
                                                         stage, self.deadline, peers))
            with lab._protected_transaction(ticket, op, p.generation) as db:
                require(self._state(db) == (head, peers), "STALE_AUTHORITY")
                now = utc_now_iso()
                if stage == "REGISTERED":
                    _register(db, self.grant, self.controller, now)
                elif stage == "PREPARED":
                    _prepare(db, p, now)
                else:
                    _advance(db, p, stage, now, self.response)
                step = dict(operation_ref=op, run_id=p.rid, stage=stage, snapshot_ref=step_snapshot(db, p.rid))
                db.execute("INSERT INTO probe_steps VALUES (:operation_ref,:run_id,:stage,:snapshot_ref)", step)
                stamp = int(time.time())
                event = _event(head["event_ref"], head["seq"]+1, op, "PROBE_STEP", digest(step), stamp)
                _append(db, event)
                _append(db, _event(event[-1], event[0]+1, op, "PENDING_CONFIRM", ticket, stamp))
                _chain(db, p.root)
                self._fresh()
            lab.confirm(op)
            self.previous = stage


def rehearse(lab: OfflineLedger, grant: PairedGrant, *, outcome="OK"):
    """Run one fixed synthetic scenario. No resume entry for a past controller."""
    require(outcome in ("OK", "UNKNOWN"))
    control = _Controller(lab, grant)
    control._head()
    with lab._witness.session(grant.plan, control.controller, control.deadline):
        return _run(control, outcome)


def _run(control, outcome):
    grant = control.grant
    for action in ("METADATA", "CATALOG", "QUOTA"):
        control.handoff(action)
    for stage in STAGES:
        control.transition(stage)
        if stage == "DISPATCHED":
            control.handoff("FIXED_TITLE")
        if stage in ("PRIMARY", "HTTP"):
            control.handoff(stage)
        if stage == "HTTP":
            if outcome == "UNKNOWN":
                control.transition("UNKNOWN")
                break
            control.handoff("READBACK")
            control.handoff("REAPED")
    return {"simulation": True, "run_ref": digest(grant.plan.rid), "state": control.previous,
            "may_redispatch": False, "incremental_cash_usd": None}
