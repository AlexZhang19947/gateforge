"""Offline invocation evidence. No grant, mutation, native client or provider access."""
from __future__ import annotations

from contextlib import contextmanager
import json
import hashlib
import os
import re
import sqlite3
from pathlib import Path

from gateforge.core.invocation_facts import conflicting_runs, probe_lock_count
from gateforge.core.metering import diagnostic, integer, unique_fields
from gateforge.core.model_invocation import FENCE, TERMINAL, digest
from gateforge.core.native_snapshot import NATIVE_TABLES, native_hazards
from gateforge.core.snapshot import UnstableSnapshot, local_file, snapshot

_LEDGER = {
    "runs": {"run_id", "owner_epoch", "repo_id", "branch_name", "worktree_path",
             "routing_snapshot_json", "project_id", "active_executor_pid", "active_candidate_id", "external_pr_number"},
    "model_invocations": {"run_id", "attempt_id", "request_id", "owner_epoch", "phase", "role",
                          "round", "candidate", "state", "fingerprint", "checkpoint"},
    "wal_ops": {"run_id", "op_type", "idempotency_key", "owner_epoch", "state"},
    "events": {"run_id", "owner_epoch", "event_type", "payload_json", "event_id"},
    "receipts": {"run_id"}, "contracts": {"run_id"},
    "locks": {"owner_run_id", "lock_key"},
    "domain_claims": {"run_id"},
}
_TABLES = {
    **_LEDGER,
    "runs": _LEDGER["runs"] | {"phase", "status", "track", "phase_results_json", "created_at", "updated_at",
                              "round", "pre_handoff_retries", "task_kind"},
    "wal_ops": _LEDGER["wal_ops"] | {"op_id", "request_json", "result_json", "error_text",
                                    "created_at", "updated_at"},
    "model_invocations": _LEDGER["model_invocations"] | {"updated_at"},
    "events": _LEDGER["events"] | {"created_at"},
}


_STATES = (*TERMINAL, "PREPARED", "DISPATCHED", "UNKNOWN", "RESULT",
           "COMMITTING", "COMMITTED", "CHECKING", "CHECKED")
_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError)


@contextmanager
def ledger_snapshot(path, *, legacy=False, details=False):
    from gateforge.core.resolution_audit import AUDIT_COLUMNS, static_index
    versions = (0, 1, 2) if legacy else (1, 2)
    tables = {**_TABLES, "receipts": AUDIT_COLUMNS["receipts"]} if details else _TABLES
    with snapshot(path, tables, version=versions, extensions={2: AUDIT_COLUMNS}) as (db, version):
        seals = static_index(db) if version == 2 else {}
        if seals and seals.keys() & conflicting_runs(db):
            raise UnstableSnapshot
        yield db, seals


def _json(raw):
    obj = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(obj, dict):
        raise UnstableSnapshot
    return obj


def _count(db, query, *args):
    return db.execute(query, args).fetchone()[0]


def _native_evidence(db, slot):
    # Inspect only the dedicated, single-session layout. Never choose a
    # convenient "latest" session or follow an ID into a personal database.
    rows = db.execute("SELECT id,version,parent_id,time_suspended,time_busy,time_idle,"
                      "resume_attempts,doorbell,model FROM session_v2 LIMIT 2").fetchall()
    activity = native_hazards(db)
    if len(rows) != 1 or activity["children"]:
        return {**activity, "status": "AMBIGUOUS", "claim": "PRESENT" if activity["claims"] else "UNKNOWN"}
    row = rows[0]
    if row["version"] != "2.6.7":
        return {**activity, "status": "UNSUPPORTED_VERSION", "claim": "UNKNOWN"}
    sid = row["id"]
    if not sid or row["doorbell"] not in (0, 1) or integer(row["resume_attempts"]) is None:
        raise UnstableSnapshot
    model = _json(row["model"])
    matches = (model.get("providerID") == slot.get("provider_id") == "opencode-go"
               and bool(slot.get("model_id")) and model.get("id") == slot["model_id"]
               and bool(slot.get("effort")) and model.get("variant") == slot["effort"])
    claimed = row["time_suspended"] is not None
    return {
        "status": "OBSERVED", "claim": "PRESENT" if claimed else "NOT_OBSERVED",
        "model_matches": matches, "attribution": "UNVERIFIED", "resume_attempts": row["resume_attempts"],
        "wake_pending": bool(row["doorbell"]), "busy_recorded": row["time_busy"] is not None,
        "idle_recorded": row["time_idle"] is not None, **activity,
        "assistant_messages": _count(db, "SELECT count(session_id) FROM session_message "
                                         "WHERE session_id=? AND type='assistant'", sid),
    }


