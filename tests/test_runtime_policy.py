"""Subscription, permission and shared quota contracts. No live provider calls."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gateforge.ops.orchestrator import run_delivery_pipeline
from gateforge.routing.policy import build_frozen_routing_snapshot, RoutingPolicyError
from test_batch3_drive_and_crossproof import _setup_workspace


_HOOK_SETUP = """
import plugin from './guard/index.js'
import cp from 'node:child_process'
import {syncBuiltinESMExports} from 'node:module'
cp.execFileSync = (bin, args, opts) => {
  if (bin !== process.execPath || args.join(' ') !== 'api experimental.usage.limits --standalone --log-level none'
      || opts.env.GF_CATALOG || opts.env.GF_PRIMARY || opts.env.GF_HTTP || opts.shell || opts.env.OPENCODE_DB !== process.env.OPENCODE_DB) process.exit(77)
  return process.env.USAGE_FIXTURE
}
syncBuiltinESMExports()
const hooks = {}
const ctx = {
  session:{hook:(k,fn)=>{hooks[k]=fn}},
  integration:{list:()=>({data:JSON.parse(process.env.AUTH_FIXTURE)})},
  model:{list:()=>JSON.parse(process.env.MODEL_FIXTURE)}
}
await plugin.setup(ctx)
const e = {sessionID:'ses_original',messageID:'msg_1',kind:'primary',model:{id:process.env.GF_MODEL,providerID:'opencode-go',variant:'high'}}
"""


def _finished(*args):
    from gateforge.adapters.process_utils import ProcessResult
    return ProcessResult(*args, cleanup_receipt={"reaped": True, "process_group_terminated": True})


def _record_native(env, session, steps):
    from contextlib import closing
    import sqlite3
    with closing(sqlite3.connect(env["OPENCODE_DB"])) as db, db:
        db.execute("INSERT INTO session_v2 VALUES (?, '2.6.7', NULL, NULL, 0, 2, 1, 0, NULL)", (session,))
        db.executemany("INSERT INTO session_message VALUES (?, ?, NULL)",
                       [(session, kind) for kind in ["user"] + ["assistant"] * steps])


def _mark_request(env, session="ses_original"):
    Path(env["GF_PRIMARY"]).with_suffix(".context").touch(mode=0o600, exist_ok=False)
    for key in ("GF_PRIMARY", "GF_HTTP"):
        Path(env[key]).touch(mode=0o600, exist_ok=False)
        Path(env[key]).write_text(json.dumps([env["GF_OPERATION"], session, 1, "msg_1", key[3:].lower()],
                                             separators=(",", ":")))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.repo, self.cfg, self.state, self.models, self.profile = _setup_workspace(self.root)
        self.profile["allowed_providers"].append("opencode")
        self.models["pools"]["go"] = dict(provider="opencode", engine="cli", family="deepseek",
                                          allowed_data_tiers=["private", "public"])
        self.slot = dict(pool="go", model="opencode-go/deepseek-v4.1-flash", effort="high")
        self.models["slots"]["slot:coder"] = self.slot
        self.save()

    def save(self):
        (self.cfg / "models.json").write_text(json.dumps(self.models))
        (self.cfg / "profiles/proj-drive.json").write_text(json.dumps(self.profile))

    def test_ac18_missing_binding_stops_before_any_delivery_effect(self):
        with patch("gateforge.ops.orchestrator.create_isolated_worktree", side_effect=AssertionError("worktree")) as wt, \
             patch("gateforge.ops.orchestrator.claim_github_issue") as issue, \
             patch("gateforge.adapters.opencode_cli.OpenCodeCliAdapter.invoke") as model:
            with self.assertRaises(RuntimeError):
                run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="offline", gh_issue=5,
                                      state_root=self.state, config_root=self.cfg)
            for effect in (wt, issue, model):
                effect.assert_not_called()

    def test_ac92_first_run_does_not_inherit_host_environment(self):
        from test_batch3_drive_and_crossproof import _StubCoderAdapter
        self.models["slots"]["slot:coder"] = dict(pool="primary_coder", model="gpt-coder", effort="high")
        self.save()
        with patch.dict(os.environ, {"GF_PRIVATE_MARKER":"inherited"}):
            result = run_delivery_pipeline(
                project_id="proj-drive", repo_key="main", goal="check", config_root=self.cfg,
                state_root=self.state, adapter_override=_StubCoderAdapter(),
                local_check_commands=['test -z "$GF_PRIVATE_MARKER"'])
        self.assertTrue(result["ok"])

    def configure(self, *, offline=True):
        if offline:
            # Intercept the new outer gate only in this synthetic protocol harness.
            # The process boundary below is also intercepted independently.
            custody = patch("gateforge.adapters.go_runtime.require_host_custody", return_value=None)
            custody.start()
            self.addCleanup(custody.stop)
            codex = patch("gateforge.adapters.codex_cli.codex_preflight", return_value=None)
            codex.start()
            self.addCleanup(codex.stop)
            from gateforge.routing.readiness import route_readiness
            def recorded_route(*args, **kwargs):
                report = route_readiness(*args, **kwargs)
                for role in report["roles"].values():
                    if "reasons" in role:
                        role["reasons"] = [r for r in role["reasons"] if r != "GO_HOST_CUSTODY_UNAVAILABLE"]
                return report
            readiness = patch("gateforge.routing.readiness.route_readiness", side_effect=recorded_route)
            readiness.start()
            self.addCleanup(readiness.stop)
        from gateforge.adapters.go_runtime import reference, GoRuntime
        import time
        self.slot["subscription_policy"] = dict(account_ref=reference("private-credential"),
                                                workspace_ref=reference("private-workspace"), runtime_id="fixture")
        self.save()
        self.auth = [{"id": "opencode", "connections": [{"type": "credential", "method": "oauth",
                                                         "id": "private-credential"}]}]
        self.usage = {"data": {"workspace": {"id": "private-workspace"}, "go": {
            k: {"limited": False, "percent": 23} for k in ("rolling", "weekly", "monthly")}}}
        settings = dict(useBalance=False, allowPaidFallback=False, autoPurchase=False)
        self.usage["data"].update(settings)
        self.usage["data"]["go"].update(settings, active=True)
        self.usage["data"]["budgets"] = [
            dict(id="offline-budget", scope="each", coverage="all", per="set", limit=0, picked=False,
                 models=[], vendors=[], shared=False, resetsAt=int(time.time() + 3600) * 1000)
        ]
        self.catalog = {"data": [dict(providerID="opencode-go", id="deepseek-v4.1-flash", variants={"high": {}})]}
        self.route = self.freeze()
        self.policy = self.route["frozen_slots"]["slot:coder"]
        self.runtime = GoRuntime(self.policy, self.cfg, "proj-drive", "slot:coder", state_root=self.state)
        self.runtime.directory.mkdir(mode=0o700, parents=True)
        from test_invocation_inspection import native
        native(self.runtime.db, empty=True)
        self.proof = dict(self.slot["subscription_policy"], project_id="proj-drive", use_balance=False, max_model_requests=4,
                          allow_paid_fallback=False, auto_purchase=False, binary_sha256=hashlib.sha256(b"offline").hexdigest(),
                          checked_at=int(time.time()) - 5, expires_at=int(time.time()) + 600)
        self.runtime.approval.touch(mode=0o600)
        self.runtime.approval.write_text(json.dumps(self.proof))
        self.binary = self.root / "dummy-binary"
        self.binary.write_text("offline")
        self.calls = []
        which = patch("gateforge.adapters.go_runtime.shutil.which", return_value=str(self.binary))
        which.start()
        self.addCleanup(which.stop)
        self.original_run = GoRuntime._run
        mock = patch.object(GoRuntime, "_run", autospec=True, side_effect=self.respond)
        mock.start()
        self.addCleanup(mock.stop)

    def freeze(self):
        return build_frozen_routing_snapshot(models_cfg=self.models, profile=self.profile, track="standard")

    def respond(self, runtime, args, home, env, cwd, timeout):
        from test_execution_identity import history
        self.calls.append((args, cwd, env))
        self.assertEqual(Path(env["OPENCODE_DB"]), self.runtime.db)
        self.assertIn("--standalone", args)
        self.assertNotIn("--auto", args)
        self.assertNotIn("GF_PRIVATE_MARKER", env)
        if args[1] == "run":
            if runtime.mode == "implement" and (Path(cwd) / "app.py").is_file():
                (Path(cwd) / "app.py").write_text("VALUE = 2\n")
            options = args[:-2] if args[-2] == "--" else args
            self.assertEqual(options.count("--title"), 1)
            self.assertEqual(options[-2:], ["--title", "GateForge"])
            session = "ses_" + env["GF_OPERATION"][:12]
            _mark_request(env, session)
            _record_native(env, session, 1)
            step, page = history()
            for item in step:
                if item["type"] == "text":
                    item["part"]["text"] = "OK"
            return _finished(0, "\n".join(map(json.dumps, step[3:])).replace("ses_original", session), "")
        if "session.message.list" in args:
            row = history()[1]["data"][-1]
            row["sessionID"] = next(arg.split("=", 1)[1] for arg in args if arg.startswith("sessionID="))
            row["credentialID"] = "private-credential"
            row["content"][0]["text"] = "OK"
            return _finished(0, json.dumps({"data": [row], "cursor": {}}), "")
        if args[1] == "models":
            path = Path(env["GF_CATALOG"])
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(json.dumps(self.catalog))
            return _finished(0, self.slot["model"] + "\n", "")
        data = self.auth if args[1] == "auth" else self.usage if "experimental.usage.limits" in args else self.catalog
        return _finished(0, json.dumps(data), "")

    def test_ac10_11_12_13_14_15_16_86_reject_before_effects(self):
        import copy
        self.configure()
        cases = [
            ([], self.usage, self.catalog, self.proof),
            ([{"id":"opencode","connections":[dict(type="credential",method="key")]}], self.usage, self.catalog, self.proof),
            (self.auth, {"data":dict(self.usage["data"], workspace={"id":"other"})}, self.catalog, self.proof),
            (self.auth, {"data":{}}, self.catalog, self.proof),
            (self.auth, {"data":{"workspace":{"id":"private-workspace"}}}, self.catalog, self.proof),
            (self.auth, self.usage, {"data":[dict(self.catalog["data"][0], variants={"low":{}})]}, self.proof),
            (self.auth, self.usage, {"data":[dict(self.catalog["data"][0], providerID="opencode")]}, self.proof),
            (self.auth, self.usage, self.catalog, dict(self.proof, use_balance=True)),
            (self.auth, self.usage, self.catalog, dict(self.proof, auto_purchase=True)),
            (self.auth, self.usage, self.catalog, dict(self.proof, expires_at=0)),
            (self.auth, self.usage, self.catalog, {}),
        ]
        for k in ("rolling", "weekly", "monthly"):
            usage = copy.deepcopy(self.usage)
            usage["data"]["go"][k]["percent"] = 100
            cases.append((self.auth, usage, self.catalog, self.proof))
        for n, (self.auth, self.usage, self.catalog, proof) in enumerate(cases):
            self.runtime.approval.write_text(json.dumps(proof))
            with self.subTest(case=n), self.assertRaises(RoutingPolicyError):
                self.runtime.preflight()
        self.assertFalse(any(a[1] == "run" for a, _, _ in self.calls))

    def test_payment_switches_cannot_be_inferred_from_attestation(self):
        from copy import deepcopy
        import time
        from gateforge.adapters.go_runtime import _access
        self.configure()
        def inspect(usage):
            return _access(self.policy, self.auth, usage, self.proof, time.time())
        self.assertEqual(inspect(self.usage)["settlement"], "UNKNOWN")
        for scope in ("data", "go"):
            for key in ("allowPaidFallback", "autoPurchase", "useBalance"):
                for value in (None, 0, True):
                    usage = deepcopy(self.usage)
                    settings = usage["data"] if scope == "data" else usage["data"]["go"]
                    if value is None:
                        del settings[key]
                    else:
                        settings[key] = value
                    with self.subTest(scope=scope, key=key, value=value), self.assertRaises(RoutingPolicyError):
                        inspect(usage)
        self.runtime.preflight()
        self.usage["data"]["budgets"][0]["resetsAt"] += 1
        with self.assertRaisesRegex(RoutingPolicyError, "ZERO_BUDGET_UNVERIFIED"):
            self.runtime.preflight()

    def test_ac17_static_doctor_and_preview_no_dynamic_calls(self):
        from gateforge.ops.doctor import run_doctor
        from gateforge.cli import compute_dry_run_plan
        self.configure()
        run_doctor(project_id="proj-drive", config_root=self.cfg)
        compute_dry_run_plan(project_id="proj-drive", goal="offline", config_root=self.cfg)
        self.assertFalse(self.calls)
        self.assertFalse(self.state.exists())

    def test_go_first_delivery_before_any_lock(self):
        from gateforge.core.store import ControlPlaneStore
        self.configure(offline=False)
        for existing in (False, True):
            root = self.root / ("known" if existing else "absent")
            if existing:
                ControlPlaneStore(root / "state.db")
            with patch("gateforge.ops.orchestrator.create_isolated_worktree") as work, \
                 patch("gateforge.ops.orchestrator.claim_github_issue") as issue, \
                 self.assertRaisesRegex(RoutingPolicyError, "GO_HOST_CUSTODY_UNAVAILABLE"):
                run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="test",gh_issue=3,
                                      state_root=root,config_root=self.cfg)
            self.assertFalse((root / "model-locks").exists())
            self.assertEqual(root.exists(),existing)
            work.assert_not_called()
            issue.assert_not_called()

    def test_host_gate_precedes_driver_lease_callback_and_git(self):
        from gateforge.core.store import ControlPlaneStore
        from gateforge.ops.drive import drive_run_pipeline
        from gateforge.ops.verify_and_pr import run_independent_verify
        self.configure(offline=False)
        store = ControlPlaneStore(self.state / "state.db")
        for phase, role in (("IMPLEMENT", "slot:coder"), ("VERIFY", "slot:auditor")):
            route = {"frozen_slots":{role:self.policy}}
            rid = "run_" + phase
            store.create_run(run_id=rid,repo_id="demo",project_id="proj-drive",phase=phase,
                             status="RUNNING",track="standard",routing_snapshot=route)
            forbidden = Mock(side_effect=AssertionError("early effects"))
            with patch("gateforge.ops.drive._acquire_driver_lease", forbidden), patch("subprocess.Popen", forbidden):
                result = drive_run_pipeline(run_id=rid, state_root=self.state, config_root=self.cfg,
                                            implement_fn=forbidden, verify_fn=forbidden, ci_runner=forbidden)
                self.assertEqual(result["stop_reason"],"GO_HOST_CUSTODY_UNAVAILABLE")
                if phase == "VERIFY":
                    with self.assertRaisesRegex(RoutingPolicyError,"GO_HOST_CUSTODY_UNAVAILABLE"):
                        run_independent_verify(run_id=rid,state_root=self.state,repo_path=self.repo,ci_exit_code=0)
            self.assertFalse((self.state / "model-locks").exists())
            self.assertEqual(store.get_run(rid)["pre_handoff_retries"],0)
            forbidden.assert_not_called()

    @patch("gateforge.routing.readiness.codex_incompatibility", return_value=None)
    @patch("gateforge.adapters.codex_cli.codex_preflight", return_value=None)
    def test_ordinary_id_is_reserved_before_worktree_creation(self, _binary, _compatible_cli):
        import sqlite3
        from gateforge.core.store import ControlPlaneStore
        self.models["slots"]["slot:coder"] = dict(pool="primary_coder",model="gpt-coder",effort="high")
        self.save()
        rid = "run_shared"
        store = ControlPlaneStore(self.state / "state.db")
        def competing_registration(**kwargs):
            self.assertEqual(store.get_run(rid)["status"],"BLOCKED")
            with self.assertRaises(sqlite3.IntegrityError):
                store.create_run(run_id=rid,project_id="other",repo_id="demo",status="RUNNING",
                                 phase="IMPLEMENT",track="standard")
            raise OSError("interrupted worktree")
        with patch("gateforge.ops.orchestrator.create_isolated_worktree", side_effect=competing_registration) as wt:
            with self.assertRaisesRegex(OSError,"interrupted worktree"):
                run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="test",
                                      config_root=self.cfg,state_root=self.state,run_id=rid)
            with self.assertRaisesRegex(RuntimeError,"RUN_ID_ALREADY_REGISTERED"):
                run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="test",
                                      config_root=self.cfg,state_root=self.state,run_id=rid)
            wt.assert_called_once()

    def test_no_live_go_from_empty_or_replaced_root(self):
        from gateforge.ops.doctor import runtime_report
        from gateforge.ops.orchestrator import delivery_adapter
        from gateforge.adapters.go_runtime import GoRuntime
        self.configure(offline=False)
        with patch.dict(os.environ, {"OPENCODE_DB": str(self.runtime.db), "GF_OFFLINE": "1"}), \
             patch("gateforge.adapters.go_runtime._private") as native, \
             patch("gateforge.adapters.go_runtime.require_quiescent_native") as opened, \
             patch("gateforge.adapters.go_runtime.run_in_process_group") as launch:
            for index, root in enumerate((self.state, self.root / "empty", self.root / "other")):
                if index == 2:
                    from gateforge.core.store import ControlPlaneStore
                    ControlPlaneStore(root / "state.db")
                for probe in (True, False):
                    report = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=root,
                                            slot_name="slot:coder", probe=probe)
                    self.assertEqual(report["reason"], "GO_HOST_CUSTODY_UNAVAILABLE")
                    self.assertEqual(report["inference"], "NOT_STARTED")
                with self.assertRaisesRegex(RoutingPolicyError, "GO_HOST_CUSTODY_UNAVAILABLE"):
                    delivery_adapter(self.policy, self.cfg, root, "proj-drive", "slot:coder")
                with self.assertRaisesRegex(RoutingPolicyError, "GO_HOST_CUSTODY_UNAVAILABLE"):
                    GoRuntime(self.policy, self.cfg, "proj-drive", "slot:coder", state_root=root)._binding()
            for spy in (native, opened, launch, GoRuntime._run):
                spy.assert_not_called()
        self.assertFalse((self.root / "empty").exists())

    def test_ac29_33_35_runtime_and_single_probe_only_synthetic(self):
        from gateforge.ops.doctor import runtime_report
        self.configure()
        args = dict(project_id="proj-drive", config_root=self.cfg, state_root=self.state, slot_name="slot:coder")
        with patch.dict(os.environ, {"GF_PRIVATE_MARKER":"private-value"}):
            report = runtime_report(**args)
            self.assertTrue(report["ok"], report)
            self.assertFalse(any(a[1] == "run" for a, _, _ in self.calls))
            probe = runtime_report(**args, probe=True)
        self.assertTrue(probe["ok"], probe)
        self.assertFalse(runtime_report(**args, probe=True)["ok"])
        call, = [(a, cwd, env) for a, cwd, env in self.calls if a[1] == "run"]
        self.assertEqual(call[0][-1], "Reply with OK only.")
        self.assertEqual(call[1], Path(call[2]["HOME"]))
        self.assertEqual(call[2]["GF_MODE"], "probe")
        for marker in ("private-value", "private-workspace", "private-credential", str(self.repo)):
            self.assertNotIn(marker, json.dumps([report,probe]))

    def test_unknown_blocks_before_any_native_open(self):
        from gateforge.core.model_invocation import Attempt
        from gateforge.core.store import ControlPlaneStore
        from gateforge.ops.doctor import runtime_report
        self.configure()
        from legacy_probe import LegacyStore
        store = LegacyStore(self.state / "state.db")
        run = store.create_run(run_id="probe_prior", project_id="same", repo_id="synthetic:probe",
                               phase="IMPLEMENT", status="RUNNING", track="standard", routing_snapshot=self.route)
        previous = Attempt.prepare(store, run, "slot:coder", {}, lambda conn: None)
        previous.advance("PREPARED", "DISPATCHED")
        previous.advance("DISPATCHED", "UNKNOWN")
        for probe in (False, True):
            result = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=self.state,
                                    slot_name="slot:coder", probe=probe)
            self.assertEqual(result["reason"], "GO_ALLOWANCE_UNRESOLVED")
            self.assertEqual(result["inference"], "NOT_STARTED")
            self.assertEqual(self.calls, [])
        with patch("gateforge.ops.orchestrator.create_isolated_worktree") as wt, \
             patch("gateforge.ops.orchestrator.claim_github_issue") as issue:
            with self.assertRaisesRegex(RuntimeError, "GO_ALLOWANCE_UNRESOLVED"):
                run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="offline", gh_issue=1,
                                      config_root=self.cfg, state_root=self.state)
            wt.assert_not_called()
            issue.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_unknown_blocks_direct_and_delivery_entrypoints_before_binding(self):
        from gateforge.core.model_invocation import Attempt
        from gateforge.core.store import ControlPlaneStore
        from gateforge.ops.orchestrator import delivery_adapter
        self.configure()
        store = ControlPlaneStore(self.state / "state.db")
        run = store.create_run(run_id="offline-other", project_id="other", repo_id="local:other",
                               phase="IMPLEMENT", status="RUNNING", track="standard", routing_snapshot=self.route)
        attempt = Attempt.prepare(store, run, "slot:coder", {}, lambda c: None)
        attempt.advance("PREPARED", "DISPATCHED")
        attempt.advance("DISPATCHED", "UNKNOWN")
        with patch("gateforge.adapters.go_runtime._private", side_effect=AssertionError("opened runtime")):
            for role in ("slot:coder", "slot:auditor"):
                with self.assertRaisesRegex(RuntimeError, "GO_ALLOWANCE_UNRESOLVED"):
                    delivery_adapter(self.policy, self.cfg, self.state, "proj-drive", role)
            with self.assertRaisesRegex(RuntimeError, "GO_ALLOWANCE_UNRESOLVED"):
                self.runtime.preflight()
        self.assertFalse(self.calls)

    def test_recheck_before_next_metadata_process(self):
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.core.model_invocation import Attempt
        from gateforge.core.store import ControlPlaneStore
        self.configure()
        store = ControlPlaneStore(self.state / "state.db")
        run = store.create_run(run_id="sibling", project_id="other", repo_id="local:other",
                               phase="IMPLEMENT", status="RUNNING", track="standard", routing_snapshot=self.route)
        def change(*args):
            result = self.respond(*args)
            attempt = Attempt.prepare(store, run, "slot:coder", {}, lambda c: None)
            attempt.advance("PREPARED", "DISPATCHED")
            attempt.advance("DISPATCHED", "UNKNOWN")
            return result
        GoRuntime._run.side_effect = change
        with self.assertRaisesRegex(RuntimeError, "GO_ALLOWANCE_UNRESOLVED"):
            self.runtime.preflight()
        self.assertEqual([a[1] for a, _, _ in self.calls], ["auth"])

    def test_suspended_native_blocks_even_at_fresh_root(self):
        import sqlite3
        from contextlib import closing
        self.configure()
        with closing(sqlite3.connect(self.runtime.db)) as db:
            db.executescript("INSERT INTO session_v2(id,version,time_suspended,doorbell,resume_attempts)"
                             " VALUES ('old','2.6.7',1,0,0)")
        with self.assertRaisesRegex(RuntimeError, "NATIVE_RECOVERY_UNRESOLVED"):
            self.runtime.preflight()
        self.assertEqual(self.calls, [])
        self.assertFalse(self.state.exists())

    def test_no_scope_or_unregistered_dispatch_never_launches(self):
        from gateforge.adapters.go_runtime import GoRuntime
        self.configure()
        standalone = GoRuntime(self.policy, self.cfg, "proj-drive", "slot:coder")
        with self.assertRaisesRegex(RuntimeError, "GO_STATE_ROOT_REQUIRED"):
            standalone.preflight()
        self.runtime.preflight()
        self.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "GO_DISPATCH_NOT_BOUND"):
            self.runtime.invoke(prompt="synthetic", cwd=self.root, model=self.slot["model"], effort="high")
        self.assertFalse(self.calls)

    def test_legacy_probe_registration_survives_runtime_changes(self):
        from gateforge.core.model_invocation import Attempt
        from legacy_probe import LegacyStore as ControlPlaneStore
        from gateforge.ops.doctor import runtime_report
        from gateforge.ops.execution import guard_tx
        self.configure()
        self.slot["subscription_policy"]["max_in_flight"] = 2
        self.save()
        route = self.freeze()
        for state in ("REGISTERED", "DISPATCHED", "UNKNOWN", "RESULT", "APPLIED"):
            with self.subTest(state=state):
                root = self.root / state
                store = ControlPlaneStore(root / "state.db")
                run = store.create_run(run_id="probe_" + "a" * 64, project_id="proj-drive",
                                       repo_id="synthetic:probe", phase="IMPLEMENT", status="RUNNING",
                                       track="standard", routing_snapshot=route)
                if state != "REGISTERED":
                    attempt = Attempt.prepare(store, run, "slot:coder", {"binding": "a" * 64},
                                              lambda conn: guard_tx(conn, run, "IMPLEMENT"))
                    attempt.advance("PREPARED", "DISPATCHED")
                    if state == "UNKNOWN":
                        attempt.advance("DISPATCHED", state)
                    if state in ("RESULT", "APPLIED"):
                        attempt.advance("DISPATCHED", "RESULT")
                    if state == "APPLIED":
                        attempt.advance("RESULT", "APPLIED")
                report = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=root,
                                        slot_name="slot:coder", probe=True)
                self.assertEqual(report["inference"], "NOT_STARTED")
                if state == "APPLIED":  # No verified result or COMPLETED run in this sample.
                    self.assertEqual(report["reason"], "GO_SCOPE_UNVERIFIED")
                else:
                    self.assertIn(report["reason"], ("PROBE_ALREADY_REGISTERED", "GO_ALLOWANCE_UNRESOLVED"))
                self.assertEqual(len(store.list_runs()), 1)
        self.assertFalse(any(args[1] == "run" for args, _, _ in self.calls))

    def test_probe_grant_is_independent_of_plugin_and_proof_format(self):
        from gateforge.ops.doctor import runtime_report
        self.configure()
        options = dict(project_id="proj-drive", config_root=self.cfg, state_root=self.state,
                       slot_name="slot:coder", probe=True)
        first = runtime_report(**options)
        self.assertTrue(first["ok"])
        self.runtime.approval.write_text(json.dumps(dict(self.proof, annotation="changed"), indent=2))
        before = len(self.calls)
        with patch("gateforge.adapters.go_runtime._PLUGIN", "synthetic update"):
            second = runtime_report(**options)
        self.assertEqual(before, len(self.calls))
        self.assertNotIn("runtime", second)
        self.assertEqual(second["inference"], "NOT_STARTED")
        self.assertEqual(second["reason"], "PROBE_ALREADY_REGISTERED")
        self.assertEqual(sum(args[1] == "run" for args, _, _ in self.calls), 1)

    def test_later_grant_never_supersedes_unresolved_dispatch(self):
        from legacy_probe import LegacyStore as ControlPlaneStore
        from gateforge.ops.doctor import runtime_report
        self.configure()
        self.slot["subscription_policy"]["max_in_flight"] = 2
        self.save()
        for state in ("APPLIED", "DISPATCHED", "UNKNOWN"):
            root = self.root / state
            options = dict(project_id="proj-drive", config_root=self.cfg, state_root=root,
                           slot_name="slot:coder", probe=True)
            self.assertTrue(runtime_report(**options)["ok"])
            store = ControlPlaneStore(root / "state.db")
            # Simulate an earlier registration with a distinct grant.
            with store.transaction() as conn:
                conn.execute("UPDATE runs SET created_at='2000-01-01T00:00:00Z'")
                conn.execute("UPDATE model_invocations SET state=?", (state,))
            self.proof["checked_at"] += 1
            self.runtime.approval.write_text(json.dumps(self.proof))
            before = sum(a[1] == "run" for a, _, _ in self.calls)
            result = runtime_report(**options)
            self.assertEqual(result["ok"], state == "APPLIED", state)
            self.assertEqual(sum(a[1] == "run" for a, _, _ in self.calls), before + int(state == "APPLIED"))

    def test_competing_probe_registrations_share_one_grant(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from gateforge.core.store import ControlPlaneStore
        from gateforge.ops.doctor import runtime_report
        self.configure()
        store = ControlPlaneStore(self.state / "state.db")
        gate = Barrier(2)
        def register(_):
            gate.wait(timeout=10)
            return runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=self.state,
                                  slot_name="slot:coder", probe=True)

        with ThreadPoolExecutor(2) as workers:
            reports = list(workers.map(register, range(2)))
        self.assertEqual(sorted(r["inference"] for r in reports), ["NOT_STARTED", "VERIFIED"])
        self.assertEqual(len(store.list_runs()), 1)
        self.assertEqual(sum(args[1] == "run" for args, _, _ in self.calls), 1)

    def test_two_registrations_at_insert_boundary(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from gateforge.core.store import ControlPlaneStore
        from gateforge.ops.doctor import runtime_report
        self.configure()
        store = ControlPlaneStore(self.state / "state.db")
        gate = Barrier(2)
        original = ControlPlaneStore.create_run

        def synchronize(db, **kwargs):
            gate.wait(timeout=10)
            return original(db, **kwargs)

        def register(_):
            return runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=self.state,
                                  slot_name="slot:coder", probe=True)

        with patch.object(ControlPlaneStore, "create_run", synchronize), ThreadPoolExecutor(2) as workers:
            reports = list(workers.map(register, range(2)))
        self.assertEqual(sorted(r["inference"] for r in reports), ["NOT_STARTED", "VERIFIED"])
        self.assertEqual(len(store.list_runs()), 1)
        self.assertEqual(sum(a[1] == "run" for a, _, _ in self.calls), 1)

    def test_go_title_reaches_process_before_stdin_and_cannot_be_overridden(self):
        from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
        self.configure()
        prompt = "private --title other"
        args = OpenCodeCliAdapter().build_command(prompt=prompt, model=self.slot["model"], effort="high")
        home = self.root / "home"
        home.mkdir()
        with patch("gateforge.adapters.go_runtime.sandbox", side_effect=lambda argv, **kw: argv), \
             patch("gateforge.adapters.go_runtime.run_in_process_group", return_value=_finished(0, "", "")) as launch:
            from gateforge.adapters.go_runtime import GoRuntime
            with self.assertRaisesRegex(RoutingPolicyError, "NATIVE_CONTEXT_REQUIRED"):
                self.original_run(self.runtime, args, home, {}, home, 1)
            launch.assert_not_called()
            for bad in (args[:-4] + args[-2:], args[:2] + ["--title", "other"] + args[2:],
                        args[:2] + ["--title=other"] + args[2:], args[:2] + ["--"] + args[2:],
                        args[:-3] + ["", *args[-2:]]):
                with self.assertRaisesRegex(RoutingPolicyError, "FIXED_TITLE_REQUIRED"):
                    self.runtime._checked(bad, home, {}, home, 1)
            self.assertEqual(GoRuntime._run.call_count, 0)

        # Run the full bound protocol but intercept the actual process boundary.
        from gateforge.ops.doctor import runtime_report
        commands = []
        def simulate(cmd, *, cwd, env, input_text, **kwargs):
            commands.append((cmd, input_text))
            return self.respond(self.runtime, cmd, Path(env["HOME"]), env, Path(cwd), 1)
        with patch.object(GoRuntime, "_run", self.original_run), \
             patch("gateforge.adapters.go_runtime.sandbox", side_effect=lambda argv, **kw: argv), \
             patch("gateforge.adapters.go_runtime.run_in_process_group", side_effect=simulate):
            result = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=self.state,
                                    slot_name="slot:coder", probe=True)
        self.assertTrue(result["ok"], result)
        argv, stdin = next(pair for pair in commands if pair[0][1] == "run")
        self.assertEqual(argv[-2:], ["--title", "GateForge"])
        self.assertNotIn(stdin, argv)
        self.assertEqual(stdin, "Reply with OK only.")

    def test_hook_denial_beats_markers_and_never_unlocks_replay(self):
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.ops.doctor import runtime_report
        from gateforge.ops.usage import usage_report
        self.configure()
        from test_usage import sample
        for reason, expected in (("TITLE_REQUEST_DENIED", "TITLE_REQUEST_DENIED"),
                                 ("private body", "HOOK_DENIED"), ("a" * 4096, "HOOK_DENIED")):
            def respond(runtime, args, home, env, cwd, timeout):
                result = self.respond(runtime, args, home, env, cwd, timeout)
                if args[1] == "run":
                    path = Path(env["GF_PRIMARY"] + ".denied")
                    path.touch(mode=0o600, exist_ok=False)
                    path.write_text(reason)
                    step = sample()[0][3:]
                    step[1]["part"]["text"] = "private denied text"
                    return _finished(76 if reason == "TITLE_REQUEST_DENIED" else 0,
                                     "\n".join(map(json.dumps, step)), "private denied error")
                return result

            GoRuntime._run.side_effect = respond
            root = self.root / ("synthetic-" + str(len(reason)))
            options = dict(project_id="proj-drive", config_root=self.cfg, state_root=root,
                           slot_name="slot:coder", probe=True)
            before = sum(a[1] == "run" for a, _, _ in self.calls)
            report = runtime_report(**options)
            self.assertFalse(report["ok"])
            item, = usage_report(root, report["run_id"])["attempts"]
            self.assertEqual(report["reason"], expected)
            self.assertEqual(item["diagnostic"], expected)
            self.assertEqual(item["quota_used_pct"]["after"], {})
            self.assertEqual(item["tokens"]["input"], 60)
            self.assertEqual(item["events"]["step_start"], 1)
            self.assertNotEqual(item["identity"], "VERIFIED")
            self.assertFalse(any("session.message.list" in args for args, _, _ in self.calls))
            self.assertNotIn("private denied", json.dumps([report, item]))
            for path in root.glob("state.db*"):
                self.assertNotIn(b"private denied", path.read_bytes())
            self.assertEqual((item["state"], item["action"]), ("UNKNOWN", "MANUAL_REQUIRED"))
            self.assertNotIn("private body", json.dumps([report, item]))
            self.assertFalse(runtime_report(**options)["ok"])
            self.assertEqual(sum(a[1] == "run" for a, _, _ in self.calls), before + 1)

    def test_probe_rejects_replaced_transport_or_old_session(self):
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.ops.doctor import runtime_report
        self.configure()
        for index, value in enumerate(("a" * 64, "ses_wrong", 3, "msg_other", "primary", "stale")):
            def respond(runtime, args, home, env, cwd, timeout):
                result = self.respond(runtime, args, home, env, cwd, timeout)
                if args[1] == "run":
                    marker = Path(env["GF_HTTP"])
                    body = json.loads(marker.read_text())
                    if value == "stale":
                        old = body[1]
                        for key in ("GF_HTTP", "GF_PRIMARY"):
                            path = Path(env[key])
                            path.write_text(path.read_text().replace(old, "ses_previous"))
                        return _finished(0, result.stdout.replace(old, "ses_previous"), "")
                    body[index] = value
                    marker.write_text(json.dumps(body, separators=(",", ":")))
                return result
            if value == "stale":
                _record_native({"OPENCODE_DB": self.runtime.db}, "ses_previous", 1)
            self.calls.clear()
            GoRuntime._run.side_effect = respond
            report = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=self.root / str(index),
                                    slot_name="slot:coder", probe=True)
            self.assertFalse(report["ok"])
            self.assertEqual(report["inference"], "UNKNOWN")
            self.assertFalse(any("session.message.list" in args for args, _, _ in self.calls))

    def test_probe_needs_http_proof_and_reaped_process_group(self):
        from dataclasses import replace
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.ops.doctor import runtime_report
        from gateforge.ops.usage import usage_report
        self.configure()
        for missing, code in (("reaped", "PROCESS_GROUP_UNRESOLVED"),
                              ("process_group_terminated", "PROCESS_GROUP_UNRESOLVED"),
                              ("context", "CONTEXT_UNVERIFIED"), ("primary", "PRIMARY_HOOK_UNVERIFIED"),
                              ("http", "HTTP_HOOK_UNVERIFIED"), ("private", "UNKNOWN")):
            def respond(runtime, args, home, env, cwd, timeout):
                result = self.respond(runtime, args, home, env, cwd, timeout)
                if args[1] != "run":
                    self.assertNotIn("GF_PRIMARY", env)
                    self.assertNotIn("GF_HTTP", env)
                elif missing == "private":
                    raise RuntimeError("private error body")
                elif missing == "context":
                    Path(env["GF_PRIMARY"]).with_suffix(".context").unlink()
                elif missing == "primary":
                    Path(env["GF_PRIMARY"]).unlink()
                elif missing == "http":
                    Path(env["GF_HTTP"]).unlink()
                else:
                    result = replace(result, cleanup_receipt={**result.cleanup_receipt, missing:False})
                return result

            GoRuntime._run.side_effect = respond
            root = self.root / missing
            report = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=root,
                                    slot_name="slot:coder", probe=True)
            self.assertFalse(report["ok"])
            self.assertEqual(report["inference"], "UNKNOWN")
            item, = usage_report(root, report["run_id"])["attempts"]
            self.assertEqual(item["action"], "MANUAL_REQUIRED")
            self.assertEqual(item["state"], "UNKNOWN")
            self.assertEqual(item["diagnostic"], code)
            self.assertNotIn("private error body", json.dumps([report, item]))

    def test_ac32_73_74_76_85_runtime_changes_before_dispatch(self):
        from gateforge.core.model_invocation import Attempt
        from gateforge.core.store import ControlPlaneStore
        from gateforge.core.fsm import TransitionError

        self.configure()
        self.runtime.preflight()
        before = self.runtime.identity
        for key, code in (("account","ACCOUNT_MISMATCH"), ("quota","QUOTA_BLOCKED_WEEKLY"),
                          ("policy","ROUTING_CHANGED"), ("binary","UNAPPROVED_EXECUTABLE"),
                          ("project","PROJECT_CONFIG_FORBIDDEN"), ("unchanged",None)):
            with self.subTest(change=key):
                self.runtime.state_root = self.root / key
                store = ControlPlaneStore(self.runtime.state_root / "state.db")
                run = store.create_run(run_id=key, project_id="proj-drive", repo_id="local:test",
                                       phase="IMPLEMENT", status="RUNNING", track="standard",
                                       routing_snapshot=self.route)
                attempt = Attempt.prepare(store, run, "slot:coder", {"runtime_binding":before}, lambda c: None)
                self.calls.clear()
                errors = []
                def invoke():
                    try:
                        return self.runtime.invoke(prompt="test", cwd=self.repo, model=self.slot["model"], effort="high")
                    except RoutingPolicyError as exc:
                        errors.append(str(exc))
                        raise
                if key == "account":
                    self.auth[0]["connections"][0]["id"] = "changed"
                elif key == "quota":
                    self.usage["data"]["go"]["weekly"]["limited"] = True
                elif key == "policy":
                    self.slot["subscription_policy"]["min_remaining_pct"] = 42
                    self.save()
                elif key == "binary":
                    self.binary.write_text("different")
                elif key == "project":
                    (self.repo / "opencode.json").write_text("{}")
                try:
                    if code:
                        with self.assertRaises(TransitionError):
                            attempt.dispatch(invoke)
                        self.assertEqual(errors, [code])
                        self.assertEqual(attempt.read()[0], "UNKNOWN")
                    else:
                        self.assertEqual(attempt.dispatch(invoke).stdout, "OK")
                    self.assertEqual(sum(a[1] == "run" for a, _, _ in self.calls), int(not code))
                finally:
                    self.auth[0]["connections"][0]["id"] = "private-credential"
                    self.usage["data"]["go"]["weekly"]["limited"] = False
                    self.slot["subscription_policy"].pop("min_remaining_pct", None)
                    self.save()
                    self.binary.write_text("offline")
                    if key == "project":
                        (self.repo / "opencode.json").unlink()

    def test_post_response_rejection_keeps_one_primary_observation(self):
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.ops.doctor import runtime_report
        from gateforge.ops.usage import usage_report
        self.configure()
        for mode, code in (("lookup","NATIVE_ACCOUNT_MISMATCH"), ("quota","QUOTA_BLOCKED_WEEKLY"),
                           ("expiry","BILLING_UNVERIFIED"), ("normal",None)):
            with self.subTest(mode=mode):
                root = self.root / mode
                self.calls.clear()
                seen = []
                def recorded(runtime, args, home, env, cwd, timeout):
                    raw = self.respond(runtime, args, home, env, cwd, timeout)
                    if "session.message.list" in args:
                        seen.append("lookup")
                        if mode == "lookup":
                            return _finished(0, raw.stdout.replace("private-credential","unrelated"), "")
                        if mode == "quota":
                            self.usage["data"]["go"]["weekly"]["limited"] = True
                        if mode == "expiry":
                            clock.return_value = self.proof["expires_at"]+1
                    return raw
                GoRuntime._run.side_effect = recorded
                with patch("time.time",return_value=self.proof["checked_at"]+5) as clock:
                    report = runtime_report(project_id="proj-drive", config_root=self.cfg, state_root=root,
                                            slot_name="slot:coder", probe=True)
                self.usage["data"]["go"]["weekly"]["limited"] = False
                self.assertEqual(seen, ["lookup"])
                self.assertEqual(sum(a[1]=="run" for a,_,_ in self.calls), 1)
                result = usage_report(root,report["run_id"])
                item, = result["attempts"]
                self.assertEqual(item["tokens"]["input"],3)
                self.assertEqual(result["observed"]["tokens"]["input"],3)
                self.assertIsNone(result["observed"]["incremental_cash_usd"])
                self.assertEqual(item["quota_used_pct"]["before"]["weekly"],23)
                self.assertEqual(item["diagnostic"],code)
                if code:
                    self.assertEqual(report["inference"], "UNKNOWN")
                    self.assertEqual(item["state"], "UNKNOWN")
                    self.assertEqual(item["action"], "MANUAL_REQUIRED")
                    self.assertEqual(item["quota_used_pct"]["after"],{})
                    self.assertNotIn("used_pct", report["runtime"])
                    self.assertNotIn("private-credential",json.dumps(result))
                else:
                    self.assertEqual(report["inference"],"VERIFIED")
                    self.assertEqual(item["quota_used_pct"]["after"]["weekly"],23)

    def test_delivery_drive_and_review_post_checks_keep_bound_usage(self):
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.core.model_invocation import active_dispatch
        from gateforge.core.fsm import TransitionError
        from gateforge.ops.drive import drive_run_pipeline
        from gateforge.ops.usage import usage_report
        from gateforge.ops.verify_and_pr import run_independent_verify
        from test_batch3_drive_and_crossproof import _seed_scout_run
        from test_verify_and_pr import TestVerifyAndPr
        self.configure()
        for entry in ("run","drive","verify"):
            for failure in ("pre","lookup","quota","none"):
                with self.subTest(entry=entry,failure=failure):
                    rid = entry+"-"+failure
                    state = self.root/rid
                    self.calls.clear()
                    reached = []
                    self.usage["data"]["go"]["weekly"]["limited"] = False
                    if entry=="verify":
                        case = TestVerifyAndPr()
                        case.setUp()
                        self.addCleanup(case.tearDown)
                        state = case.state_root
                        case.profile["allowed_providers"].append("opencode")
                        case.models_cfg["slots"]["slot:auditor"] = self.slot
                        case.models_cfg["pools"]["go"] = self.models["pools"]["go"]
                        (self.cfg/"profiles/demo-app.json").write_text(json.dumps(case.profile))
                        (self.cfg/"models.json").write_text(json.dumps(case.models_cfg))
                        self.proof["project_id"] = "demo-app"
                        self.runtime.approval.write_text(json.dumps(self.proof))
                        case._start_run(rid)
                        case._submit_handoff(rid)
                    def recorded(runtime,args,home,env,cwd,timeout):
                        if failure=="pre" and args[1]=="auth" and active_dispatch():
                            self.usage["data"]["go"]["weekly"]["limited"] = True
                            reached.append("pre")
                        raw = self.respond(runtime,args,home,env,cwd,timeout)
                        if "session.message.list" in args:
                            reached.append("lookup")
                            if failure=="lookup":
                                return _finished(0, raw.stdout.replace("private-credential","other"), "")
                            if failure=="quota":
                                self.usage["data"]["go"]["weekly"]["limited"] = True
                        if entry=="verify" and (args[1]=="run" or "session.message.list" in args):
                            answer = json.dumps(dict(findings=[], reviewed_files=["app/service.py"], resolved_ids=[]))
                            return _finished(0,raw.stdout.replace('"OK"',json.dumps(answer)),"")
                        return raw
                    GoRuntime._run.side_effect = recorded
                    try:
                        if entry=="run":
                            run_delivery_pipeline(project_id="proj-drive",repo_key="main",goal="offline",
                                config_root=self.cfg,state_root=state,run_id=rid)
                        elif entry=="drive":
                            _seed_scout_run(state_root=state,models_cfg=self.models,profile=self.profile,run_id=rid)
                            drive_run_pipeline(run_id=rid,state_root=state,config_root=self.cfg,until="implement")
                        else:
                            run_independent_verify(run_id=rid,state_root=state,config_root=self.cfg,
                                                   repo_path=case.repo,ci_exit_code=0)
                    except TransitionError:
                        if failure=="none":
                            raise
                    self.assertEqual(reached,["pre" if failure=="pre" else "lookup"])
                    self.assertEqual(sum(a[1]=="run" for a,_,_ in self.calls),int(failure!="pre"))
                    report = usage_report(state,rid)
                    item, = report["attempts"]
                    self.assertEqual(report["observed"]["tokens"]["input"],None if failure=="pre" else 3)
                    self.assertEqual(item["quota_used_pct"]["after"].get("weekly"),23 if failure=="none" else None)
                    if failure!="none":
                        self.assertEqual(item["state"],"UNKNOWN")
                        self.assertEqual(item["diagnostic"],"NATIVE_ACCOUNT_MISMATCH" if failure=="lookup"
                                         else "QUOTA_BLOCKED_WEEKLY")

    def test_ac75_frozen_permission_billing_and_substitution(self):
        self.configure()
        self.assertEqual(self.route["schema_version"], "routing_snapshot.v2")
        self.assertFalse(self.policy["billing_policy"]["allow_paid_fallback"])
        self.assertFalse(self.policy["execution_policy"]["allow_model_substitution"])
        self.assertEqual(self.policy["permission_profile"], "restricted_implementation")
        self.slot["subscription_policy"]["max_in_flight"] = 9
        self.assertEqual(self.policy["subscription_policy"]["max_in_flight"], 1)
        self.slot["fallback_pool"] = "primary_coder"
        with self.assertRaises(RoutingPolicyError):
            self.freeze()

    def test_ac83_84_same_workspace_shared_dispatch_claim(self):
        from gateforge.core.store import ControlPlaneStore
        from gateforge.core.fsm import TransitionError
        from gateforge.core.model_invocation import Attempt
        from gateforge.ops.execution import guard_tx
        self.configure()
        store = ControlPlaneStore(self.state / "state.db")
        def prepared(project):
            self.policy["pool"] = project
            run = store.create_run(run_id=project, project_id=project, repo_id="local:"+project,
                                   phase="IMPLEMENT", status="RUNNING", track="standard", routing_snapshot=self.route)
            return Attempt.prepare(store, run, "slot:coder", {}, lambda conn: guard_tx(conn, run, "IMPLEMENT"))
        one, two = prepared("first"), prepared("second")
        one.advance("PREPARED","DISPATCHED")
        with self.assertRaises(TransitionError):
            two.advance("PREPARED","DISPATCHED")
        one.advance("DISPATCHED","UNKNOWN")
        with self.assertRaises(TransitionError):
            two.advance("PREPARED","DISPATCHED")
        self.assertEqual(two.read()[0], "PREPARED")

    def test_ac34_unsupported_isolation_prevents_launch(self):
        from gateforge.adapters.isolation import sandbox, IsolationError
        with patch("sys.platform", "unsupported"), self.assertRaises(IsolationError):
            sandbox(["missing"], home=self.root, work=self.repo, mode="review")

    @unittest.skipUnless(sys.platform == "darwin", "native containment is macOS only")
    def test_ac30_31_real_sandbox_denies_writes_and_private_sibling(self):
        import subprocess
        from gateforge.adapters.isolation import sandbox, clean_env
        home = self.root / "home"
        home.mkdir()
        sibling = self.root / "private"
        sibling.write_text("offline\n")
        for mode in ("review", "implement", "check"):
            args = ["/bin/bash", "-c", 'echo changed > sample; if read line < "$1"; then echo LEAK; fi; echo done',
                    "case", str(sibling)]
            proc = subprocess.run(sandbox(args, home=home, work=self.repo, mode=mode), cwd=self.repo,
                                  env=clean_env(home), capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.stdout.strip(), "done", proc.stderr)
            self.assertEqual((self.repo/"sample").exists(), mode == "implement")
            (self.repo/"sample").unlink(missing_ok=True)

    @unittest.skipUnless(sys.platform == "darwin", "native containment is macOS only")
    def test_standalone_can_fork_only_the_approved_executable(self):
        import subprocess
        from gateforge.adapters.isolation import sandbox, clean_env
        home = self.root / "home"
        home.mkdir()
        binary = "/bin/bash"
        code = '/bin/bash -c "echo standalone" && ! /bin/echo denied'
        cmd = sandbox([binary, "-c", code], home=home, work=home, mode="probe", db=home / "db")
        self.assertIn('(local ip "localhost:*")', cmd[2])
        proc = subprocess.run(cmd, cwd=home, env=clean_env(home), capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.stdout.strip(), "standalone")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_cold_catalog_requires_current_hook_and_cli_agreement(self):
        from gateforge.adapters.go_runtime import GoRuntime
        self.configure()
        self.catalog["data"][0]["variants"] = [{"id":"high"}, {"id":"low"}]
        self.runtime.preflight()
        for failure in ("missing", "cli", "duplicate"):
            def respond(runtime, args, home, env, cwd, timeout):
                if args[1] == "models" and failure == "missing":
                    return _finished(0, self.slot["model"], "")
                result = self.respond(runtime, args, home, env, cwd, timeout)
                if args[1] == "models" and failure == "cli":
                    return _finished(0, "other", "")
                return result
            if failure == "duplicate":
                self.catalog["data"][0]["variants"].append({"id":"high", "disabled": True})
            GoRuntime._run.side_effect = respond
            with self.assertRaises(RoutingPolicyError):
                self.runtime.preflight()
        self.assertFalse(any(a[1] == "run" for a, _, _ in self.calls))

    def test_ac93_drive_checks_strip_host_environment(self):
        from test_batch3_drive_and_crossproof import _StubCoderAdapter, _seed_scout_run
        from gateforge.ops.drive import drive_run_pipeline
        self.models["slots"]["slot:coder"] = dict(pool="primary_coder", model="gpt-coder", effort="high")
        self.save()
        _seed_scout_run(state_root=self.state, models_cfg=self.models, profile=self.profile, run_id="checks")
        with patch.dict(os.environ, {"GF_PRIVATE_MARKER":"inherited"}):
            result = drive_run_pipeline(run_id="checks", state_root=self.state, config_root=self.cfg, until="implement",
                                        coder_adapter_override=_StubCoderAdapter(),
                                        local_check_commands=['test -z "$GF_PRIVATE_MARKER"'])
        self.assertTrue(result["ok"], result)

    def test_ac94_95_external_inference_needs_separate_authority(self):
        from gateforge.ops.discuss import build_rfc_with_verifier
        from gateforge.adapters.crossproof import CrossproofExecutionError
        runner = Mock()
        build_rfc_with_verifier(state_root=self.state, topic="test", verifier="none", crossproof_runner=runner)
        with self.assertRaises(CrossproofExecutionError):
            build_rfc_with_verifier(state_root=self.state, topic="test", verifier="crossproof", crossproof_runner=runner)
        runner.assert_not_called()

    def test_multistep_go_changes_candidate_then_separate_codex_review(self):
        # Only the provider boundaries are recorded. Git, state, routing, and
        # the review handoff are the real implementations in a temporary root.
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.ops.verify_and_pr import run_independent_verify
        from gateforge.core.store import ControlPlaneStore
        from test_batch3_drive_and_crossproof import _StubReviewerAdapter
        from test_execution_identity import history
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("offline implementation hook exercise requires Node")
        self.configure()
        original = self.respond
        stream, page = history()
        edit_id = "msg_edit"
        common = dict(sessionID="ses_original", messageID=edit_id)
        done = {"status": "completed", "input": {"filePath": "app.py", "oldString": "1", "newString": "3"},
                "output": "VALUE = 3\n"}
        stream[3:3] = [
            dict(sessionID="ses_original", type="step_start", part=common),
            dict(sessionID="ses_original", type="tool_use", part=dict(common, id="call_edit", tool="edit", state=done)),
            dict(sessionID="ses_original", type="step_finish", part=dict(common, reason="tool-calls")),
        ]
        page["data"].insert(1, dict(page["data"][0], id=edit_id,
            content=[dict(type="tool", id="call_edit", name="edit", state=done)]))
        for row in page["data"]:
            row["credentialID"] = "private-credential"
        def provider(runtime, args, home, env, cwd, timeout):
            if args[1] == "run":
                self.assertEqual(runtime.mode, "implement")
                (home / "package.json").write_text('{"type":"module"}')
                code = _HOOK_SETUP + """
