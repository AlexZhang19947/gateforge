"""Hermetic offline unit & M2 end-to-end tests for scripts/crossproof_bridge.py."""
from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gateforge.cli import main as gateforge_main
from gateforge.contracts.local import digest as gf_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_PATH = REPO_ROOT / "scripts" / "crossproof_bridge.py"


def _load_bridge():
    spec = importlib.util.spec_from_file_location("crossproof_bridge", BRIDGE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bridge = _load_bridge()


def _cp_sha(payload) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _build_trace_dir(
    root: Path,
    run_id: str,
    *,
    kind: str,
    events: list[tuple[str, str, dict]],
    manifest_extra: dict,
    cas_blobs: dict[str, bytes] | None = None,
    artifacts: dict[str, bytes] | None = None,
) -> Path:
    tdir = root / run_id
    tdir.mkdir(parents=True, exist_ok=True)
    if cas_blobs:
        for digest_hex, raw in cas_blobs.items():
            blob = tdir / "cas" / digest_hex[:2] / digest_hex
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(raw)
    if artifacts:
        for rel, raw in artifacts.items():
            apath = tdir / "artifacts" / rel
            apath.parent.mkdir(parents=True, exist_ok=True)
            apath.write_bytes(raw)

    rows = []
    prev = ""
    for idx, (ev_kind, actor, payload) in enumerate(events, 1):
        body = {
            "schema": "crossproof.trace.event.v1",
            "run_id": run_id,
            "event_id": f"ev-{idx}",
            "seq": idx,
            "ts": f"2026-01-01T00:00:0{idx}.000000Z",
            "kind": ev_kind,
            "actor": actor,
            "payload": payload,
            "prev_sha256": prev,
        }
        body["entry_sha256"] = _cp_sha(body)
        prev = body["entry_sha256"]
        rows.append(body)

    events_bytes = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows).encode("utf-8")
    (tdir / "events.jsonl").write_bytes(events_bytes)

    manifest = {
        "schema": "crossproof.trace.manifest.v1",
        "run_id": run_id,
        "kind": kind,
        "last_seq": len(rows),
        "log_sha256": _cp_sha([r["entry_sha256"] for r in rows]),
        **manifest_extra,
    }
    (tdir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return tdir


class TestBridgeStaticHygiene(unittest.TestCase):
    def test_bridge_is_stdlib_only_and_zero_core_imports(self) -> None:
        tree = ast.parse(BRIDGE_PATH.read_text(encoding="utf-8"))
        stdlib = sys.stdlib_module_names
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("gateforge", imported)
        self.assertNotIn("crossproof", imported)
        self.assertTrue(imported <= stdlib, f"Non-stdlib imports: {imported - stdlib}")


class TestBridgeUnit(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.trace_root = self.dir / ".trace"
        self.trace_root.mkdir()
        self.contract = hashlib.sha256(b"contract-v1").hexdigest()
        self.candidate = hashlib.sha256(b"candidate-v1").hexdigest()
        self.material = hashlib.sha256(b"material-v1").hexdigest()

    def _make_challenge_trace(
        self,
        run_id: str = "chal-1",
        *,
        status: str = "UPHELD",
        decision: str = "upheld",
        ok: bool = True,
        completed: bool = True,
        votes: list[dict] | None = None,
        target_files: list[str] | None = None,
        surface_tests_failed: bool = False,
        extra_events: list[tuple[str, str, dict]] | None = None,
    ) -> Path:
        if votes is None:
            votes = [
                {
                    "challenger_id": "chal-alpha",
                    "verdict": "upheld" if decision == "upheld" else "refute",
                    "objection": "" if decision == "upheld" else "Edge case bypass on empty header",
                    "actual_model": "model-alpha-1",
                    "actual_family": "family-a",
                    "reason_code": "TRIBUNAL_UPHELD" if decision == "upheld" else "REFUTED_BY_COUNTEREXAMPLE",
                }
            ]
        tfiles = ["src/a.py"] if target_files is None else target_files
        summary = {
            "ok": ok,
            "decision": decision,
            "reason_code": "TRIBUNAL_UPHELD" if decision == "upheld" else "REFUTED_BY_COUNTEREXAMPLE",
            "audit_mode": "code",
            "diversity_tier": "cross_family",
            "surface_tests_failed": surface_tests_failed,
            "target_files": tfiles,
            "tribunal": {"decision": decision, "votes": votes},
        }
        events = list(extra_events or [])
        events.append(("challenge_summary", "tribunal", summary))
        return _build_trace_dir(
            self.trace_root,
            run_id,
            kind="challenge",
            events=events,
            manifest_extra={**summary, "status": status, "completed": completed},
        )

    def test_xray_supported_and_non_supported_fail_closed(self) -> None:
        tdir = _build_trace_dir(
            self.trace_root,
            "xray-ok",
            kind="xray",
            events=[
                (
                    "xray_summary",
                    "xray",
                    {
                        "status": "SUPPORTED",
                        "discriminator": {"coverage": "complete", "content": "supported"},
                        "tables": [{"path": "rows.csv", "rows": 10}],
                        "invariants": [{"expr": "x1>x0", "passed": True}],
                        "chart_checks": [],
                    },
                )
            ],
            manifest_extra={"status": "SUPPORTED"},
        )
        out = bridge.bridge_crossproof_to_gateforge(
            trace_path=tdir / "manifest.json",  # also verifies auto-discovery of sibling events.jsonl
            contract=self.contract,
            actor="verifier",
            candidate=self.candidate,
            criterion="C_XRAY",
            base="none",
            head=self.material,
            out_envelope=self.dir / "xray_env.json",
            out_proof=self.dir / "xray_proof.json",
        )
        self.assertTrue(out["trace_verified"])
        self.assertEqual(out["envelope_type"], "check")
        self.assertEqual(out["envelope"]["result"], "pass")
        self.assertEqual(out["fail_closed_reasons"], [])
        self.assertEqual(
            hashlib.sha256((self.dir / "xray_proof.json").read_bytes()).hexdigest(),
            out["envelope"]["proof"],
        )

        # MEASURED (zero invariants), REFUTED, UNCOVERED must all fail closed to "fail".
        for bad_status, content in (("MEASURED", "none"), ("REFUTED", "refuted"), ("UNCOVERED", "none")):
            bad_dir = _build_trace_dir(
                self.trace_root,
                f"xray-{bad_status.lower()}",
                kind="xray",
                events=[
                    (
                        "xray_summary",
                        "xray",
                        {
                            "status": bad_status,
                            "discriminator": {"coverage": "complete", "content": content},
                            "tables": [],
                            "invariants": [],
                            "chart_checks": [],
                        },
                    )
                ],
                manifest_extra={"status": bad_status},
            )
            res = bridge.bridge_crossproof_to_gateforge(
                trace_path=bad_dir,
                contract=self.contract,
                actor="verifier",
                candidate=self.candidate,
                criterion="C_XRAY",
                base="none",
                head=self.material,
            )
            self.assertEqual(res["envelope"]["result"], "fail", f"{bad_status} must fail closed")

    def test_gate_gate_loop_guard_decide_check_mappings(self) -> None:
        gate_ok = _build_trace_dir(
            self.trace_root,
            "gate-ok",
            kind="gate",
            events=[("gate_verified", "gate", {"node_id": "V_1", "outs_sha256": {"out.csv": self.material}})],
            manifest_extra={"status": "VERIFIED", "node_id": "V_1"},
        )
        res = bridge.bridge_crossproof_to_gateforge(
            trace_path=gate_ok,
            contract=self.contract,
            actor="ci",
            candidate=self.candidate,
            criterion="C_GATE",
            base="none",
            head=self.material,
        )
        self.assertEqual(res["envelope"]["result"], "pass")
        self.assertEqual(res["envelope"]["check_id"], "crossproof-gate-V_1")

        for bad_status in ("QUARANTINED", "FALSIFIED", "BLOCKED"):
            gate_bad = _build_trace_dir(
                self.trace_root,
                f"gate-{bad_status.lower()}",
                kind="gate",
                events=[("gate_quarantined", "gate", {"node_id": "V_1", "status": bad_status})],
                manifest_extra={"status": bad_status, "node_id": "V_1"},
            )
            bad_res = bridge.bridge_crossproof_to_gateforge(
                trace_path=gate_bad,
                contract=self.contract,
                actor="ci",
                candidate=self.candidate,
                criterion="C_GATE",
                base="none",
                head=self.material,
            )
            self.assertEqual(bad_res["envelope"]["result"], "fail")

        loop_ok = _build_trace_dir(
            self.trace_root,
            "loop-ok",
            kind="gate_loop",
            events=[("gate_loop_summary", "gate-loop", {"ok": True, "status": "VERIFIED", "active_v_node": "V_1"})],
            manifest_extra={"status": "VERIFIED", "node_id": "V_1", "completed": True},
        )
        self.assertEqual(
            bridge.bridge_crossproof_to_gateforge(
                trace_path=loop_ok,
                contract=self.contract,
                actor="ci",
                candidate=self.candidate,
                criterion="C_LOOP",
                base="none",
                head=self.material,
            )["envelope"]["result"],
            "pass",
        )

        guard_clean = _build_trace_dir(
            self.trace_root,
            "guard-clean",
            kind="guard",
            events=[("guard_summary", "guard-check", {"ok": True, "status": "CLEAN", "failed_regressions": []})],
            manifest_extra={"status": "CLEAN"},
        )
        self.assertEqual(
            bridge.bridge_crossproof_to_gateforge(
                trace_path=guard_clean,
                contract=self.contract,
                actor="ci",
                candidate=self.candidate,
                criterion="C_GUARD",
                base="none",
                head=self.material,
            )["envelope"]["result"],
            "pass",
        )

        guard_advisory = _build_trace_dir(
            self.trace_root,
            "guard-adv",
            kind="guard",
            events=[("guard_summary", "guard-check", {"ok": True, "status": "ADVISORY_MATCH", "failed_regressions": []})],
            manifest_extra={"status": "ADVISORY_MATCH"},
        )
        self.assertEqual(
            bridge.bridge_crossproof_to_gateforge(
                trace_path=guard_advisory,
                contract=self.contract,
                actor="ci",
                candidate=self.candidate,
                criterion="C_GUARD",
                base="none",
                head=self.material,
            )["envelope"]["result"],
            "fail",
        )

        decide_degraded = _build_trace_dir(
            self.trace_root,
            "dec-deg",
            kind="decide",
            events=[
                (
                    "decide_summary",
                    "pi",
                    {
                        "ok": True,
                        "status": "VERIFIED_DEGRADED",
                        "disposition": "ADOPT",
                        "completed": True,
                        "degraded": True,
                        "winner_cid": "C1",
                    },
                )
            ],
            manifest_extra={"status": "VERIFIED_DEGRADED", "disposition": "ADOPT", "completed": True},
        )
        self.assertEqual(
            bridge.bridge_crossproof_to_gateforge(
                trace_path=decide_degraded,
                contract=self.contract,
                actor="ci",
                envelope_type="check",
                candidate=self.candidate,
                criterion="C_DEC",
                base="none",
                head=self.material,
            )["envelope"]["result"],
            "fail",
        )

    def test_tampered_trace_and_detached_manifest_fail_closed(self) -> None:
        tdir = self._make_challenge_trace("chal-tamper")
        # Tamper manifest log_sha256
        mpath = tdir / "manifest.json"
        doc = json.loads(mpath.read_text(encoding="utf-8"))
        doc["log_sha256"] = "a" * 64
        mpath.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaisesRegex(bridge.BridgeError, "MANIFEST_CHAIN_MISMATCH"):
            bridge.load_crossproof_source(tdir)

        # Tamper event chain line
        tdir2 = self._make_challenge_trace("chal-chain")
        epath = tdir2 / "events.jsonl"
        epath.write_text(epath.read_text(encoding="utf-8").replace("src/a.py", "src/b.py"), encoding="utf-8")
        with self.assertRaisesRegex(bridge.BridgeError, "CORRUPT_EVENT_CHAIN"):
            bridge.load_crossproof_source(tdir2)

        # Missing referenced CAS blob
        missing_cas = hashlib.sha256(b"missing").hexdigest()
        tdir3 = _build_trace_dir(
            self.trace_root,
            "dec-missing-cas",
            kind="decide",
            events=[("decide_summary", "pi", {"status": "VERIFIED", "memo_cas_sha256": missing_cas})],
            manifest_extra={"status": "VERIFIED"},
        )
        with self.assertRaisesRegex(bridge.BridgeError, "MISSING_CAS_BLOB"):
            bridge.load_crossproof_source(tdir3)

        # Detached manifest.json without sibling events.jsonl
        detached = self.dir / "manifest.json"
        detached.write_text(json.dumps({"schema": "crossproof.trace.manifest.v1", "kind": "xray", "run_id": "x"}), encoding="utf-8")
        with self.assertRaisesRegex(bridge.BridgeError, "MISSING_EVENTS_LOG"):
            bridge.load_crossproof_source(detached)

        # Duplicate JSON key rejected
        dup = self.dir / "dup.json"
        dup.write_text('{"kind":"xray","status":"SUPPORTED","status":"REFUTED"}', encoding="utf-8")
        with self.assertRaisesRegex(bridge.BridgeError, "Duplicate JSON key"):
            bridge.load_crossproof_source(dup)

        # Symlink trace rejected
        link = self.dir / "trace-link"
        link.symlink_to(tdir)
        with self.assertRaisesRegex(bridge.BridgeError, "symlink"):
            bridge.load_crossproof_source(link)

    def test_ask_artifact_cas_verification_and_challenge_as_check(self) -> None:
        answer_bytes = b"# Verified Report\n\nAll table totals checked (#L1-L5).\n"
        answer_sha = hashlib.sha256(answer_bytes).hexdigest()
        ask_dir = _build_trace_dir(
            self.trace_root,
            "ask-verified",
            kind="ask",
            events=[
                (
                    "ask_summary",
                    "pi",
                    {
                        "ok": True,
                        "status": "VERIFIED",
                        "degraded": False,
                        "scope_retreated": False,
                        "unaddressed_obligations": [],
                        "final_answer_cas_sha256": answer_sha,
                    },
                )
            ],
            manifest_extra={"status": "VERIFIED", "final_answer_cas_sha256": answer_sha},
            cas_blobs={answer_sha: answer_bytes},
            artifacts={"final_answer.md": answer_bytes},
        )
        ask_out = bridge.bridge_crossproof_to_gateforge(
            trace_path=ask_dir,
            contract=self.contract,
            actor="writer",
        )
        self.assertEqual(ask_out["envelope_type"], "artifact")
        self.assertEqual(Path(ask_out["artifact_path"]), (ask_dir / "artifacts" / "final_answer.md").resolve())

        # Tampering final_answer.md relative to final_answer_cas_sha256 must fail closed
        (ask_dir / "artifacts" / "final_answer.md").write_bytes(b"tampered\n")
        with self.assertRaisesRegex(bridge.BridgeError, "FINAL_ANSWER_CAS_MISMATCH"):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=ask_dir,
                contract=self.contract,
                actor="writer",
            )

        # Challenge bridged as `check`: upheld passes, surface_tests_failed or aborted fails closed
        chal_ok = self._make_challenge_trace("chal-check-ok")
        ok_res = bridge.bridge_crossproof_to_gateforge(
            trace_path=chal_ok,
            contract=self.contract,
            actor="verifier",
            envelope_type="check",
            candidate=self.candidate,
            criterion="C_CHAL",
            base="none",
            head=self.material,
        )
        self.assertEqual(ok_res["envelope"]["result"], "pass")

        chal_surf = self._make_challenge_trace("chal-check-surf", surface_tests_failed=True)
        surf_res = bridge.bridge_crossproof_to_gateforge(
            trace_path=chal_surf,
            contract=self.contract,
            actor="verifier",
            envelope_type="check",
            candidate=self.candidate,
            criterion="C_CHAL",
            base="none",
            head=self.material,
        )
        self.assertEqual(surf_res["envelope"]["result"], "fail")

        chal_aborted = self._make_challenge_trace(
            "chal-check-abort",
            status="ABORTED",
            completed=False,
            extra_events=[("run_aborted", "host", {"kind": "challenge", "error": "timeout"})],
        )
        abort_res = bridge.bridge_crossproof_to_gateforge(
            trace_path=chal_aborted,
            contract=self.contract,
            actor="verifier",
            envelope_type="check",
            candidate=self.candidate,
            criterion="C_CHAL",
            base="none",
            head=self.material,
        )
        self.assertEqual(abort_res["envelope"]["result"], "fail")

    def test_manual_and_waiver_auto_generation_always_refused(self) -> None:
        tdir = self._make_challenge_trace("chal-no-manual")
        for forbidden in ("manual", "waiver"):
            with self.assertRaisesRegex(bridge.BridgeError, "cannot be auto-generated"):
                bridge.bridge_crossproof_to_gateforge(
                    trace_path=tdir,
                    contract=self.contract,
                    actor="owner",
                    envelope_type=forbidden,
                    candidate=self.candidate,
                    criterion="B",
                )

    def test_fail_closed_review_identity_and_model_checks(self) -> None:
        # 1) Default review has null origin + unconfirmed isolation -> unsigned_reference_only=True
        good = self._make_challenge_trace("chal-good")
        out = bridge.bridge_crossproof_to_gateforge(
            trace_path=good,
            contract=self.contract,
            actor="reviewer",
            candidate=self.candidate,
            criterion="C",
            material=self.material,
        )
        env = out["envelope"]
        self.assertTrue(out["unsigned_reference_only"])
        self.assertEqual((env["instance"], env["session"], env["turn"]), (None, None, None))
        self.assertEqual((env["read_only"], env["isolated"]), (False, False))
        self.assertIn("MISSING_NATIVE_REVIEW_IDENTITY", out["fail_closed_reasons"])
        self.assertNotIn("--attest", out["receive_command_hint"])

        # 2) Partial origin is refused (never fabricate missing turn)
        with self.assertRaisesRegex(bridge.BridgeError, "Partial origin identity forbidden"):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=good,
                contract=self.contract,
                actor="reviewer",
                candidate=self.candidate,
                criterion="C",
                material=self.material,
                instance="pc",
                session="rev-1",
                turn=None,
            )

        # 3) Missing / unreported actual_model -> unsigned reference by default, refuses identity binding
        unreported = self._make_challenge_trace(
            "chal-unreported",
            votes=[
                {
                    "challenger_id": "codex-seat",
                    "verdict": "upheld",
                    "actual_model": None,
                    "actual_family": "",
                }
            ],
        )
        ref_out = bridge.bridge_crossproof_to_gateforge(
            trace_path=unreported,
            contract=self.contract,
            actor="reviewer",
            candidate=self.candidate,
            criterion="C",
            material=self.material,
        )
        self.assertTrue(ref_out["unsigned_reference_only"])
        self.assertIn("UNREPORTED_ACTUAL_MODEL:codex-seat", ref_out["fail_closed_reasons"])
        with self.assertRaisesRegex(bridge.BridgeError, "missing verifiable actual_model"):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=unreported,
                contract=self.contract,
                actor="reviewer",
                candidate=self.candidate,
                criterion="C",
                material=self.material,
                instance="pc",
                session="rev-1",
                turn="turn-1",
            )

        # 4) Workspace drift refuses --confirm-read-only
        drifted = self._make_challenge_trace(
            "chal-drift",
            extra_events=[("workspace_drift_observed", "sandbox", {"paths": ["src/a.py"]})],
        )
        with self.assertRaisesRegex(bridge.BridgeError, "workspace_drift_observed"):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=drifted,
                contract=self.contract,
                actor="reviewer",
                candidate=self.candidate,
                criterion="C",
                material=self.material,
                confirm_read_only=True,
            )

        # 5) Empty covered paths fail closed to result="fail" with explicit issue
        empty_cov = self._make_challenge_trace("chal-empty-cov", target_files=[])
        empty_out = bridge.bridge_crossproof_to_gateforge(
            trace_path=empty_cov,
            contract=self.contract,
            actor="reviewer",
            candidate=self.candidate,
            criterion="C",
            material=self.material,
        )
        self.assertEqual(empty_out["envelope"]["result"], "fail")
        self.assertTrue(bool(empty_out["envelope"]["issues"]))

        # 6) Standalone JSON summary refuses review identity binding
        standalone = self.dir / "chal_summary.json"
        standalone.write_text(
            json.dumps(
                {
                    "kind": "challenge",
                    "run_id": "chal-json",
                    "ok": True,
                    "status": "UPHELD",
                    "decision": "upheld",
                    "completed": True,
                    "target_files": ["src/a.py"],
                    "tribunal": {"decision": "upheld", "votes": [{"challenger_id": "s1", "verdict": "upheld", "actual_model": "m1"}]},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(bridge.BridgeError, "unverified standalone summary"):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=standalone,
                contract=self.contract,
                actor="reviewer",
                candidate=self.candidate,
                criterion="C",
                material=self.material,
                instance="pc",
                session="rev-1",
                turn="turn-1",
            )

        # 7) Non-challenge trace cannot produce review envelope
        xray_dir = _build_trace_dir(
            self.trace_root,
            "xray-not-review",
            kind="xray",
            events=[("xray_summary", "xray", {"status": "SUPPORTED"})],
            manifest_extra={"status": "SUPPORTED"},
        )
        with self.assertRaisesRegex(bridge.BridgeError, "Only Crossproof 'challenge'"):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=xray_dir,
                contract=self.contract,
                actor="reviewer",
                envelope_type="review",
                candidate=self.candidate,
                criterion="C",
                material=self.material,
            )

    def test_cli_subprocess_happy_and_error(self) -> None:
        summary = self.dir / "xray_cli.json"
        summary.write_text(
            json.dumps(
                {
                    "kind": "xray",
                    "run_id": "xray-cli-1",
                    "ok": True,
                    "status": "SUPPORTED",
                    "discriminator": {"coverage": "complete", "content": "supported"},
                    "tables": [{"path": "data.csv", "rows": 5}],
                }
            ),
            encoding="utf-8",
        )
        env_out = self.dir / "cli_env.json"
        proof_out = self.dir / "cli_proof.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(BRIDGE_PATH),
                "--trace", str(summary),
                "--contract", self.contract,
                "--actor", "verifier",
                "--candidate", self.candidate,
                "--criterion", "C_XRAY",
                "--base", "none",
                "--head", self.material,
                "--out-envelope", str(env_out),
                "--out-proof", str(proof_out),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["envelope"]["result"], "pass")
        self.assertIn("UNVERIFIED_STANDALONE_SUMMARY", payload["fail_closed_reasons"])
        self.assertTrue(env_out.is_file() and proof_out.is_file())

        bad = subprocess.run(
            [
                sys.executable,
                str(BRIDGE_PATH),
                "--trace", str(summary),
                "--contract", self.contract,
                "--actor", "owner",
                "--type", "manual",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertFalse(json.loads(bad.stderr)["ok"])


class TestBridgeEndToEndGateForgeM2(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.state = self.dir / "private-state"
        self.trace_root = self.dir / ".trace"
        self.trace_root.mkdir()
        self.out_dir = self.dir / "bridged"
        self.out_dir.mkdir()

    def _gf(self, *args, bad: bool = False) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = gateforge_main(["--state-root", str(self.state), *map(str, args)])
        self.assertEqual(code, 1 if bad else 0, buf.getvalue())
        return json.loads(buf.getvalue())

    def test_e2e_report_decide_artifact_plus_xray_check_preserves_human_gate(self) -> None:
        task = {
            "task": "study",
            "revision": 1,
            "project": "demo",
            "goal": "Deliver decision memo verified by Crossproof xray with human sign-off",
            "kind": "report",
            "endpoint": "report",
            "author": "writer",
            "criteria": [
                {"id": "A", "standard": "Decision memo artifact delivered", "source": "artifact"},
                {"id": "B", "standard": "Crossproof xray invariants supported", "source": "check", "by": "verifier"},
                {"id": "C", "standard": "Human owner sign-off", "source": "manual", "by": "owner"},
            ],
        }
        task_path = self.dir / "task.json"
        task_path.write_text(json.dumps(task), encoding="utf-8")

        planned = self._gf("plan", "--contract", task_path)
        contract = planned["contract"]
        self._gf("register", "--contract", task_path, "--approve", contract)

        # 1) Pre-dev/report artifact from Crossproof decide trace with CAS memo
        memo_bytes = b"# Decision Memo\n\nWinner: C1 (verified baseline delta > 0).\n"
        memo_sha = hashlib.sha256(memo_bytes).hexdigest()
        decide_trace = _build_trace_dir(
            self.trace_root,
            "decide-20260101",
            kind="decide",
            events=[
                (
                    "decide_summary",
                    "pi",
                    {
                        "ok": True,
                        "status": "VERIFIED",
                        "disposition": "ADOPT",
                        "completed": True,
                        "winner_cid": "C1",
                        "memo_cas_sha256": memo_sha,
                    },
                )
            ],
            manifest_extra={"status": "VERIFIED", "disposition": "ADOPT", "completed": True, "winner_cid": "C1"},
            cas_blobs={memo_sha: memo_bytes},
        )
        art_env = self.out_dir / "delivery.json"
        art_file = self.out_dir / "decision_memo.md"
        bridged_art = bridge.bridge_crossproof_to_gateforge(
            trace_path=decide_trace,
            contract=contract,
            actor="writer",
            out_envelope=art_env,
            out_artifact=art_file,
        )
        self.assertEqual(bridged_art["envelope_type"], "artifact")
        self.assertEqual(Path(bridged_art["artifact_path"]).read_bytes(), memo_bytes)

        ref_art = self._gf("receive", "study", "--input", art_env, "--artifact", art_file)
        self.assertEqual(ref_art["passed"], 0)
        attested_art = self._gf("receive", "study", "--input", art_env, "--artifact", art_file, "--attest", ref_art["reference"])
        self.assertEqual((attested_art["passed"], attested_art["state"]), (1, "awaiting_evidence"))

        # 2) Post-dev Crossproof xray trace bridged into M2 check envelope + proof
        xray_trace = _build_trace_dir(
            self.trace_root,
            "xray-20260101",
            kind="xray",
            events=[
                (
                    "xray_summary",
                    "xray",
                    {
                        "status": "SUPPORTED",
                        "discriminator": {"coverage": "complete", "content": "supported"},
                        "tables": [{"path": "rows.csv", "rows": 12}],
                        "invariants": [{"expr": "paired_dominates(x1, x0)", "passed": True}],
                        "chart_checks": [],
                    },
                )
            ],
            manifest_extra={"status": "SUPPORTED"},
        )
        chk_env = self.out_dir / "xray_env.json"
        chk_proof = self.out_dir / "xray_proof.json"
        bridge.bridge_crossproof_to_gateforge(
            trace_path=xray_trace,
            contract=contract,
            actor="verifier",
            candidate=attested_art["candidate"],
            criterion="B",
            base="none",
            head=attested_art["facts"]["material"],
            out_envelope=chk_env,
            out_proof=chk_proof,
        )
        ref_chk = self._gf("receive", "study", "--input", chk_env, "--artifact", chk_proof)
        self.assertEqual(ref_chk["passed"], 1)
        attested_chk = self._gf("receive", "study", "--input", chk_env, "--artifact", chk_proof, "--attest", ref_chk["reference"])
        self.assertEqual((attested_chk["passed"], attested_chk["missing"], attested_chk["actor"]), (2, ["C"], "owner"))
        self.assertEqual(attested_chk["state"], "awaiting_evidence")

        # 3) Human manual gate remains required and cannot be auto-generated by bridge
        with self.assertRaises(bridge.BridgeError):
            bridge.bridge_crossproof_to_gateforge(
                trace_path=xray_trace,
                contract=contract,
                actor="owner",
                envelope_type="manual",
                candidate=attested_art["candidate"],
                criterion="C",
            )
        assessed = self._gf("assess", "study")
        self.assertEqual((assessed["state"], assessed["passed"], assessed["missing"]), ("awaiting_evidence", 2, ["C"]))

    def test_e2e_git_commit_review_unsigned_ref_blocked_and_rework_cycle(self) -> None:
        clean = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
        clean.update(HOME=str(self.dir), XDG_CONFIG_HOME=str(self.dir))
        with patch.dict(os.environ, clean, clear=True):
            repo = self.dir / "repo"
            repo.mkdir()

            def git(*args: str) -> str:
                return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()

            git("init", "--template=", "-q", "-b", "work")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Tester")
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("x = 1\n", encoding="utf-8")
            git("add", "--all")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")

            task = {
                "task": "patchfix",
                "revision": 1,
                "project": "demo",
                "goal": "Fix parser and pass Crossproof gate + independent review",
                "kind": "commit",
                "endpoint": "review",
                "author": "coder",
                "scope": {
                    "repo": "local",
                    "branch": "work",
                    "base": base,
                    "allow": ["src/"],
                    "deny": ["src/private/"],
                    "required": ["src/a.py"],
                    "expected": ["src/a.py"],
                },
                "criteria": [
                    {"id": "A", "standard": "Approved scope", "source": "scope"},
                    {"id": "B", "standard": "Crossproof gate verified", "source": "check", "by": "gatebot"},
                    {"id": "C", "standard": "Independent review", "source": "review", "by": "reviewer"},
                ],
            }
            task_path = self.dir / "code_task.json"
            task_path.write_text(json.dumps(task), encoding="utf-8")
            contract = self._gf("plan", "--contract", task_path, "--workspace", repo)["contract"]
            self._gf("register", "--contract", task_path, "--workspace", repo, "--approve", contract)

            # Round 1 commit delivery
            (repo / "src/a.py").write_text("x = 2\n", encoding="utf-8")
            git("add", "--all")
            git("commit", "-qm", "round1")
            head1 = git("rev-parse", "HEAD")

            d1_path = self.out_dir / "d1.json"
            d1_path.write_text(
                json.dumps(
                    {
                        "id": "delivery-1",
                        "contract": contract,
                        "round": 1,
                        "actor": "coder",
                        "instance": "pc",
                        "session": "impl-sess",
                        "turn": "t1",
                        "type": "artifact",
                    }
                ),
                encoding="utf-8",
            )
            r1_ref = self._gf("receive", "patchfix", "--input", d1_path, "--workspace", repo)
            r1 = self._gf("receive", "patchfix", "--input", d1_path, "--workspace", repo, "--attest", r1_ref["reference"])
            self.assertEqual((r1["state"], r1["passed"]), ("awaiting_evidence", 1))

            # 1) Unsigned Crossproof challenge (no identity/isolation) -> recorded as reference ONLY, --attest fails!
            chal_unattested = _build_trace_dir(
                self.trace_root,
                "chal-unsigned",
                kind="challenge",
                events=[
                    (
                        "challenge_summary",
                        "tribunal",
                        {
                            "ok": True,
                            "decision": "upheld",
                            "reason_code": "TRIBUNAL_UPHELD",
                            "target_files": ["src/a.py"],
                            "surface_tests_failed": False,
                            "tribunal": {
                                "decision": "upheld",
                                "votes": [{"challenger_id": "c1", "verdict": "upheld", "actual_model": None}],
                            },
                        },
                    )
                ],
                manifest_extra={"status": "UPHELD", "decision": "upheld", "completed": True},
            )
            u_env = self.out_dir / "u_rev.json"
            u_proof = self.out_dir / "u_proof.json"
            u_res = bridge.bridge_crossproof_to_gateforge(
                trace_path=chal_unattested,
                contract=contract,
                actor="reviewer",
                candidate=r1["candidate"],
                criterion="C",
                material=r1["facts"]["material"],
                out_envelope=u_env,
                out_proof=u_proof,
            )
            self.assertTrue(u_res["unsigned_reference_only"])
            ref_u = self._gf("receive", "patchfix", "--input", u_env, "--artifact", u_proof, "--workspace", repo)
            self.assertEqual((ref_u["state"], ref_u["passed"], ref_u["missing"]), ("awaiting_evidence", 1, ["B", "C"]))
            # Attempting to attest the unsigned reference MUST fail closed in GateForge M2!
            self._gf(
                "receive", "patchfix", "--input", u_env, "--artifact", u_proof,
                "--workspace", repo, "--attest", ref_u["reference"], bad=True,
            )

            # 2) Verified REFUTED Crossproof challenge -> blocking review -> rework -> round 2 pass
            chal_refute = _build_trace_dir(
                self.trace_root,
                "chal-refute",
                kind="challenge",
                events=[
                    (
                        "challenge_summary",
                        "tribunal",
                        {
                            "ok": False,
                            "decision": "refuted",
                            "reason_code": "REFUTED_BY_COUNTEREXAMPLE",
                            "target_files": ["src/a.py"],
                            "surface_tests_failed": False,
                            "tribunal": {
                                "decision": "refuted",
                                "votes": [
                                    {
                                        "challenger_id": "chal-beta",
                                        "verdict": "refute",
                                        "objection": "Zero-length input triggers division by zero",
                                        "actual_model": "verified-model-b",
                                        "actual_family": "family-b",
                                        "reason_code": "REFUTED_BY_COUNTEREXAMPLE",
                                    }
                                ],
                            },
                        },
                    )
                ],
                manifest_extra={"status": "REFUTED", "decision": "refuted", "completed": True},
            )
            b_env = self.out_dir / "block_rev.json"
            b_proof = self.out_dir / "block_proof.json"
            b_res = bridge.bridge_crossproof_to_gateforge(
                trace_path=chal_refute,
                contract=contract,
                actor="reviewer",
                candidate=r1["candidate"],
                criterion="C",
                material=r1["facts"]["material"],
                instance="pc",
                session="rev-sess",
                turn="rev-t1",
                confirm_read_only=True,
                confirm_isolated=True,
                out_envelope=b_env,
                out_proof=b_proof,
            )
            self.assertFalse(b_res["unsigned_reference_only"])
            self.assertEqual(b_res["envelope"]["result"], "fail")
            self.assertIn("CP_REFUTE_1", b_res["envelope"]["issues"])

            b_ref = self._gf("receive", "patchfix", "--input", b_env, "--artifact", b_proof, "--workspace", repo)
            blocked = self._gf(
                "receive", "patchfix", "--input", b_env, "--artifact", b_proof,
                "--workspace", repo, "--attest", b_ref["reference"],
            )
            self.assertEqual(blocked["state"], "changes_requested")
            rework_out = self._gf("rework", "patchfix", "--approve", blocked["review"])
            self.assertEqual(rework_out["issues"], b_res["envelope"]["issues"])

            # Round 2 fix commit
            (repo / "src/a.py").write_text("x = 3\n", encoding="utf-8")
            git("add", "--all")
            git("commit", "-qm", "round2")
            head2 = git("rev-parse", "HEAD")

            d2_path = self.out_dir / "d2.json"
            d2_path.write_text(
                json.dumps(
                    {
                        "id": "delivery-2",
                        "contract": contract,
                        "round": 2,
                        "actor": "coder",
                        "instance": "pc",
                        "session": "impl-sess",
                        "turn": "t2",
                        "type": "artifact",
                    }
                ),
                encoding="utf-8",
            )
            r2_ref = self._gf("receive", "patchfix", "--input", d2_path, "--workspace", repo)
            r2 = self._gf("receive", "patchfix", "--input", d2_path, "--workspace", repo, "--attest", r2_ref["reference"])
            self.assertEqual(r2["round"], 2)

            # Gate check pass on round 2
            gate_v2 = _build_trace_dir(
                self.trace_root,
                "gate-v2",
                kind="gate",
                events=[("gate_verified", "gate", {"node_id": "V_1", "outs_sha256": {"src/a.py": r2["facts"]["material"]}})],
                manifest_extra={"status": "VERIFIED", "node_id": "V_1"},
            )
            g_env = self.out_dir / "gate_r2.json"
            g_proof = self.out_dir / "gate_r2_proof.json"
            bridge.bridge_crossproof_to_gateforge(
                trace_path=gate_v2,
                contract=contract,
                actor="gatebot",
                round_num=2,
                candidate=r2["candidate"],
                criterion="B",
                base=base,
                head=head2,
                out_envelope=g_env,
                out_proof=g_proof,
            )
            g_ref = self._gf("receive", "patchfix", "--input", g_env, "--artifact", g_proof, "--workspace", repo)
            self._gf("receive", "patchfix", "--input", g_env, "--artifact", g_proof, "--workspace", repo, "--attest", g_ref["reference"])

            # Round 2 verified UPHELD challenge + resolution proof
            resolutions_path = self.out_dir / "resolutions.json"
            resolutions_path.write_text(
                json.dumps(
                    {
                        "CP_REFUTE_1": {
                            "review": gf_digest(b_res["envelope"]),
                            "candidate": r2["candidate"],
                            "observation": "Verified zero-length guard added and re-checked",
                        }
                    }
                ),
                encoding="utf-8",
            )
            chal_pass = _build_trace_dir(
                self.trace_root,
                "chal-r2-pass",
                kind="challenge",
                events=[
                    (
                        "challenge_summary",
                        "tribunal",
                        {
                            "ok": True,
                            "decision": "upheld",
                            "reason_code": "TRIBUNAL_UPHELD",
                            "target_files": ["src/a.py"],
                            "surface_tests_failed": False,
                            "tribunal": {
                                "decision": "upheld",
                                "votes": [
                                    {
                                        "challenger_id": "chal-beta",
                                        "verdict": "upheld",
                                        "actual_model": "verified-model-b",
                                        "actual_family": "family-b",
                                    }
                                ],
                            },
                        },
                    )
                ],
                manifest_extra={"status": "UPHELD", "decision": "upheld", "completed": True},
            )
            p_env = self.out_dir / "pass_rev.json"
            p_proof = self.out_dir / "pass_proof.json"
            bridge.bridge_crossproof_to_gateforge(
                trace_path=chal_pass,
                contract=contract,
                actor="reviewer",
                round_num=2,
                candidate=r2["candidate"],
                criterion="C",
                material=r2["facts"]["material"],
                resolutions_file=resolutions_path,
                instance="pc",
                session="rev-sess",
                turn="rev-t2",
                confirm_read_only=True,
                confirm_isolated=True,
                out_envelope=p_env,
                out_proof=p_proof,
            )
            p_ref = self._gf("receive", "patchfix", "--input", p_env, "--artifact", p_proof, "--workspace", repo)
            done = self._gf(
                "receive", "patchfix", "--input", p_env, "--artifact", p_proof,
                "--workspace", repo, "--attest", p_ref["reference"],
            )
            self.assertEqual((done["state"], done["passed"], done["total"]), ("complete", 3, 3))
            self.assertEqual(self._gf("assess", "patchfix")["state"], "complete")


if __name__ == "__main__":
    unittest.main()
