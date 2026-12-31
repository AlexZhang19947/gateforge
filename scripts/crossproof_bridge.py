#!/usr/bin/env python3
"""Standalone stdlib bridge from Crossproof .trace/ artifacts to GateForge M2 receive envelopes.

Zero third-party dependencies, Python >= 3.10 stdlib only, zero modifications to
src/gateforge/. Strictly read-only on Crossproof .trace/ directories and fails
closed on tampered traces, missing fields, unverified reviewer identity/model,
and human/manual acceptance gates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Mapping, Sequence

TRACE_EVENT_SCHEMA = "crossproof.trace.event.v1"
TRACE_MANIFEST_SCHEMA = "crossproof.trace.manifest.v1"

MAX_JSON_BYTES = 262_144
MAX_ARTIFACT_BYTES = 8_388_608
MAX_DESCRIPTION_LEN = 512
MAX_ISSUES = 100
MAX_PATHS = 4096

TOKEN_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")
SHA_RE = re.compile(r"^[a-f0-9]{64}$")

SUPPORTED_CROSSPROOF_KINDS = frozenset({
    "decide",
    "challenge",
    "xray",
    "gate",
    "gate_loop",
    "guard",
    "ask",
})
SUMMARY_EVENT_BY_KIND = {
    "decide": "decide_summary",
    "challenge": "challenge_summary",
    "xray": "xray_summary",
    "gate": ("gate_verified", "gate_quarantined", "gate_blocked"),
    "gate_loop": "gate_loop_summary",
    "guard": "guard_summary",
    "ask": "ask_summary",
}
DEFAULT_ENVELOPE_TYPE_BY_KIND = {
    "decide": "artifact",
    "ask": "artifact",
    "xray": "check",
    "gate": "check",
    "gate_loop": "check",
    "guard": "check",
    "challenge": "review",
}
REFUSED_ENVELOPE_TYPES = frozenset({"manual", "waiver"})
ALLOWED_ENVELOPE_TYPES = frozenset({"artifact", "check", "review"})
UNVERIFIED_MODEL_VALUES = frozenset({"", "unreported", "unknown", "none", "null"})


class BridgeError(ValueError):
    """Fail-closed validation or integrity error in the Crossproof-to-GateForge bridge."""


def _crossproof_canonical_bytes(payload: Any) -> bytes:
    """Match Crossproof trace.py canonical JSON serialization (ensure_ascii=False)."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _crossproof_canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(_crossproof_canonical_bytes(payload)).hexdigest()


