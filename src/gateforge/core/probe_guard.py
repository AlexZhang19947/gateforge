"""Transaction-local protection for the reserved synthetic run namespace."""
from __future__ import annotations


def reserved(run_id, repo_id=None, status=None):
    return (not isinstance(run_id, str) or run_id.startswith("probe_")
            or repo_id == "synthetic:probe" or status == "SEALED")


def refuse():
    from gateforge.core.fsm import TransitionError
    raise TransitionError("PROBE_RUN_RESERVED")


def ordinary(db, run_id):
    if reserved(run_id):
        refuse()
    row = db.execute("SELECT repo_id,status FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row and reserved(run_id, *row):
        refuse()


def guard_writes(db):
    """Cover direct SQL and cascading writes on ordinary v1 store transactions.

    TEMP triggers are per connection. Nothing is installed in historical files.
    Recursive triggers ensure REPLACE cannot evict a protected row implicitly.
    """
    db.execute("PRAGMA recursive_triggers=ON")
    protected = "substr(run_id,1,6)='probe_' OR repo_id='synthetic:probe' OR status='SEALED'"
    tables = ["runs"]
    if db.execute("SELECT 1 FROM runs WHERE " + protected + " LIMIT 1").fetchone():
        tables += ["model_invocations", "events", "wal_ops", "locks", "domain_claims", "receipts", "contracts"]
    for table in tables:
        col = "owner_run_id" if table == "locks" else "run_id"
        for action, sides in (("INSERT", ["NEW"]), ("UPDATE", ["OLD", "NEW"]), ("DELETE", ["OLD"])):
            checks = []
            for side in sides:
                checks.append(f"substr({side}.{col},1,6)='probe_'")
                if table == "runs":
                    checks.extend((f"{side}.repo_id='synthetic:probe'", f"{side}.status='SEALED'"))
                else:
                    checks.append(f"{side}.{col} IN (SELECT run_id FROM runs WHERE {protected})")
                if table == "locks":
                    checks.append(f"{side}.lock_key IN (SELECT 'drive:'||run_id FROM runs WHERE {protected})")
            db.execute(f"CREATE TEMP TRIGGER guard_{table}_{action} BEFORE {action} ON main.{table} "
                       f"WHEN {' OR '.join(checks)} BEGIN SELECT RAISE(ABORT,'PROBE_RUN_RESERVED'); END")
