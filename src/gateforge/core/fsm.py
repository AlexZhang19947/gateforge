"""Orthogonal Finite State Machine (Phase x Status) for gateforge."""

from __future__ import annotations

import json
from typing import Any, Callable

from gateforge.contracts.schemas import (
    ContractValidationError,
    validate_execution_handoff,
    validate_task_contract,
    validate_verification_verdict,
)
from gateforge.core.locks import DomainClaimRegistry, OrderedLockManager
from gateforge.core.store import (
    BlockingWALError,
    ControlPlaneStore,
    EpochConflictError,
    PhaseConflictError,
)

PHASES = (
    "SCOUT",
    "ROUTE_PRE_REVIEW",
    "IMPLEMENT",
    "VERIFY",
    "MERGE",
    "STAGING_VERIFY",
    "GATE_DONE",
    "CLOSED",
)

VALID_PHASES = frozenset(PHASES)
ALLOWED_PHASE_TRANSITIONS: dict[str, frozenset[str]] = {
    "SCOUT": frozenset({"SCOUT", "ROUTE_PRE_REVIEW", "IMPLEMENT"}),
    "ROUTE_PRE_REVIEW": frozenset({"ROUTE_PRE_REVIEW", "IMPLEMENT"}),
    "IMPLEMENT": frozenset({"IMPLEMENT", "VERIFY"}),
    "VERIFY": frozenset({"VERIFY", "IMPLEMENT", "MERGE"}),
    "MERGE": frozenset({"MERGE", "STAGING_VERIFY", "GATE_DONE"}),
    "STAGING_VERIFY": frozenset({"STAGING_VERIFY", "GATE_DONE", "IMPLEMENT"}),
    "GATE_DONE": frozenset({"GATE_DONE", "CLOSED"}),
    "CLOSED": frozenset({"CLOSED"}),
}
VALID_STATUSES = frozenset(
    {
        "READY",
        "RUNNING",
        "WAITING_LOCK",
        "WAITING_HUMAN",
        "BLOCKED",
        "TAKEN_OVER",
        "PENDING_DONE",
        "UNKNOWN",
        "FAILED",
        "CANCELLED",
        "SUPERSEDED",
        "COMPLETED",
    }
)
# SEALED is reserved for the resolution transaction. It is deliberately
# absent from VALID_STATUSES so a generic transition cannot create it.
TERMINAL_STATUSES = frozenset({"CANCELLED", "SUPERSEDED", "COMPLETED", "SEALED"})
HALTING_STATUSES = frozenset(
    {
        "SEALED",
        "WAITING_HUMAN",
        "BLOCKED",
        "UNKNOWN",
        "TAKEN_OVER",
        "WAITING_LOCK",
        "PENDING_DONE",
        "FAILED",
        "CANCELLED",
        "SUPERSEDED",
        "COMPLETED",
    }
)


class TransitionError(RuntimeError):
    """Raised when a state transition violates FSM invariants."""


class PolicyGateError(RuntimeError):
    """Raised when a branch, hotfix, or production gate blocks an unauthorized action."""


def match_high_risk_paths(changed_files: list[str], high_risk_prefixes: list[str]) -> list[str]:
    hits: list[str] = []
    for path in changed_files:
        norm = path.lstrip("./")
        for prefix in high_risk_prefixes:
            p = prefix.lstrip("./")
            if norm == p or norm.startswith(p.rstrip("/") + "/") or (p.endswith("/") and norm.startswith(p)):
                hits.append(path)
                break
    return hits


def determine_initial_track(*, tier: str, risk: str, expected_paths: list[str], high_risk_paths: list[str]) -> str:
    if tier == "L" or risk == "high" or bool(match_high_risk_paths(expected_paths, high_risk_paths)):
        return "heavy"
    if tier == "M":
        return "standard"
    return "fast"


