"""Read-only consistency checks shared by admission and historical projections."""
from __future__ import annotations

import json

from gateforge.core.metering import unique_fields
from gateforge.core.model_invocation import FENCE, TERMINAL, TRANSITIONS, digest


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
        "m.state,m.checkpoint,m.fingerprint,r.repo_id,r.branch_name,r.worktree_path,r.routing_snapshot_json "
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
            policy = cfg["frozen_slots"][role].get("subscription_policy")
            if policy and state != "PREPARED":
                for k in ("workspace_ref", "max_in_flight"):
                    if ck["allowance"][k] != policy[k] or type(ck["allowance"][k]) is not type(policy[k]):
                        conflicts.add(rid)
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
            conflicts.add(rid)
    conflicts.update(k[0] for k in fences)
    conflicts.update(k[0] for k in paths)
    return conflicts
