"""v2 schema for the synthetic migration rehearsal only."""
from __future__ import annotations

from gateforge.core.resolution import require

VERSION = 2
TABLES = {
    "resolution_root": """
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        root_ref TEXT NOT NULL, build_ref TEXT NOT NULL, backup_ref TEXT NOT NULL""",
    "invocation_resolutions": """
        attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES model_invocations(attempt_id),
        request_id TEXT UNIQUE NOT NULL REFERENCES model_invocations(request_id),
        run_id TEXT UNIQUE NOT NULL REFERENCES runs(run_id),
        operation_ref TEXT UNIQUE NOT NULL, target_ref TEXT NOT NULL,
        original_epoch INTEGER NOT NULL, sealed_epoch INTEGER NOT NULL,
        decision TEXT NOT NULL CHECK(decision IN
            ('CONFIRMED_NOT_SENT','CONFIRMED_TERMINAL','TERMINAL_UNATTRIBUTED')),
        custody TEXT NOT NULL CHECK(custody IN ('CLEAN_NATIVE','SEALED_NATIVE')),
        evidence_ref TEXT NOT NULL, subject_ref TEXT NOT NULL, generation INTEGER NOT NULL,
        committed_at INTEGER NOT NULL, CHECK(sealed_epoch=original_epoch+1)""",
    "resolution_consumptions": """
        serial TEXT PRIMARY KEY NOT NULL, purpose TEXT NOT NULL,
        operation_ref TEXT NOT NULL REFERENCES invocation_resolutions(operation_ref),
        claims_ref TEXT UNIQUE NOT NULL, issuer_ref TEXT NOT NULL,
        UNIQUE(operation_ref,purpose)""",
    "resolution_events": """
        seq INTEGER PRIMARY KEY CHECK(seq>0), previous_ref TEXT NOT NULL, event_ref TEXT UNIQUE NOT NULL,
        operation_ref TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN
            ('MIGRATED','SEALED','PENDING_CONFIRM','CONFIRMED','REVOKED','CONFLICT')),
        proof_ref TEXT NOT NULL, recorded_at INTEGER NOT NULL, UNIQUE(operation_ref,kind)""",
}


def _forbid(db, table, action, when=""):
    db.execute(f"""CREATE TRIGGER protect_{table}_{action} BEFORE {action} ON {table} {when}
                  BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RESOLUTION'); END""")


def _install(db, lab, backup_ref):
    """All DDL runs within the caller's transaction. No implicit executescript commit."""
    from gateforge.ops.resolution_lab import OfflineLedger
    require(type(lab) is OfflineLedger, "LAB_ONLY")
    lab._owned()
    files = db.execute("PRAGMA database_list").fetchall()
    require(len(files) == 1 and files[0][2] == str(lab._path), "LAB_ONLY")
    root_ref, build_ref = lab._root_id, lab._build
    require(db.in_transaction and db.execute("PRAGMA user_version").fetchone()[0] == 1,
            "V1_SNAPSHOT_REQUIRED")
    for table, columns in TABLES.items():
        db.execute(f"CREATE TABLE {table} ({columns})")
        _forbid(db, table, "UPDATE")
        _forbid(db, table, "DELETE")
    for table, keys in (
        ("invocation_resolutions", ("attempt_id", "request_id", "run_id", "operation_ref")),
        ("resolution_consumptions", ("serial", "claims_ref")),
        ("resolution_events", ("seq", "event_ref")),
    ):
        guards = ["rowid=NEW.rowid", *(f"{k}=NEW.{k}" for k in keys)]
        if table == "resolution_consumptions":
            guards.append("(operation_ref=NEW.operation_ref AND purpose=NEW.purpose)")
        if table == "resolution_events":
            guards.append("(operation_ref=NEW.operation_ref AND kind=NEW.kind)")
        _forbid(db, table, "INSERT", f"WHEN EXISTS(SELECT 1 FROM {table} WHERE " + " OR ".join(guards) + ")")
    db.execute("INSERT INTO resolution_root VALUES (1,?,?,?)", (root_ref, build_ref, backup_ref))
    _forbid(db, "resolution_root", "INSERT")
    # Keep the original history, including the manual fence. No generic
    # writer may acquire resources or project a late result for a sealed run.
    for table in ("runs", "events", "model_invocations", "wal_ops", "receipts",
                  "contracts", "domain_claims", "locks"):
        key = "owner_run_id" if table == "locks" else "run_id"
        for action in ("INSERT", "UPDATE", "DELETE"):
            aliases = {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}[action]
            clause = " OR ".join(f"{a}.{key} IN (SELECT run_id FROM invocation_resolutions)" for a in aliases)
            if action in ("INSERT", "UPDATE"):
                # A stale connection may have recursive_triggers off. REPLACE
                # can then evict a sealed row without firing its DELETE guard.
                collisions = ["rowid=NEW.rowid"]
                if table == "model_invocations":
                    collisions.extend(("attempt_id=NEW.attempt_id", "request_id=NEW.request_id"))
                elif table == "wal_ops":
                    collisions.append("idempotency_key=NEW.idempotency_key")
                clause += (f" OR EXISTS(SELECT 1 FROM {table} WHERE {key} IN "
                           "(SELECT run_id FROM invocation_resolutions) AND ("
                           + " OR ".join(collisions) + "))")
            if table == "runs" and action == "UPDATE":
                # Only the trigger below may perform this one transition.
                clause = (f"({clause}) AND (OLD.status != 'RUNNING' OR NEW.status != 'SEALED' "
                          "OR OLD.rowid != NEW.rowid OR OLD.run_id IS NOT NEW.run_id)")
            _forbid(db, table, action, "WHEN " + clause)
    db.execute("""CREATE TRIGGER seal_target AFTER INSERT ON invocation_resolutions
                  BEGIN
                    UPDATE runs SET status='SEALED', owner_epoch=NEW.sealed_epoch,
                        updated_at=strftime('%Y-%m-%dT%H:%M:%SZ',NEW.committed_at,'unixepoch')
                      WHERE run_id=NEW.run_id AND owner_epoch=NEW.original_epoch
                        AND status='RUNNING' AND phase='IMPLEMENT';
                    SELECT CASE WHEN changes()!=1 THEN RAISE(ABORT, 'STALE_TARGET') END;
                  END""")
    db.execute("PRAGMA user_version=2")
