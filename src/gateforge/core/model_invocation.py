"""Durable delivery-model intents. A committed DISPATCHED may already have cost money."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from functools import wraps
from pathlib import Path
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable

from gateforge.core.fsm import TransitionError
from gateforge.core.metering import diagnostic
from gateforge.core.redactor import redact_obj
from gateforge.core.store import ControlPlaneStore, EpochConflictError, utc_now_iso

_dispatch = ContextVar("model_dispatch", default=None)


_observation = ContextVar("model_observation", default=None)


def retain_observation(result, before):
    """Retain a bounded fallback for this dispatch only, never an authorization."""
    from gateforge.core.metering import WINDOWS, projection
    pending = _observation.get()
    attempt = active_dispatch()
    if pending is None or attempt is None or pending[0] is not attempt:
        return
    windows = {k:v for k,v in before.items() if k in WINDOWS and type(v) in (int,float) and 0 <= v <= 100}
    pending[1]["verification"] = {
        "request_id":attempt.request_id, "invocation_id":attempt.attempt_id,
        "completed":False, "verified":False, "identity_status":"UNVERIFIED",
        "meter":projection(result), "runtime":{"before_pct":windows},
    }


def active_dispatch():
    return _dispatch.get()


# Event readers and transactional writers must agree on the entire path.
TRANSITIONS = {
    "PREPARED": {"DISPATCHED"},
    "DISPATCHED": {"UNKNOWN", "FAILED_CONFIRMED", "REJECTED", "RESULT"},
    "RESULT": {"COMMITTING", "APPLIED"},
    "COMMITTING": {"COMMITTED"},
    "COMMITTED": {"CHECKING"},
    "CHECKING": {"CHECKED", "REJECTED"},
    "CHECKED": {"APPLIED", "REJECTED"},
}
TERMINAL = ("APPLIED", "FAILED_CONFIRMED", "REJECTED")
UNRESOLVED = ("DISPATCHED", "UNKNOWN", "CHECKING")
FENCE = "model_invocation_v1"
Guard = Callable[[Any], None]


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def uncertain(result) -> bool:
    """A local exit/cleanup never contradicts a structured unknown or timeout."""
    if result is None or result.timed_out:
        return True
    receipt = getattr(result, "cleanup_receipt", None)
    # In-memory adapters need no process receipt. A native result (including
    # unparseable CLI output) must prove both parent and group termination.
    if receipt is not None or getattr(result, "evidence_source", None) != "adapter_metadata":
        if (not isinstance(receipt, dict) or receipt.get("reaped") is not True
                or receipt.get("process_group_terminated") is not True
                or ("final_returncode" in receipt and (type(receipt["final_returncode"]) is not int
                                                        or receipt["final_returncode"] != result.exit_code))):
            return True
    reason = str(result.exit_reason or "").strip().lower()
    return (reason in {"unknown", "unknown_external_side_effect", "timeout", "timed_out", "signal",
                       "interrupted", "aborted", "cancelled", "transport_error"}
            or result.exit_code < 0 or (not result.exit_code and reason != "completed"))


def serialize_run(fn=None, *, role="slot:auditor", before_lock=None):
    """Serialize result consumers across direct run/verify and drive, including same-epoch processes.

    Use a separate, empty per-run SQLite lock file. Process death releases the OS lock.
    No control-plane transaction is held during a model request or local check.
    """
    if fn is None:
        return lambda f: serialize_run(f, role=role, before_lock=before_lock)

    @wraps(fn)
    def serialized(**kwargs):
        from gateforge.routing.config import default_state_root
        run_id = kwargs.get("run_id") or kwargs.get("run", {}).get("run_id")
        if run_id is None:
            run_id = kwargs["run_id"] = "run_" + uuid.uuid4().hex[:12]
        if run_id.startswith("probe_"):
            raise TransitionError("PROBE_RUN_RESERVED")
        from gateforge.routing.quota import check_unscoped_launch
        state_root = Path(kwargs.get("state_root") or default_state_root())
        check_unscoped_launch(state_root)
        if before_lock:
            before_lock(kwargs)
        if (state_root / "state.db").exists():
            from gateforge.core.probe_guard import ordinary
            with closing(ControlPlaneStore(state_root / "state.db", read_only=True)._connect()) as conn:
                ordinary(conn, run_id)
                row = conn.execute("SELECT routing_snapshot_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if row:
                    slot = (json.loads(row[0]) or {}).get("frozen_slots", {}).get(role) or {}
                    if (
                        slot.get("subscription_policy") is not None
                        or slot.get("provider_id") == "opencode-go"
                        or str(slot.get("model", "")).startswith("opencode-go/")
                    ):
                        raise TransitionError("GO_HOST_CUSTODY_UNAVAILABLE")
        state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = state_root / "model-locks"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(root / (digest(run_id) + ".lock"), timeout=0)) as lock:
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                raise TransitionError("Another controller owns this model invocation") from exc
            return fn(**kwargs)
    return serialized


def pending(store: ControlPlaneStore, run_id: str) -> dict | None:
    if run_id.startswith("probe_"):
        from gateforge.ops.inspection import ledger_snapshot
        with ledger_snapshot(store.db_path) as (conn, seals):
            row = conn.execute("SELECT * FROM model_invocations WHERE run_id=? "
                               "AND state NOT IN ('APPLIED','FAILED_CONFIRMED','REJECTED')", (run_id,)).fetchone()
            return {**dict(row), **seals.get(run_id, {})} if row else None
    with closing(store._connect()) as conn:
        # Old read-only snapshots must not be migrated by a preview.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_invocations'").fetchone():
            return None
        row = conn.execute("SELECT * FROM model_invocations WHERE run_id=? "
                           "AND state NOT IN ('APPLIED','FAILED_CONFIRMED','REJECTED')", (run_id,)).fetchone()
        return dict(row) if row else None


def summary(store: ControlPlaneStore, run: dict) -> dict | None:
    if run["run_id"].startswith("probe_") or run.get("repo_id") == "synthetic:probe":
        from gateforge.ops.inspection import probe_index
        entries, _ = probe_index(store.db_path.parent, run_id=run["run_id"])
        return entries.get(run["run_id"])
    with closing(store._connect()) as db:
        return pending_summary(pending_row(db, run["run_id"]), run, db=db)


def pending_row(db, rid):
    columns = {"candidate":"candidate", "fingerprint":"fingerprint",
               "checkpoint":"CAST(checkpoint AS BLOB) AS checkpoint"}
    def current():
        return db.execute("SELECT request_id,attempt_id,phase,role,state,round,owner_epoch," + ",".join(columns.values()) +
                          " FROM model_invocations WHERE run_id=? AND state NOT IN "
                          "('APPLIED','FAILED_CONFIRMED','REJECTED')", (rid,)).fetchone()
    while True:
        try:
            row = current()
            break
        except sqlite3.OperationalError as exc:
            if str(exc) == "no such table: model_invocations":
                row = None
                break
            missing = str(exc).removeprefix("no such column: ")
            if missing not in columns or columns[missing].startswith("NULL"):
                raise
            columns[missing] = "NULL AS " + missing
    return row


def _recoverable(row, run, saved, inputs, db):
    """A hint for the original controller only. Never grants a new dispatch."""
    phase, state = row["phase"], row["state"]
    implementation = phase == "IMPLEMENT"
    route = run["routing_snapshot"]
    current = run["active_candidate_id"] or ""
    key = digest([run["run_id"], phase, row["role"], row["round"], current,
                  len(route.get("switch_history", []))])
    if (row["request_id"] != key or row["round"] != run["round"] + int(implementation)
            or phase != run["phase"] or row["candidate"] != current
            or row["role"] != ("slot:coder" if implementation else "slot:auditor")
            or row["fingerprint"] != digest([route, run["repo_id"], run["branch_name"],
                                             run["worktree_path"], inputs])):
        return False
    required = ("base_sha", "input_head", "checks", "profile") if implementation else ("ci", "head", "task")
    if not all(isinstance(inputs.get(k), str) and inputs[k] for k in (*required, "prompt")):
        return False
    if state == "PREPARED":
        return True
    proof = saved["verification"]
    slot = route["frozen_slots"][row["role"]]
    if (not isinstance(proof.get("source"), str) or not proof["source"]
            or not isinstance(proof.get("native_steps"), list)
            or proof.get("completed") is not True or proof.get("slot") != row["role"]
            or proof.get("identity_status") != "VERIFIED" or proof.get("track") != run["track"]
            or proof.get("actual_model") != slot["model"] or proof.get("declared_model") != slot["model"]
            or proof.get("requested_variant") != slot.get("effort", "medium")
            or proof.get("verified") is not True or proof.get("request_id") != key
            or proof.get("invocation_id") != row["attempt_id"] or proof.get("origin") != inputs["origin"]):
        return False
    # RESULT can precede the receipt write. Once one exists, a changed
    # checkpoint cannot be projected over the original receipt.
    if db is not None:
        from gateforge.core.metering import unique_fields
        rows = db.execute("SELECT CAST(payload_json AS BLOB) FROM receipts WHERE run_id=? "
                          "AND receipt_type='model_verification'", (run["run_id"],))
        matches = [r for raw, in rows if (r := json.loads(raw, object_pairs_hook=unique_fields)).get(
            "invocation_id") == row["attempt_id"]]
        if matches and (len(matches) != 1 or digest(matches[0]) != digest(redact_obj(proof))):
            return False
        if not matches and state != "RESULT":
            return False
    if not implementation:
        return (state == "RESULT" and isinstance(saved["findings"], list)
                and saved["answer"]["findings"] == saved["findings"]
                and proof["answer_digest"] == digest(saved["answer"])
                and proof["findings_digest"] == digest(saved["findings"]))
    if (proof.get("round") != row["round"] or proof.get("owner_epoch") != row["owner_epoch"]
            or proof.get("input_head") != inputs["input_head"] or proof.get("routing_digest") != digest(route)
            or proof.get("request_digest") != inputs["prompt"]):
        return False
    import re
    if (not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", saved["tree"])
            or not re.fullmatch(r"[a-f0-9]{64}", saved["paths_digest"]) or type(saved["changed"]) is not bool):
        return False
    if state in ("RESULT", "COMMITTING"):
        return True
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", saved["head"]):
        return False
    if state == "CHECKED":
        from gateforge.contracts.schemas import validate_execution_handoff
        handoff = saved["handoff"]
        validate_execution_handoff(handoff, task_kind=run["task_kind"])
        return (handoff["run_id"] == run["run_id"] and handoff["owner_epoch"] == run["owner_epoch"]
                and handoff["round"] == row["round"] and handoff["candidate"]["head_sha"] == saved["head"]
                and handoff["candidate"]["base_sha"] == inputs["base_sha"]
                and handoff["control_plane_facts"]["secret_scan_ok"] is True)
    return state == "COMMITTED"


def pending_summary(row, run, *, db=None):
    if not row:
        return None
    from gateforge.core.metering import unique_fields
    try:
        stored = json.loads(row["checkpoint"], object_pairs_hook=unique_fields)
        inputs = stored.get("input", {})
        if not isinstance(inputs, dict):
            raise ValueError("Invalid invocation input")
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        return {**{key: row[key] for key in ("request_id", "attempt_id", "phase", "role", "state", "round")},
                "action": "MANUAL_REQUIRED", "reason": "INVALID_CHECKPOINT", "may_redispatch": False}
    legacy = (inputs.get("origin") not in ("native", "rehearsal")
              or row["phase"] == "IMPLEMENT" and (type(inputs.get("format_version")) is not int
                                                  or inputs["format_version"] != 2)
              or row["phase"] == "VERIFY" and (not isinstance(inputs.get("ci"), str) or not inputs["ci"])
              or row["phase"] not in {"IMPLEMENT", "VERIFY"} or row["state"] not in TRANSITIONS)
    uncertain = legacy or stored.get("protected_output") or row["state"] in UNRESOLVED or row["owner_epoch"] != run["owner_epoch"]
    if not uncertain:
        try:
            uncertain = not _recoverable(row, run, stored, inputs, db)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
            uncertain = True
    return {**{key: row[key] for key in ("request_id", "attempt_id", "phase", "role", "state", "round")},
            "action": "MANUAL_REQUIRED" if uncertain else "CONTINUE_ORIGINAL",
            **({"reason": "INCOMPLETE_CHECKPOINT"} if uncertain and row["state"] not in UNRESOLVED else {}),
            **({"reason": "LEGACY_CHECKPOINT_REQUIRES_MANUAL_REVIEW"} if legacy else {}),
            **({"reason": "PROTECTED_OUTPUT_REQUIRES_REVIEW"} if stored.get("protected_output") else {}),
            "may_redispatch": False}


@dataclass(frozen=True)
class Attempt:
    store: ControlPlaneStore
    request_id: str
    attempt_id: str
    run_id: str
    epoch: int
    guard: Guard

    @classmethod
    def prepare(cls, store: ControlPlaneStore, run: dict, role: str, inputs: dict, guard: Guard) -> Attempt:
        """One immutable scope per frozen route. A changed payload cannot buy another claim."""
        rid, phase, epoch = run["run_id"], run["phase"], run["owner_epoch"]
        round_no = run["round"] + int(phase == "IMPLEMENT")
        candidate = run["active_candidate_id"] or ""
        route = run["routing_snapshot"]
        # Only a persisted policy-approved switch after confirmed failure opens another scope.
        key = digest([rid, phase, role, round_no, candidate, len(route.get("switch_history", []))])
        fingerprint = digest([route, run["repo_id"], run["branch_name"], run["worktree_path"], inputs])
        with store.transaction(run_id=rid) as conn:
            guard(conn)
            row = conn.execute("SELECT * FROM model_invocations WHERE request_id=?", (key,)).fetchone()
            if row:
                if row["fingerprint"] != fingerprint or row["owner_epoch"] != epoch:
                    raise TransitionError("Model request conflict: input, route or owner changed")
                if row["state"] in TERMINAL + UNRESOLVED:
                    raise TransitionError("Model attempt cannot be reissued: " + row["state"])
                return cls(store, key, row["attempt_id"], rid, epoch, guard)
            if conn.execute("SELECT 1 FROM model_invocations WHERE run_id=? AND state NOT IN "
                            "('APPLIED','FAILED_CONFIRMED','REJECTED')", (rid,)).fetchone():
                raise TransitionError("Another model attempt requires reconciliation")
            if inputs.get("origin") == "native":
                history = conn.execute("SELECT checkpoint FROM model_invocations WHERE run_id=?", (rid,))
                if route.get("rehearsal") or any(
                        json.loads(item[0]).get("input", {}).get("origin") != "native" for item in history):
                    raise TransitionError("Cannot dispatch live work for rehearsal or legacy history")
            aid = uuid.uuid4().hex
            now = utc_now_iso()
            conn.execute("INSERT INTO model_invocations(request_id,attempt_id,run_id,owner_epoch,phase,role,"
                         "round,candidate,fingerprint,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?,'PREPARED',?)",
                         (key, aid, rid, epoch, phase, role, round_no, candidate, fingerprint, now))
            conn.execute("UPDATE model_invocations SET checkpoint=? WHERE request_id=?",
                         (json.dumps({"input": inputs}, sort_keys=True), key))
            # A compatibility fence, not an external request. Older clients understand MANUAL_REQUIRED.
            conn.execute("INSERT INTO wal_ops(run_id,owner_epoch,op_type,idempotency_key,state,request_json,"
                         "created_at,updated_at) VALUES(?,?,?,?,'MANUAL_REQUIRED','{}',?,?)",
                         (rid, epoch, FENCE, "model:" + aid, now, now))
            return cls(store, key, aid, rid, epoch, guard)

    def read(self) -> tuple[str, dict]:
        with closing(self.store._connect()) as conn:
            row = conn.execute("SELECT state,checkpoint FROM model_invocations WHERE attempt_id=?",
                               (self.attempt_id,)).fetchone()
            return row["state"], json.loads(row["checkpoint"])

    def advance_tx(self, conn, expected: str, state: str, **fields) -> None:
        if state not in TRANSITIONS.get(expected, ()):
            raise TransitionError("Invalid invocation transition")
        self.guard(conn)
        row = conn.execute("SELECT m.state,m.checkpoint,r.owner_epoch FROM model_invocations m JOIN runs r "
                           "ON m.run_id=r.run_id WHERE m.request_id=? AND m.attempt_id=? AND m.owner_epoch=?",
                           (self.request_id, self.attempt_id, self.epoch)).fetchone()
        if not row or row["owner_epoch"] != self.epoch:
            raise EpochConflictError("Stale model invocation owner")
        if row["state"] != expected:
            raise TransitionError("Stale invocation checkpoint: " + row["state"])
        payload = json.loads(row["checkpoint"])
        if expected == "DISPATCHED" and "started_ns" in payload:
            elapsed = time.time_ns() - payload["started_ns"]
            fields["wall_ms"] = elapsed // 1_000_000 if elapsed >= 0 else None
        if state == "DISPATCHED":
            fields["started_ns"] = time.time_ns()
            from gateforge.routing.quota import require_capacity
            route = conn.execute("SELECT routing_snapshot_json FROM runs WHERE run_id=?", (self.run_id,)).fetchone()
            role = conn.execute("SELECT role FROM model_invocations WHERE attempt_id=?", (self.attempt_id,)).fetchone()
            slot = json.loads(route[0]).get("frozen_slots", {}).get(role[0], {})
            policy = slot.get("subscription_policy")
            if not policy:
                require_capacity(conn, None)
            if policy:
                require_capacity(conn, policy, preparing=self)
                fields["allowance"] = {k: policy[k] for k in ("workspace_ref", "max_in_flight")}
        if payload.keys() & fields.keys():
            raise TransitionError("Cannot overwrite model evidence")
        payload.update(redact_obj(fields))
        conn.execute("UPDATE model_invocations SET state=?,checkpoint=?,updated_at=? WHERE attempt_id=?",
                     (state, json.dumps(payload, sort_keys=True), utc_now_iso(), self.attempt_id))
        if state in TERMINAL:
            conn.execute("DELETE FROM wal_ops WHERE run_id=? AND op_type=? AND idempotency_key=?",
                         (self.run_id, FENCE, "model:" + self.attempt_id))
        self.store._append_event_tx(conn, self.run_id, self.epoch, "MODEL_" + state,
                                    {"attempt_id": self.attempt_id, "request_id": self.request_id})

    def advance(self, expected: str, state: str, **fields) -> None:
        with self.store.transaction(run_id=self.run_id) as conn:
            self.advance_tx(conn, expected, state, **fields)

    @contextmanager
    def dispatch_scope(self):
        observation = {}
        token = _dispatch.set(self)
        meter = _observation.set((self, observation))
        try:
            yield observation
        finally:
            _observation.reset(meter)
            _dispatch.reset(token)

    def dispatch(self, fn):
        # BEGIN IMMEDIATE and the expected-state comparison select the sole caller.
        self.advance("PREPARED", "DISPATCHED")
        with self.dispatch_scope() as observed:
            try:
                return fn()
            except Exception as exc:
                code = diagnostic(exc)
                self.advance("DISPATCHED", "UNKNOWN", diagnostic=code, **observed)
                raise TransitionError("Model dispatch outcome unknown: " + code) from None

    def check_return(self, result, check, *, observed=None):
        """Preserve this response as uncertain when post-dispatch admission is lost."""
        try:
            return check()
        except Exception:
            from gateforge.core.metering import projection
            evidence = {"request_id": self.request_id, "invocation_id": self.attempt_id,
                        "verified": False, "completed": False}
            if result is not None:
                evidence["meter"] = projection(result)
            elif observed:
                evidence.update(observed.get("verification", {}))
            self.advance("DISPATCHED", "UNKNOWN", verification=evidence)
            raise

    def receipt(self, evidence: dict, *, candidate_id=None):
        """Idempotently project a durable result into the existing receipts interface."""
        with self.store.transaction(run_id=self.run_id) as conn:
            self.guard(conn)
            rows = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND receipt_type='model_verification'",
                                (self.run_id,))
            for (raw,) in rows:
                prior = json.loads(raw)
                if prior.get("invocation_id") == self.attempt_id:
                    if prior != redact_obj(evidence):
                        raise TransitionError("Conflicting model receipt")
                    return
            conn.execute("INSERT INTO receipts(run_id,receipt_type,candidate_id,payload_json,created_at) "
                         "VALUES(?,'model_verification',?,?,?)",
                         (self.run_id, candidate_id, json.dumps(redact_obj(evidence), sort_keys=True), utc_now_iso()))