def check_branch_and_production_gate(
    *,
    profile: dict[str, Any],
    base_branch: str,
    head_branch: str,
    task_kind: str,
    human_prod_approved: bool = False,
    human_hotfix_approved: bool = False,
) -> None:
    """Enforce release_topology branch rules and mandatory_human production gate."""
    topo = profile.get("release_topology", {})
    mode = topo.get("mode", "trunk_based")
    prod_branch = topo.get("production_branch", "main")
    integ_branch = topo.get("integration_branch", "develop")

    if mode == "two_stage_promotion":
        if task_kind == "hotfix":
            if base_branch != prod_branch:
                raise PolicyGateError(f"hotfix must target production branch {prod_branch!r}, got {base_branch!r}")
            if not (human_hotfix_approved and human_prod_approved):
                raise PolicyGateError("HOTFIX_APPROVAL_REQUIRED: hotfix requires explicit human hotfix + production approval")
            return
        if base_branch == prod_branch:
            if head_branch != integ_branch:
                raise PolicyGateError(
                    f"PR_TARGET_BRANCH_FORBIDDEN: routine PR cannot target {prod_branch!r} directly (use {integ_branch!r})"
                )
            if not human_prod_approved:
                raise PolicyGateError("PRODUCTION_GATE_MANDATORY_HUMAN: promotion to production requires human approval")
    elif mode == "trunk_based":
        if base_branch == prod_branch and topo.get("trunk_merge_triggers_production", False):
            if not human_prod_approved:
                raise PolicyGateError(
                    "PRODUCTION_GATE_MANDATORY_HUMAN: trunk_based merge triggers production deploy without human approval"
                )