import fs from 'node:fs'
const file = process.env.WORK_FILE
const observed = []
for (let step = 1; step <= 3; step++) {
  e.messageID = ['msg_0', 'msg_edit', 'msg_1'][step-1]
  const tools = {read:{},edit:{},bash:{},task:{}}
  await hooks.context({...e, tools, system:[], options:{}})
  if (!tools.read || !tools.edit || tools.bash || tools.task) process.exit(77)
  await hooks['model.request'](e)
  if (step === 2 && process.env.REVOKE) {
    const usage = JSON.parse(process.env.USAGE_FIXTURE)
    delete usage.data.go.autoPurchase
    process.env.USAGE_FIXTURE = JSON.stringify(usage)
  }
  await hooks['http.request'](e)
  if (step === 1) observed.push(fs.readFileSync(file, 'utf8'))
  if (step === 2) {
    fs.writeFileSync(file, observed[0].replace('VALUE = 1', 'VALUE = 3'))
    observed.push(fs.readFileSync(file, 'utf8'))
  }
}
console.log(JSON.stringify(observed))
"""
                file = Path(cwd) / "app.py"
                fixture = {**env, "WORK_FILE": str(file), "AUTH_FIXTURE": json.dumps(self.auth),
                           "USAGE_FIXTURE": json.dumps(self.usage)}
                def exercise(**overrides):
                    return subprocess.run([node, "--input-type=module", "-e", code], cwd=home,
                                          env={**fixture, **overrides}, timeout=10, capture_output=True)
                before = file.read_text()
                denied = exercise(REVOKE="1", GF_PRIMARY=str(home / "blocked"), GF_HTTP=str(home / "transfer"))
                self.assertEqual(denied.returncode, 76, denied.stderr[:160])
                self.assertEqual((home / "blocked.denied").read_text(), "BILLING_UNVERIFIED")
                self.assertTrue((home / "blocked.2").exists())
                self.assertFalse((home / "transfer.2").exists())
                self.assertEqual(file.read_text(), before)
                passed = exercise()
                self.assertEqual(passed.returncode, 0, passed.stderr[:160])
                _record_native(env, "ses_original", 3)
                self.assertEqual(json.loads(passed.stdout), [before, file.read_text()])
                for i, output in enumerate(json.loads(passed.stdout)):
                    stream[1 + 3*i]["part"]["state"]["output"] = output
                    page["data"][i]["content"][0]["state"]["output"] = output
                return _finished(0, "\n".join(map(json.dumps, stream)), "")
            if "session.message.list" in args:
                return _finished(0, json.dumps(page), "")
            return original(runtime, args, home, env, cwd, timeout)
        GoRuntime._run.side_effect = provider
        result = run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="three steps",
                                       config_root=self.cfg, state_root=self.state)
        self.assertTrue(result["handoff_accepted"])
        self.assertEqual(result["changed_files"], ["app.py"])
        review = _StubReviewerAdapter()
        verdict = run_independent_verify(run_id=result["run_id"], state_root=self.state, config_root=self.cfg,
                                         ci_exit_code=0, repo_path=Path(result["worktree_path"]),
                                         reviewer_adapter_override=review)
        self.assertTrue(verdict["passed"])
        self.assertEqual(review.calls, 1)
        run = ControlPlaneStore(self.state / "state.db").get_run(result["run_id"])
        slots = run["routing_snapshot"]["frozen_slots"]
        self.assertEqual(slots["slot:coder"]["provider_id"], "opencode-go")
        self.assertEqual(slots["slot:auditor"]["adapter"], "codex_cli")

    def test_bound_coder_through_real_ledger(self):
        from gateforge.core.store import ControlPlaneStore
        self.configure()
        result = run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="offline",
                                       config_root=self.cfg, state_root=self.state)
        self.assertTrue(result["ok"], result)
        evidence, = ControlPlaneStore(self.state / "state.db").list_receipts(result["run_id"], "model_verification")
        self.assertEqual(evidence["payload"]["runtime"]["account_ref"], self.policy["subscription_policy"]["account_ref"])
        self.assertEqual(evidence["payload"]["runtime"]["mode"], "implement")
        self.assertEqual(sum(a[1] == "run" for a, _, _ in self.calls), 1)

    def test_ac53_bound_probe_keeps_usage_on_rejected_replay(self):
        from gateforge.adapters.go_runtime import GoRuntime
        from gateforge.ops.doctor import runtime_report
        from gateforge.ops.usage import usage_report
        from test_usage import sample
        self.configure()
        def respond(runtime, args, home, env, cwd, timeout):
            if args[1] == "run":
                _mark_request(env)
                stream, _ = sample()
                return _finished(0, "\n".join(map(json.dumps, [*stream, stream[-1]])), "")
            return self.respond(runtime, args, home, env, cwd, timeout)

        GoRuntime._run.side_effect = respond
        options = dict(project_id="proj-drive", config_root=self.cfg, state_root=self.state,
                       slot_name="slot:coder", probe=True)
        report = runtime_report(**options)
        self.assertFalse(report["ok"])
        item, = usage_report(self.state, report["run_id"])["attempts"]
        self.assertEqual(item["state"], "UNKNOWN")
        self.assertEqual(item["action"], "MANUAL_REQUIRED")
        self.assertEqual(item["tokens"]["input"], 100)
        self.assertEqual(item["duplicates"], 1)
        self.assertNotEqual(item["identity"], "VERIFIED")
        self.assertFalse(runtime_report(**options)["ok"])

    def test_bound_review_uses_only_read_tools(self):
        from gateforge.adapters.go_runtime import GoRuntime
        self.configure()
        self.models["slots"]["slot:auditor"] = dict(self.slot)
        self.save()
        slot = self.freeze()["frozen_slots"]["slot:auditor"]
        reviewer = GoRuntime(slot, self.cfg, "proj-drive", "slot:auditor", state_root=self.state)
        reviewer.preflight()
        from gateforge.core.store import ControlPlaneStore
        from gateforge.core.model_invocation import Attempt
        store = ControlPlaneStore(self.state / "state.db")
        run = store.create_run(run_id="review", project_id="proj-drive", repo_id="local:review",
                               phase="VERIFY", status="RUNNING", track="standard", routing_snapshot=self.freeze())
        attempt = Attempt.prepare(store, run, "slot:auditor", {"runtime_binding": reviewer.identity}, lambda c: None)
        result = attempt.dispatch(lambda: reviewer.invoke(prompt="review", cwd=self.repo, model=slot["model"],
                                                         effort="high", read_only=True))
        self.assertEqual(result.stdout, "OK")
        cmd, = [item for item in self.calls if item[0][1] == "run"]
        rules = json.loads(cmd[2]["OPENCODE_CONFIG_CONTENT"])["permissions"]
        self.assertEqual([r["action"] for r in rules if r["effect"] == "allow"], ["read"])

    def test_ac18_bound_but_depleted_stops_before_issue(self):
        self.configure()
        self.usage["data"]["go"]["monthly"]["limited"] = True
        with patch("gateforge.ops.orchestrator.claim_github_issue") as issue:
            with self.assertRaisesRegex(RoutingPolicyError, "MONTHLY"):
                run_delivery_pipeline(project_id="proj-drive", repo_key="main", goal="offline", gh_issue=1,
                                       config_root=self.cfg, state_root=self.state)
            issue.assert_not_called()
        self.assertFalse((self.state / "worktrees").exists())
        self.assertFalse(any(a[1] == "run" for a, _, _ in self.calls))

    def test_native_credential_and_tools_cannot_be_hidden_by_matching_preflight(self):
        self.configure()
        self.runtime.preflight()
        args = ["binary", "api", "session.message.list"]
        for mode, tool in (("review","write"), ("probe","read"), ("implement","shell")):
            self.runtime.mode = mode
            row = {"credentialID":"private-credential","content":[{"type":"tool","name":tool}]}
            with self.assertRaisesRegex(RoutingPolicyError, "UNAUTHORIZED_NATIVE_TOOL"):
                self.runtime._verify_native(args, json.dumps({"data":[row]}))
            with self.assertRaisesRegex(RoutingPolicyError, "UNAUTHORIZED_STREAM_TOOL"):
                self.runtime._verify_native(["binary","run"],json.dumps({"type":"tool_use","part":{"tool":tool}}))
            for credential in (None, "different"):
                with self.assertRaises(RoutingPolicyError):
                    self.runtime._verify_native(args,json.dumps({"data":[dict(row,content=[],credentialID=credential)]}))

    def test_ac35_go_error_never_persists_raw_output(self):
        self.configure()
        original = self.respond
        marker = "offline private error canary"
        def fail(runtime, args, home, env, cwd, timeout):
            if args[1] == "run":
                _mark_request(env)
                return _finished(1, marker, marker)
            return original(runtime, args, home, env, cwd, timeout)
        from gateforge.adapters.go_runtime import GoRuntime
        GoRuntime._run.side_effect = fail
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        from gateforge.cli import main
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            rc = main(["--config-root", str(self.cfg), "--state-root", str(self.state), "run", "--project",
                       "proj-drive", "--goal", "offline", "--execute"])
        self.assertNotEqual(rc, 0)
        self.assertNotIn(marker, output.getvalue())
        db = self.state / "state.db"
        self.assertTrue(db.exists())
        for path in self.state.glob("state.db*"):
            self.assertNotIn(marker.encode(), path.read_bytes())

    def test_strict_check_requires_platform_containment(self):
        from gateforge.adapters.isolation import IsolationError
        from gateforge.verification.pre_handoff import run_local_checks
        with patch("sys.platform", "other"), patch("subprocess.run") as launch:
            with self.assertRaises(IsolationError):
                run_local_checks(commands=["true"], cwd=self.repo, cas=Mock(), require_isolation=True)
            launch.assert_not_called()

    def test_request_hook_expiry_limits_and_one_probe(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("optional offline JavaScript hook harness requires Node")
        self.configure()
        self.runtime.mode = "probe"
        home = self.root / "hook"
        home.mkdir()
        env = self.runtime._environment(home, home)
        self.runtime._inspect(home, env, home)
        code = _HOOK_SETUP + """