def gateforge_digest(value: Any) -> str:
    """Match GateForge contracts/local.py digest() serialization (ensure_ascii=True)."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise BridgeError(message)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA_RE.fullmatch(value)) and value != "0" * 64


def _validate_sha256(value: Any, label: str) -> str:
    _require(_is_sha256(value), f"Expected 64-hex SHA-256 for {label}")
    return str(value)


def _validate_token(value: Any, label: str) -> str:
    _require(isinstance(value, str) and bool(TOKEN_RE.fullmatch(value)), f"Invalid token for {label}")
    return value


def _sanitize_token(raw: str, prefix: str = "cp") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(raw or "").strip()).strip(".-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{prefix}-{cleaned}" if cleaned else prefix
    cleaned = cleaned[:96]
    return _validate_token(cleaned, "sanitized token")


def _sanitize_description(raw: Any, fallback: str = "Crossproof observation") -> str:
    text = str(raw or "")
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = fallback
    if len(text) > MAX_DESCRIPTION_LEN:
        text = text[: MAX_DESCRIPTION_LEN - 3].rstrip() + "..."
    _require(0 < len(text) <= MAX_DESCRIPTION_LEN and text.isprintable(), "Invalid description")
    return text


def _validate_rel_paths(items: Sequence[str]) -> list[str]:
    _require(isinstance(items, (list, tuple)) and len(items) <= MAX_PATHS, "Invalid covered path list")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in items:
        _require(isinstance(raw, str) and bool(raw) and len(raw) <= 1024, "Invalid relative path")
        p = raw.strip()
        _require(
            p and p.isprintable() and "\\" not in p and ":" not in p and not p.startswith("/"),
            f"Invalid relative path: {raw!r}",
        )
        parts = p.removesuffix("/").split("/")
        _require(
            all(part.casefold() not in ("", ".", "..", ".git") for part in parts),
            f"Unsafe relative path: {raw!r}",
        )
        if p not in seen:
            seen.add(p)
            normalized.append(p)
    return sorted(normalized)


def _read_regular_file(path: Path, limit: int = MAX_ARTIFACT_BYTES) -> bytes:
    _require(path is not None and path.exists() and path.is_file() and not path.is_symlink(),
             f"Expected regular non-symlink file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit,
                 f"Invalid file size for {path}")
        content = stream.read(limit + 1)
        _require(len(content) == info.st_size, f"Unstable file read for {path}")
        return content


def _decode_json_strict(raw: bytes) -> Any:
    def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        _require(len(pairs) == len(result), "Duplicate JSON key")
        return result

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (UnicodeDecodeError, ValueError) as exc:
        raise BridgeError(f"Invalid JSON input: {exc}") from None


def _collect_cas_refs(node: Any, out: set[str]) -> None:
    if isinstance(node, Mapping):
        for key, value in node.items():
            k = str(key)
            if (k == "cas_sha256" or k.endswith("_cas_sha256")) and isinstance(value, str) and value:
                out.add(value)
            else:
                _collect_cas_refs(value, out)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_cas_refs(item, out)
    elif isinstance(node, str) and node.startswith("cas://"):
        digest = node[len("cas://"):].strip()
        if _is_sha256(digest):
            out.add(digest)


def _verify_trace_directory(trace_dir: Path) -> dict[str, Any]:
    """Fail-closed read-only verification of a Crossproof .trace/<run_id>/ directory."""
    _require(trace_dir.is_dir() and not trace_dir.is_symlink(), f"Expected trace directory: {trace_dir}")
    manifest_path = trace_dir / "manifest.json"
    events_path = trace_dir / "events.jsonl"
    _require(manifest_path.is_file() and not manifest_path.is_symlink(), "MISSING_MANIFEST")
    _require(events_path.is_file() and not events_path.is_symlink(), "MISSING_EVENTS_LOG")

    manifest = _decode_json_strict(_read_regular_file(manifest_path, MAX_JSON_BYTES))
    _require(isinstance(manifest, dict), "CORRUPT_MANIFEST_OBJECT")
    _require(manifest.get("schema") == TRACE_MANIFEST_SCHEMA, "INVALID_MANIFEST_SCHEMA")
    run_id = str(manifest.get("run_id") or "").strip()
    _require(bool(run_id), "MISSING_MANIFEST_RUN_ID")
    kind = str(manifest.get("kind") or "").strip().lower()
    _require(kind in SUPPORTED_CROSSPROOF_KINDS, f"UNSUPPORTED_CROSSPROOF_KIND:{kind or 'missing'}")

    raw_events = _read_regular_file(events_path, MAX_ARTIFACT_BYTES)
    lines = raw_events.splitlines(keepends=True)
    rows: list[dict[str, Any]] = []
    for idx, chunk in enumerate(lines):
        if not chunk.strip():
            continue
        _require(chunk.endswith(b"\n"), f"CORRUPT_EVENT_CHAIN:unterminated_line_{idx + 1}")
        row = _decode_json_strict(chunk)
        _require(isinstance(row, dict), f"CORRUPT_EVENT_CHAIN:non_object_line_{idx + 1}")
        rows.append(row)
    _require(bool(rows), "EMPTY_EVENT_CHAIN")

    prev = ""
    for idx, row in enumerate(rows):
        expected_body = {k: v for k, v in row.items() if k != "entry_sha256"}
        seq = row.get("seq")
        _require(
            row.get("schema") == TRACE_EVENT_SCHEMA
            and str(row.get("run_id") or "") == run_id
            and type(seq) is int
            and seq == idx + 1
            and str(row.get("prev_sha256") or "") == prev
            and str(row.get("entry_sha256") or "") == _crossproof_canonical_sha256(expected_body),
            f"CORRUPT_EVENT_CHAIN:seq_{idx + 1}",
        )
        prev = str(row["entry_sha256"])

    log_sha256 = _crossproof_canonical_sha256([str(r["entry_sha256"]) for r in rows])
    last_seq = manifest.get("last_seq")
    _require(
        type(last_seq) is int
        and last_seq == len(rows)
        and str(manifest.get("log_sha256") or "") == log_sha256,
        "MANIFEST_CHAIN_MISMATCH",
    )

    referenced_cas: set[str] = set()
    for row in rows:
        _collect_cas_refs(row.get("payload"), referenced_cas)
    _collect_cas_refs(manifest, referenced_cas)
    cas_root = trace_dir / "cas"
    for digest in sorted(referenced_cas):
        _require(_is_sha256(digest), f"INVALID_CAS_DIGEST:{digest}")
        blob_path = cas_root / digest[:2] / digest
        _require(blob_path.is_file() and not blob_path.is_symlink(), f"MISSING_CAS_BLOB:{digest}")
        blob_bytes = _read_regular_file(blob_path, MAX_ARTIFACT_BYTES)
        _require(hashlib.sha256(blob_bytes).hexdigest() == digest, f"CORRUPT_CAS_BLOB:{digest}")

    summary_kinds = SUMMARY_EVENT_BY_KIND[kind]
    if isinstance(summary_kinds, str):
        summary_kinds = (summary_kinds,)
    summary_payload: dict[str, Any] = {}
    for row in reversed(rows):
        if row.get("kind") in summary_kinds and isinstance(row.get("payload"), dict):
            summary_payload = dict(row["payload"])
            break

    event_kinds = [str(r.get("kind") or "") for r in rows]
    aborted = any(ek == "run_aborted" for ek in event_kinds) or str(manifest.get("status") or "").upper() == "ABORTED"
    workspace_drift = any(ek == "workspace_drift_observed" for ek in event_kinds)

    return {
        "trace_verified": True,
        "trace_dir": trace_dir.resolve(),
        "run_id": run_id,
        "kind": kind,
        "manifest": manifest,
        "summary": summary_payload,
        "event_count": len(rows),
        "event_kinds": event_kinds,
        "log_sha256": log_sha256,
        "aborted": aborted,
        "workspace_drift": workspace_drift,
    }


def _infer_summary_kind(data: Mapping[str, Any]) -> str:
    explicit = str(data.get("kind") or "").strip().lower()
    if explicit in SUPPORTED_CROSSPROOF_KINDS:
        return explicit
    if "tribunal" in data and ("target_files" in data or "audit_mode" in data):
        return "challenge"
    if "discriminator" in data and "tables" in data:
        return "xray"
    if "active_h_node" in data or "active_v_node" in data:
        return "gate_loop"
    if "node_id" in data and ("outs_sha256" in data or "quarantine_dir" in data or "reasons" in data):
        return "gate"
    if "disposition" in data and "obligation_set_sha256" in data:
        return "decide"
    if "matched_guards" in data or "matched_guard_ids" in data or "failed_regressions" in data:
        return "guard"
    if "final_answer_cas_sha256" in data or "evidence_counts" in data:
        return "ask"
    raise BridgeError("UNRECOGNIZED_CROSSPROOF_SUMMARY_KIND")


def load_crossproof_source(path: str | Path) -> dict[str, Any]:
    """Load a Crossproof .trace/<run_id>/ directory, manifest.json, or standalone --json summary."""
    src = Path(path)
    _require(src.exists() and not src.is_symlink(), f"Trace path does not exist or is a symlink: {src}")
    if src.is_dir():
        return _verify_trace_directory(src)

    if src.name == "manifest.json" and (src.parent / "events.jsonl").is_file():
        return _verify_trace_directory(src.parent)

    payload = _decode_json_strict(_read_regular_file(src, MAX_JSON_BYTES))
    _require(isinstance(payload, dict), "Expected JSON object in Crossproof summary")
    if payload.get("schema") == TRACE_MANIFEST_SCHEMA:
        raise BridgeError("MISSING_EVENTS_LOG: detached manifest.json without sibling events.jsonl")

    kind = _infer_summary_kind(payload)
    run_id = str(payload.get("run_id") or "").strip()
    status = str(payload.get("status") or "").strip()
    aborted = status.upper() == "ABORTED" or payload.get("completed") is False
    return {
        "trace_verified": False,
        "trace_dir": None,
        "run_id": run_id,
        "kind": kind,
        "manifest": {
            "kind": kind,
            "run_id": run_id,
            "status": status,
            "completed": payload.get("completed"),
        },
        "summary": dict(payload),
        "event_count": 0,
        "event_kinds": [],
        "log_sha256": None,
        "aborted": aborted,
        "workspace_drift": False,
    }


def _merged_field(source: Mapping[str, Any], key: str, default: Any = None) -> Any:
    summary = source.get("summary") or {}
    manifest = source.get("manifest") or {}
    if key in summary:
        return summary[key]
    if key in manifest:
        return manifest[key]
    return default


def _inspect_challenge_models(source: Mapping[str, Any]) -> tuple[bool, list[str], list[str]]:
    """Inspect challenger votes for verifiable non-empty actual_model values."""
    tribunal = _merged_field(source, "tribunal")
    if not isinstance(tribunal, Mapping):
        return False, [], ["MISSING_TRIBUNAL_DATA"]
    votes = tribunal.get("votes")
    if not isinstance(votes, list) or not votes:
        return False, [], ["MISSING_CHALLENGER_VOTES"]

    models: list[str] = []
    reasons: list[str] = []
    for idx, vote in enumerate(votes, 1):
        if not isinstance(vote, Mapping):
            reasons.append(f"MALFORMED_VOTE_{idx}")
            continue
        raw_model = vote.get("actual_model")
        model = str(raw_model).strip() if isinstance(raw_model, str) else ""
        if not model or model.lower() in UNVERIFIED_MODEL_VALUES:
            seat = str(vote.get("challenger_id") or f"seat_{idx}").strip()
            reasons.append(f"UNREPORTED_ACTUAL_MODEL:{seat}")
        else:
            models.append(model)
    return len(reasons) == 0 and len(models) > 0, sorted(set(models)), reasons


def _evaluate_check_outcome(source: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Strict allowlisted pass/fail mapping for Crossproof -> GateForge M2 `check`."""
    kind = str(source["kind"])
    status = str(_merged_field(source, "status", "") or "").strip().upper()
    ok_flag = _merged_field(source, "ok")
    completed = _merged_field(source, "completed")
    reasons: list[str] = []

    if source.get("aborted") or status == "ABORTED" or completed is False:
        return "fail", ["RUN_ABORTED_OR_INCOMPLETE"]
    if not status:
        return "fail", ["MISSING_STATUS"]
    if ok_flag is False:
        return "fail", [f"CROSSPROOF_OK_FALSE:{status}"]

    if kind == "xray":
        disc = _merged_field(source, "discriminator")
        content = str(disc.get("content") or "").strip().lower() if isinstance(disc, Mapping) else ""
        coverage = str(disc.get("coverage") or "").strip().lower() if isinstance(disc, Mapping) else ""
        if status == "SUPPORTED" and ok_flag is not False:
            if disc is None or (content == "supported" and coverage == "complete"):
                return "pass", []
            return "fail", [f"XRAY_DISCRIMINATOR_NOT_SUPPORTED:{coverage}/{content}"]
        return "fail", [f"XRAY_STATUS_NOT_SUPPORTED:{status}"]

    if kind == "gate":
        if status == "VERIFIED" and ok_flag is not False:
            return "pass", []
        return "fail", [f"GATE_STATUS_NOT_VERIFIED:{status}"]

    if kind == "gate_loop":
        if status == "VERIFIED" and completed is True and ok_flag is not False:
            return "pass", []
        return "fail", [f"GATE_LOOP_STATUS_NOT_VERIFIED:{status}"]

    if kind == "guard":
        failed_regs = _merged_field(source, "failed_regressions") or []
        if status in ("CLEAN", "RESOLVE_PASSED") and ok_flag is not False and not failed_regs:
            return "pass", []
        return "fail", [f"GUARD_STATUS_NOT_CLEAN:{status}"]

    if kind == "challenge":
        decision = str(_merged_field(source, "decision", "") or "").strip().lower()
        surface_failed = bool(_merged_field(source, "surface_tests_failed", False))
        tribunal = _merged_field(source, "tribunal")
        tribunal_dec = str(tribunal.get("decision") or "").strip().lower() if isinstance(tribunal, Mapping) else ""
        if (
            status == "UPHELD"
            and decision == "upheld"
            and tribunal_dec == "upheld"
            and ok_flag is True
            and completed is True
            and not surface_failed
        ):
            return "pass", []
        if surface_failed:
            reasons.append("SURFACE_TESTS_FAILED")
        reasons.append(f"CHALLENGE_NOT_UPHELD:{status or 'MISSING'}/{decision or 'missing'}")
        return "fail", reasons

    if kind == "decide":
        disposition = str(_merged_field(source, "disposition", "") or "").strip().upper()
        degraded = bool(_merged_field(source, "degraded", False))
        ablation = bool(_merged_field(source, "prior_art_ablation_required", False))
        winner = str(_merged_field(source, "winner_cid", "") or "").strip()
        if (
            status == "VERIFIED"
            and disposition == "ADOPT"
            and completed is True
            and not degraded
            and not ablation
            and bool(winner)
            and ok_flag is not False
        ):
            return "pass", []
        return "fail", [f"DECIDE_NOT_UNCONDITIONAL_ADOPT:{status}/{disposition or 'NONE'}"]

    if kind == "ask":
        degraded = bool(_merged_field(source, "degraded", False))
        retreated = bool(_merged_field(source, "scope_retreated", False))
        unaddressed = _merged_field(source, "unaddressed_obligations") or []
        if status == "VERIFIED" and ok_flag is True and not degraded and not retreated and not unaddressed:
            return "pass", []
        return "fail", [f"ASK_NOT_VERIFIED:{status}"]

    return "fail", [f"UNSUPPORTED_KIND:{kind}"]