class RunStateMachine:
    """Transactional FSM controller backed by ControlPlaneStore."""

    def __init__(
        self,
        store: ControlPlaneStore,
        *,
        locks: OrderedLockManager | None = None,
        claims: DomainClaimRegistry | None = None,
        max_pre_handoff_retries: int = 3,
        max_review_rounds: int = 6,
    ) -> None:
        self.store = store
        self.locks = locks or OrderedLockManager(store)
        self.claims = claims or DomainClaimRegistry(store)
        self.max_pre_handoff_retries = max_pre_handoff_retries
        self.max_review_rounds = max_review_rounds

    def start_run(
        self,
        *,
        task_contract: dict[str, Any],
        routing_snapshot: dict[str, Any],
        branch_name: str | None = None,
        worktree_path: str | None = None,
        pending_worktree: bool = False,
    ) -> dict[str, Any]:
        validate_task_contract(task_contract)
        # Bind even an absent policy on business runs. Historical probe routes
        # retain their original serialized form for read-only reconciliation.
        routing_snapshot = {"verification_policy": None, **routing_snapshot}
        run = self.store.create_run(
            run_id=task_contract["run_id"],
            project_id=task_contract["project_id"],
            repo_id=task_contract["repo_id"],
            phase="SCOUT",
            status="BLOCKED" if pending_worktree else "READY",
            track=task_contract["track"],
            task_kind=task_contract["task_kind"],
            routing_snapshot=routing_snapshot,
            branch_name=branch_name,
            worktree_path=worktree_path,
        )
        self.store.save_contract(
            run["run_id"],
            run["owner_epoch"],
            "task_contract.v1",
            task_contract,
        )
        for dom in task_contract.get("shared_domains", []):
            self.claims.claim(repo_id=task_contract["repo_id"], domain_id=dom, run_id=run["run_id"],
                              owner_epoch=run["owner_epoch"])
        return run

    def transition(
        self,
        run_id: str,
        expected_epoch: int,
        *,
        phase: str | None = None,
        status: str | None = None,
        event_type: str = "STATE_TRANSITION",
        event_payload: dict[str, Any] | None = None,
        pre_commit_check: Callable[[Any], None] | None = None,
        require_no_blocking_wal: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        run = self.store.business_run(run_id)
        if run["status"] in TERMINAL_STATUSES:
            raise TransitionError(f"Run {run_id} is already in terminal status {run['status']}")
        if phase is not None and phase not in VALID_PHASES:
            raise TransitionError(f"Unknown phase: {phase!r}")
        if status is not None and status not in VALID_STATUSES:
            raise TransitionError(f"Unknown status: {status!r}")
        current_phase = str(run["phase"])
        if phase is not None:
            if phase == "CLOSED":
                raise TransitionError("Direct transition to CLOSED is forbidden; use confirm_done()")
            allowed_targets = ALLOWED_PHASE_TRANSITIONS.get(current_phase, frozenset())
            if phase not in allowed_targets:
                raise TransitionError(
                    f"Illegal phase transition for run {run_id}: {current_phase!r} -> {phase!r} "
                    f"(allowed: {sorted(allowed_targets)})"
                )

        updates: dict[str, Any] = dict(extra)
        if phase is not None:
            updates["phase"] = phase
        if status is not None:
            updates["status"] = status
        try:
            return self.store.update_run_cas(
                run_id,
                expected_epoch,
                expected_phase=current_phase,
                expected_status=run["status"],
                require_no_blocking_wal=require_no_blocking_wal,
                pre_commit_check=pre_commit_check,
                event_type=event_type,
                event_payload=event_payload or updates,
                **updates,
            )
        except PhaseConflictError as exc:
            raise TransitionError(str(exc)) from exc

    def record_pre_handoff_failure(
        self,
        run_id: str,
        expected_epoch: int,
        reason: str,
        *,
        has_continuing_executor: bool = False,
        recovery_suggestion: str | None = None,
        timed_out: bool = False,
        exit_reason: str | None = None,
        cleanup_receipt: dict[str, Any] | None = None,
        pre_commit_check: Callable[[Any], None] | None = None,
        require_no_blocking_wal: bool = False,
    ) -> dict[str, Any]:
        run = self.store.business_run(run_id)
        retries = int(run["pre_handoff_retries"]) + 1
        retries_exceeded = retries > self.max_pre_handoff_retries
        payload: dict[str, Any] = {
            "retries": retries,
            "reason": reason,
            "has_continuing_executor": bool(has_continuing_executor),
            "timed_out": bool(timed_out),
        }
        if exit_reason is not None:
            payload["exit_reason"] = exit_reason
        if cleanup_receipt is not None:
            payload["cleanup_receipt"] = cleanup_receipt

        if retries_exceeded or not has_continuing_executor:
            suggestion = recovery_suggestion or (
                "Inspect worktree changes and failure receipt, then resume in-place or hand off manually."
            )
            payload["recovery_suggestion"] = suggestion
            event_type = "PRE_HANDOFF_RETRY_EXCEEDED" if retries_exceeded else "PRE_HANDOFF_BLOCKED"
            return self.transition(
                run_id,
                expected_epoch,
                phase="IMPLEMENT",
                status="BLOCKED",
                pre_handoff_retries=retries,
                active_executor_pid=None,
                pre_commit_check=pre_commit_check,
                require_no_blocking_wal=require_no_blocking_wal,
                event_type=event_type,
                event_payload=payload,
            )
        return self.transition(
            run_id,
            expected_epoch,
            phase="IMPLEMENT",
            status="RUNNING",
            pre_handoff_retries=retries,
            pre_commit_check=pre_commit_check,
            require_no_blocking_wal=require_no_blocking_wal,
            event_type="PRE_HANDOFF_RETRY",
            event_payload=payload,
        )

    def submit_handoff(
        self,
        run_id: str,
        expected_epoch: int,
        handoff: dict[str, Any],
        *,
        high_risk_paths: list[str] | None = None,
        extra_pre_commit_check: Callable[[Any], None] | None = None,
    ) -> dict[str, Any]:
        return self._accept_handoff(run_id, expected_epoch, handoff, high_risk_paths, extra_pre_commit_check)

    def _accept_handoff(self, run_id, expected_epoch, handoff, high_risk_paths,
                        extra_pre_commit_check=None, *, handback=False):
        run = self.store.business_run(run_id)
        if handback and (run["status"] != "TAKEN_OVER" or run["owner_epoch"] != expected_epoch):
            raise TransitionError("Handback owner changed")
        validate_execution_handoff(handoff, task_kind=run["task_kind"], control_plane_verified=True)
        from gateforge.verification.pre_handoff import validate_handoff_scope
        tasks = self.store.get_contracts(run_id, "task_contract.v1")
        if len(tasks) != 1 or tasks[0]["task_kind"] != run["task_kind"]:
            raise TransitionError("Missing or ambiguous task contract")
        validate_handoff_scope(handoff, tasks[0], self.store.db_path.parent)
        cid = handoff["candidate"]["candidate_id"]
        facts = handoff["control_plane_facts"]
        changed = facts["changed_files"]
        hits = list(match_high_risk_paths(changed, high_risk_paths or []))
        for recorded_hit in facts.get("high_risk_paths_hit") or []:
            if isinstance(recorded_hit, str) and recorded_hit and recorded_hit not in hits:
                hits.append(recorded_hit)

        new_track = run["track"]
        upgraded = False
        if hits and new_track != "heavy":
            new_track = "heavy"
            upgraded = True

        next_status = "WAITING_HUMAN" if hits else "RUNNING"
        results = dict(run.get("phase_results") or {})
        if hits:
            results["HIGH_RISK_GATE"] = "WAITING_HUMAN"

        def _save_handoff_in_tx(conn: Any) -> None:
            row = conn.execute(
                "SELECT phase, status, phase_results_json, round, track, active_candidate_id FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise TransitionError(f"Run not found: {run_id}")
            if row["phase"] not in {"IMPLEMENT", "VERIFY"}:
                raise TransitionError(
                    f"Cannot submit handoff when run {run_id} is in phase {row['phase']!r}"
                )
            if handback:
                if (row["status"] != "TAKEN_OVER" or row["round"] + 1 != handoff["round"]
                        or any(row[key] != run[key] for key in ("phase", "track", "active_candidate_id"))
                        or json.loads(row["phase_results_json"]) != run["phase_results"]):
                    raise TransitionError("Handback input changed")
                originals = conn.execute("SELECT payload_json FROM contracts WHERE run_id=? "
                                         "AND schema_version='task_contract.v1'", (run_id,))
                if [json.loads(r[0]) for r in originals] != tasks:
                    raise TransitionError("Handback contract changed")
                from gateforge.contracts.local import digest
                self.store._append_event_tx(conn, run_id, expected_epoch + 1, "HUMAN_HANDBACK",
                                            {"input": digest([handoff, high_risk_paths or []])})
            elif row["status"] in HALTING_STATUSES:
                raise TransitionError(
                    f"Cannot submit handoff when run {run_id} is in halting status {row['status']!r}"
                )
            live_results = json.loads(row["phase_results_json"] or "{}")
            if live_results.get("HIGH_RISK_GATE") == "WAITING_HUMAN":
                raise TransitionError(
                    f"HIGH_RISK_GATE_REQUIRED: run {run_id} is WAITING_HUMAN; cannot submit handoff"
                )
            if run["task_kind"] == "bugfix":
                check = conn.execute(
                    "SELECT checkpoint FROM model_invocations WHERE run_id=? AND owner_epoch=? "
                    "AND round=? AND role='slot:coder' AND state='CHECKED'",
                    (run_id, expected_epoch, handoff["round"]),
                ).fetchone()
                if not check or json.loads(check[0]).get("handoff") != {
                    key: value for key, value in handoff.items() if key != "execution_binding"
                }:
                    raise TransitionError("Bugfix requires original control-plane checks")
            if extra_pre_commit_check is not None:
                extra_pre_commit_check(conn)
            self.store._save_contract_tx(
                conn,
                run_id,
                "execution_handoff.v1",
                handoff,
                candidate_id=cid,
                round_num=handoff["round"],
            )

        return self.transition(
            run_id,
            expected_epoch,
            phase="VERIFY",
            status=next_status,
            track=new_track,
            round=handoff["round"],
            pre_handoff_retries=0,
            active_candidate_id=cid,
            active_executor_pid=None,
            phase_results=results,
            require_no_blocking_wal=True,
            pre_commit_check=_save_handoff_in_tx,
            increment_epoch=handback,
            event_type="HANDOFF_ACCEPTED",
            event_payload={
                "candidate_id": cid,
                "track_upgraded": upgraded,
                "high_risk_hits": hits,
                "high_risk_gate_required": bool(hits),
            },
        )

    def approve_high_risk_gate(
        self,
        run_id: str,
        expected_epoch: int,
        *,
        human_approved: bool = False,
        approver: str = "",
    ) -> dict[str, Any]:
        """Explicitly clear HIGH_RISK_GATE after human review."""
        if human_approved is not True:
            raise PolicyGateError("HIGH_RISK_GATE_REQUIRED: approve_high_risk_gate requires human_approved=True")
        run = self.store.business_run(run_id)
        results = dict(run.get("phase_results") or {})
        results["HIGH_RISK_GATE"] = "APPROVED"
        return self.transition(
            run_id,
            expected_epoch,
            status="RUNNING",
            phase_results=results,
            event_type="HIGH_RISK_GATE_APPROVED",
            event_payload={"approver": approver},
        )

    def submit_verdict(
        self,
        run_id: str,
        expected_epoch: int,
        verdict: dict[str, Any],
        *,
        extra_pre_commit_check: Callable[[Any], None] | None = None,
    ) -> dict[str, Any]:
        run = self.store.business_run(run_id)
        validate_verification_verdict(verdict)
        if (run.get("phase_results") or {}).get("HIGH_RISK_GATE") == "WAITING_HUMAN" or run.get("status") == "WAITING_HUMAN":
            raise TransitionError(
                "HIGH_RISK_GATE_REQUIRED: run is WAITING_HUMAN; explicit human approval is required before verdict progression"
            )
        if run.get("status") in HALTING_STATUSES:
            raise TransitionError(
                f"Run {run_id} is in halting status {run.get('status')!r}; verdict progression refused"
            )
        if verdict["bound_candidate_id"] != run["active_candidate_id"]:
            raise TransitionError(
                f"Stale verdict candidate {verdict['bound_candidate_id']} != active {run['active_candidate_id']}"
            )

        def _check_verdict_preconditions_in_tx(conn: Any) -> None:
            row = conn.execute(
                "SELECT active_candidate_id, status, phase_results_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise TransitionError(f"Run not found: {run_id}")
            live_results = json.loads(row["phase_results_json"] or "{}")
            if live_results.get("HIGH_RISK_GATE") == "WAITING_HUMAN" or row["status"] == "WAITING_HUMAN":
                raise TransitionError(
                    "HIGH_RISK_GATE_REQUIRED: run entered WAITING_HUMAN before verdict commit"
                )
            if row["status"] in HALTING_STATUSES:
                raise TransitionError(
                    f"Run {run_id} is in halting status {row['status']!r}; verdict commit refused"
                )
            if row["active_candidate_id"] != verdict["bound_candidate_id"]:
                raise TransitionError(
                    f"Stale verdict candidate {verdict['bound_candidate_id']} != live {row['active_candidate_id']}"
                )
            if extra_pre_commit_check is not None:
                extra_pre_commit_check(conn)
            self.store._save_contract_tx(
                conn,
                run_id,
                "verification_verdict.v1",
                verdict,
                candidate_id=verdict["bound_candidate_id"],
                round_num=verdict["round"],
            )

        decision = verdict["tribunal_decision"]
        if decision == "UPHELD":
            return self.transition(
                run_id,
                expected_epoch,
                phase="MERGE",
                status="READY",
                event_type="VERDICT_UPHELD",
                require_no_blocking_wal=True,
                pre_commit_check=_check_verdict_preconditions_in_tx,
            )
        if decision == "ARBITRATION_REQUIRED" or verdict["oscillation_detected"]:
            return self.transition(
                run_id,
                expected_epoch,
                phase="VERIFY",
                status="WAITING_HUMAN",
                event_type="GATE_ARBITRATION",
                require_no_blocking_wal=True,
                pre_commit_check=_check_verdict_preconditions_in_tx,
            )
        if decision == "BLOCKED":
            return self.transition(
                run_id,
                expected_epoch,
                phase="VERIFY",
                status="BLOCKED",
                event_type="VERDICT_BLOCKED",
                require_no_blocking_wal=True,
                pre_commit_check=_check_verdict_preconditions_in_tx,
            )
        if verdict["round"] >= self.max_review_rounds:
            return self.transition(
                run_id,
                expected_epoch,
                phase="VERIFY",
                status="WAITING_HUMAN",
                event_type="MAX_ROUNDS_ARBITRATION",
                require_no_blocking_wal=True,
                pre_commit_check=_check_verdict_preconditions_in_tx,
            )
        return self.transition(
            run_id,
            expected_epoch,
            phase="IMPLEMENT",
            status="READY",
            event_type="CHANGES_REQUESTED",
            require_no_blocking_wal=True,
            pre_commit_check=_check_verdict_preconditions_in_tx,
        )

    def mark_staging_not_applicable(
        self,
        run_id: str,
        expected_epoch: int,
        *,
        pre_commit_check: Callable[[Any], None] | None = None,
        require_no_blocking_wal: bool = False,
    ) -> dict[str, Any]:
        run = self.store.business_run(run_id)
        results = dict(run["phase_results"])
        results["STAGING_VERIFY"] = "NOT_APPLICABLE"
        return self.transition(
            run_id,
            expected_epoch,
            phase="GATE_DONE",
            status="WAITING_HUMAN",
            phase_results=results,
            pre_commit_check=pre_commit_check,
            require_no_blocking_wal=require_no_blocking_wal,
            event_type="STAGING_NOT_APPLICABLE",
        )

    def takeover(
        self,
        run_id: str,
        expected_epoch: int,
        *,
        is_executor_stopped_fn: Callable[[int | None], bool],
    ) -> dict[str, Any]:
        """Pause run for human editing; refuses takeover if active executor has not stopped."""
        run = self.store.business_run(run_id)
        if run["status"] in TERMINAL_STATUSES:
            raise TransitionError(f"Cannot takeover terminal run {run_id}")
        self.store.assert_epoch(run_id, expected_epoch)
        if not is_executor_stopped_fn(run.get("active_executor_pid")):
            raise TransitionError("TAKEOVER_DENIED: active executor is still running; stop it before takeover")
        def unchanged_executor(db):
            pid = db.execute("SELECT active_executor_pid FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
            if pid != run.get("active_executor_pid"):
                raise TransitionError("TAKEOVER_DENIED: executor changed")
        return self.store.update_run_cas(
            run_id,
            expected_epoch,
            increment_epoch=True, pre_commit_check=unchanged_executor,
            expected_phase=run["phase"], expected_status=run["status"],
            status="TAKEN_OVER",
            active_executor_pid=None,
            event_type="HUMAN_TAKEOVER",
        )

    def handback(
        self,
        run_id: str,
        expected_epoch: int,
        *,
        handoff: dict[str, Any],
        high_risk_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return control from human to FSM: increments epoch, preserves round, validates PreHandoffHook output."""
        run = self.store.business_run(run_id)
        if (type(expected_epoch) is not int or not isinstance(handoff, dict)
                or handoff.get("human_authored") is not True or handoff.get("run_id") != run_id
                or type(handoff.get("round")) is not int or type(handoff.get("owner_epoch")) is not int
                or handoff["owner_epoch"] != expected_epoch):
            raise TransitionError("Human handback must match the original task and owner")
        from copy import deepcopy
        from gateforge.contracts.local import digest
        material, paths = deepcopy((handoff, high_risk_paths or []))
        original = digest([material, paths])
        material["owner_epoch"] = expected_epoch + 1

        def unchanged(conn):
            if digest([handoff, high_risk_paths or []]) != original:
                raise TransitionError("Human submission changed before acceptance")
        if run["status"] != "TAKEN_OVER":
            # Only the exact accepted submission may be retried after a lost response.
            from gateforge.core.redactor import redact_obj
            events = [event for event in self.store.list_events(run_id)
                      if event["owner_epoch"] == expected_epoch + 1
                      and event["event_type"] in {"HUMAN_HANDBACK", "HANDOFF_ACCEPTED"}]
            history = self.store.get_contracts(run_id, "execution_handoff.v1")
            if (run["owner_epoch"] == expected_epoch + 1 and run["phase"] == "VERIFY"
                    and run["round"] == material["round"] and history
                    and len(events) >= 2 and events[-2]["event_type"] == "HUMAN_HANDBACK"
                    and events[-2]["payload"].get("input") == digest([material, paths])
                    and events[-1]["event_type"] == "HANDOFF_ACCEPTED"
                    and history[-1] == redact_obj(material)
                    and run["active_candidate_id"] == material["candidate"]["candidate_id"]):
                return run
            raise TransitionError("Handback requires a current takeover")
        if run["round"] + 1 != material["round"]:
            raise TransitionError("Handback must advance exactly one round")
        # update_run_cas executes the handoff guard, contract, epoch and events
        # inside one transaction, including the final pending-WAL check.
        return self._accept_handoff(run_id, expected_epoch, material, paths, unchanged, handback=True)

    def abort(self, run_id: str, expected_epoch: int, reason: str = "") -> dict[str, Any]:
        return self.transition(
            run_id,
            expected_epoch,
            status="CANCELLED", increment_epoch=True,
            event_type="RUN_ABORTED",
            event_payload={"reason": reason},
        )

    def supersede(self, run_id: str, expected_epoch: int, replaced_by: str) -> dict[str, Any]:
        return self.transition(
            run_id,
            expected_epoch,
            status="SUPERSEDED", increment_epoch=True,
            event_type="RUN_SUPERSEDED",
            event_payload={"replaced_by": replaced_by},
        )
