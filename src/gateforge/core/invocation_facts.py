"""Read-only consistency checks shared by admission and historical projections."""
from __future__ import annotations

import json

from gateforge.core.metering import unique_fields
from gateforge.core.model_invocation import FENCE, TERMINAL, digest


def conflicting_runs(conn):
    """Never infer release from a state column, a label, or missing allowance alone.

    Correlate the retained fence and event history before trusting any scope
    exclusion. Only live attempts and probe rows need a frozen-route check:
    ordinary closed work may since have switched pools.
    """
    conflicts = set()
    fences = {(rid, epoch, key): state for rid, epoch, key, state in conn.execute(
        "SELECT run_id,owner_epoch,idempotency_key,state FROM wal_ops WHERE op_type=?", (FENCE,))}
    last = {}
    for rid, epoch, kind, payload in conn.execute(
            "SELECT run_id,owner_epoch,event_type,payload_json FROM events "
            "WHERE event_type GLOB 'MODEL_*' ORDER BY event_id"):
        try:
            data = json.loads(payload, object_pairs_hook=unique_fields)
            key = (rid, epoch, data["attempt_id"], data["request_id"])
            if last.get(key) in (*TERMINAL, "UNKNOWN"):
                conflicts.add(rid)
            last[key] = kind[6:]
        except (TypeError, ValueError, KeyError, RecursionError):
            conflicts.add(rid)
    rows = conn.execute(
        "SELECT m.run_id,m.owner_epoch,m.attempt_id,m.request_id,m.phase,m.role,m.round,m.candidate,"
        "m.state,m.checkpoint,m.fingerprint,r.repo_id,r.branch_name,r.worktree_path,r.routing_snapshot_json "
        "FROM model_invocations m LEFT JOIN runs r ON r.run_id=m.run_id")
    for rid, epoch, aid, req, phase, role, n, candidate, state, raw, fp, repo, branch, work, route in rows:
        try:
            fence = fences.pop((rid, epoch, "model:" + aid), None)
            event = last.pop((rid, epoch, aid, req), None)
            if (not repo or (event != (None if state == "PREPARED" else state))
                    or fence != (None if state in TERMINAL else "MANUAL_REQUIRED")):
                conflicts.add(rid)
            if state in TERMINAL and repo != "synthetic:probe" and not rid.startswith("probe_"):
                continue
            cfg = json.loads(route, object_pairs_hook=unique_fields)
            ck = json.loads(raw, object_pairs_hook=unique_fields)
            expected = digest([rid, phase, role, n, candidate, len(cfg.get("switch_history", []))])
            if (req != expected or role not in ("slot:coder", "slot:auditor")
                    or fp != digest([cfg, repo, branch, work, ck["input"]])):
                conflicts.add(rid)
            policy = cfg["frozen_slots"][role].get("subscription_policy")
            if policy and state != "PREPARED":
                for k in ("workspace_ref", "max_in_flight"):
                    if ck["allowance"][k] != policy[k] or type(ck["allowance"][k]) is not type(policy[k]):
                        conflicts.add(rid)
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
            conflicts.add(rid)
    conflicts.update(k[0] for k in fences)
    conflicts.update(k[0] for k in last)
    return conflicts
