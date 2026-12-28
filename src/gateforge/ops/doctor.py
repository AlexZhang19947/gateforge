"""Environment and configuration self-check (`gateforge doctor`)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from gateforge.routing.config import ConfigError, load_models_config, load_project_profile


def run_doctor(
    *,
    project_id: str | None = None,
    config_root: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    ok = True

    py_ok = sys.version_info >= (3, 10)
    checks.append({"name": "python_version", "ok": py_ok, "detail": sys.version.split()[0]})
    ok = ok and py_ok

    for tool in ("git", "gh", "codex", "opencode", "orca", "dsh", "pi", "claude", "crossproof"):
        found = shutil.which(tool)
        required = tool == "git"
        tool_ok = (found is not None) if required else True
        checks.append({"name": f"cli:{tool}", "ok": tool_ok, "detail": found or "not_in_path", "required": required})
        ok = ok and tool_ok

    try:
        models_cfg = load_models_config(config_root=config_root)
        checks.append(
            {
                "name": "config:models.json",
                "ok": True,
                "detail": f"pools={len(models_cfg.get('pools', {}))}, slots={len(models_cfg.get('slots', {}))}",
            }
        )
    except ConfigError as exc:
        checks.append({"name": "config:models.json", "ok": False, "detail": str(exc)})
        ok = False

    if project_id:
        try:
            prof = load_project_profile(project_id, repo_root=repo_root, config_root=config_root)
            checks.append(
                {
                    "name": f"profile:{project_id}",
                    "ok": True,
                    "detail": f"mode={prof.get('release_topology', {}).get('mode')}, repos={list(prof.get('repos', {}).keys())}",
                }
            )
            if any(row["name"] == "config:models.json" and row["ok"] for row in checks):
                from gateforge.routing.policy import build_frozen_routing_snapshot
                from gateforge.routing.readiness import route_readiness
                route = build_frozen_routing_snapshot(models_cfg=models_cfg, profile=prof, track="standard")
                matrix = {f"{tier}/{risk}": route_readiness(route, prof, tier, risk)
                          for tier in ("S", "M", "L") for risk in ("normal", "high")}
                checks.append({"name": "delivery_matrix", "ok": not any(x["blockers"] for x in matrix.values()),
                               "detail": matrix})
                ok = ok and checks[-1]["ok"]
            cp_cfg = prof.get("crossproof")
            if isinstance(cp_cfg, dict) and cp_cfg:
                cp_bin = str(cp_cfg.get("bin") or "crossproof")
                cp_found = shutil.which(cp_bin) or (cp_bin if Path(cp_bin).is_file() else None)
                requires_cp = (
                    cp_cfg.get("discuss_verifier") == "crossproof"
                    or cp_cfg.get("verify_verifier") == "crossproof"
                )
                cp_ok = not requires_cp
                checks.append(
                    {
                        "name": f"crossproof:{project_id}",
                        "ok": cp_ok,
                        "detail": (
                            "CROSSPROOF_ISOLATION_REQUIRED "
                            f"tiers={cp_cfg.get('enabled_tiers')}, risks={cp_cfg.get('enabled_risks')}, "
                            f"discuss={cp_cfg.get('discuss_verifier')}, verify={cp_cfg.get('verify_verifier')}, "
                            f"bin={cp_found or 'not_in_path'}, auto_trace_dir={cp_cfg.get('auto_trace_dir')}"
                        ),
                    }
                )
                ok = ok and cp_ok
        except ConfigError as exc:
            checks.append({"name": f"profile:{project_id}", "ok": False, "detail": str(exc)})
            ok = False

    return {"ok": ok, "checks": checks}


def runtime_report(*, project_id, config_root, state_root, slot_name, probe=False):
    """The default doctor never reaches this entry point."""
    from gateforge.adapters.go_runtime import GoRuntime
    from gateforge.adapters.isolation import IsolationError
    from gateforge.routing.policy import RoutingPolicyError, build_frozen_routing_snapshot
    from gateforge.routing.quota import check_capacity
    from gateforge.core.fsm import TransitionError

    report = {"ok": False, "mode": "probe" if probe else "runtime", "slot": slot_name,
              "inference": "NOT_STARTED"}
    try:
        if not project_id:
            raise RoutingPolicyError("PROJECT_REQUIRED")
        profile = load_project_profile(project_id, config_root=config_root)
        route = build_frozen_routing_snapshot(models_cfg=load_models_config(config_root), profile=profile,
                                              track="standard")
        slot = route["frozen_slots"].get(slot_name, {})
        if slot.get("provider_id") != "opencode-go":
            raise RoutingPolicyError("UNSUPPORTED: Go runtime slot required")
        runtime = GoRuntime(slot, config_root, project_id, slot_name, probe=probe, state_root=state_root)
        check_capacity(state_root, slot["subscription_policy"])
        if probe and (state_root / "state.db").exists():
            from contextlib import closing
            from gateforge.core.store import ControlPlaneStore
            # Use the locally bound attestation before any OpenCode operation.
            # Repeat the check in the registration transaction to close races.
            _, proof, _, _ = runtime._binding()
            with closing(ControlPlaneStore(state_root / "state.db", read_only=True)._connect()) as db:
                _check_probe_registration(db, project_id, slot["subscription_policy"]["workspace_ref"],
                                          proof["checked_at"])
        report["runtime"] = runtime.preflight()
        check_capacity(state_root, slot["subscription_policy"])
        if probe:
            try:
                _probe(runtime, state_root, route, report)
            finally:
                report["runtime"] = runtime.report
        report["ok"] = True
    except (RoutingPolicyError, IsolationError, TransitionError) as exc:
        report["reason"] = str(exc)
    except Exception as exc:
        report["reason"] = type(exc).__name__
    return report


def _check_probe_registration(conn, project, workspace, checked_at):
    """Check existing attempts inside the registration transaction.

    Older IDs included mutable code. A proof valid when a prior probe was
    registered cannot establish a new grant. An unresolved dispatch remains
    blocked even with a later proof and spare capacity.
    """
    import json
    from datetime import datetime, timezone
    from gateforge.routing.policy import RoutingPolicyError

    issued = datetime.fromtimestamp(checked_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT r.routing_snapshot_json, m.role FROM runs r "
        "LEFT JOIN model_invocations m ON m.run_id=r.run_id "
        "WHERE (r.repo_id='synthetic:probe' OR substr(r.run_id,1,6)='probe_') AND "
        "(r.created_at >= ? OR m.state IN ('DISPATCHED','UNKNOWN'))", (issued,))
    for route, role in rows:
        slots = json.loads(route).get("frozen_slots", {})
        previous = [slots.get(role, {})] if role else slots.values()
        scopes = {(slot.get("subscription_policy") or {}).get("workspace_ref") for slot in previous}
        if not scopes or None in scopes or workspace in scopes:
            raise RoutingPolicyError("PROBE_ALREADY_REGISTERED")


def _probe(runtime, state_root, route, report):
    """One fixed prompt per operator attestation. No project paths, tools or recovery dispatch."""
    import sqlite3
    from gateforge.core.metering import HOOK_DENIALS
    from gateforge.core.model_invocation import Attempt, digest
    from gateforge.core.store import ControlPlaneStore
    from gateforge.ops.execution import guard_tx
    from gateforge.routing.identity import verify_invocation
    from gateforge.routing.policy import RoutingPolicyError

    # A plugin, binary, slot or title change affects execution identity only.
    runtime._guard()
    grant = runtime.report
    rid = "probe_" + digest(["go-probe-v1", runtime.project, grant["account_ref"],
                              grant["workspace_ref"], grant["checked_at"]])
    class FirstProbe(ControlPlaneStore):
        # Private to the one fresh registration. Never reopen an old run as a controller.
        registered = False

        def _guard_writes(self, db, run_id):
            from gateforge.core.probe_guard import refuse
            if run_id != rid:
                refuse()
            row = db.execute("SELECT repo_id FROM runs WHERE run_id=?", (rid,)).fetchone()
            if not self.registered and row:
                raise sqlite3.IntegrityError("duplicate probe registration")
            if self.registered and (not row or row[0] != "synthetic:probe"):
                refuse()

    store = FirstProbe(state_root / "state.db")
    report["run_id"] = rid
    try:
        run = store.create_run(run_id=rid, project_id=runtime.project, repo_id="synthetic:probe",
                               phase="IMPLEMENT", status="RUNNING", track="standard", routing_snapshot=route,
                               pre_insert_check=lambda conn: _check_probe_registration(
                                   conn, runtime.project, grant["workspace_ref"], grant["checked_at"]))
    except sqlite3.IntegrityError:
        raise RoutingPolicyError("PROBE_ALREADY_REGISTERED") from None
    store.registered = True
    attempt = Attempt.prepare(store, run, runtime.role, {"binding": runtime.identity},
                              lambda conn: guard_tx(conn, run, "IMPLEMENT"))
    report["inference"] = "UNKNOWN"
    result = attempt.dispatch(lambda: runtime.invoke(prompt="Reply with OK only.", cwd=None,
                              model=runtime.slot["model"], effort=runtime.slot["effort"], timeout_seconds=90))
    proof = verify_invocation(runtime.slot, result, role=runtime.role, track="standard")
    proof["runtime"] = runtime.report
    proof["invocation_id"] = attempt.attempt_id
    proof["request_id"] = attempt.request_id
    if (not proof["verified"] or not proof["completed"] or result.exit_reason != "completed"
            or result.stdout.strip() != "OK" or len(result.native_steps) != 1):
        attempt.advance("DISPATCHED", "UNKNOWN", verification=proof)
        code = runtime.report.get("diagnostic")
        raise RoutingPolicyError(code if code in HOOK_DENIALS else "PROBE_UNVERIFIED")
    attempt.advance("DISPATCHED", "RESULT", verification=proof)
    store.update_run_cas(rid, run["owner_epoch"], expected_phase="IMPLEMENT",
                         pre_commit_check=lambda conn: attempt.advance_tx(conn, "RESULT", "APPLIED"),
                         status="COMPLETED", require_no_blocking_wal=True)
    report.update(inference="VERIFIED", steps=1, billing="UNKNOWN", usage=result.usage)
