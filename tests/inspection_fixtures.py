"""Shared offline test fixtures extracted from archived v2 invocation inspection tests."""

from __future__ import annotations

import sqlite3
from contextlib import closing

from gateforge.core.model_invocation import Attempt


def seed_ledger(root, state="UNKNOWN", *, cap=1, verified=False):
    from legacy_probe import LegacyStore

    store = LegacyStore(root / "state.db")
    policy = dict(account_ref="b" * 64, workspace_ref="a" * 64, runtime_id="synthetic", max_in_flight=cap)
    slot = dict(
        model="opencode-go/deepseek-v4.1-flash",
        provider_id="opencode-go",
        model_id="deepseek-v4.1-flash",
        effort="high",
        subscription_policy=policy,
    )
    route = {"frozen_slots": {"slot:coder": slot}}
    if verified:
        from gateforge.routing.policy import build_frozen_routing_snapshot

        route = build_frozen_routing_snapshot(
            models_cfg={
                "pools": {"go": {"provider": "opencode-go", "family": "deepseek", "subscription_policy": policy}},
                "slots": {"slot:coder": {"pool": "go", "model": slot["model"], "effort": "high"}},
            },
            profile={"project_id": "PRIVATE_MARKER", "data_tier": "public"},
            track="standard",
        )
        slot = route["frozen_slots"]["slot:coder"]
        policy = slot["subscription_policy"]
    run = store.create_run(
        run_id="probe_" + "d" * 64,
        project_id="PRIVATE_MARKER",
        repo_id="synthetic:probe",
        phase="IMPLEMENT",
        track="standard",
        status="RUNNING",
        routing_snapshot=route,
    )
    if state == "NO_ATTEMPT":
        return None
    attempt = Attempt.prepare(store, run, "slot:coder", {"binding": "d" * 64}, lambda conn: None)
    if state != "PREPARED":
        attempt.advance("PREPARED", "DISPATCHED")
        proof = {}
        if verified:
            proof["verification"] = {
                "source": "native_assistant_message",
                "identity_status": "VERIFIED",
                "verified": True,
                "actual_model": slot["model"],
                "session_id": "ses_synthetic",
                "completed": True,
                "invocation_id": attempt.attempt_id,
                "request_id": attempt.request_id,
                "slot": "slot:coder",
                "track": "standard",
                "declared_model": slot["model"],
                "requested_variant": "high",
                "native_steps": [
                    {
                        "model": slot["model_id"],
                        "provider": "opencode-go",
                        "variant": "high",
                        "finish": "stop",
                        "message_id": "msg_synthetic",
                    }
                ],
                "observed_events": {"step_start": 1},
                "meter": {
                    "schema": "meter.v1",
                    "status": "PARTIAL",
                    "steps": 1,
                    "duplicates": 0,
                    "groups": {"primary": {"steps": 1, "kind": "delta", "input": 3, "provider_usd": None}},
                    "events": {"step_start": 1},
                    "tokens": {"input": 3},
                    "provider_usd": None,
                },
                "runtime": {
                    **policy,
                    "binding": "d" * 64,
                    "mode": "probe",
                    "service": "standalone",
                    "expires_at": attempt.read()[1]["started_ns"] // 10**9 + 1800,
                },
            }
        attempt.advance("DISPATCHED", "UNKNOWN" if state == "UNKNOWN" else "RESULT", **proof)
    if state == "CHECKING":
        attempt.advance("RESULT", "COMMITTING")
        attempt.advance("COMMITTING", "COMMITTED")
        attempt.advance("COMMITTED", "CHECKING")
    return attempt


def native(path, *, empty=False):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            """
            CREATE TABLE session_v2(id TEXT PRIMARY KEY,version TEXT,parent_id TEXT,time_suspended INTEGER,
                doorbell INTEGER,time_idle INTEGER,time_busy INTEGER,resume_attempts INTEGER,model TEXT);
            INSERT INTO session_v2 VALUES ('PRIVATE_MARKER','2.6.7',NULL,1,0,NULL,1,0,
                '{"providerID":"opencode-go","id":"deepseek-v4.1-flash","variant":"high"}');
            CREATE TABLE session_message(session_id TEXT,type TEXT,data TEXT);
            INSERT INTO session_message VALUES ('PRIVATE_MARKER','user','PRIVATE_BODY');
            CREATE TABLE session_inbox(session_id TEXT);
            CREATE TABLE job(session_id TEXT,status TEXT);
            CREATE TABLE automation(id TEXT);
        """
        )
        if empty:
            conn.executescript("DELETE FROM session_v2; DELETE FROM session_message;")
    path.chmod(0o600)
