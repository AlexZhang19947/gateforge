"""OpenCode 2.6.7 metadata only. A positive hazard must never start a client."""
from __future__ import annotations

import sqlite3

from gateforge.core.snapshot import snapshot
from gateforge.core.fsm import TransitionError

NATIVE_TABLES = {
    "session_v2": {"id", "version", "parent_id", "time_suspended", "time_busy", "time_idle",
                   "resume_attempts", "doorbell", "model"},
    "session_inbox": {"", "session_id"}, "session_message": {"session_id", "type"},
    "job": {"", "session_id"}, "automation": {""},
}


def require_quiescent_native(path):
    """Veto recovery risk. An empty result is not an attestation or resolution."""
    try:
        with snapshot(path, NATIVE_TABLES, private=True) as db:
            pending = db.execute(
                "SELECT 1 FROM session_v2 WHERE version IS NOT '2.6.7' OR time_suspended IS NOT NULL "
                "OR parent_id IS NOT NULL OR doorbell IS NOT 0 OR time_idle IS NULL OR resume_attempts IS NOT 0 "
                "OR (time_busy IS NOT NULL AND time_busy > time_idle) LIMIT 1"
            ).fetchone()
            if pending or any(db.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone()
                              for table in ("session_inbox", "job", "automation")):
                raise TransitionError("NATIVE_RECOVERY_UNRESOLVED")
    except (sqlite3.Error, OSError, ValueError):
        raise TransitionError("NATIVE_EVIDENCE_UNSTABLE") from None
