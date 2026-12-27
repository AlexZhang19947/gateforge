"""Read one consistent ledger snapshot. Never scan project files, sessions or receipts."""
from __future__ import annotations

from contextlib import closing
import json
import os
import re
import sqlite3
from decimal import Decimal, localcontext
from pathlib import Path

from gateforge.core.metering import FIELDS, GROUPS, KINDS, WINDOWS, combine, diagnostic, dollars, event_counts, integer, tokens, unique_fields
from gateforge.core.model_invocation import TERMINAL, UNRESOLVED, digest
from gateforge.core.store import ControlPlaneStore

STATES = TERMINAL + UNRESOLVED + ("PREPARED", "RESULT", "COMMITTING", "COMMITTED", "CHECKED")
METERS = ("OBSERVED", "SNAPSHOT", "PARTIAL", "AMBIGUOUS", "CONFLICT")
MONEY = ("provider_usd", "reference_usd", "subscription_usd", "incremental_cash_usd")


def _enum(value, allowed):
    return value if value in allowed else "UNKNOWN"


def _object(value):
    return value if isinstance(value, dict) else {}


MAX_DOCUMENT_BYTES = 1 << 20


def _document(path, schema):
    from gateforge.core.snapshot import _stamp, local_file

    private = schema == "billing.v1"
    path = local_file(path, private=private)
    before = path.lstat()
    if not 0 < before.st_size <= MAX_DOCUMENT_BYTES:
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if _stamp(before) != _stamp(os.fstat(fd)):
            raise ValueError
        payload = stream.read(MAX_DOCUMENT_BYTES+1)
        if (len(payload) != before.st_size or _stamp(before) != _stamp(os.fstat(fd))
                or _stamp(before) != _stamp(local_file(path, private=private).lstat())):
            raise ValueError
    doc = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_fields)
    extra = {"source", "run_ref"} if private else {"unit", "source_sha256"}
    if (not isinstance(doc, dict) or set(doc) != {"schema", "currency", "items"} | extra
            or doc["schema"] != schema or doc["currency"] != "USD" or not isinstance(doc["items"], dict)):
        raise ValueError
    return doc


def _amount(raw):
    if not isinstance(raw, str) or dollars(raw) is None:
        raise ValueError
    return dollars(raw)


def _rates(path):
    if path is None:
        return {}
    doc = _document(path, "rates.v1")
    if doc["unit"] != "per_million" or not re.fullmatch(r"[0-9a-f]{64}", doc["source_sha256"]):
        raise ValueError
    for label, row in doc["items"].items():
        if not re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,256}#(?:low|medium|high|max|xhigh)", label):
            raise ValueError
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            raise ValueError
        for price in row.values():
            _amount(price)
    return doc


def _billing(path, run_ref, attempts):
    if path is None:
        return {}
    doc = _document(path, "billing.v1")
    rows = doc["items"]
    if doc["run_ref"] != run_ref or not rows.keys() <= attempts or doc["source"] != "operator_receipt":
        raise ValueError
    seen = set()
    for row in rows.values():
        ref = row["receipt_sha256"]
        if ref in seen or not re.fullmatch(r"[0-9a-f]{64}", ref) or row["confirmed"] is not True:
            raise ValueError
        seen.add(ref)
        if not set(row) <= {"receipt_sha256", "confirmed", *MONEY[2:]} or not set(row).intersection(MONEY[2:]):
            raise ValueError
        for field in MONEY[2:]:
            if field in row:
                row[field] = _amount(row[field])
    return rows


def _windows(raw):
    return {key: v for key, v in _object(raw).items()
            if key in WINDOWS and type(v) in (int, float) and 0 <= v <= 100}


