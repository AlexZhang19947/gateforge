"""OpenCode 2.6.7 metadata only. A positive hazard must never start a client."""
from __future__ import annotations

import sqlite3

from gateforge.core.snapshot import snapshot
from gateforge.core.fsm import TransitionError

NATIVE_TABLES = {
    "session_v2": {"", "id", "version", "parent_id", "time_suspended", "time_busy", "time_idle",
                   "resume_attempts", "doorbell", "model"},
    "session_inbox": {"", "session_id"}, "session_message": {"session_id", "type"},
    "job": {"", "session_id"}, "automation": {""},
}


def native_hazards(db):
    """Inspect the entire scope. Ambiguous attribution cannot hide hazards."""
    def count(table, condition="1"):
        return db.execute("SELECT count(*) FROM " + table + " WHERE " + condition).fetchone()[0]

    activity = {
        "children": count("session_v2", "parent_id IS NOT NULL"),
        "claims": count("session_v2", "time_suspended IS NOT NULL"),
        "wakes": count("session_v2", "doorbell IS NOT 0"),
        "resumed": count("session_v2", "resume_attempts IS NOT 0"),
        "not_idle": count("session_v2", "typeof(time_idle) != 'integer' OR time_idle <= 0 OR "
                          "(time_busy IS NOT NULL AND (typeof(time_busy) != 'integer' OR time_busy > time_idle))"),
        "unknown_versions": count("session_v2", "version IS NOT '2.6.7'"),
        "queued": count("session_inbox"), "jobs": count("job"), "automations": count("automation"),
    }
    return {**activity, "recovery_risk": "PRESENT" if any(activity.values()) else "UNVERIFIED"}


def require_quiescent_native(path):
    """Veto recovery risk. An empty result is not an attestation or resolution."""
    try:
        with snapshot(path, NATIVE_TABLES, private=True) as db:
            if native_hazards(db)["recovery_risk"] == "PRESENT":
                raise TransitionError("NATIVE_RECOVERY_UNRESOLVED")
    except (sqlite3.Error, OSError, ValueError):
        raise TransitionError("NATIVE_EVIDENCE_UNSTABLE") from None