def _ledger_evidence(db, key, seals=None):
    if not re.fullmatch("[0-9a-f]{32}|[0-9a-f]{64}", key):
        return None
    if len(key) == 64:
        matches = [r[0] for r in db.execute("SELECT attempt_id FROM model_invocations") if digest(r[0]) == key]
        if len(matches) != 1:
            return None
        key = matches[0]
    rows = db.execute(
        "SELECT m.attempt_id,m.request_id,m.run_id,m.owner_epoch,m.phase,m.role,m.round,m.candidate,"
        "m.fingerprint,m.state,m.checkpoint,r.owner_epoch AS epoch,r.repo_id,r.branch_name,r.worktree_path,"
        "r.active_candidate_id,r.external_pr_number,"
        "r.routing_snapshot_json,r.project_id,r.active_executor_pid FROM model_invocations m "
        "JOIN runs r ON r.run_id=m.run_id WHERE m.attempt_id=? LIMIT 2", (key,)).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0]["state"] not in _STATES:
        raise UnstableSnapshot
    row = rows[0]
    rid, state = row["run_id"], row["state"]
    seal = (seals or {}).get(rid, {})
    route, checkpoint = _json(row["routing_snapshot_json"]), _json(row["checkpoint"])
    slot = route["frozen_slots"][row["role"]]
    request = digest([rid, row["phase"], row["role"], row["round"], row["candidate"],
                      len(route.get("switch_history", []))])
    fingerprint = digest([route, row["repo_id"], row["branch_name"], row["worktree_path"], checkpoint["input"]])
    wal = db.execute("SELECT op_type,idempotency_key,owner_epoch,state FROM wal_ops WHERE run_id=?", (rid,)).fetchall()
    fence = len(wal) == 1 and tuple(wal[0]) == (FENCE, "model:" + key, row["owner_epoch"], "MANUAL_REQUIRED")
    events = []
    sequence_ok = True
    for event in db.execute("SELECT event_type,owner_epoch,payload_json FROM events WHERE run_id=? ORDER BY event_id",
                            (rid,)):
        if event[1] != row["owner_epoch"]:
            sequence_ok = False
        if event[0].startswith("MODEL_"):
            payload = _json(event[2])
            if payload.get("attempt_id") != key or payload.get("request_id") != request:
                sequence_ok = False
        events.append(event[0])
    probe = row["repo_id"] == "synthetic:probe"
    scope = checkpoint.get("allowance") or {}
    policy = slot.get("subscription_policy") or {}
    scope_ok = bool(scope) and all(scope.get(k) == policy.get(k) and k in policy
                                   for k in ("workspace_ref", "max_in_flight"))
    binding = checkpoint["input"].get("binding")
    checks = {
        "request_matches": request == row["request_id"], "fingerprint_matches": fingerprint == row["fingerprint"],
        "owner_matches": row["epoch"] == row["owner_epoch"] + int(seal.get("run_state") == "SEALED"), "manual_fence": fence,
        "scope_matches": scope_ok, "probe_label": probe,
        "binding_recorded": isinstance(binding, str) and bool(re.fullmatch("[0-9a-f]{64}", binding)),
        "event_sequence_matches": sequence_ok and events == ["RUN_CREATED", "MODEL_DISPATCHED", "MODEL_UNKNOWN"],
        "single_attempt": _count(db, "SELECT count(run_id) FROM model_invocations WHERE run_id=?", rid) == 1,
    }
    counts = {
        "locks": probe_lock_count(db, rid),
        "claims": _count(db, "SELECT count(run_id) FROM domain_claims WHERE run_id=?", rid),
        "receipts": _count(db, "SELECT count(run_id) FROM receipts WHERE run_id=?", rid),
        "contracts": _count(db, "SELECT count(run_id) FROM contracts WHERE run_id=?", rid),
    }
    checks["no_business_effects_recorded"] = not any(counts.values()) and all(row[k] is None for k in (
        "worktree_path", "active_executor_pid", "branch_name", "active_candidate_id", "external_pr_number"))
    checks["history_matches"] = rid not in conflicting_runs(db)
    checks["consistent"] = state == "UNKNOWN" and all(checks.values())
    return slot, {
        **seal, "execution_state": state, "attempt_ref": digest(key), "request_ref": digest(row["request_id"]),
        "run_ref": digest(rid), "project_ref": digest(row["project_id"]), "checkpoint_ref": digest(checkpoint),
        "wall_ms": integer(checkpoint.get("wall_ms")), "diagnostic": diagnostic(checkpoint.get("diagnostic")),
        "ledger": checks, "origin": "UNVERIFIED", "process_terminal": "UNVERIFIED",
        "pid_recorded": row["active_executor_pid"] is not None, **counts,
    }