def _attempt(row, prices, bills):
    state = _enum(row["state"], STATES)
    data = json.loads(row["checkpoint"], object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError
    evidence = _object(data.get("verification"))
    if (evidence.get("invocation_id") != row["attempt_id"]
            or evidence.get("request_id") != row["request_id"] or state == "PREPARED"):
        evidence = {}
    runtime = _object(evidence.get("runtime"))
    meter = _object(evidence.get("meter"))
    if meter.get("schema") != "meter.v1":
        meter = {}
    status = _enum(meter.get("status"), METERS)
    events = event_counts(meter.get("events"))
    if status not in ("OBSERVED", "SNAPSHOT", "PARTIAL"):
        meter = {}
    groups = {}
    for name, part in _object(meter.get("groups")).items():
        if name in GROUPS and isinstance(part, dict):
            groups[name] = {**tokens(part), "steps": integer(part.get("steps")),
                            "kind": _enum(part.get("kind"), KINDS), "provider_usd": dollars(part.get("provider_usd"))}
    counts = tokens(meter.get("tokens"))
    identity = _enum(evidence.get("identity_status"), ("VERIFIED", "UNVERIFIED", "MISMATCH"))
    model, variant = evidence.get("declared_model"), evidence.get("requested_variant")
    canonical = model.partition("#")[0] if isinstance(model, str) else ""
    rate = None
    if canonical and variant and model in (canonical, f"{canonical}#{variant}"):
        rate = prices.get(f"{canonical}#{variant}")
    cost = None
    if (rate and identity == "VERIFIED" and evidence.get("verified") is True
            and status in ("OBSERVED", "SNAPSHOT") and set(counts) == set(FIELDS)
            and ((status == "OBSERVED" and set(groups) == {"primary"})
                 or (status == "SNAPSHOT" and not groups))):
        with localcontext() as ctx:
            ctx.prec = 60
            cost = format(sum(counts[k] * Decimal(rate[k]) for k in FIELDS) / 1_000_000, "f")
    ref = digest(row["attempt_id"])
    receipt = bills.get(ref, {})
    return {
        "attempt_ref": ref, "request_ref": digest(row["request_id"]),
        "role": _enum(row["role"], ("slot:coder", "slot:auditor")), "round": integer(row["round"]),
        "diagnostic": diagnostic(data.get("diagnostic") or evidence.get("diagnostic") or runtime.get("diagnostic"))
                      if state == "UNKNOWN" else None,
        "state": state, "wall_ms": integer(data.get("wall_ms")), "identity": identity,
        "action": ("MANUAL_REQUIRED" if state in UNRESOLVED else
                   "CLOSED" if state in TERMINAL else "CONTINUE_ORIGINAL"),
        "model_ref": digest(model) if isinstance(model, str) else None,
        "variant": _enum(variant, ("low", "medium", "high", "max", "xhigh")),
        "meter": status, "steps": integer(meter.get("steps")), "duplicates": integer(meter.get("duplicates")),
        "events": events, "groups": groups, "tokens": counts,
        "quota_used_pct": {"before": _windows(runtime.get("before_pct")), "after": _windows(runtime.get("used_pct"))},
        "provider_usd": dollars(meter.get("provider_usd")), "reference_usd": cost,
        "receipt_sha256": receipt.get("receipt_sha256"),
        **{k: receipt.get(k) for k in MONEY[2:]},
    }


def _totals(rows):
    counts = combine([a["tokens"] for a in rows])
    amounts = {}
    with localcontext() as ctx:
        ctx.prec = 64
        for key in MONEY:
            values = [a[key] for a in rows]
            amounts[key] = format(sum(map(Decimal, values)), "f") if values and None not in values else None
    return {"tokens": {k: counts.get(k) for k in FIELDS}, **amounts}


def usage_report(state_root: Path, run_id: str, *, rates=None, billing=None):
    """A missing meter or an unconfirmed charge always stays unknown."""
    try:
        store = ControlPlaneStore(state_root / "state.db", read_only=True)
        from gateforge.core.invocation_facts import conflicting_runs
        from gateforge.ops.inspection import ledger_snapshot, probe_view
        probe = run_id.startswith("probe_")
        seal = None
        if probe:
            with ledger_snapshot(store.db_path) as (conn, seals):
                run = conn.execute("SELECT owner_epoch,repo_id,status FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if not run:
                    return {"ok": False, "reason": "RUN_NOT_FOUND"}
                conflicts = conflicting_runs(conn)
                seal = probe_view(conn, run_id, run[2], seals, conflicts)
                rows = conn.execute("SELECT * FROM model_invocations WHERE run_id=?", (run_id,)).fetchall()
        else:
            # Ordinary attempts may be live. Keep their consistent transaction
            # and insertion order (timestamps can tie within a second).
            with closing(store._connect()) as conn:
                conn.execute("BEGIN")
                run = conn.execute("SELECT owner_epoch,repo_id,status FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if not run:
                    return {"ok": False, "reason": "RUN_NOT_FOUND"}
                if run[1] == "synthetic:probe" or run[2] == "SEALED":
                    return {"ok": False, "reason": "INVALID_PROBE_IDENTITY"}
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_invocations'").fetchone():
                    return {"ok": False, "reason": "NO_INVOCATION_LEDGER"}
                rows = conn.execute("SELECT * FROM model_invocations WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return {"ok": False, "reason": "EVIDENCE_UNSTABLE"}
    try:
        prices = _rates(rates)
        refs = {digest(r["attempt_id"]) for r in rows if r["state"] != "PREPARED"}
        bills = _billing(billing, digest(run_id), refs)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return {"ok": False, "reason": "INVALID_USAGE_INPUT"}
    try:
        # A supplied billing file cannot establish payment for a protected probe.
        items = [_attempt(r, prices.get("items", {}), {} if probe else bills) for r in rows]
        if probe:
            for item in items:
                if item["attempt_ref"] in bills:
                    item["unverified_operator_amounts"] = bills[item["attempt_ref"]]
        for row, item in zip(rows, items):
            if seal:
                item.update({k:v for k,v in seal.items() if k not in ("run_ref","attempt_ref","status")})
            elif row["owner_epoch"] != run[0] and item["state"] not in TERMINAL:
                item["action"] = "MANUAL_REQUIRED"
        sent = [item for item in items if item["state"] != "PREPARED"]
        return {"ok": True, "schema": "usage.v1", "run_ref": digest(run_id),
                **({"probe": seal} if seal else {}),
                "scope": "observed_delivery_attempts_only", "dispatched": len(sent), "attempts": items,
                "rate_source_sha256": prices.get("source_sha256"),
                "billing_source": "operator_receipt" if bills else "UNKNOWN",
                "observed": _totals(sent)}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return {"ok": False, "reason": "EVIDENCE_UNSTABLE"}
