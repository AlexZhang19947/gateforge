"""Read and verify local history. Never infer a live grant from stored events."""
from gateforge.core.model_invocation import digest
from gateforge.core.resolution import DECISIONS, RISK, reference, require


def _event(previous, seq, operation, kind, proof, now):
    fields = (seq, previous, operation, kind, proof, now)
    return (*fields, digest(["audit.v1", *fields]))


def _seal_ref(db, operation):
    """Cover the disposition, all consumed approvals and the preserved facts."""
    resolution = db.execute("SELECT * FROM invocation_resolutions WHERE operation_ref=?", (operation,)).fetchone()
    require(resolution, "AUDIT_CONFLICT")
    grants = db.execute("SELECT * FROM resolution_consumptions WHERE operation_ref=? ORDER BY purpose",
                        (operation,)).fetchall()
    required = {"SEAL_HISTORY", "ATTEST_EVIDENCE"}
    if resolution["decision"] == RISK:
        required.add("ACCEPT_UNATTRIBUTED_RISK")
    require({g["purpose"] for g in grants} == required, "AUDIT_CONFLICT")
    rid = resolution["run_id"]
    from gateforge.core.invocation_facts import probe_lock_count
    require(not probe_lock_count(db, rid), "AUDIT_CONFLICT")
    facts = {}
    for table, key in (("runs", "run_id"), ("model_invocations", "attempt_id"),
                       ("events", "event_id"), ("wal_ops", "op_id")):
        facts[table] = [dict(r) for r in db.execute(
            f"SELECT * FROM {table} WHERE run_id=? ORDER BY {key}", (rid,))]
    return digest(["sealed.v1", dict(resolution), [dict(g) for g in grants], facts])


STAGES = ("REGISTERED", "PREPARED", "DISPATCHED", "PRIMARY", "HTTP_READY", "HTTP", "RESULT", "APPLIED")


