"""Shared pre-dispatch checks and candidate-bound evidence. No model selection here."""
from __future__ import annotations

import json
from typing import Any

from gateforge.contracts.schemas import CandidateIdentity
from gateforge.core.fsm import TransitionError
from gateforge.core.model_invocation import FENCE, digest
from gateforge.core.store import ControlPlaneStore, EpochConflictError, utc_now_iso
from gateforge.adapters.base import EngineInvocationResult
from gateforge.routing.identity import verify_invocation


def guard_tx(conn: Any, run: dict, phase: str, *, own_operation: str | None = None) -> None:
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
        "AND NOT (op_type=? AND ? IN ('IMPLEMENT','VERIFY')) "
        "AND NOT (? AND idempotency_key=? AND owner_epoch=? AND op_type IN ('pr_create','pr_merge') "
        "AND state IN ('INTENT_RECORDED','DISPATCHED'))",
        (run["run_id"], FENCE, phase, bool(phase=="MERGE" and own_operation and own_operation.strip()),
         own_operation, run["owner_epoch"]),
    ).fetchone()
    if pending:
        raise TransitionError("Unresolved external operation")


def guard(store: ControlPlaneStore, run: dict, phase: str, check=None, *, returning=None) -> None:
    with store.transaction(run_id=run["run_id"]) as conn:
        guard_tx(conn, run, phase)
        if check:
            check(conn)
        from gateforge.routing.quota import require_capacity
        require_capacity(conn, None, returning=returning)


def _verify_coder(conn, run, handoff, proof):
    records = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? "
                           "AND receipt_type='model_verification' ORDER BY receipt_id DESC", (run["run_id"],))
    latest = next((item for (raw,) in records if (item := json.loads(raw)).get("slot") == "slot:coder"), {})
    prior = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? AND schema_version='execution_handoff.v1' "
                         "AND round < ? ORDER BY contract_id DESC LIMIT 1", (run["run_id"], handoff["round"])).fetchone()
    expected_head = json.loads(prior[0])["candidate"]["head_sha"] if prior else handoff["candidate"]["base_sha"]
    if (not proof["invocation_id"] or latest.get("invocation_id") != proof["invocation_id"]
            or latest.get("round") != handoff["round"] or latest.get("owner_epoch") != handoff["owner_epoch"]
            or latest.get("input_head") != expected_head or proof["input_head"] != expected_head
            or latest.get("routing_digest") != digest(run["routing_snapshot"])
            or not latest.get("request_digest") or latest.get("completed") is not True
            or latest.get("verified") is not True or digest(latest) != proof["verification_digest"]):
        raise TransitionError("Missing or stale implementation invocation")
    slot = run["routing_snapshot"]["frozen_slots"]["slot:coder"]
    _check_identity(slot, latest, run["track"])


def _check_identity(slot, record, track):
    result = EngineInvocationResult(exit_code=0, stdout="", stderr="", declared_model=record["declared_model"],
                                    actual_model=record["actual_model"], session_id=record.get("session_id"),
                                    native_steps=tuple(record["native_steps"]), evidence_source=record["source"],
                                    cleanup_receipt=record.get("cleanup_receipt"))
    if (record["requested_variant"] != slot["effort"]
            or not verify_invocation(slot, result, role=record["slot"], track=track)["verified"]):
        raise TransitionError("Stored identity differs from frozen route")


def bind_execution(store, run, handoff, evidence, input_head, invocation_id, *, recover=False):
    """Claim one invocation for one candidate in the same write transaction."""
    candidate = CandidateIdentity.from_dict(handoff["candidate"])
    payload = {
        "invocation_id": invocation_id, "owner_epoch": run["owner_epoch"], "round": handoff["round"],
        "candidate": handoff["candidate"], "input_head": input_head,
        "routing_digest": digest(run["routing_snapshot"]),
        "files_digest": digest(handoff["control_plane_facts"]["changed_files"]),
        "verification_digest": digest(evidence),
    }
    with store.transaction(run_id=run["run_id"]) as conn:
        guard_tx(conn, run, "IMPLEMENT")
        if (handoff["owner_epoch"] != run["owner_epoch"] or handoff["run_id"] != run["run_id"]
                or handoff["round"] != run["round"] + 1):
            raise TransitionError("Unexpected execution handoff")
        _verify_coder(conn, run, handoff, payload)
        rows = conn.execute("SELECT payload_json FROM receipts WHERE receipt_type='execution_binding'")
        for row in rows:
            prior = json.loads(row[0])
            if prior["invocation_id"] == invocation_id:
                if recover and prior == payload:
                    handoff["execution_binding"] = digest(payload)
                    return
                raise TransitionError("Invocation already bound")
        conn.execute("INSERT INTO receipts (run_id,receipt_type,candidate_id,payload_json,created_at) "
                     "VALUES (?, 'execution_binding', ?, ?, ?)",
                     (run["run_id"], candidate.candidate_id, json.dumps(payload, sort_keys=True), utc_now_iso()))
    handoff["execution_binding"] = digest(payload)


def check_binding(conn, run, handoff):
    cid = CandidateIdentity.from_dict(handoff["candidate"]).candidate_id
    if (cid != run["active_candidate_id"] or handoff["round"] != run["round"]
            or handoff["run_id"] != run["run_id"]):
        raise TransitionError("Stale handoff")
    binding = handoff.get("execution_binding")
    slots = run["routing_snapshot"].get("frozen_slots", {})
    if not binding and "slot:coder" not in slots and "slot:auditor" in slots:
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
    _verify_coder(conn, run, handoff, proof)


