"""Read-only consistency checks shared by admission and historical projections."""
from __future__ import annotations

import json
import re
import sqlite3

from gateforge.core.metering import unique_fields
from gateforge.core.model_invocation import FENCE, TERMINAL, TRANSITIONS, digest


def probe_lock_count(db, rid):
    # Driver rows use a per-controller owner, not the run ID itself.
    return db.execute("SELECT count(owner_run_id) FROM locks WHERE owner_run_id=? OR lock_key=?",
                      (rid, "drive:" + rid)).fetchone()[0]


def _complete_probe(conn, rid, epoch, aid, req, role, slot, ck):
    """The historical doctor only closed a verified single-step result."""
    if epoch != 1 or not re.fullmatch(r"probe_[a-f0-9]{64}", rid):
        return False
    run = conn.execute("SELECT repo_id,status,owner_epoch,phase,track,active_executor_pid,active_candidate_id,"
                       "external_pr_number,worktree_path,branch_name,round,pre_handoff_retries,phase_results_json "
                       "FROM runs WHERE run_id=?", (rid,)).fetchone()
    if (not run or tuple(run)[:-1] != ("synthetic:probe","COMPLETED",epoch,"IMPLEMENT","standard",
                                       None,None,None,None,None,0,0)
            or json.loads(run[-1], object_pairs_hook=unique_fields) != {}):
        return False
    if (conn.execute("SELECT count(run_id) FROM model_invocations WHERE run_id=?", (rid,)).fetchone()[0] != 1
            or conn.execute("SELECT 1 FROM wal_ops WHERE run_id=?", (rid,)).fetchone()
            or probe_lock_count(conn, rid)
            or conn.execute("SELECT 1 FROM domain_claims WHERE run_id=?", (rid,)).fetchone()
            or conn.execute("SELECT 1 FROM contracts WHERE run_id=?", (rid,)).fetchone()):
        return False
    events = [tuple(r) for r in conn.execute("SELECT owner_epoch,event_type FROM events "
                                           "WHERE run_id=? ORDER BY event_id", (rid,))]
    if events != [(epoch, kind) for kind in ("RUN_CREATED","MODEL_DISPATCHED","MODEL_RESULT","MODEL_APPLIED")]:
        return False
    created = conn.execute("SELECT payload_json FROM events WHERE run_id=? AND event_type='RUN_CREATED'",
                           (rid,)).fetchone()
    if json.loads(created[0], object_pairs_hook=unique_fields) != {
            "phase":"IMPLEMENT", "track":"standard", "status":"RUNNING"}:
        return False
    proof = ck["verification"]
    policy = slot["subscription_policy"]
    binding = ck["input"]["binding"]
    if (ck.get("diagnostic") or proof.get("diagnostic") or (proof.get("runtime") or {}).get("diagnostic")
            or proof.get("timed_out") or ck.get("timed_out")):
        return False
    if not (proof["invocation_id"] == aid and proof["request_id"] == req
            and proof["verified"] is True and proof["completed"] is True
            and proof["identity_status"] == "VERIFIED" and proof["declared_model"] == slot["model"]
            and proof["requested_variant"] == slot["effort"] and slot["provider_id"] == "opencode-go"
            and re.fullmatch("[a-f0-9]{64}", binding)):
        return False
    if proof["source"] == "simulated_probe":
        # A marker alone can never close a v1 row. Require the v2 grant,
        # immutable audit and the single matching simulated receipt.
        if conn.execute("PRAGMA user_version").fetchone()[0] != 2:
            return False
        grant = conn.execute("SELECT plan_ref FROM probe_grants WHERE run_id=?", (rid,)).fetchone()
        receipts = conn.execute("SELECT receipt_type,payload_json FROM receipts WHERE run_id=?", (rid,)).fetchall()
        return bool(grant and grant[0] == binding and len(receipts) == 1
                    and receipts[0][0] == "simulated_probe"
                    and json.loads(receipts[0][1], object_pairs_hook=unique_fields)["attempt_ref"] == digest(aid))
    from gateforge.adapters.base import EngineInvocationResult
    from gateforge.adapters.opencode_runtime import validate_steps
    runtime = proof["runtime"]
    from gateforge.core.probe_origin import _verify_policy
    _verify_policy(slot, role)
    project, raw = conn.execute("SELECT project_id,routing_snapshot_json FROM runs WHERE run_id=?",(rid,)).fetchone()
    route = json.loads(raw, object_pairs_hook=unique_fields)
    if (route.get("schema_version") != "routing_snapshot.v2" or route.get("track") != "standard"
            or route.get("switch_history") != [] or type(ck.get("started_ns")) is not int or ck["started_ns"] <= 0
            or type(ck.get("wall_ms")) is not int or ck["wall_ms"] < 0):
        return False
    dispatched = ck["started_ns"]//10**9
    expires = runtime.get("expires_at")
    if type(expires) is not int or not dispatched < expires <= dispatched + 86400:
        return False
    suffix = binding
    if "checked_at" in runtime:
        start = runtime["checked_at"]
        if type(start) is not int or not 0 < start <= dispatched < expires <= start + 86400:
            return False
        suffix = digest(["go-probe-v1",project,policy["account_ref"],policy["workspace_ref"],start])
    if rid != "probe_" + suffix:
        return False
    # Both supported native writers persist the single observed primary
    # finish. Meter deduplication preserves counts but never proves success.
    meter = proof.get("meter")
    if (not isinstance(meter, dict) or meter.get("schema") != "meter.v1"
            or meter.get("status") not in ("OBSERVED", "PARTIAL")
            or type(meter.get("duplicates")) is not int or meter["duplicates"] != 0):
        return False
    groups = meter.get("groups")
    if not isinstance(groups, dict) or set(groups) != {"primary"}:
        return False
    for counter in (meter, groups["primary"]):
        if not isinstance(counter, dict) or type(counter.get("steps")) is not int or counter["steps"] != 1:
            return False
    for counts in (proof.get("observed_events"), meter.get("events")):
        if (not isinstance(counts, dict) or "step_start" not in counts
                or any(type(v) is not int or v != (1 if k=="step_start" else 0) for k,v in counts.items())):
            return False
    steps = proof["native_steps"]
    if not isinstance(steps, list) or len(steps) != 1:
        return False
    for identity in (proof["session_id"], steps[0]["message_id"]):
        if not isinstance(identity, str) or not identity.strip():
            return False
    result = EngineInvocationResult(0, "", "", proof["declared_model"], proof["actual_model"],
                                    session_id=proof["session_id"], native_steps=tuple(steps))
    return (proof["source"] == "native_assistant_message" and proof["slot"] == role
            and proof["track"] == "standard" and runtime["mode"] == "probe"
            and runtime["service"] == "standalone" and runtime["binding"] == binding
            and all(runtime[k] == policy[k] for k in ("account_ref","workspace_ref"))
            and steps[0]["model"] == slot["model_id"] and steps[0]["provider"] == "opencode-go"
            and validate_steps(result, slot["model"], slot["effort"]) == "VERIFIED"
            and not conn.execute("SELECT 1 FROM receipts WHERE run_id=?", (rid,)).fetchone())


