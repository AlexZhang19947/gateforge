"""Only disposable stores, synthetic witnesses, recorded process replies and local Git."""
from contextlib import contextmanager
from dataclasses import replace
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from gateforge.adapters.base import EngineInvocationResult
from gateforge.adapters.codex_cli import CodexCliAdapter, codex_preflight
from gateforge.adapters.go_authority import Grant, Observation, OfflineReservations, Scope, offline_store
from gateforge.adapters.go_runtime import require_host_custody
from gateforge.adapters.process_utils import ProcessResult
from gateforge.core.model_invocation import digest, uncertain
from gateforge.core.resolution import Approval, Refused
from gateforge.routing.identity import verify_invocation
from gateforge.routing.policy import RoutingPolicyError
from test_execution_identity import history, replay, check


class RuntimeProof(unittest.TestCase):
    def test_result_requires_parent_and_group(self):
        slot = dict(provider="openai", model="model", effort="high")
        done = {"reaped": True, "process_group_terminated": True}
        result = EngineInvocationResult(0, "ok", "", "model", "model", cleanup_receipt=done,
                                        evidence_source="codex_turn")
        for receipt in (None, {}, {"reaped": True}, dict(done, reaped=False),
                        dict(done, process_group_terminated=False), dict(done, process_group_terminated=1),
                        dict(done, final_returncode=1)):
            pending = replace(result, cleanup_receipt=receipt)
            self.assertTrue(uncertain(pending))
            proof = verify_invocation(slot, pending, role="slot:coder", track="standard")
            self.assertFalse(proof["verified"] or proof["completed"])
        self.assertTrue(uncertain(replace(result, timed_out=True)))
        self.assertFalse(uncertain(result))
        self.assertTrue(verify_invocation(slot, result, role="slot:coder", track="standard")["verified"])

    def test_unknown_never_replayed_or_applied(self):
        from test_batch3_drive_and_crossproof import _setup_workspace, _StubCoderAdapter, _seed_scout_run
        from gateforge.core.store import ControlPlaneStore
        from gateforge.ops.drive import drive_run_pipeline
        class Unfinished(_StubCoderAdapter):
            def invoke(self, **kwargs):
                return replace(super().invoke(**kwargs), evidence_source="codex_turn",
                               cleanup_receipt={"reaped": True, "process_group_terminated": False})
        with tempfile.TemporaryDirectory() as root:
            _, cfg, state, models, profile = _setup_workspace(Path(root))
            _seed_scout_run(state_root=state, models_cfg=models, profile=profile, run_id="incomplete")
            coder = Unfinished()
            for _ in range(2):
                drive_run_pipeline(run_id="incomplete", state_root=state, config_root=cfg, until="implement",
                                   coder_adapter_override=coder)
            self.assertEqual(coder.calls, 1)
            store = ControlPlaneStore(state / "state.db")
            self.assertIsNone(store.get_run("incomplete")["active_candidate_id"])
            with sqlite3.connect(state / "state.db") as db:
                self.assertEqual(db.execute("SELECT state FROM model_invocations").fetchall(), [("UNKNOWN",)])

    def test_codex_has_isolated_home_and_no_inherited_markers(self):
        runner = Mock(return_value=ProcessResult(1, "", ""))
        with patch.dict(os.environ, {"GF_PRIVATE_MARKER": "private", "OPENAI_API_KEY": "synthetic",
                                     "CODEX_HOME": "/private-marker", "GIT_CONFIG_COUNT": "1"}):
            CodexCliAdapter(runner=runner).invoke(prompt="--help", cwd=".", model="model", effort="high")
        env = runner.call_args.kwargs["env"]
        self.assertFalse(set(env) & {"GF_PRIVATE_MARKER", "OPENAI_API_KEY", "GIT_CONFIG_COUNT"})
        self.assertEqual(env["CODEX_HOME"], env["HOME"])
        self.assertNotEqual(env["HOME"], "/private-marker")
        self.assertEqual(runner.call_args.args[0][-2:], ["--", "--help"])

    def test_preflight_is_static_and_only_stats_dedicated_login(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            login = root / "codex" / "auth.json"
            login.parent.mkdir(mode=0o700)
            binary = root / "binary"
            binary.write_bytes(b"#!/usr/bin/env node")
            binary.chmod(0o700)
            with patch("gateforge.adapters.codex_cli._dedicated_login", return_value=login), \
                 patch("gateforge.adapters.codex_cli.shutil.which", return_value=str(binary)), \
                 patch("gateforge.adapters.codex_cli.os.access", return_value=True), \
                 patch("sys.platform", "darwin"), patch("subprocess.Popen") as launch:
                self.assertEqual(codex_preflight(), "CODEX_NATIVE_BINARY_REQUIRED")
                binary.write_bytes(b"\xcf\xfa\xed\xfe" + b"synthetic")
                self.assertEqual(codex_preflight(), "CODEX_DEDICATED_LOGIN_REQUIRED")
                login.touch(mode=0o600)
                login.write_text("synthetic")
                self.assertEqual(codex_preflight(), "CODEX_BINARY_NOT_APPROVED")
                pin = login.parent / "codex.sha256"
                pin.touch(mode=0o600)
                import hashlib
                pin.write_text(hashlib.sha256(binary.read_bytes()).hexdigest())
                original = Path.open
                def forbid_credentials(path, *args, **kwargs):
                    self.assertIn(path, {binary, pin})
                    return original(path, *args, **kwargs)
                with patch.object(Path, "open", forbid_credentials):
                    self.assertIsNone(codex_preflight())
                binary.write_bytes(binary.read_bytes()+b"replaced")
                self.assertEqual(codex_preflight(), "CODEX_BINARY_NOT_APPROVED")
                (login.parent / "config.toml").touch()
                self.assertEqual(codex_preflight(), "CODEX_DEDICATED_LOGIN_REQUIRED")
                with patch("sys.platform", "other"):
                    self.assertEqual(codex_preflight(), "CODEX_SANDBOX_UNAVAILABLE")
                launch.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "macOS outer sandbox")
    def test_local_inert_cli_cannot_read_or_write_outside_or_start_helper(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            work = root / "work"
            work.mkdir()
            (root / "marker").write_text("fixture\n")
            # /bin/bash treats the adapter's fixed first argument as a script.
            # Never resolve or launch a real model client.
            (work / "exec").write_text("""
if read marker < ../marker; then exit 91; fi
if echo marker > ../written; then exit 92; fi
if echo altered > "$CODEX_HOME/auth.json"; then exit 93; fi
if ! read marker < "$CODEX_HOME/auth.json"; then exit 94; fi
echo visible > local
exec /usr/bin/touch helper
""")
            login = root / "codex" / "auth.json"
            login.parent.mkdir(mode=0o700)
            login.touch(mode=0o600)
            login.write_text("fixture\n")
            with patch("gateforge.adapters.codex_cli._dedicated_login", return_value=login):
                self.assertEqual(codex_preflight("/bin/bash"), "CODEX_BINARY_NOT_APPROVED")
                import hashlib
                pin = login.parent / "codex.sha256"
                pin.touch(mode=0o600)
                pin.write_text(hashlib.sha256(Path("/bin/bash").read_bytes()).hexdigest())
                result = CodexCliAdapter(binary="/bin/bash").invoke(
                    prompt="synthetic", cwd=str(work), model="offline", effort="high", timeout_seconds=5)
            self.assertNotEqual(result.exit_code, 0)
            self.assertFalse((root / "written").exists() or (work / "helper").exists())
            self.assertTrue((work / "local").exists(), result.stderr[:250])
            self.assertEqual((work / "local").read_text(), "visible\n")
            self.assertEqual(login.read_text(), "fixture\n")

    def test_each_tool_input_output_and_history_must_match(self):
        good, _ = replay(*history())
        self.assertTrue(check(good)["verified"])
        self.assertEqual(len(good.native_steps[0].pop("tools_digest")), 64)
        self.assertFalse(check(good)["verified"])
        for mutation in ("sessionID", "part", "input", "output", "missing", "cursor", "extra", "wrong_step"):
            with self.subTest(mutation=mutation):
                stream, page = history()
                row = page["data"][0]
                part = row["content"][0]
                if mutation == "sessionID":
                    del row["sessionID"]
                elif mutation == "part":
                    del stream[1]["part"]["sessionID"]
                elif mutation == "missing":
                    del part["state"]["output"]
                    del stream[1]["part"]["state"]["output"]
                elif mutation in ("input", "output"):
                    part["state"][mutation] = {} if mutation == "input" else "different"
                elif mutation == "cursor":
                    page["cursor"]["next"] = False
                elif mutation == "extra":
                    page["hasMore"] = True
                else:
                    part["messageID"] = "msg_1"
                result, _ = replay(stream, page)
                self.assertFalse(check(result)["verified"])
                self.assertFalse(result.stdout)


class SyntheticHost:
    def __init__(self):
        self.now = 20
        self.revoked = False
        self.pending = ()
        self.completed = None
        self.scope = Scope(*(digest(name) for name in ("binding", "workspace", "account", "native",
                                                       "history", "controls")), generation=2, max_requests=2)

    def grant(self, suffix=""):
        def approval(purpose, subject):
            return Approval(purpose, digest(purpose+suffix), subject, digest(purpose), 10, 100, b"fixture")
        limit = approval("LIMIT_PROOF", self.scope.ref)
        return Grant(self.scope, approval("GO_EXECUTE", digest([self.scope.ref, digest(limit.claims())])), limit)

    def verify(self, issuer, purpose, claims_ref, signature):
        return not self.revoked and issuer == digest(purpose) and signature == b"fixture"

    @contextmanager
    def protect(self, scope, owner, action, operation):
        yield Observation(self.scope, self.now, self.pending, self.completed)


def _compete(path, root, start, out):
    host = SyntheticHost()
    service = OfflineReservations(path, host)
    start.wait(10)
    try:
        owner = service.reserve(host.grant(), run=digest(root))
        service.begin(host.grant(), owner, "METADATA")
        out.put(owner)
    except Refused as exc:
        out.put(str(exc))


class HostProtocol(unittest.TestCase):
    def test_two_roots_one_approval_survives_controller_exit(self):
        with offline_store() as path:
            ctx = multiprocessing.get_context("spawn")
            start, out = ctx.Event(), ctx.Queue()
            processes = [ctx.Process(target=_compete, args=(path, root, start, out)) for root in ("root1", "root2")]
            for proc in processes:
                proc.start()
            start.set()
            for proc in processes:
                proc.join(15)
                self.assertEqual(proc.exitcode, 0)
            results = [out.get(timeout=3) for _ in processes]
            self.assertEqual(results.count("SERIAL_USED"), 1)
            owner = next(item for item in results if len(item) == 64)
            host = SyntheticHost()
            restarted = OfflineReservations(path, host)
            with self.assertRaisesRegex(Refused, "ACTION_UNRESOLVED"):
                restarted.begin(host.grant(), owner, "LAUNCH")
            with self.assertRaisesRegex(Refused, "SCOPE_HELD"):
                restarted.reserve(host.grant("fresh"), run=digest("another"))
            with self.assertRaisesRegex(RoutingPolicyError, "GO_HOST_CUSTODY_UNAVAILABLE"):
                require_host_custody()

    def test_each_handoff_checks_scope_order_completion_and_revocation(self):
        with offline_store() as path:
            host = SyntheticHost()
            grant = host.grant()
            service = OfflineReservations(path, host)
            host.pending = ("UNKNOWN",)
            with self.assertRaisesRegex(Refused, "SCOPE_HELD"):
                service.reserve(grant, run=digest("one"))
            host.pending = ()
            owner = service.reserve(grant, run=digest("one"))
            def step(action):
                operation = service.begin(grant, owner, action)
                with self.assertRaises(Refused):
                    service.confirm(grant, owner, operation)
                host.completed = operation
                service.confirm(grant, owner, operation)
                with self.assertRaises(Refused):
                    service.confirm(grant, owner, operation)
                host.completed = None
            for action in ("METADATA", "LAUNCH", "PRIMARY", "HTTP", "PRIMARY"):
                step(action)
            host.revoked = True
            with self.assertRaisesRegex(Refused, "UNTRUSTED_APPROVAL"):
                service.begin(grant, owner, "HTTP")
            host.revoked = False
            for field in (dict(generation=3), dict(controls=digest("changed")), dict(history=digest("stale"))):
                host.scope = replace(grant.scope, **field)
                with self.assertRaisesRegex(Refused, "SCOPE_HELD"):
                    service.begin(grant, owner, "HTTP")
            host.scope = grant.scope
            step("HTTP")
            with self.assertRaisesRegex(Refused, "REQUEST_LIMIT"):
                service.begin(grant, owner, "PRIMARY")
            with self.assertRaisesRegex(Refused, "ACTION_OUT_OF_ORDER"):
                service.begin(grant, owner, "HTTP")
            step("VERIFIED")
            with self.assertRaisesRegex(Refused, "SERIAL_USED"):
                service.reserve(grant, run=digest("two"))
            service.reserve(host.grant("fresh"), run=digest("two"))

    def test_expiry_and_clock_rollback(self):
        with offline_store() as path:
            host = SyntheticHost()
            service = OfflineReservations(path, host)
            grant = host.grant()
            owner = service.reserve(grant, run=digest("one"))
            host.now = 100
            with self.assertRaisesRegex(Refused, "APPROVAL_EXPIRED"):
                service.begin(grant, owner, "METADATA")
            host.now = 21
            with self.assertRaisesRegex(Refused, "CLOCK_ROLLBACK"):
                service.begin(grant, owner, "METADATA")