def _extract_challenge_issues(source: Mapping[str, Any], extra_reasons: Sequence[str]) -> dict[str, str]:
    """Deterministically build GateForge review `issues` map (token -> printable <=512 description)."""
    issues: dict[str, str] = {}
    tribunal = _merged_field(source, "tribunal")
    votes = tribunal.get("votes") if isinstance(tribunal, Mapping) else []
    if isinstance(votes, list):
        refute_idx = 0
        for vote in votes:
            if not isinstance(vote, Mapping):
                continue
            verdict = str(vote.get("verdict") or "").strip().lower()
            if verdict == "refute":
                refute_idx += 1
                key = _sanitize_token(f"CP_REFUTE_{refute_idx}")
                seat = str(vote.get("challenger_id") or f"seat-{refute_idx}").strip()
                code = str(vote.get("reason_code") or "").strip()
                obj = str(vote.get("objection") or "").strip()
                text = f"[{seat}] {code + ': ' if code else ''}{obj or 'Refuted by challenger'}"
                issues[key] = _sanitize_description(text)
                if len(issues) >= MAX_ISSUES:
                    break

    if bool(_merged_field(source, "surface_tests_failed", False)) and len(issues) < MAX_ISSUES:
        issues["CP_SURFACE_TESTS"] = _sanitize_description("Surface tests failed during Crossproof challenge")

    if not issues:
        status = str(_merged_field(source, "status", "") or "UNKNOWN").strip()
        decision = str(_merged_field(source, "decision", "") or "unresolved").strip()
        reason_code = str(_merged_field(source, "reason_code", "") or "").strip()
        detail = "; ".join(extra_reasons) if extra_reasons else (reason_code or f"status={status} decision={decision}")
        issues["CP_CHALLENGE_FAIL"] = _sanitize_description(f"Crossproof challenge not upheld: {detail}")

    return issues


