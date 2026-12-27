"""Read-only shadow evaluation of a repository git diff.

Produces advisory signals (high-risk track upgrade, secret scan, test tampering
warnings, CI failure triage) without mutating the repository or blocking a run.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from gateforge.core.fsm import match_high_risk_paths
from gateforge.core.redactor import redact_obj, scan_secret_findings
from gateforge.verification.tamper_guard import detect_test_tampering
from gateforge.verification.triage import classify_ci_failure

_JS_TEST_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.jsx",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.jsx",
)

_JS_TEST_CALL_RE = re.compile(
    r"""(?<![A-Za-z0-9_$])(?:it|test)(?:\.(?:only|skip|todo|concurrent))?\s*\(\s*"""
    r"""(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)"|`((?:\\.|[^`\\])*)`)"""
)


class ShadowEvalGitError(RuntimeError):
    """Raised when a required read-only git query fails (e.g. unknown ref)."""


def _extract_python_test_ids(path: str, source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    ids: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            ids.append(f"{path}::{node.name}")
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test_"):
                    ids.append(f"{path}::{node.name}::{child.name}")
    return ids


def _extract_js_test_ids(path: str, source: str) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for match in _JS_TEST_CALL_RE.finditer(source):
        name = next((g for g in match.groups() if g is not None), None)
        if not name:
            continue
        test_id = f"{path}::{name}"
        if test_id not in seen:
            seen.add(test_id)
            ids.append(test_id)
    return ids


def extract_test_ids_from_source(path: str, source: str) -> list[str]:
    """Extract canonical ``<path>::<test name>`` ids from Python or JS/TS test source."""
    lower = path.lower()
    if lower.endswith(".py"):
        return _extract_python_test_ids(path, source)
    if lower.endswith(_JS_TEST_SUFFIXES):
        return _extract_js_test_ids(path, source)
    return []


def _run_git(repo_path: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        env={**{k:os.environ[k] for k in ("PATH","SYSTEMROOT","WINDIR") if k in os.environ},
             "GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":os.devnull,"GIT_OPTIONAL_LOCKS":"0",
             "GIT_TERMINAL_PROMPT":"0","GIT_NO_LAZY_FETCH":"1"},
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ShadowEvalGitError(f"git {' '.join(args)} failed: {stderr}")
    return proc


def _git_show_text(git, ref: str, path: str) -> str:
    proc = git(["show", f"{ref}:{path}"], check=False)
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", errors="replace")


def _canonical_diff_sha256(diff_text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in diff_text.replace("\r\n", "\n").splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _is_test_source(path: str, protected_test_paths: list[str] | None = None) -> bool:
    norm = path.lstrip("./").replace("\\", "/")
    lower = norm.lower()
    if lower.endswith(".py"):
        filename = lower.rsplit("/", 1)[-1]
        if filename.startswith("test_") or filename.endswith("_test.py"):
            return True
        parts = lower.split("/")
        if any(part in {"tests", "test", "__tests__"} for part in parts[:-1]):
            return True
    elif lower.endswith(_JS_TEST_SUFFIXES):
        return True

    for prefix in protected_test_paths or []:
        p = prefix.lstrip("./").replace("\\", "/")
        if norm == p or norm.startswith(p.rstrip("/") + "/"):
            return True
    return False


def evaluate_git_diff_shadow(
    *,
    repo_path: Path,
    base_ref: str,
    state_root: Path | None = None,
    head_ref: str = "HEAD",
    high_risk_paths: list[str] | None = None,
    protected_test_paths: list[str] | None = None,
    expected_paths: list[str] | None = None,
    initial_track: str = "standard",
    ci_exit_code: int | None = None,
    ci_log_text: str = "",
) -> dict[str, Any]:
    """Evaluate a git diff in strict read-only shadow mode (never mutates repo, never blocks)."""
    repo_path = Path(repo_path)
    from gateforge.routing.config import default_state_root
    from gateforge.routing.quota import check_unscoped_preview
    state = state_root or default_state_root()

    def git(args, **options):
        check_unscoped_preview(state)
        return _run_git(repo_path, args, **options)

    base_sha = git(["rev-parse", "--verify", "--end-of-options", base_ref+"^{commit}"]).stdout.decode("utf-8").strip()
    head_sha = git(["rev-parse", "--verify", "--end-of-options", head_ref+"^{commit}"]).stdout.decode("utf-8").strip()

    diff_range = f"{base_sha}..{head_sha}"
    names_out = git(["diff", "--no-ext-diff", "--no-textconv", "--name-only", diff_range]).stdout.decode("utf-8", errors="replace")
    changed_files = [line.strip() for line in names_out.splitlines() if line.strip()]

    diff_bytes = git(["diff", "--no-ext-diff", "--no-textconv", diff_range]).stdout
    diff_text = diff_bytes.decode("utf-8", errors="replace")
    canonical_diff_sha256 = _canonical_diff_sha256(diff_text)

    # 1. High-risk path hits and advisory track upgrade.
    high_risk_hits = match_high_risk_paths(changed_files, high_risk_paths or [])
    would_upgrade_to_heavy = bool(high_risk_hits) and initial_track != "heavy"

    # 2. Secret scan over added lines only, attributed to the current diff file.
    findings: list[dict[str, str]] = []
    seen_findings: set[tuple[str, str]] = set()
    cur_file: str | None = None
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            cur_file = None
            continue
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target.startswith("b/"):
                cur_file = target[2:]
            elif target == "/dev/null":
                cur_file = None
            else:
                cur_file = target.strip('"')
            continue
        if raw_line.startswith("--- "):
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            added_line = raw_line[1:]
            for finding in scan_secret_findings(added_line, source_path=cur_file):
                key = (finding["path"], finding["rule"])
                if key not in seen_findings:
                    seen_findings.add(key)
                    findings.append(finding)
    secret_scan_ok = not findings

    # 3. Test-tampering guard over changed test source at base vs head.
    base_test_ids: list[str] = []
    head_test_ids: list[str] = []
    for path in changed_files:
        if not _is_test_source(path, protected_test_paths):
            continue
        base_source = _git_show_text(git, base_sha, path)
        head_source = _git_show_text(git, head_sha, path)
        base_test_ids.extend(extract_test_ids_from_source(path, base_source))
        head_test_ids.extend(extract_test_ids_from_source(path, head_source))

    tamper_warnings = detect_test_tampering(
        base_test_ids=base_test_ids,
        head_test_ids=head_test_ids,
        changed_files=changed_files,
        protected_test_paths=protected_test_paths,
    )

    # 4. Optional CI failure triage.
    ci_triage: dict[str, Any] | None = None
    if ci_exit_code is not None:
        decision = classify_ci_failure(exit_code=ci_exit_code, log_text=ci_log_text)
        ci_triage = {
            **decision.to_contract_dict(),
            "rerun_allowed": decision.rerun_allowed,
            "reason": decision.reason,
        }

    report: dict[str, Any] = {
        "schema_version": "shadow_eval.v1",
        "mode": "shadow_read_only",
        "repo_path": str(repo_path),
        "base_ref": base_ref,
        "head_ref": head_ref,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "canonical_diff_sha256": canonical_diff_sha256,
        "changed_files": changed_files,
        "expected_paths": list(expected_paths or []),
        "initial_track": initial_track,
        "high_risk_hits": high_risk_hits,
        "would_upgrade_to_heavy": would_upgrade_to_heavy,
        "secret_scan_ok": secret_scan_ok,
        "secret_findings": findings,
        "tamper_warnings": tamper_warnings,
        "ci_triage": ci_triage,
    }
    return redact_obj(report)


def write_shadow_report(report: dict[str, Any], state_root: Path) -> Path:
    """Persist a redacted shadow report under ``<state_root>/shadow_reports``."""
    Path(state_root).mkdir(mode=0o700, parents=True, exist_ok=True)
    reports_dir = Path(state_root) / "shadow_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    head_sha = str(report.get("head_sha") or "unknown")
    out_path = reports_dir / f"shadow_{head_sha[:12]}.json"
    out_path.write_text(json.dumps(redact_obj(report), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out_path