def _legacy_claim(root):
    # Optional operator-created source hint. Never parse arbitrary files and
    # never use this as identity, terminal-state evidence, or permission.
    path = root / "probe.claim"
    if not path.exists() and not path.is_symlink():
        return {"status": "ABSENT"}
    path = local_file(path, private=True)
    before = path.stat()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not os.path.samestat(before, os.fstat(fd)) or before.st_size != 40:
            raise UnstableSnapshot
        data = source.read(41)
    if not re.fullmatch(b"[0-9a-f]{40}", data):
        raise UnstableSnapshot
    return {"status": "UNVERIFIED", "digest": hashlib.sha256(data).hexdigest()}


def inspect_invocation(state_root: Path, attempt: str, *, native_snapshot: Path | None = None):
    """The optional native view is an observation, never authority to release."""
    blocked = {"ok": False, "schema": "inspection.v1", "may_redispatch": False, "capacity_released": False,
               "resolution_state": "STILL_UNRESOLVED", "incremental_cash_usd": None}
    try:
        with ledger_snapshot(state_root / "state.db") as (db, seals):
            evidence = _ledger_evidence(db, attempt, seals)
            if evidence is None:
                return {**blocked, "reason": "ATTEMPT_NOT_FOUND"}
            slot, ledger = evidence
            # v2 has no trusted CLI mapping from arbitrary paths to custody.
            # A sibling run, a renamed file or a legacy hint cannot establish ownership.
            legacy = db.execute("PRAGMA user_version").fetchone()[0] == 1
            if not legacy and native_snapshot is not None:
                return {**blocked, "reason": "CUSTODIAN_VIEW_REQUIRED"}
            if legacy and ledger["ledger"]["probe_label"]:
                ledger["legacy_claim"] = _legacy_claim(state_root)
            native = {"status": "NOT_SUPPLIED", "claim": "UNKNOWN"}
            if native_snapshot is not None:
                with snapshot(native_snapshot, NATIVE_TABLES, private=True) as raw:
                    native = _native_evidence(raw, slot)
        if ledger.get("run_state") == "SEALED":
            return {**blocked, **ledger, "ok": True, "native": native,
                    "can_resolve": False, "gaps": [ledger["hold_reason"]]}
        pending = (ledger["execution_state"] not in TERMINAL or not ledger["ledger"]["history_matches"]
                   or ledger.get("capacity_held") is True)
        gaps = ["ORIGIN_UNVERIFIED", "PROCESS_TERMINATION_UNVERIFIED", "PROVIDER_STATUS_UNKNOWN",
                "NO_RELEASE_AUTHORITY"]
        if ledger["ledger"]["probe_label"] and (not ledger["ledger"]["history_matches"]
                or (ledger["execution_state"] == "UNKNOWN" and not ledger["ledger"]["consistent"])):
            gaps.append("PROBE_CHAIN_INCOMPLETE")
        if native["claim"] == "PRESENT":
            gaps.append("NATIVE_CLAIM_PRESENT")
        if native.get("recovery_risk") == "PRESENT":
            gaps.append("NATIVE_RECOVERY_UNRESOLVED")
        else:
            gaps.append("NATIVE_ISOLATION_UNVERIFIED")
        return {**blocked, **ledger, "ok": True, "native": native, "gaps": gaps, "can_resolve": False,
                "resolution_state": "STILL_UNRESOLVED" if pending else "NOT_APPLICABLE",
                "action": "MANUAL_REQUIRED" if pending else "CLOSED"}
    except _ERRORS:
        return {**blocked, "reason": "EVIDENCE_UNSTABLE"}


@contextmanager
def _inventory_db(path, details):
    if os.name == "posix":
        with ledger_snapshot(path, legacy=True, details=details) as view:
            yield view
        return
    # Only an ordinary ledger may use the portable business reader. Never
    # silently downgrade a protected snapshot to live access.
    from gateforge.core.snapshot import portable_business_reader
    with portable_business_reader(path) as db:
        yield db, {}


