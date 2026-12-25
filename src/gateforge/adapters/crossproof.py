"""Optional one-way adapter for `crossproof decide` (Crossproof zero-awareness).

GateForge adapts to Crossproof's native CLI and `.trace/<run_id>/` contract:
- CLI: `crossproof decide <question> [--must ...] [--forbid ...] [--anchor ...] --json`
- Native exit codes:
  - `0`: completed with an `ADOPT` winner (`ok == True`)
  - `2`: completed lawfully without an `ADOPT` winner (e.g., `NO_SAFE_CANDIDATE`,
    `DISSENT_UNVERIFIED`, `NO_WORTHWHILE_CANDIDATE`; stdout still emits valid JSON)
  - any other non-zero exit code: execution error (fail-closed)
- `.trace/<run_id>/` evidence directory (read-only inspection):
  - `manifest.json`
  - `events.jsonl`
  - `artifacts/decision_memo.md`
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from gateforge.adapters.process_utils import ProcessResult, run_in_process_group
from gateforge.core.redactor import redact_text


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
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                summary["manifest_kind"] = manifest.get("kind")
                summary["manifest_status"] = manifest.get("status")
                summary["manifest_disposition"] = manifest.get("disposition")
                summary["manifest_winner_cid"] = manifest.get("winner_cid")
                summary["manifest_obligation_set_sha256"] = manifest.get("obligation_set_sha256")
        except (OSError, json.JSONDecodeError, ValueError):
            summary["manifest_corrupt"] = True

    events_path = tpath / "events.jsonl"
    if events_path.is_file():
        try:
            lines = [ln for ln in events_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            summary["events_count"] = len(lines)
        except OSError:
            pass

    memo_path = tpath / "artifacts" / "decision_memo.md"
    if memo_path.is_file():
        summary["decision_memo_present"] = True
        summary["decision_memo_path"] = str(memo_path)

    return summary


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


def run_crossproof_decide(
    *,
    question: str,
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
                f"Crossproof CLI is unavailable ({avail.reason}); install `crossproof` or pass --verifier none"
            )
        resolved_exe = avail.resolved_path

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

    exec_fn = runner or run_in_process_group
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