def _require_native(record):
    if (record.get("origin") != "native" or not record.get("session_id")
            or record.get("source") not in {"codex_turn", "orca_read", "native_assistant_message"}):
        raise TransitionError("Rehearsal or unverified session cannot authorize release")


def _match_review(conn, run, handoff, proof, verdict):
    verification = proof["verification"]
    cid = run["active_candidate_id"]
    row = conn.execute(
        "SELECT * FROM model_invocations WHERE run_id=? AND owner_epoch=? AND phase='VERIFY' "
        "AND role='slot:auditor' AND round=? AND candidate=? AND state='APPLIED' "
        "AND attempt_id=? AND request_id=?",
        (run["run_id"], run["owner_epoch"], run["round"], cid, verification.get("invocation_id"),
         verification.get("request_id"))).fetchone()
    if not row:
        raise TransitionError("Independent review invocation missing")
    data = json.loads(row["checkpoint"])
    inputs = data["input"]
    task = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? AND schema_version='task_contract.v1' "
                        "ORDER BY contract_id DESC LIMIT 1", (run["run_id"],)).fetchone()
    if (not task or inputs.get("task") != digest(json.loads(task[0]))
            or (inputs.get("verifier") == "crossproof" and (verdict.get("crossproof_evidence") or {}).get("ok") is not True)):
        raise TransitionError("Task or verification evidence changed")
    receipts = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND candidate_id=? "
                            "AND receipt_type='model_verification'", (run["run_id"], cid))
    records = [json.loads(r[0]) for r in receipts]
    expected = digest([run["routing_snapshot"], run["repo_id"], run["branch_name"], run["worktree_path"], inputs])
    if (records.count(verification) != 1 or data.get("verification") != verification
            or inputs.get("origin") != verification.get("origin")
            or data.get("verdict_id") != verdict["verdict_id"] or row["fingerprint"] != expected
            or inputs.get("head") != handoff["candidate"]["head_sha"]
            or inputs.get("ci") != proof.get("ci_digest") or not inputs.get("ci")
            or not isinstance(data.get("answer"), dict)
            or verification.get("answer_digest") != digest(data.get("answer"))
            or data["answer"].get("findings") != data.get("findings")
            or verification.get("findings_digest") != digest(data.get("findings"))
            or verification.get("coverage_digest") != digest(sorted(handoff["control_plane_facts"]["changed_files"]))):
        raise TransitionError("Review result or candidate binding changed")
    from gateforge.ops.verify_and_pr import _review_response
    previous = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? AND "
                            "schema_version='verification_verdict.v1' AND round < ? ORDER BY contract_id DESC LIMIT 1",
                            (run["run_id"], run["round"])).fetchone()
    prior_ids = [f["finding_id"] for f in json.loads(previous[0])["findings"]
                 if f["severity"] == "blocking"] if previous else []
    _review_response(json.dumps(data["answer"]), handoff["control_plane_facts"]["changed_files"],
                     prior_ids, verification["origin"] == "rehearsal")
    _require_native(verification)
    if "slot:coder" in run["routing_snapshot"]["frozen_slots"]:
        binding = conn.execute("SELECT payload_json FROM receipts WHERE run_id=? AND candidate_id=? "
                               "AND receipt_type='execution_binding' ORDER BY receipt_id DESC LIMIT 1",
                               (run["run_id"], cid)).fetchone()
        original = json.loads(binding[0])
        coder = conn.execute("SELECT checkpoint FROM model_invocations WHERE run_id=? AND phase='IMPLEMENT' "
                             "AND role='slot:coder' AND round=? AND state='APPLIED' AND attempt_id=?",
                             (run["run_id"], run["round"], original["invocation_id"])).fetchone()
        if not coder:
            raise TransitionError("Original implementation invocation missing")
        record = json.loads(coder[0])["verification"]
        if (digest(record) != original["verification_digest"]
                or record.get("session_id") and record["session_id"] == verification.get("session_id")):
            raise TransitionError("Implementation and review not independent")
        _require_native(record)


def require_release(conn, run, *, head=None):
    def latest(schema):
        row = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? AND schema_version=? "
                           "ORDER BY contract_id DESC LIMIT 1", (run["run_id"], schema)).fetchone()
        if not row:
            raise TransitionError("Missing " + schema)
        return json.loads(row[0])
    if "verification_policy" not in run["routing_snapshot"]:
        raise TransitionError("Legacy release has no frozen verification policy")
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
            or proof.get("source") not in {"NATIVE_MODEL_REVIEW", "REHEARSAL"}
            or proof.get("routing_digest") != digest(run["routing_snapshot"])):
        raise TransitionError("Missing trusted review authority")
    changes = handoff["control_plane_facts"]["changed_files"]
    coverage = verdict.get("review_coverage") or {}
    if (proof.get("verdict_digest") != digest({k: v for k, v in verdict.items() if k != "review_evidence"})
            or proof.get("files_digest") != digest(changes)
            or not changes or coverage.get("total_files") != len(changes)
            or coverage.get("reviewed_files") != len(changes)):
        raise TransitionError("Missing, incomplete or changed review binding")
    verification = proof.get("verification") or {}
    if (verification.get("slot") != "slot:auditor" or verification.get("completed") is not True
            or verification.get("verified") is not True
            or proof["source"] != ("NATIVE_MODEL_REVIEW" if verification.get("origin") == "native" else "REHEARSAL")):
        raise TransitionError("Invalid review verification")
    _check_identity(run["routing_snapshot"]["frozen_slots"]["slot:auditor"], verification, run["track"])
    _match_review(conn, run, handoff, proof, verdict)
    return handoff["candidate"]