def _business_facts(db, run):
    from gateforge.core.model_invocation import pending_summary
    from gateforge.core.store import ControlPlaneStore
    from gateforge.core.wal import WAL_NON_TERMINAL_FOR_RESUME
    rid = run["run_id"]
    states = [r[0] for r in db.execute("SELECT state FROM wal_ops WHERE run_id=?", (rid,))]
    pending = [s for s in states if s in WAL_NON_TERMINAL_FOR_RESUME]
    manual = [s for s in states if s == "MANUAL_REQUIRED"]
    receipts = ControlPlaneStore.decode_receipts(db.execute(
        "SELECT * FROM receipts WHERE run_id=? ORDER BY receipt_id", (rid,)))
    from gateforge.core.model_invocation import pending_row
    row = pending_row(db, rid)
    return pending, manual, receipts, pending_summary(row, run)


def probe_view(db, rid, status, seals, conflicts):
    """One projection for the selected run in the caller's pinned snapshot."""
    from gateforge.core.fsm import VALID_STATUSES
    calls = db.execute("SELECT attempt_id,state FROM model_invocations WHERE run_id=? LIMIT 2",
                       (rid,)).fetchall()
    single = len(calls) == 1
    state = calls[0][1] if single and calls[0][1] in _STATES else "UNVERIFIED"
    closed = state in TERMINAL and rid not in conflicts
    view = {
        "run_ref": digest(rid), "attempt_ref": digest(calls[0][0]) if single else None,
        "execution_state": state, "may_redispatch": False,
        "status": status if status in VALID_STATUSES else "UNKNOWN",
        "action": "CLOSED" if closed else "MANUAL_REQUIRED",
        "capacity_held": not closed, "hold_reason": None if closed else "UNRESOLVED",
    }
    if rid in seals:
        view.update(seals[rid])
        if seals[rid].get("run_state") == "SEALED":
            view["status"] = "SEALED"
        elif not single and seals[rid].get("probe_stage") == "REGISTERED":
            view["execution_state"] = "REGISTERED"
    view["registered"] = True
    return view


def inventory(state_root: Path, project_id=None, run_id=None, *, details=False, index_only=False):
    """Classify and collect every row in one view, then close it before callbacks."""
    from gateforge.core.fsm import TransitionError, VALID_STATUSES
    from gateforge.core.probe_guard import reserved
    from gateforge.core.store import ControlPlaneStore

    if project_id is not None and not project_id.strip():
        raise TransitionError("PROJECT_REQUIRED")
    path = state_root / "state.db"
    if not path.exists() and not path.is_symlink():
        return {}, [], {}
    try:
        result = {}
        with _inventory_db(path, details) as (db, seals):
            query = " FROM runs WHERE (? IS NULL OR project_id=?) AND (? IS NULL OR run_id=?)"
            args = (project_id, project_id, run_id, run_id)
            rows = db.execute("SELECT run_id,repo_id,status" + query, args).fetchall()
            if not any(reserved(*r) for r in rows):
                if index_only:
                    return {}, rows, {}
                runs = ControlPlaneStore.decode_runs(db.execute("SELECT *" + query + " ORDER BY created_at DESC", args))
                facts = {r["run_id"]:_business_facts(db, r) for r in runs if details and r["status"] == "RUNNING"}
                return {}, runs, facts
            try:
                conflicts = conflicting_runs(db)
            except sqlite3.OperationalError as exc:
                if str(exc) not in {"no such column: m." + k for k in ("candidate", "checkpoint", "fingerprint")}:
                    raise
                # Historical projection only. Incomplete protocol data can
                # never release a reservation, invoke a callback or prove a seal.
                for rid, _, status in rows:
                    result[rid] = {"run_ref": digest(rid), "action": "MANUAL_REQUIRED",
                                   "reason": "INCOMPLETE_LEDGER", "capacity_held": True,
                                   "may_redispatch": False, "status": status if status in VALID_STATUSES else "UNKNOWN"}
                return result, list(result.values()), {}
            for rid, repo, status in rows:
                if not reserved(rid, repo, status):
                    result[rid] = {"run_ref": digest(rid), "action": "STATIC_ONLY",
                                   "status": status if status in VALID_STATUSES else "UNKNOWN"}
                    if rid in conflicts or db.execute(
                            "SELECT 1 FROM model_invocations WHERE run_id=? AND state NOT IN "
                            "('APPLIED','FAILED_CONFIRMED','REJECTED') LIMIT 1", (rid,)).fetchone():
                        result[rid].update(action="MANUAL_REQUIRED", may_redispatch=False, capacity_held=True)
                    continue
                result[rid] = probe_view(db, rid, status, seals, conflicts)
        return result, list(result.values()), {}
    except _ERRORS:
        raise TransitionError("EVIDENCE_UNSTABLE") from None


def probe_index(state_root: Path, project_id=None, run_id=None):
    probes, rows, _ = inventory(state_root, project_id, run_id, index_only=True)
    return probes, len(rows)