// OpenCode 2.6.7 prepares the title provider before it consumes the fixed result.
const ordering = process.env.TEST_ORDER
const title = async () => {
  const draft = {sessionID:e.sessionID}
  await hooks.title(draft)
  if (draft.result !== "GateForge") process.exit(77)
  await hooks['model.request']({...e, kind:"title"})
}
if (process.env.DENIED_HOOK) await hooks[process.env.DENIED_HOOK]({private:"synthetic"})
if (ordering === "first") await title()
if (!process.env.NO_CONTEXT) await hooks.context({...e,system:['item'],tools:{read:{}},options:{}})
if (process.env.EARLY_HTTP) await hooks['http.request'](e)
if (ordering === "after_context") await title()
if (ordering === "parallel") await Promise.all([hooks['model.request'](e),title()])
else await hooks['model.request'](e)
if (ordering === "after_primary") await title()
if (process.env.REPEAT) await hooks['model.request'](e)
if (process.env.REVOKE) process.env.GF_PROOF_HASH = 'changed'
await hooks['http.request'](e)
if (ordering === "after_http") await title()
if (process.env.SECOND_HTTP) await hooks['http.request'](e)
"""
        (home / "package.json").write_text('{"type":"module"}')
        (home / "prior").write_text("[]")
        stale = json.dumps([hashlib.sha256(b"ses_original").hexdigest()])
        (home / "stale").write_text(stale)
        env.update(GF_PRIMARY=str(home / "primary"), GF_HTTP=str(home / "http"),
                   GF_OPERATION="a" * 64,
                   GF_SESSIONS=str(home / "prior"), GF_SESSIONS_HASH=hashlib.sha256(b"[]").hexdigest(),
                   GF_BUDGET=hashlib.sha256(b"offline-budget").hexdigest(),
                   AUTH_FIXTURE=json.dumps(self.auth), USAGE_FIXTURE=json.dumps(self.usage),
                   MODEL_FIXTURE=json.dumps(self.catalog))
        orders = ("first", "after_context", "parallel", "after_primary", "after_http")
        denied_hooks = {"retry": "RETRY_DENIED", "compaction": "AUXILIARY_REQUEST_DENIED",
                        "generate": "AUXILIARY_REQUEST_DENIED"}
        cases = [({"TEST_ORDER": order}, 76) for order in orders]
        cases.append(({"GF_SESSIONS": str(home / "stale"),
                       "GF_SESSIONS_HASH": hashlib.sha256(stale.encode()).hexdigest()}, 76))
        cases.extend(({"DENIED_HOOK": hook}, 76) for hook in denied_hooks)
        for overrides, expected in cases + [({}, 0), ({"REPEAT": "yes"}, 76), ({"SECOND_HTTP":"yes"}, 76),
                                    ({"EARLY_HTTP":"yes"}, 76), ({"NO_CONTEXT":"yes"}, 76),
                                    ({"GF_PRIMARY":""}, 76), ({"GF_CATALOG":str(home/"catalog")},76),
                                    ({"REVOKE":"yes"},76), ({"GF_EXPIRY":"1"},76),
                                    ({"GF_ACCOUNT":"wrong"},76), ({"GF_MIN_REMAINING":"90"},76),
                                    ({"GF_PROOF_HASH":"wrong"},76), ({"USAGE_FIXTURE":"{}"},76)]:
            with self.subTest(overrides=list(overrides), order=overrides.get("TEST_ORDER"),
                              hook=overrides.get("DENIED_HOOK")):
                denied = home / "primary.denied"
                denied.unlink(missing_ok=True)
                (home / "primary").unlink(missing_ok=True)
                (home / "http").unlink(missing_ok=True)
                (home / "primary.context").unlink(missing_ok=True)
                p = subprocess.run([node,"--input-type=module","-e",code], cwd=home, env={**env,**overrides},
                                   capture_output=True,timeout=10)
                self.assertEqual(p.returncode, expected, p.stderr[:160])
                if "DENIED_HOOK" in overrides:
                    self.assertEqual(denied.read_text(), denied_hooks[overrides["DENIED_HOOK"]])
                if "GF_SESSIONS" in overrides:
                    self.assertEqual(denied.read_text(), "PRIMARY_REQUEST_DENIED")
                    self.assertFalse((home / "primary").exists() or (home / "http").exists())
                if "TEST_ORDER" in overrides:
                    self.assertTrue(denied.is_file())
                    self.assertEqual(denied.read_text(), "TITLE_REQUEST_DENIED")
                    self.assertEqual((home / "http").exists(), overrides["TEST_ORDER"] == "after_http")
                if expected == 0:
                    self.assertFalse(denied.exists())
                    self.assertTrue((home / "http").is_file())
                if overrides.get("REVOKE") or overrides.get("GF_CATALOG"):
                    self.assertFalse((home / "http").exists())
