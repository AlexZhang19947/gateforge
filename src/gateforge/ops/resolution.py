"""Read-only review of a v1 attempt. Never import the offline writer here."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import time

from gateforge.core.model_invocation import digest
from gateforge.core.native_snapshot import NATIVE_TABLES
from gateforge.core.resolution import (
    BLOCKED, DECISIONS, MAX_PACKET, RISK, Refused, classify, evidence, number, reference, require,
)
from gateforge.core.snapshot import local_file, snapshot
from gateforge.ops.inspection import _ERRORS, _TABLES, _json, _ledger_evidence, _legacy_claim, _native_evidence

@dataclass(frozen=True)
class Target:
    run: str
    attempt: str
    request: str
    epoch: int
    start_ms: int
    end_ms: int
    target_ref: str
    project_ref: str
    binding: str
    role: str
    route_ref: str
    frozen_route: bool
    origin: str | None = None
    native: str | None = None
    session: str | None = None
    view_ref: str | None = None
    generation: int | None = None
    provider: str | None = None
    matches: int | None = None


def target(db, key, root_ref, build_ref):
    """Reconstruct the full proposal anchor in one read or write transaction."""
    found = _ledger_evidence(db, key)
    require(found is not None, "ATTEMPT_NOT_FOUND")
    slot, view = found
    require(view["execution_state"] == "UNKNOWN" and view["ledger"]["consistent"], "INELIGIBLE_INVOCATION")
    if len(key) == 64:
        key, = (r[0] for r in db.execute("SELECT attempt_id FROM model_invocations") if digest(r[0]) == key)
    m = dict(db.execute("SELECT * FROM model_invocations WHERE attempt_id=?", (key,)).fetchone())
    rid = m["run_id"]
    r = dict(db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone())
    w = dict(db.execute("SELECT * FROM wal_ops WHERE run_id=?", (rid,)).fetchone())
    events = [dict(e) for e in db.execute("SELECT * FROM events WHERE run_id=? ORDER BY event_id", (rid,))]
    require(re.fullmatch("probe_[a-f0-9]{64}", rid) and r["status"] == "RUNNING"
            and r["phase"] == m["phase"] == "IMPLEMENT" and r["track"] == "standard"
            and r["round"] == 0 and m["round"] == 1 and not m["candidate"]
            and not _json(r["phase_results_json"]) and not r["pre_handoff_retries"]
            and not _json(w["request_json"]) and w["result_json"] is None and w["error_text"] is None,
            "INELIGIBLE_INVOCATION")
    policy = slot["subscription_policy"]
    reference(policy["account_ref"])
    reference(policy["workspace_ref"])
    require(slot["provider_id"] == "opencode-go" and slot["model"] == "opencode-go/" + slot["model_id"]
            and slot["effort"] == "high" and m["role"] in ("slot:coder", "slot:auditor"),
            "UNSUPPORTED_PROBE_SCOPE")
    checkpoint = _json(m["checkpoint"])
    require(set(checkpoint["input"]) == {"binding"}, "INELIGIBLE_INVOCATION")
    start = number(checkpoint["started_ns"]) // 1_000_000
    end = start + number(checkpoint["wall_ms"])
    route = _json(r["routing_snapshot_json"])
    frozen = (route.get("schema_version") == "routing_snapshot.v2" and route.get("track") == "standard"
              and route.get("switch_history") == [])
    anchor = digest(["probe-target.v1", reference(root_ref), reference(build_ref), r, m, w, events])
    return Target(rid, key, m["request_id"], r["owner_epoch"], start, end, anchor,
                  digest(r["project_id"]), checkpoint["input"]["binding"], m["role"], digest(route), frozen), slot


def _read_evidence(path):
    path = local_file(path, private=True)
    before = path.stat()
    require(0 < before.st_size <= MAX_PACKET)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        require(os.path.samestat(before, os.fstat(fd)))
        raw = src.read(MAX_PACKET + 1)
        after = os.fstat(fd)
        require(len(raw) == before.st_size == after.st_size and before.st_ctime_ns == after.st_ctime_ns
                and os.path.samestat(after, path.lstat()))
    return raw


def preview(state_root: Path, attempt: str, *, decision=None, native_snapshot=None,
            evidence_file=None, apply=False, approval_supplied=False):
    report = {"schema": "resolution-preview.v1", "ok": False, "mode": "PREVIEW_ONLY",
              "can_apply": False, "resolution_state": BLOCKED, "may_redispatch": False,
              "capacity_released": False, "incremental_cash_usd": None}
    if apply or approval_supplied:
        return {**report, "reason": "PRODUCTION_RESOLUTION_DISABLED"}
    if decision is not None and decision not in DECISIONS:
        return {**report, "reason": "INVALID_DECISION"}
    try:
        path = state_root / "state.db"
        # v1 has no trusted root registration. Bind this observation locally
        # and domain-separate it from any v2 submission.
        with snapshot(path, _TABLES, version=1) as db:
            info = path.stat()
            subject, slot = target(db, attempt, digest(["preview", info.st_dev, info.st_ino]),
                                   digest("unregistered-preview"))
            claim = _legacy_claim(state_root)
            scope = digest(["preview-only", subject.target_ref, claim])
            gaps = ["NO_RELEASE_AUTHORITY", "UNREGISTERED_ROOT", "ORIGIN_UNVERIFIED",
                    "PROCESS_TERMINATION_UNVERIFIED", "PROVIDER_STATUS_UNVERIFIED",
                    "ISOLATION_UNVERIFIED", "NO_TRUSTED_WITNESS"]
            if native_snapshot is not None:
                with snapshot(Path(native_snapshot), NATIVE_TABLES, private=True) as native:
                    observation = _native_evidence(native, slot)
                    # Bind even a perfect look-alike to its own snapshot and
                    # session. Keep identifiers and raw metadata out of output.
                    meta = Path(native_snapshot).stat()
                    rows = [tuple(r) for r in native.execute(
                        "SELECT id,version,parent_id,time_suspended,time_busy,time_idle,"
                        "resume_attempts,doorbell,model FROM session_v2 ORDER BY id LIMIT 2")]
                    native_ref = digest([meta.st_dev, meta.st_ino, meta.st_ctime_ns, rows])
                if observation["claim"] == "PRESENT":
                    gaps.append("NATIVE_CLAIM_PRESENT")
                if observation.get("recovery_risk") == "PRESENT":
                    gaps.append("NATIVE_RECOVERY_UNRESOLVED")
                gaps.append("SESSION_BINDING_UNVERIFIED")
                if observation.get("model_matches") is False:
                    gaps.append("NATIVE_MODEL_MISMATCH")
                scope = digest([scope, native_ref, observation])
        manifest_ref = None
        if evidence_file is not None:
            manifest = evidence(_read_evidence(evidence_file), target=scope, start_ms=subject.start_ms,
                                end_ms=subject.end_ms)
            manifest_ref = digest(manifest)
            gaps.append("UNAUTHENTICATED_MANIFEST")
            if not manifest["observed_at"] <= time.time() < manifest["expires_at"]:
                gaps.append("STALE_EVIDENCE")
            if classify(manifest) == BLOCKED:
                gaps.append("EVIDENCE_INSUFFICIENT")
            elif decision and decision != classify(manifest):
                gaps.append("DECISION_CONFLICT")
        else:
            gaps.append("MISSING_EVIDENCE")
        if decision == RISK:
            gaps.append("SEPARATE_RISK_ACCEPTANCE_REQUIRED")
        return {**report, "ok": True, "execution_state": "UNKNOWN", "action": "MANUAL_REQUIRED",
                "target_ref": scope, "manifest_ref": manifest_ref, "requested_decision": decision,
                "review_ref": digest(["preview.v1", scope, manifest_ref, decision]), "gaps": gaps}
    except Refused as exc:
        return {**report, "reason": str(exc)}
    except _ERRORS:
        return {**report, "reason": "EVIDENCE_UNSTABLE"}
