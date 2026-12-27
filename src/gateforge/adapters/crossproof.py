"""Optional one-way adapter for Crossproof (`decide`, `verify --offline`, `xray`).

GateForge adapts to Crossproof's native CLI and `.trace/<run_id>/` contract
without requiring Crossproof to know about GateForge (zero-awareness):
- `crossproof decide <question> [--must ...] [--forbid ...] [--anchor ...] --json`
  - exit `0`: completed with an `ADOPT` winner (`ok == True`)
  - exit `2`: completed lawfully without an `ADOPT` winner (`ok == False`, valid JSON)
- `crossproof verify <trace_dir> --offline --json`
  - exit `0`: trace hash chain, CAS digests, anti-downgrade, and secret checks passed (`ok == True`)
  - exit `2`: verification completed and detected failure (`ok == False`, valid JSON)
- `crossproof xray <targets...> [--invariant ...] --json`
  - exit `0`: dataset checks `SUPPORTED` or `MEASURED` (`ok == True`)
  - exit `2`: dataset checks `REFUTED` or `UNCOVERED` (`ok == False`, valid JSON)
- Any other non-zero exit code, timeout, missing binary (when explicitly requested), or
  malformed/contradictory JSON fails closed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from gateforge.adapters.process_utils import ProcessResult
from gateforge.core.redactor import redact_obj, redact_text


class CrossproofAdapterError(RuntimeError):
    """Base error for fail-closed Crossproof adapter failures."""


class CrossproofUnavailableError(CrossproofAdapterError):
    """Raised when `crossproof` CLI is requested explicitly but not installed/executable."""


class CrossproofTimeoutError(CrossproofAdapterError):
    """Raised when `crossproof decide` exceeds its wall-clock timeout."""


class CrossproofExecutionError(CrossproofAdapterError):
    """Raised when `crossproof decide` exits abnormally."""


class CrossproofParseError(CrossproofAdapterError):
    """Raised when `crossproof decide` output cannot be parsed or violates the contract."""


@dataclass(frozen=True)
class CrossproofAvailability:
    available: bool
    executable: str
    resolved_path: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "executable": self.executable,
            "resolved_path": self.resolved_path,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CrossproofDecideResult:
    ok: bool
    exit_code: int
    status: str
    disposition: str
    question: str
    run_id: str
    trace_dir: str
    diversity_tier: str
    obligation_set_sha256: str
    winner_cid: str
    dissent_cid: str
    repaired: bool
    repair_rounds: int
    obligations: list[dict[str, Any]] = field(default_factory=list)
    winner: dict[str, Any] | None = None
    adopted_candidates: list[dict[str, Any]] = field(default_factory=list)
    rejected_candidates: list[dict[str, Any]] = field(default_factory=list)
    trace_summary: dict[str, Any] = field(default_factory=dict)
    raw_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "status": self.status,
            "disposition": self.disposition,
            "question": self.question,
            "run_id": self.run_id,
            "trace_dir": self.trace_dir,
            "diversity_tier": self.diversity_tier,
            "obligation_set_sha256": self.obligation_set_sha256,
            "winner_cid": self.winner_cid,
            "dissent_cid": self.dissent_cid,
            "repaired": self.repaired,
            "repair_rounds": self.repair_rounds,
            "obligations": list(self.obligations),
            "winner": dict(self.winner) if self.winner is not None else None,
            "adopted_candidates": list(self.adopted_candidates),
            "rejected_candidates": list(self.rejected_candidates),
            "trace_summary": dict(self.trace_summary),
        }


def detect_crossproof(executable: str = "crossproof") -> CrossproofAvailability:
    """Detect whether the `crossproof` CLI binary is installed and executable."""
    exe = str(executable or "crossproof").strip()
    if not exe:
        return CrossproofAvailability(
            available=False,
            executable="",
            resolved_path=None,
            reason="empty_executable",
        )
    candidate_path = Path(exe)
    if candidate_path.is_absolute() or os.sep in exe or (os.altsep and os.altsep in exe):
        if candidate_path.is_file() and os.access(candidate_path, os.X_OK):
            return CrossproofAvailability(
                available=True,
                executable=exe,
                resolved_path=str(candidate_path.resolve()),
                reason="ok",
            )
        return CrossproofAvailability(
            available=False,
            executable=exe,
            resolved_path=None,
            reason=f"executable_not_found:{exe}",
        )
    found = shutil.which(exe)
    if found:
        return CrossproofAvailability(
            available=True,
            executable=exe,
            resolved_path=str(Path(found).resolve()),
            reason="ok",
        )
    return CrossproofAvailability(
        available=False,
        executable=exe,
        resolved_path=None,
        reason=f"command_not_in_path:{exe}",
    )


def build_crossproof_decide_command(
    *,
    executable: str,
    question: str,
    must: Sequence[str] = (),
    forbid: Sequence[str] = (),
    anchors: Sequence[str] = (),
    attach_files: Sequence[str] = (),
    candidates: int | None = None,
    max_repairs: int | None = None,
    prior_art_policy: str | None = None,
    trace_root: str | Path | None = None,
    config_path: str | Path | None = None,
    model_timeout_seconds: float | None = None,
    strict_cross_family: bool = False,
    demo_scripted: bool = False,
) -> list[str]:
    """Build native `crossproof decide ... --json` argv list."""
    clean_q = str(question or "").strip()
    if not clean_q:
        raise ValueError("question must be a non-empty string")
    cmd = [executable, "decide", clean_q]
    for item in must:
        val = str(item or "").strip()
        if val:
            cmd.extend(["--must", val])
    for item in forbid:
        val = str(item or "").strip()
        if val:
            cmd.extend(["--forbid", val])
    for item in anchors:
        val = str(item or "").strip()
        if val:
            cmd.extend(["--anchor", val])
    for item in attach_files:
        val = str(item or "").strip()
        if val:
            cmd.extend(["--attach", val])
    if candidates is not None:
        if int(candidates) < 1:
            raise ValueError("candidates must be >= 1")
        cmd.extend(["--candidates", str(int(candidates))])
    if max_repairs is not None:
        if int(max_repairs) < 0:
            raise ValueError("max_repairs must be >= 0")
        cmd.extend(["--max-repairs", str(int(max_repairs))])
    if prior_art_policy:
        cmd.extend(["--prior-art-policy", str(prior_art_policy).strip()])
    if trace_root is not None and str(trace_root).strip():
        cmd.extend(["--trace-root", str(trace_root)])
    if config_path is not None and str(config_path).strip():
        cmd.extend(["--config", str(config_path)])
    if model_timeout_seconds is not None:
        if float(model_timeout_seconds) <= 0:
            raise ValueError("model_timeout_seconds must be positive")
        cmd.extend(["--timeout", str(int(model_timeout_seconds))])
    if strict_cross_family:
        cmd.append("--strict-cross-family")
    if demo_scripted:
        cmd.append("--demo-scripted")
    cmd.append("--json")
    return cmd


def _summarize_trace_dir(
    trace_dir: str,
    *,
    memo_cas_sha256: str = "",
    base_cwd: str | Path | None = None,
    expected_run_id: str = "",
) -> dict[str, Any]:
    """Read-only summary of a Crossproof `.trace/<run_id>/` directory."""
    summary: dict[str, Any] = {
        "trace_dir": trace_dir,
        "exists": False,
        "manifest_present": False,
        "events_count": 0,
        "decision_memo_present": False,
        "memo_cas_sha256": memo_cas_sha256,
    }
    if not trace_dir:
        return summary
    raw_path = Path(trace_dir)
    if not raw_path.is_absolute() and base_cwd is not None:
        tpath = (Path(base_cwd) / raw_path).resolve()
    else:
        tpath = raw_path
    summary["resolved_trace_dir"] = str(tpath)
    if not tpath.is_dir():
        return summary
    summary["exists"] = True
    if expected_run_id:
        summary["run_id_dir_match"] = tpath.name == expected_run_id

    manifest_path = tpath / "manifest.json"
    if manifest_path.is_file():
        summary["manifest_present"] = True
        try:
            raw_manifest = manifest_path.read_bytes()
            summary["manifest_sha256"] = hashlib.sha256(raw_manifest).hexdigest()
            manifest = json.loads(raw_manifest.decode("utf-8"))
            if isinstance(manifest, dict):
                summary["manifest_kind"] = manifest.get("kind")
                summary["manifest_status"] = manifest.get("status")
                summary["manifest_disposition"] = manifest.get("disposition")
                summary["manifest_winner_cid"] = manifest.get("winner_cid")
                summary["manifest_obligation_set_sha256"] = manifest.get("obligation_set_sha256")
                if manifest.get("log_sha256"):
                    summary["manifest_log_sha256"] = str(manifest.get("log_sha256"))
                if manifest.get("sanitization_attestation_sha256"):
                    summary["manifest_sanitization_attestation_sha256"] = str(
                        manifest.get("sanitization_attestation_sha256")
                    )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            summary["manifest_corrupt"] = True

    events_path = tpath / "events.jsonl"
    if events_path.is_file():
        try:
            raw_events = events_path.read_bytes()
            summary["events_sha256"] = hashlib.sha256(raw_events).hexdigest()
            lines = [ln for ln in raw_events.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            summary["events_count"] = len(lines)
            if lines:
                try:
                    last_ev = json.loads(lines[-1])
                    if isinstance(last_ev, dict) and last_ev.get("entry_sha256"):
                        summary["events_tail_sha256"] = str(last_ev["entry_sha256"])
                except (json.JSONDecodeError, ValueError):
                    summary["events_tail_corrupt"] = True
        except OSError:
            pass

    cas_dir = tpath / "cas"
    if cas_dir.is_dir():
        try:
            summary["cas_blob_count"] = sum(1 for p in cas_dir.rglob("*") if p.is_file())
        except OSError:
            pass

    memo_path = tpath / "artifacts" / "decision_memo.md"
    if memo_path.is_file():
        summary["decision_memo_present"] = True
        summary["decision_memo_path"] = str(memo_path)

    return redact_obj(summary)


def _effective_verdict(decision: Mapping[str, Any]) -> str:
    raw = decision.get("effective_verdict") or decision.get("decision") or decision.get("verdict") or ""
    return str(raw).strip().upper()


def parse_crossproof_decide_output(
    stdout: str,
    *,
    exit_code: int = 0,
    base_cwd: str | Path | None = None,
) -> CrossproofDecideResult:
    """Strictly parse `crossproof decide --json` stdout into a structured result (fail-closed)."""
    text = (stdout or "").strip()
    if not text:
        raise CrossproofParseError("Crossproof decide produced empty stdout; failing closed")

    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise CrossproofParseError(redact_text(f"Crossproof decide stdout is not valid JSON: {exc}")) from exc

    if not isinstance(payload, dict):
        raise CrossproofParseError("Crossproof decide JSON root must be an object")

    if "status" not in payload or not isinstance(payload.get("status"), str) or not payload["status"].strip():
        raise CrossproofParseError("Crossproof decide JSON is missing required non-empty 'status'")
    if "ok" not in payload or not isinstance(payload.get("ok"), bool):
        raise CrossproofParseError("Crossproof decide JSON is missing required boolean 'ok'")

    raw_candidates = payload.get("candidates")
    raw_decisions = payload.get("decisions")
    raw_obligations = payload.get("obligations", [])
    if not isinstance(raw_candidates, list) or not all(isinstance(c, dict) for c in raw_candidates):
        raise CrossproofParseError("Crossproof decide JSON 'candidates' must be a list of objects")
    if not isinstance(raw_decisions, list) or not all(isinstance(d, dict) for d in raw_decisions):
        raise CrossproofParseError("Crossproof decide JSON 'decisions' must be a list of objects")
    if not isinstance(raw_obligations, list) or not all(isinstance(o, dict) for o in raw_obligations):
        raise CrossproofParseError("Crossproof decide JSON 'obligations' must be a list of objects")

    ok = bool(payload["ok"])
    # Native Crossproof contract: exit_code=0 iff ok=True; exit_code=2 iff ok=False.
    if exit_code == 2 and ok:
        raise CrossproofParseError("Contradictory Crossproof output: exit_code=2 cannot report ok=True")
    if exit_code == 0 and not ok:
        raise CrossproofParseError("Contradictory Crossproof output: exit_code=0 cannot report ok=False")

    status = str(payload["status"]).strip()
    raw_disp = payload.get("disposition")
    if ok:
        if not isinstance(raw_disp, str) or raw_disp.strip().upper() != "ADOPT":
            raise CrossproofParseError(
                redact_text(
                    f"Contradictory Crossproof output: ok=True requires explicit disposition='ADOPT', got {raw_disp!r}"
                )
            )
        disposition = raw_disp.strip()
    else:
        disposition = str(raw_disp or status).strip()

    question = str(payload.get("question") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    trace_dir = str(payload.get("trace_dir") or "").strip()
    diversity_tier = str(payload.get("diversity_tier") or "").strip()
    obligation_set_sha256 = str(payload.get("obligation_set_sha256") or "").strip()
    winner_cid = str(payload.get("winner_cid") or "").strip()
    dissent_cid = str(payload.get("dissent_cid") or "").strip()
    repaired = bool(payload.get("repaired", False))
    repair_rounds = int(payload.get("repair_rounds") or 0)
    memo_cas_sha256 = str(payload.get("memo_cas_sha256") or "").strip()

    cand_by_cid: dict[str, dict[str, Any]] = {}
    for c in raw_candidates:
        cid = str(c.get("cid") or "").strip()
        if cid:
            cand_by_cid[cid] = dict(c)

    # Latest decision per cid wins (e.g. after Phase-R repair) while preserving all decision records.
    latest_dec_by_cid: dict[str, dict[str, Any]] = {}
    for d in raw_decisions:
        cid = str(d.get("cid") or "").strip()
        if cid:
            latest_dec_by_cid[cid] = dict(d)

    def _merge_card(cid: str, cand: Mapping[str, Any], dec: Mapping[str, Any] | None) -> dict[str, Any]:
        verdict = _effective_verdict(dec or {})
        return {
            "cid": cid,
            "title": str(cand.get("title") or cid),
            "proposal": str(cand.get("proposal") or ""),
            "baseline_residual_targeted": str(cand.get("baseline_residual_targeted") or ""),
            "fragile_assumption": str(cand.get("fragile_assumption") or ""),
            "falsification_probe": str(cand.get("falsification_probe") or ""),
            "scope_refs": list(cand.get("scope_refs") or []),
            "witnesses": dict(cand.get("witnesses") or {}),
            "parent_cid": str(cand.get("parent_cid") or ""),
            "repair_round": int(cand.get("repair_round") or 0),
            "verdict": verdict,
            "upside_rank": dec.get("upside_rank") if dec else None,
            "prior_art_verdict": str((dec or {}).get("prior_art_verdict") or ""),
            "obligation_verdicts": dict((dec or {}).get("obligation_verdicts") or {}),
            "flaw": str((dec or {}).get("flaw") or ""),
            "repair_instruction": str((dec or {}).get("repair_instruction") or ""),
            "veto_codes": list((dec or {}).get("veto_codes") or []),
            "judge_seat": str((dec or {}).get("judge_seat") or ""),
            "judge_family": str((dec or {}).get("judge_family") or ""),
        }

    adopted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_adopted: set[str] = set()
    seen_rejected: set[str] = set()

    for cid, dec in latest_dec_by_cid.items():
        verdict = _effective_verdict(dec)
        cand = cand_by_cid.get(cid, {"cid": cid})
        merged = _merge_card(cid, cand, dec)
        if verdict == "ADOPT":
            if cid not in seen_adopted:
                seen_adopted.add(cid)
                adopted.append(merged)
        else:
            if cid not in seen_rejected:
                seen_rejected.add(cid)
                rejected.append(merged)

    # Include reserve_queue entries only when they have an explicit ADOPT decision.
    raw_reserve = payload.get("reserve_queue")
    if isinstance(raw_reserve, list):
        for entry in raw_reserve:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("cid") or "").strip()
            if not cid or cid in seen_adopted:
                continue
            dec = latest_dec_by_cid.get(cid)
            if dec is not None and _effective_verdict(dec) == "ADOPT":
                cand = cand_by_cid.get(cid, entry)
                seen_adopted.add(cid)
                adopted.append(_merge_card(cid, cand, dec))

    winner: dict[str, Any] | None = None
    if ok:
        if not winner_cid:
            raise CrossproofParseError("Crossproof decide reported ok=True without a winner_cid")
        if winner_cid not in cand_by_cid:
            raise CrossproofParseError(
                redact_text(f"Crossproof decide winner_cid={winner_cid!r} not found in candidates")
            )
        winner_dec = latest_dec_by_cid.get(winner_cid)
        if winner_dec is None or _effective_verdict(winner_dec) != "ADOPT":
            raise CrossproofParseError(
                redact_text(f"Contradictory Crossproof output: winner_cid={winner_cid!r} lacks final ADOPT verdict")
            )
        winner = _merge_card(winner_cid, cand_by_cid[winner_cid], winner_dec)
    elif winner_cid:
        raise CrossproofParseError(
            redact_text(f"Contradictory Crossproof output: ok=False cannot specify winner_cid={winner_cid!r}")
        )

    # Place winner first in adopted_candidates for deterministic consumption.
    if winner is not None:
        adopted.sort(key=lambda item: (0 if item["cid"] == winner["cid"] else 1, item.get("upside_rank") or 99))

    trace_summary = _summarize_trace_dir(
        trace_dir,
        memo_cas_sha256=memo_cas_sha256,
        base_cwd=base_cwd,
        expected_run_id=run_id,
    )

    return CrossproofDecideResult(
        ok=ok,
        exit_code=exit_code,
        status=status,
        disposition=disposition,
        question=question,
        run_id=run_id,
        trace_dir=trace_dir,
        diversity_tier=diversity_tier,
        obligation_set_sha256=obligation_set_sha256,
        winner_cid=winner_cid,
        dissent_cid=dissent_cid,
        repaired=repaired,
        repair_rounds=repair_rounds,
        obligations=[dict(o) for o in raw_obligations],
        winner=winner,
        adopted_candidates=adopted,
        rejected_candidates=rejected,
        trace_summary=trace_summary,
        raw_payload=dict(payload),
    )


def _external_process(cmd, *, cwd, timeout_seconds):
    """No host launcher is available until cross-platform isolation is proven."""
    raise CrossproofUnavailableError("CROSSPROOF_ISOLATION_REQUIRED")


def _transport(runner):
    # A caller-supplied executor is not an isolation authority. Offline tests
    # replace this function, never the production launcher via an option.
    raise CrossproofUnavailableError("CROSSPROOF_ISOLATION_REQUIRED")


def check_verifier(mode, executable, runner=None):
    """Stop before spending work on an explicitly unavailable verifier."""
    if mode == "none":
        return
    if mode == "auto" and runner is None and not detect_crossproof(executable).available:
        return
    _transport(runner)


def run_crossproof_decide(
    *,
    question: str,
    external_authorization: str | None = None,
    cwd: str | Path | None = None,
    must: Sequence[str] = (),
    forbid: Sequence[str] = (),
    anchors: Sequence[str] = (),
    attach_files: Sequence[str] = (),
    candidates: int | None = None,
    max_repairs: int | None = None,
    prior_art_policy: str | None = None,
    trace_root: str | Path | None = None,
    config_path: str | Path | None = None,
    timeout_seconds: float = 300.0,
    strict_cross_family: bool = False,
    demo_scripted: bool = False,
    executable: str = "crossproof",
    runner: Callable[..., ProcessResult] | None = None,
) -> CrossproofDecideResult:
    """Invoke `crossproof decide --json` and return a validated CrossproofDecideResult.

    Fail-closed on missing binary, timeout, abnormal exit code, or malformed JSON output.
    """
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    resolved_exe = executable
    if runner is None:
        avail = detect_crossproof(executable)
        if not avail.available or not avail.resolved_path:
            raise CrossproofUnavailableError(
                f"Crossproof CLI is unavailable ({avail.reason}); CROSSPROOF_ISOLATION_REQUIRED"
            )
        resolved_exe = avail.resolved_path
    if not isinstance(external_authorization, str) or not external_authorization.strip():
        raise CrossproofExecutionError("External model call requires separate authorization and billing")

    cmd = build_crossproof_decide_command(
        executable=resolved_exe,
        question=redact_text(question),
        must=tuple(redact_text(str(m)) for m in must),
        forbid=tuple(redact_text(str(f)) for f in forbid),
        anchors=tuple(redact_text(str(a)) for a in anchors),
        attach_files=tuple(redact_text(str(f)) for f in attach_files),
        candidates=candidates,
        max_repairs=max_repairs,
        prior_art_policy=prior_art_policy,
        trace_root=redact_text(str(trace_root)) if trace_root is not None else None,
        config_path=redact_text(str(config_path)) if config_path is not None else None,
        model_timeout_seconds=timeout_seconds,
        strict_cross_family=strict_cross_family,
        demo_scripted=demo_scripted,
    )

    exec_fn = _transport(runner)
    try:
        proc = exec_fn(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            timeout_seconds=timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise CrossproofUnavailableError(
            redact_text(f"Crossproof CLI executable not found: {resolved_exe}")
        ) from exc
    except OSError as exc:
        raise CrossproofExecutionError(
            redact_text(f"Failed to launch Crossproof CLI: {exc}")
        ) from exc

    if getattr(proc, "timed_out", False):
        raise CrossproofTimeoutError(
            f"Crossproof decide timed out after {timeout_seconds}s (exit_code={proc.exit_code})"
        )

    # Crossproof native contract: rc=0 (ADOPT winner) or rc=2 (lawful non-ADOPT exit with JSON).
    if proc.exit_code not in (0, 2):
        err_excerpt = redact_text((proc.stderr or proc.stdout or "").strip())[:300]
        raise CrossproofExecutionError(
            f"Crossproof decide failed with exit_code={proc.exit_code}: {err_excerpt}"
        )

    return parse_crossproof_decide_output(proc.stdout, exit_code=proc.exit_code, base_cwd=cwd)


@dataclass(frozen=True)
class CrossproofVerifyResult:
    ok: bool
    exit_code: int
    verifier_id: str
    trust_level: str
    run_id: str
    trace_dir: str
    log_sha256: str
    sanitization_attestation_sha256: str
    checks: dict[str, bool | None] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    trace_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return redact_obj(
            {
                "ok": self.ok,
                "exit_code": self.exit_code,
                "verifier_id": self.verifier_id,
                "trust_level": self.trust_level,
                "run_id": self.run_id,
                "trace_dir": self.trace_dir,
                "log_sha256": self.log_sha256,
                "sanitization_attestation_sha256": self.sanitization_attestation_sha256,
                "checks": dict(self.checks),
                "details": dict(self.details),
                "trace_summary": dict(self.trace_summary),
            }
        )


@dataclass(frozen=True)
class CrossproofXrayResult:
    ok: bool
    exit_code: int
    status: str
    run_id: str
    trace_dir: str
    discriminator: dict[str, Any] = field(default_factory=dict)
    tables: list[dict[str, Any]] = field(default_factory=list)
    invariants: list[dict[str, Any]] = field(default_factory=list)
    chart_checks: list[dict[str, Any]] = field(default_factory=list)
    trace_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return redact_obj(
            {
                "ok": self.ok,
                "exit_code": self.exit_code,
                "status": self.status,
                "run_id": self.run_id,
                "trace_dir": self.trace_dir,
                "discriminator": dict(self.discriminator),
                "tables": list(self.tables),
                "invariants": list(self.invariants),
                "chart_checks": list(self.chart_checks),
                "trace_summary": dict(self.trace_summary),
            }
        )


def resolve_latest_trace_dir(workspace_or_trace_root: str | Path) -> Path | None:
    """Find the most recent Crossproof `.trace/<run_id>/` directory containing manifest.json or events.jsonl."""
    base = Path(workspace_or_trace_root)
    if not base.exists() or not base.is_dir():
        return None
    if (base / "manifest.json").is_file() or (base / "events.jsonl").is_file():
        return base.resolve()
    trace_root = base / ".trace" if (base / ".trace").is_dir() else base
    if not trace_root.is_dir():
        return None
    candidates: list[tuple[float, str, Path]] = []
    try:
        for child in trace_root.iterdir():
            if not child.is_dir():
                continue
            manifest = child / "manifest.json"
            events = child / "events.jsonl"
            if manifest.is_file() or events.is_file():
                marker = manifest if manifest.is_file() else events
                try:
                    mtime = marker.stat().st_mtime
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, child.name, child.resolve()))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def build_crossproof_verify_command(
    *,
    executable: str,
    trace_dir: str | Path,
    offline: bool = True,
    verifier_plugin: str = "local",
) -> list[str]:
    """Build native `crossproof verify <trace_dir> [--offline] [--verifier ...] --json` argv list."""
    clean_trace = str(trace_dir or "").strip()
    if not clean_trace:
        raise ValueError("trace_dir must be a non-empty path")
    cmd = [executable, "verify", clean_trace]
    if verifier_plugin and str(verifier_plugin).strip():
        cmd.extend(["--verifier", str(verifier_plugin).strip()])
    if offline:
        cmd.append("--offline")
    cmd.append("--json")
    return cmd


def parse_crossproof_verify_output(
    stdout: str,
    *,
    exit_code: int = 0,
    trace_dir: str | Path = "",
    base_cwd: str | Path | None = None,
) -> CrossproofVerifyResult:
    """Strictly parse `crossproof verify --offline --json` stdout (fail-closed)."""
    text = (stdout or "").strip()
    if not text:
        raise CrossproofParseError("Crossproof verify produced empty stdout; failing closed")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise CrossproofParseError(redact_text(f"Crossproof verify stdout is not valid JSON: {exc}")) from exc

    if not isinstance(payload, dict):
        raise CrossproofParseError("Crossproof verify JSON root must be an object")
    if "ok" not in payload or not isinstance(payload.get("ok"), bool):
        raise CrossproofParseError("Crossproof verify JSON is missing required boolean 'ok'")

    ok = bool(payload["ok"])
    if exit_code == 2 and ok:
        raise CrossproofParseError("Contradictory Crossproof verify output: exit_code=2 cannot report ok=True")
    if exit_code == 0 and not ok:
        raise CrossproofParseError("Contradictory Crossproof verify output: exit_code=0 cannot report ok=False")

    checks_raw = payload.get("checks")
    if not isinstance(checks_raw, dict):
        raise CrossproofParseError("Crossproof verify JSON 'checks' must be an object")
    checks: dict[str, bool | None] = {}
    for k, v in checks_raw.items():
        if v is not None and not isinstance(v, bool):
            raise CrossproofParseError(
                redact_text(f"Crossproof verify check {k!r} must be bool or null, got {type(v).__name__}")
            )
        checks[str(k)] = v

    log_sha256 = str(payload.get("log_sha256") or "").strip()
    if ok:
        if checks.get("hash_chain_and_cas") is not True:
            raise CrossproofParseError("Contradictory Crossproof verify output: ok=True requires hash_chain_and_cas=True")
        if any(v is False for v in checks.values()):
            raise CrossproofParseError("Contradictory Crossproof verify output: ok=True cannot have failed checks")
        if not log_sha256:
            raise CrossproofParseError("Crossproof verify reported ok=True without log_sha256")

    details_raw = payload.get("details")
    if details_raw is not None and not isinstance(details_raw, dict):
        raise CrossproofParseError("Crossproof verify JSON 'details' must be an object")
    details = redact_obj(dict(details_raw or {}))

    run_id = str(payload.get("run_id") or "").strip()
    verifier_id = str(payload.get("verifier_id") or "local").strip()
    trust_level = str(payload.get("trust_level") or "").strip()
    sanitization_sha = str(payload.get("sanitization_attestation_sha256") or "").strip()
    trace_dir_str = str(trace_dir or payload.get("trace_dir") or "").strip()
    trace_summary = _summarize_trace_dir(trace_dir_str, base_cwd=base_cwd, expected_run_id=run_id)

    return CrossproofVerifyResult(
        ok=ok,
        exit_code=exit_code,
        verifier_id=verifier_id,
        trust_level=trust_level,
        run_id=run_id,
        trace_dir=redact_text(trace_dir_str),
        log_sha256=log_sha256,
        sanitization_attestation_sha256=sanitization_sha,
        checks=checks,
        details=details,
        trace_summary=trace_summary,
    )


def run_crossproof_verify(
    *,
    trace_dir: str | Path,
    cwd: str | Path | None = None,
    offline: bool = True,
    verifier_plugin: str = "local",
    timeout_seconds: float = 120.0,
    executable: str = "crossproof",
    runner: Callable[..., ProcessResult] | None = None,
) -> CrossproofVerifyResult:
    """Invoke `crossproof verify <trace_dir> --offline --json` (fail-closed on infra/parse errors)."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    resolved_exe = executable
    if runner is None:
        avail = detect_crossproof(executable)
        if not avail.available or not avail.resolved_path:
            raise CrossproofUnavailableError(
                f"Crossproof CLI is unavailable ({avail.reason}); CROSSPROOF_ISOLATION_REQUIRED"
            )
        resolved_exe = avail.resolved_path

    cmd = build_crossproof_verify_command(
        executable=resolved_exe,
        trace_dir=trace_dir,
        offline=offline,
        verifier_plugin=verifier_plugin,
    )
    exec_fn = _transport(runner)
    try:
        proc = exec_fn(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            timeout_seconds=timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise CrossproofUnavailableError(
            redact_text(f"Crossproof CLI executable not found: {resolved_exe}")
        ) from exc
    except OSError as exc:
        raise CrossproofExecutionError(
            redact_text(f"Failed to launch Crossproof CLI: {exc}")
        ) from exc

    if getattr(proc, "timed_out", False):
        raise CrossproofTimeoutError(
            f"Crossproof verify timed out after {timeout_seconds}s (exit_code={proc.exit_code})"
        )
    if proc.exit_code not in (0, 2):
        err_excerpt = redact_text((proc.stderr or proc.stdout or "").strip())[:300]
        raise CrossproofExecutionError(
            f"Crossproof verify failed with exit_code={proc.exit_code}: {err_excerpt}"
        )

    return parse_crossproof_verify_output(
        proc.stdout,
        exit_code=proc.exit_code,
        trace_dir=trace_dir,
        base_cwd=cwd,
    )


def build_crossproof_xray_command(
    *,
    executable: str,
    targets: Sequence[str],
    invariants: Sequence[str] = (),
    simpson_specs: Sequence[str] = (),
    discrete_x_cols: Sequence[str] = (),
    trace_root: str | Path | None = None,
) -> list[str]:
    """Build native `crossproof xray <targets...> [--invariant ...] --json` argv list."""
    clean_targets = [str(t or "").strip() for t in targets if str(t or "").strip()]
    if not clean_targets:
        raise ValueError("xray targets must contain at least one non-empty path or glob")
    cmd = [executable, "xray", *clean_targets]
    for inv in invariants:
        val = str(inv or "").strip()
        if val:
            cmd.extend(["--invariant", val])
    for spec in simpson_specs:
        val = str(spec or "").strip()
        if val:
            cmd.extend(["--simpson", val])
    for col in discrete_x_cols:
        val = str(col or "").strip()
        if val:
            cmd.extend(["--discrete-x", val])
    if trace_root is not None and str(trace_root).strip():
        cmd.extend(["--trace-root", str(trace_root).strip()])
    cmd.append("--json")
    return cmd


def parse_crossproof_xray_output(
    stdout: str,
    *,
    exit_code: int = 0,
    base_cwd: str | Path | None = None,
) -> CrossproofXrayResult:
    """Strictly parse `crossproof xray --json` stdout (fail-closed)."""
    text = (stdout or "").strip()
    if not text:
        raise CrossproofParseError("Crossproof xray produced empty stdout; failing closed")
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise CrossproofParseError(redact_text(f"Crossproof xray stdout is not valid JSON: {exc}")) from exc

    if not isinstance(payload, dict):
        raise CrossproofParseError("Crossproof xray JSON root must be an object")
    if "ok" not in payload or not isinstance(payload.get("ok"), bool):
        raise CrossproofParseError("Crossproof xray JSON is missing required boolean 'ok'")
    status = str(payload.get("status") or "").strip()
    if not status:
        raise CrossproofParseError("Crossproof xray JSON is missing required non-empty 'status'")

    ok = bool(payload["ok"])
    if exit_code == 2 and ok:
        raise CrossproofParseError("Contradictory Crossproof xray output: exit_code=2 cannot report ok=True")
    if exit_code == 0 and not ok:
        raise CrossproofParseError("Contradictory Crossproof xray output: exit_code=0 cannot report ok=False")

    disc = payload.get("discriminator")
    if disc is not None and not isinstance(disc, dict):
        raise CrossproofParseError("Crossproof xray JSON 'discriminator' must be an object")

    for field_name in ("tables", "invariants", "chart_checks"):
        val = payload.get(field_name, [])
        if not isinstance(val, list) or not all(isinstance(x, dict) for x in val):
            raise CrossproofParseError(f"Crossproof xray JSON {field_name!r} must be a list of objects")

    run_id = str(payload.get("run_id") or "").strip()
    trace_dir = str(payload.get("trace_dir") or "").strip()
    trace_summary = _summarize_trace_dir(trace_dir, base_cwd=base_cwd, expected_run_id=run_id)

    return CrossproofXrayResult(
        ok=ok,
        exit_code=exit_code,
        status=status,
        run_id=run_id,
        trace_dir=redact_text(trace_dir),
        discriminator=redact_obj(dict(disc or {})),
        tables=redact_obj([dict(x) for x in payload.get("tables", [])]),
        invariants=redact_obj([dict(x) for x in payload.get("invariants", [])]),
        chart_checks=redact_obj([dict(x) for x in payload.get("chart_checks", [])]),
        trace_summary=trace_summary,
    )


def run_crossproof_xray(
    *,
    targets: Sequence[str],
    cwd: str | Path | None = None,
    invariants: Sequence[str] = (),
    simpson_specs: Sequence[str] = (),
    discrete_x_cols: Sequence[str] = (),
    trace_root: str | Path | None = None,
    timeout_seconds: float = 120.0,
    executable: str = "crossproof",
    runner: Callable[..., ProcessResult] | None = None,
) -> CrossproofXrayResult:
    """Invoke `crossproof xray <targets...> --json` (fail-closed on infra/parse errors)."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    resolved_exe = executable
    if runner is None:
        avail = detect_crossproof(executable)
        if not avail.available or not avail.resolved_path:
            raise CrossproofUnavailableError(
                f"Crossproof CLI is unavailable ({avail.reason}); CROSSPROOF_ISOLATION_REQUIRED"
            )
        resolved_exe = avail.resolved_path

    cmd = build_crossproof_xray_command(
        executable=resolved_exe,
        targets=tuple(redact_text(str(t)) for t in targets),
        invariants=tuple(redact_text(str(i)) for i in invariants),
        simpson_specs=tuple(redact_text(str(s)) for s in simpson_specs),
        discrete_x_cols=tuple(redact_text(str(c)) for c in discrete_x_cols),
        trace_root=redact_text(str(trace_root)) if trace_root is not None else None,
    )
    exec_fn = _transport(runner)
    try:
        proc = exec_fn(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            timeout_seconds=timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise CrossproofUnavailableError(
            redact_text(f"Crossproof CLI executable not found: {resolved_exe}")
        ) from exc
    except OSError as exc:
        raise CrossproofExecutionError(
            redact_text(f"Failed to launch Crossproof CLI: {exc}")
        ) from exc

    if getattr(proc, "timed_out", False):
        raise CrossproofTimeoutError(
            f"Crossproof xray timed out after {timeout_seconds}s (exit_code={proc.exit_code})"
        )
    if proc.exit_code not in (0, 2):
        err_excerpt = redact_text((proc.stderr or proc.stdout or "").strip())[:300]
        raise CrossproofExecutionError(
            f"Crossproof xray failed with exit_code={proc.exit_code}: {err_excerpt}"
        )

    return parse_crossproof_xray_output(proc.stdout, exit_code=proc.exit_code, base_cwd=cwd)