def _resolve_origin(
    instance: str | None,
    session: str | None,
    turn: str | None,
) -> tuple[str | None, str | None, str | None]:
    vals = (instance, session, turn)
    if all(v is None for v in vals):
        return None, None, None
    if any(v is None for v in vals):
        raise BridgeError(
            "Partial origin identity forbidden; provide all of --instance, --session, --turn or omit all three"
        )
    return (
        _validate_token(instance, "instance"),
        _validate_token(session, "session"),
        _validate_token(turn, "turn"),
    )


def _validate_text_artifact(path: Path) -> Path:
    raw = _read_regular_file(path, MAX_ARTIFACT_BYTES)
    _require(b"\x00" not in raw, f"Binary NUL bytes not allowed in text artifact: {path}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BridgeError(f"Text artifact must be valid UTF-8 ({path}): {exc}") from None
    _require(bool(text.strip()), f"Text artifact must be non-empty: {path}")
    return path.resolve()


def _resolve_report_artifact(
    source: Mapping[str, Any],
    *,
    explicit_artifact: Path | None,
    out_artifact: Path | None,
) -> tuple[Path | None, list[str]]:
    if explicit_artifact is not None:
        validated = _validate_text_artifact(explicit_artifact)
        if out_artifact is not None:
            raw = _read_regular_file(validated, MAX_ARTIFACT_BYTES)
            out_artifact.parent.mkdir(parents=True, exist_ok=True)
            out_artifact.write_bytes(raw)
            return out_artifact.resolve(), []
        return validated, []

    trace_dir: Path | None = source.get("trace_dir")
    kind = str(source["kind"])
    candidate_bytes: bytes | None = None
    candidate_path: Path | None = None

    if trace_dir is not None:
        if kind == "ask":
            final_file = trace_dir / "artifacts" / "final_answer.md"
            if final_file.is_file() and not final_file.is_symlink():
                raw = _read_regular_file(final_file, MAX_ARTIFACT_BYTES)
                expected_cas = str(_merged_field(source, "final_answer_cas_sha256") or "").strip()
                if expected_cas:
                    _require(hashlib.sha256(raw).hexdigest() == expected_cas, "FINAL_ANSWER_CAS_MISMATCH")
                candidate_path = _validate_text_artifact(final_file)
                candidate_bytes = raw
        elif kind == "decide":
            memo_cas = str(_merged_field(source, "memo_cas_sha256") or "").strip()
            if _is_sha256(memo_cas):
                blob = trace_dir / "cas" / memo_cas[:2] / memo_cas
                if blob.is_file() and not blob.is_symlink():
                    raw = _read_regular_file(blob, MAX_ARTIFACT_BYTES)
                    _require(hashlib.sha256(raw).hexdigest() == memo_cas, "MEMO_CAS_MISMATCH")
                    candidate_path = _validate_text_artifact(blob)
                    candidate_bytes = raw

    if out_artifact is not None:
        if candidate_bytes is None:
            summary_doc = {
                "crossproof_kind": kind,
                "run_id": source.get("run_id") or "",
                "status": _merged_field(source, "status", ""),
                "disposition": _merged_field(source, "disposition", ""),
                "trace_verified": bool(source.get("trace_verified")),
                "trace_log_sha256": source.get("log_sha256"),
                "winner_cid": _merged_field(source, "winner_cid", ""),
            }
            candidate_bytes = (json.dumps(summary_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        out_artifact.parent.mkdir(parents=True, exist_ok=True)
        out_artifact.write_bytes(candidate_bytes)
        return out_artifact.resolve(), []

    if candidate_path is not None:
        return candidate_path, []
    return None, ["ARTIFACT_FILE_REQUIRED"]


def _load_resolutions_file(
    path: Path | None, *, candidate: str
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    if path is None:
        return {}, {}
    raw = _decode_json_strict(_read_regular_file(path, MAX_JSON_BYTES))
    _require(isinstance(raw, dict) and len(raw) <= MAX_ISSUES, "Invalid resolutions file")
    resolved_digests: dict[str, str] = {}
    resolved_details: dict[str, dict[str, str]] = {}
    for issue_id, detail in raw.items():
        key = _validate_token(issue_id, "resolved issue id")
        _require(isinstance(detail, dict) and set(detail.keys()) == {"review", "candidate", "observation"},
                 f"Resolution for {key} must have exact keys review, candidate, observation")
        prior_review = _validate_sha256(detail["review"], f"resolutions[{key}].review")
        cand = _validate_sha256(detail["candidate"], f"resolutions[{key}].candidate")
        _require(cand == candidate, f"resolutions[{key}].candidate does not match --candidate")
        obs = _sanitize_description(detail["observation"], fallback="")
        _require(bool(obs) and obs != key, f"resolutions[{key}].observation must be descriptive")
        clean_detail = {"review": prior_review, "candidate": cand, "observation": obs}
        digest_val = gateforge_digest(clean_detail)
        _require(digest_val not in resolved_digests.values(), "Duplicate resolution proof digest")
        resolved_digests[key] = digest_val
        resolved_details[key] = clean_detail
    return resolved_digests, resolved_details


def _build_evidence_text(
    source: Mapping[str, Any],
    *,
    outcome_result: str | None,
    fail_closed_reasons: Sequence[str],
    models_verified: bool | None = None,
    actual_models: Sequence[str] = (),
) -> str:
    parts = [
        f"crossproof_kind={source['kind']}",
        f"run_id={source.get('run_id') or 'unreported'}",
        f"status={_merged_field(source, 'status', 'MISSING')}",
        f"trace_verified={str(bool(source.get('trace_verified'))).lower()}",
    ]
    if source.get("log_sha256"):
        parts.append(f"log_sha256={source['log_sha256']}")
    if outcome_result is not None:
        parts.append(f"bridged_result={outcome_result}")
    if source["kind"] in ("gate", "gate_loop"):
        node_id = _merged_field(source, "node_id") or _merged_field(source, "active_v_node")
        if node_id:
            parts.append(f"node_id={node_id}")
    if source["kind"] == "decide":
        disp = _merged_field(source, "disposition")
        if disp:
            parts.append(f"disposition={disp}")
        winner = _merged_field(source, "winner_cid")
        if winner:
            parts.append(f"winner_cid={winner}")
    if source["kind"] == "challenge":
        dec = _merged_field(source, "decision")
        if dec:
            parts.append(f"decision={dec}")
        tier = _merged_field(source, "diversity_tier")
        if tier:
            parts.append(f"diversity_tier={tier}")
        if models_verified is not None:
            parts.append(f"actual_models_verified={str(models_verified).lower()}")
        if actual_models:
            parts.append(f"actual_models={','.join(actual_models)}")
    if fail_closed_reasons:
        parts.append(f"fail_closed_reasons={','.join(fail_closed_reasons)}")
    return " | ".join(parts)


def bridge_crossproof_to_gateforge(
    *,
    trace_path: str | Path,
    contract: str,
    actor: str,
    envelope_type: str | None = None,
    receipt_id: str | None = None,
    round_num: int = 1,
    candidate: str | None = None,
    criterion: str | None = None,
    check_id: str | None = None,
    attempt: int = 1,
    base: str = "none",
    head: str | None = None,
    material: str | None = None,
    covered: Sequence[str] | None = None,
    resolutions_file: str | Path | None = None,
    explicit_artifact: str | Path | None = None,
    instance: str | None = None,
    session: str | None = None,
    turn: str | None = None,
    confirm_read_only: bool = False,
    confirm_isolated: bool = False,
    out_envelope: str | Path | None = None,
    out_proof: str | Path | None = None,
    out_artifact: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministically convert a Crossproof .trace/ run or summary into a GateForge M2 receive envelope."""
    source = load_crossproof_source(trace_path)
    kind = str(source["kind"])

    target_type = (envelope_type or DEFAULT_ENVELOPE_TYPE_BY_KIND[kind]).strip().lower()
    if target_type in REFUSED_ENVELOPE_TYPES:
        raise BridgeError(
            f"Envelope type '{target_type}' cannot be auto-generated from Crossproof traces; "
            "human acceptance and waiver gates must be authored and attested directly by the operator"
        )
    _require(target_type in ALLOWED_ENVELOPE_TYPES, f"Unsupported envelope type: {target_type}")
    if target_type == "review" and kind != "challenge":
        raise BridgeError(
            f"Only Crossproof 'challenge' traces can be bridged to M2 'review' envelopes (got '{kind}')"
        )
    if target_type != "review" and (confirm_read_only or confirm_isolated or resolutions_file is not None):
        raise BridgeError("--confirm-read-only, --confirm-isolated, and --resolutions-file are only valid for review envelopes")
    if target_type != "artifact" and out_artifact is not None:
        raise BridgeError("--out-artifact is only valid for artifact envelopes")

    contract_sha = _validate_sha256(contract, "contract")
    actor_tok = _validate_token(actor, "actor")
    _require(type(round_num) is int and 1 <= round_num < 2**31, "Invalid round")
    inst, sess, trn = _resolve_origin(instance, session, turn)

    default_id_seed = source.get("run_id") or (source.get("log_sha256") or "")[:12] or "summary"
    rec_id = _validate_token(receipt_id, "id") if receipt_id else _sanitize_token(f"cp-{kind}-{default_id_seed}")

    base_envelope: dict[str, Any] = {
        "id": rec_id,
        "contract": contract_sha,
        "round": round_num,
        "actor": actor_tok,
        "instance": inst,
        "session": sess,
        "turn": trn,
        "type": target_type,
    }

    fail_closed_reasons: list[str] = []
    if not source.get("trace_verified"):
        fail_closed_reasons.append("UNVERIFIED_STANDALONE_SUMMARY")

    proof_bundle: dict[str, Any] | None = None
    proof_bytes: bytes | None = None
    proof_sha: str | None = None
    artifact_path: Path | None = None
    unsigned_reference_only = False

    if target_type == "artifact":
        envelope = dict(base_envelope)
        artifact_path, art_reasons = _resolve_report_artifact(
            source,
            explicit_artifact=Path(explicit_artifact) if explicit_artifact else None,
            out_artifact=Path(out_artifact) if out_artifact else None,
        )
        fail_closed_reasons.extend(art_reasons)

    elif target_type == "check":
        cand_sha = _validate_sha256(candidate, "candidate")
        crit_tok = _validate_token(criterion, "criterion")
        _require(type(attempt) is int and 0 < attempt < 2**31, "Invalid attempt")
        base_tok = _validate_token(base, "base")
        _require(head is not None and bool(str(head).strip()), "Check envelope requires --head")
        head_tok = _validate_token(head, "head")

        if check_id:
            chk_tok = _validate_token(check_id, "check_id")
        else:
            node_suffix = _merged_field(source, "node_id") or _merged_field(source, "active_v_node") or ""
            chk_tok = _sanitize_token(f"crossproof-{kind}" + (f"-{node_suffix}" if node_suffix else ""))

        result_val, outcome_reasons = _evaluate_check_outcome(source)
        fail_closed_reasons.extend(outcome_reasons)

        receipt_body = {
            **base_envelope,
            "candidate": cand_sha,
            "criterion": crit_tok,
            "check_id": chk_tok,
            "attempt": attempt,
            "base": base_tok,
            "head": head_tok,
            "result": result_val,
        }
        evidence_text = _build_evidence_text(
            source, outcome_result=result_val, fail_closed_reasons=fail_closed_reasons
        )
        proof_bundle = {"receipt": receipt_body, "evidence": evidence_text}
        proof_bytes = (json.dumps(proof_bundle, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        proof_sha = hashlib.sha256(proof_bytes).hexdigest()
        envelope = {**receipt_body, "proof": proof_sha}

    else:  # target_type == "review"
        cand_sha = _validate_sha256(candidate, "candidate")
        crit_tok = _validate_token(criterion, "criterion")
        mat_sha = _validate_sha256(material, "material")

        models_ok, actual_models, model_reasons = _inspect_challenge_models(source)
        fail_closed_reasons.extend(model_reasons)

        if source.get("workspace_drift"):
            fail_closed_reasons.append("WORKSPACE_DRIFT_OBSERVED")
            if confirm_read_only:
                raise BridgeError("Cannot confirm read-only review: trace recorded workspace_drift_observed")

        has_origin = inst is not None and sess is not None and trn is not None
        if has_origin:
            if not source.get("trace_verified"):
                raise BridgeError(
                    "Cannot bind review identity (--instance/--session/--turn) to an unverified standalone summary"
                )
            if not models_ok:
                raise BridgeError(
                    "Cannot bind review identity: Crossproof challenge vote missing verifiable actual_model "
                    f"({', '.join(model_reasons)})"
                )
        else:
            fail_closed_reasons.append("MISSING_NATIVE_REVIEW_IDENTITY")

        read_only_flag = bool(confirm_read_only)
        isolated_flag = bool(confirm_isolated)
        if not read_only_flag:
            fail_closed_reasons.append("READ_ONLY_UNCONFIRMED")
        if not isolated_flag:
            fail_closed_reasons.append("ISOLATION_UNCONFIRMED")

        raw_covered = list(covered) if covered is not None else list(_merged_field(source, "target_files") or [])
        covered_paths = _validate_rel_paths(raw_covered)
        if not covered_paths:
            fail_closed_reasons.append("EMPTY_COVERED_PATHS")

        resolved_map, resolutions_evidence = _load_resolutions_file(
            Path(resolutions_file) if resolutions_file else None, candidate=cand_sha
        )

        check_result, outcome_reasons = _evaluate_check_outcome(source)
        if check_result == "pass" and covered_paths:
            result_val = "pass"
            issues_map: dict[str, str] = {}
        else:
            result_val = "fail"
            extra = [*outcome_reasons, *(["EMPTY_COVERED_PATHS"] if not covered_paths else [])]
            issues_map = _extract_challenge_issues(source, extra)
            fail_closed_reasons.extend(r for r in outcome_reasons if r not in fail_closed_reasons)

        unsigned_reference_only = not (
            has_origin and models_ok and read_only_flag and isolated_flag and bool(source.get("trace_verified"))
        )

        receipt_body = {
            **base_envelope,
            "candidate": cand_sha,
            "criterion": crit_tok,
            "material": mat_sha,
            "covered": covered_paths,
            "read_only": read_only_flag,
            "isolated": isolated_flag,
            "issues": issues_map,
            "resolved": resolved_map,
            "result": result_val,
        }
        observations = _build_evidence_text(
            source,
            outcome_result=result_val,
            fail_closed_reasons=fail_closed_reasons,
            models_verified=models_ok,
            actual_models=actual_models,
        )
        proof_bundle = {
            "receipt": receipt_body,
            "evidence": {
                "observations": observations,
                "resolutions": resolutions_evidence,
            },
        }
        proof_bytes = (json.dumps(proof_bundle, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        proof_sha = hashlib.sha256(proof_bytes).hexdigest()
        envelope = {**receipt_body, "proof": proof_sha}

    envelope_path: Path | None = None
    if out_envelope is not None:
        env_out = Path(out_envelope)
        env_out.parent.mkdir(parents=True, exist_ok=True)
        env_out.write_text(json.dumps(envelope, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        envelope_path = env_out.resolve()

    if out_proof is not None:
        _require(proof_bytes is not None, "--out-proof is only valid for check or review envelopes")
        proof_out = Path(out_proof)
        proof_out.parent.mkdir(parents=True, exist_ok=True)
        proof_out.write_bytes(proof_bytes)
        artifact_path = proof_out.resolve()

    dedup_reasons = list(dict.fromkeys(fail_closed_reasons))
    cmd_hint = [
        "gateforge",
        "receive",
        "<task_id>",
        "--input",
        str(envelope_path or "<envelope.json>"),
    ]
    if artifact_path is not None:
        cmd_hint.extend(["--artifact", str(artifact_path)])
    elif target_type in ("check", "review"):
        cmd_hint.extend(["--artifact", "<proof.json>"])

    output: dict[str, Any] = {
        "ok": True,
        "source_kind": kind,
        "source_status": str(_merged_field(source, "status", "") or ""),
        "trace_verified": bool(source.get("trace_verified")),
        "trace_run_id": source.get("run_id") or "",
        "trace_log_sha256": source.get("log_sha256"),
        "envelope_type": target_type,
        "envelope": envelope,
        "envelope_path": str(envelope_path) if envelope_path else None,
        "artifact_path": str(artifact_path) if artifact_path else None,
        "proof_sha256": proof_sha,
        "unsigned_reference_only": unsigned_reference_only,
        "fail_closed_reasons": dedup_reasons,
        "receive_command_hint": cmd_hint,
    }
    if proof_bundle is not None and out_proof is None:
        output["proof_bundle"] = proof_bundle
    return output


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert Crossproof .trace/ artifacts into GateForge M2 receive JSON envelopes (fail-closed)."
    )
    parser.add_argument("--trace", required=True, help="Path to Crossproof .trace/<run_id>/ dir, manifest.json, or --json summary")
    parser.add_argument("--contract", required=True, help="GateForge 64-hex contract digest")
    parser.add_argument("--actor", required=True, help="GateForge actor token (matches task author or criterion 'by')")
    parser.add_argument("--type", dest="envelope_type", choices=["artifact", "check", "review", "manual", "waiver"],
                        help="Target GateForge M2 envelope type (default inferred; manual/waiver fail closed)")
    parser.add_argument("--id", dest="receipt_id", help="Receipt ID token (default derived deterministically)")
    parser.add_argument("--round", dest="round_num", type=int, default=1, help="Candidate round number (default: 1)")
    parser.add_argument("--candidate", help="64-hex GateForge candidate digest (required for check/review)")
    parser.add_argument("--criterion", help="GateForge criterion ID token (required for check/review)")
    parser.add_argument("--check-id", dest="check_id", help="GateForge check_id token (check only)")
    parser.add_argument("--attempt", type=int, default=1, help="Positive check attempt number (default: 1)")
    parser.add_argument("--base", default="none", help="Base commit SHA or 'none' for report checks")
    parser.add_argument("--head", help="Head commit SHA, patch digest, or report material digest (check only)")
    parser.add_argument("--material", help="64-hex candidate material digest (review only)")
    parser.add_argument("--covered", nargs="*", help="Covered relative paths (review only; defaults to trace target_files)")
    parser.add_argument("--resolutions-file", help="JSON file mapping prior blocker issue IDs to resolution objects")
    parser.add_argument("--artifact", dest="explicit_artifact", help="Existing regular UTF-8 text artifact file (artifact type)")
    parser.add_argument("--instance", help="Verified native instance token (must pass with --session and --turn)")
    parser.add_argument("--session", help="Verified native session token (must pass with --instance and --turn)")
    parser.add_argument("--turn", help="Verified native turn token (must pass with --instance and --session)")
    parser.add_argument("--confirm-read-only", action="store_true",
                        help="Operator-confirmed read-only review boundary (review only; refused on workspace drift)")
    parser.add_argument("--confirm-isolated", action="store_true",
                        help="Operator-confirmed isolated review boundary (review only)")
    parser.add_argument("--out-envelope", help="Write GateForge M2 receive envelope JSON to this path")
    parser.add_argument("--out-proof", help="Write GateForge M2 proof bundle JSON to this path (for --artifact)")
    parser.add_argument("--out-artifact", help="Write verified report text artifact to this path (artifact type)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = bridge_crossproof_to_gateforge(
            trace_path=args.trace,
            contract=args.contract,
            actor=args.actor,
            envelope_type=args.envelope_type,
            receipt_id=args.receipt_id,
            round_num=args.round_num,
            candidate=args.candidate,
            criterion=args.criterion,
            check_id=args.check_id,
            attempt=args.attempt,
            base=args.base,
            head=args.head,
            material=args.material,
            covered=args.covered,
            resolutions_file=args.resolutions_file,
            explicit_artifact=args.explicit_artifact,
            instance=args.instance,
            session=args.session,
            turn=args.turn,
            confirm_read_only=args.confirm_read_only,
            confirm_isolated=args.confirm_isolated,
            out_envelope=args.out_envelope,
            out_proof=args.out_proof,
            out_artifact=args.out_artifact,
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    except BridgeError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    except OSError as exc:
        print(json.dumps({"ok": False, "error": f"IO error: {exc}"}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
