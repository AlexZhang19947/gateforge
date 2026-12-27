"""Shared pre-dispatch checks and candidate-bound evidence. No model selection here."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from gateforge.contracts.schemas import CandidateIdentity
from gateforge.core.fsm import TransitionError
from gateforge.core.store import ControlPlaneStore, EpochConflictError


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def guard_tx(conn: Any, run: dict, phase: str, *, own_pr: str | None = None) -> None:
    row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run["run_id"],)).fetchone()
    if not row or row["owner_epoch"] != run["owner_epoch"]:
        raise EpochConflictError("Execution owner changed")
    if (row["phase"] != phase or row["status"] not in ("READY", "RUNNING")
            or any(row[k] != run[k] for k in ("phase", "status", "round", "active_candidate_id",
                                              "branch_name", "worktree_path", "repo_id"))
            or json.loads(row["routing_snapshot_json"]) != run["routing_snapshot"]
            or json.loads(row["phase_results_json"]).get("HIGH_RISK_GATE") == "WAITING_HUMAN"):
        raise TransitionError("Execution blocked: phase, status, routing or candidate changed")
    pending = conn.execute(
        "SELECT 1 FROM wal_ops WHERE run_id=? AND state IN "
        "('INTENT_RECORDED','DISPATCHED','UNKNOWN','RECONCILE','MANUAL_REQUIRED') "
        "AND NOT (idempotency_key=coalesce(?, '') AND state='INTENT_RECORDED')",
        (run["run_id"], own_pr),
    ).fetchone()
    if pending:
        raise TransitionError("Unresolved external operation")


def guard(store: ControlPlaneStore, run: dict, phase: str, check=None) -> None:
    with store.transaction() as conn:
        guard_tx(conn, run, phase)
        if check:
            check(conn)


def bind_execution(store, run, handoff, evidence, input_head, invocation_id):
    """Append a separate binding. Never mutate the original pre-candidate receipt."""
    payload = {
        "invocation_id": invocation_id, "owner_epoch": run["owner_epoch"], "round": handoff["round"],
        "candidate": handoff["candidate"], "input_head": input_head,
        "routing_digest": digest(run["routing_snapshot"]),
        "files_digest": digest(handoff["control_plane_facts"]["changed_files"]),
        "verification_digest": digest(evidence),
    }
    store.add_receipt(run["run_id"], run["owner_epoch"], "execution_binding", payload,
                      candidate_id=handoff["candidate"]["candidate_id"])
    handoff["execution_binding"] = digest(payload)


def check_binding(conn, run, handoff):
    cid = CandidateIdentity.from_dict(handoff["candidate"]).candidate_id
    if (cid != run["active_candidate_id"] or handoff["round"] != run["round"]
            or handoff["run_id"] != run["run_id"]):
        raise TransitionError("Stale handoff")
    binding = handoff.get("execution_binding")
    if not binding and "slot:coder" not in run["routing_snapshot"].get("frozen_slots", {}):
        return  # Independently supplied review input, no GateForge implementation.
    row = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND candidate_id=? "
                       "AND receipt_type='execution_binding' ORDER BY receipt_id DESC LIMIT 1",
                       (run["run_id"], cid)).fetchone()
    if not row:
        raise TransitionError("Missing execution binding")
    proof = json.loads(row[0])
    if (digest(proof) != binding or proof["candidate"] != handoff["candidate"]
            or proof["round"] != handoff["round"] or proof["owner_epoch"] != handoff["owner_epoch"]
            or proof["files_digest"] != digest(handoff["control_plane_facts"]["changed_files"])
            or proof["routing_digest"] != digest(run["routing_snapshot"])):
        raise TransitionError("Execution binding drift")
    for record in conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND receipt_type='model_verification'",
                               (run["run_id"],)):
        verification = json.loads(record[0])
        if (verification.get("invocation_id") == proof["invocation_id"]
                and verification.get("verified") is True and digest(verification) == proof["verification_digest"]):
            return
    raise TransitionError("Missing matching model verification")


def require_release(conn, run, *, head=None):
    def latest(schema):
        row = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? AND schema_version=? "
                           "ORDER BY contract_id DESC LIMIT 1", (run["run_id"], schema)).fetchone()
        if not row:
            raise TransitionError("Missing " + schema)
        return json.loads(row[0])
    handoff = latest("execution_handoff.v1")
    check_binding(conn, run, handoff)
    verdict = latest("verification_verdict.v1")
    if (verdict["bound_candidate_id"] != run["active_candidate_id"] or verdict["round"] != run["round"]
            or verdict["tribunal_decision"] != "UPHELD" or not verdict.get("review_evidence")
            or (head is not None and head != handoff["candidate"]["head_sha"])):
        raise TransitionError("Missing or stale release evidence")
    row = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND candidate_id=? AND receipt_id=? "
                       "AND receipt_type='review_authority'",
                       (run["run_id"], run["active_candidate_id"], verdict["review_evidence"]["id"])).fetchone()
    proof = json.loads(row[0]) if row else {}
    if (digest(proof) != verdict["review_evidence"]["digest"] or proof.get("verdict_id") != verdict["verdict_id"]
            or proof.get("source") != verdict["review_evidence"].get("source")
            or proof.get("candidate_id") != run["active_candidate_id"]
            or (proof.get("source") == "NATIVE_MODEL_REVIEW" and (proof.get("verification") or {}).get("verified") is not True)
            or (proof.get("source") == "AUTHORIZED_OVERRIDE" and not proof.get("authorization"))
            or proof.get("source") not in {"NATIVE_MODEL_REVIEW", "AUTHORIZED_OVERRIDE"}
            or proof.get("routing_digest") != digest(run["routing_snapshot"])):
        raise TransitionError("Missing trusted review authority")
    return handoff["candidate"]