def conflicting_runs(conn):
    """Never infer release from a state column, a label, or missing allowance alone.

    Correlate the retained fence and event history before trusting any scope
    exclusion. Only live attempts and probe rows need a frozen-route check:
    ordinary closed work may since have switched pools.
    """
    conflicts = set()
    fences = {(rid, epoch, key): state for rid, epoch, key, state in conn.execute(
        "SELECT run_id,owner_epoch,idempotency_key,state FROM wal_ops WHERE op_type=?", (FENCE,))}
    paths = {}
    for rid, epoch, kind, payload in conn.execute(
            "SELECT run_id,owner_epoch,event_type,payload_json FROM events "
            "WHERE event_type GLOB 'MODEL_*' ORDER BY event_id"):
        try:
            data = json.loads(payload, object_pairs_hook=unique_fields)
            key = (rid, epoch, data["attempt_id"], data["request_id"])
            path = paths.setdefault(key, [])
            next_state = kind[6:]
            if next_state not in TRANSITIONS.get(path[-1] if path else "PREPARED", ()):
                conflicts.add(rid)
            else:
                path.append(next_state)
        except (TypeError, ValueError, KeyError, RecursionError):
            conflicts.add(rid)
    rows = conn.execute(
        "SELECT m.run_id,m.owner_epoch,m.attempt_id,m.request_id,m.phase,m.role,m.round,m.candidate,"
        "m.state,CAST(m.checkpoint AS BLOB),m.fingerprint,r.repo_id,r.branch_name,r.worktree_path,r.routing_snapshot_json "
        "FROM model_invocations m LEFT JOIN runs r ON r.run_id=m.run_id")
    for rid, epoch, aid, req, phase, role, n, candidate, state, raw, fp, repo, branch, work, route in rows:
        try:
            fence = fences.pop((rid, epoch, "model:" + aid), None)
            path = paths.pop((rid, epoch, aid, req), [])
            if (not repo or (path[-1] if path else "PREPARED") != state
                    or fence != (None if state in TERMINAL else "MANUAL_REQUIRED")):
                conflicts.add(rid)
            if state in TERMINAL and repo != "synthetic:probe" and not rid.startswith("probe_"):
                continue
            if repo == "synthetic:probe" and state == "APPLIED" and path != ["DISPATCHED", "RESULT", "APPLIED"]:
                conflicts.add(rid)
            cfg = json.loads(route, object_pairs_hook=unique_fields)
            ck = json.loads(raw, object_pairs_hook=unique_fields)
            expected = digest([rid, phase, role, n, candidate, len(cfg.get("switch_history", []))])
            if (req != expected or role not in ("slot:coder", "slot:auditor")
                    or fp != digest([cfg, repo, branch, work, ck["input"]])):
                conflicts.add(rid)
            slot = cfg["frozen_slots"][role]
            if state in TERMINAL and (state != "APPLIED" or phase != "IMPLEMENT" or n != 1 or candidate
                                      or not _complete_probe(conn, rid, epoch, aid, req, role, slot, ck)):
                conflicts.add(rid)
            policy = slot.get("subscription_policy")
            if policy and state != "PREPARED":
                for k in ("workspace_ref", "max_in_flight"):
                    if ck["allowance"][k] != policy[k] or type(ck["allowance"][k]) is not type(policy[k]):
                        conflicts.add(rid)
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError, sqlite3.Error):
            conflicts.add(rid)
    conflicts.update(k[0] for k in fences)
    conflicts.update(k[0] for k in paths)
    return conflicts