def step_snapshot(db, rid):
    rows = {}
    for table, key in (("probe_grants", "run_id"), ("runs", "run_id"), ("model_invocations", "attempt_id"),
                       ("events", "event_id"), ("wal_ops", "op_id"), ("receipts", "receipt_id")):
        rows[table] = [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY {key}", (rid,))]
    return digest(["probe-step.v1", rows])


def _chain(db, root):
    events = list(db.execute("SELECT seq,previous_ref,operation_ref,kind,proof_ref,recorded_at,event_ref "
                             "FROM resolution_events ORDER BY seq"))
    require(events and events[0]["kind"] == "MIGRATED", "MISSING_MIGRATION")
    build, backup = db.execute("SELECT build_ref,backup_ref FROM resolution_root").fetchone()
    previous = root
    states = {}
    steps = {r["operation_ref"]: r for r in db.execute("SELECT * FROM probe_steps")}
    total = len(steps)
    last = {}
    high_water = 0
    for n, row in enumerate(events, 1):
        stamp = row["recorded_at"]
        require(type(stamp) is int and stamp >= high_water, "CLOCK_ROLLBACK")
        high_water = stamp
        require(tuple(row) == _event(previous, n, *tuple(row)[2:6]), "AUDIT_CONFLICT")
        op, kind = row["operation_ref"], row["kind"]
        proof = reference(row["proof_ref"])
        if kind == "MIGRATED":
            require(n == 1 and op == digest(["migrate.v2", root, build]) and proof == backup, "AUDIT_CONFLICT")
        elif kind == "SEALED":
            require(op not in states and events[n-2]["kind"] in ("CONFIRMED", "REVOKED", "CONFLICT")
                    and proof == _seal_ref(db, op), "AUDIT_CONFLICT")
        elif kind == "PROBE_STEP":
            step = steps.pop(op, None)
            require(step and op not in states and events[n-2]["kind"] in ("CONFIRMED", "REVOKED", "CONFLICT")
                    and proof == digest(dict(step)), "AUDIT_CONFLICT")
            rid = step["run_id"]
            prior = last.get(rid)
            index = STAGES.index(prior["stage"])+1 if prior and prior["stage"] in STAGES else 0
            require((index < len(STAGES) and step["stage"] == STAGES[index] and (index or not prior))
                    or (prior and prior["stage"] in ("HTTP_READY", "HTTP") and step["stage"] == "UNKNOWN")
                    or (prior and prior["stage"] == "HTTP_READY" and step["stage"] == "NOT_HANDED_OFF"),
                    "AUDIT_CONFLICT")
            last[rid] = step
        elif kind == "PENDING_CONFIRM":
            require(states.get(op) in ("SEALED", "MIGRATED", "PROBE_STEP")
                    and events[n-2]["operation_ref"] == op, "AUDIT_CONFLICT")
        elif kind == "CONFIRMED":
            prior = events[n-2]
            require(states.get(op) == "PENDING_CONFIRM" and prior["operation_ref"] == op
                    and proof == digest(["ack", op, prior["proof_ref"]]), "AUDIT_CONFLICT")
        else:
            require(kind in ("REVOKED", "CONFLICT") and states.get(op) in ("PENDING_CONFIRM", "CONFIRMED")
                    and op != events[0]["operation_ref"] and any(
                        e["kind"] == "SEALED" and e["operation_ref"] == op for e in events[:n-1]), "AUDIT_CONFLICT")
        states[op] = kind
        previous = row["event_ref"]
    require(not steps and set(last) == {r[0] for r in db.execute("SELECT run_id FROM probe_grants")},
            "AUDIT_CONFLICT")
    for rid, step in last.items():
        require(step["snapshot_ref"] == step_snapshot(db, rid), "AUDIT_CONFLICT")
    require(not set(states.values()).intersection({"MIGRATED", "SEALED", "PROBE_STEP"})
            and len(states)-1-total == db.execute("SELECT count(*) FROM invocation_resolutions").fetchone()[0],
            "AUDIT_CONFLICT")
    return events


AUDIT_COLUMNS = {
    "probe_grants": set(("run_id anchor plan_ref permit_ref limit_ref permit_serial limit_serial workspace "
                         "account native runtime cap generation controller").split()),
    "probe_steps": {"operation_ref", "run_id", "stage", "snapshot_ref"},
    "receipts": {"receipt_id", "run_id", "receipt_type", "payload_json", "candidate_id", "created_at"},
    "resolution_root": {"root_ref", "build_ref", "backup_ref"},
    "invocation_resolutions": set(("attempt_id request_id run_id operation_ref target_ref original_epoch "
                                   "sealed_epoch decision custody native_ref evidence_ref subject_ref generation "
                                   "committed_at").split()) | {""},
    "resolution_consumptions": {"serial", "purpose", "operation_ref", "claims_ref", "issuer_ref"},
    "resolution_events": {"seq", "previous_ref", "operation_ref", "kind", "proof_ref", "recorded_at", "event_ref"},
}


def sealed_index(db):
    roots = db.execute("SELECT root_ref FROM resolution_root").fetchall()
    require(len(roots) == 1, "AUDIT_CONFLICT")
    events = _chain(db, reference(roots[0][0]))
    latest = {e["operation_ref"]: e for e in events}
    result = {}
    for row in db.execute("SELECT * FROM invocation_resolutions"):
        require(row["decision"] in DECISIONS, "AUDIT_CONFLICT")
        rid = row["run_id"]
        fact = db.execute(
            "SELECT r.status,r.owner_epoch,m.owner_epoch,m.attempt_id,m.request_id,m.state,r.repo_id "
            "FROM runs r JOIN model_invocations m ON m.run_id=r.run_id WHERE r.run_id=?", (rid,)).fetchall()
        require(rid.startswith("probe_") and len(fact) == 1 and tuple(fact[0]) ==
                ("SEALED", row["original_epoch"]+1, row["original_epoch"], row["attempt_id"],
                 row["request_id"], "UNKNOWN", "synthetic:probe")
                and row["sealed_epoch"] == row["original_epoch"]+1 and rid not in result, "AUDIT_CONFLICT")
        event = latest[row["operation_ref"]]
        result[rid] = {
            "custody": row["custody"], "run_state": "SEALED", "resolution_state": row["decision"], "audit_state": event["kind"],
            "audit_ref": event["event_ref"], "action": "SEALED", "may_redispatch": False,
            "capacity_released": False, "capacity_held": True,
            "hold_reason": "LIVE_GUARANTEE_UNVERIFIED" if event["kind"] == "CONFIRMED" else event["kind"],
        }
    require(set(result) == {r[0] for r in db.execute("SELECT run_id FROM runs WHERE status='SEALED'")},
            "AUDIT_CONFLICT")
    return result


def static_index(db):
    """Confirmed history is not a live capacity permit."""
    result = sealed_index(db)
    for row in db.execute("""SELECT s.run_id,s.stage,e.kind,e.event_ref
        FROM probe_steps s JOIN resolution_events e ON e.operation_ref=s.operation_ref ORDER BY e.seq"""):
        rid, stage, kind, ref = row
        closed = stage == "APPLIED" and kind == "CONFIRMED"
        result[rid] = {
            "probe_stage": stage, "audit_state": kind, "audit_ref": ref,
            "capacity_held": not closed, "capacity_released": False, "may_redispatch": False,
            "action": "CLOSED" if closed else "MANUAL_REQUIRED",
            "hold_reason": None if closed else ("PENDING_CONFIRM" if kind == "PENDING_CONFIRM" else stage),
        }
        if stage in ("HTTP_READY", "HTTP", "UNKNOWN"):
            # A child can exit after handoff but before the HTTP step commits.
            result[rid]["transport_outcome"] = "UNKNOWN"
            result[rid]["hold_reason"] = "TRANSPORT_OUTCOME_UNKNOWN"
        elif stage == "NOT_HANDED_OFF":
            result[rid]["transport_outcome"] = stage
        elif stage in ("RESULT", "APPLIED"):
            result[rid]["transport_outcome"] = "RECEIPT_VERIFIED"
    return result
