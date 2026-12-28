"""B05. Exercise user inputs and real temporary Git versions, without providers."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from gateforge.cli import main
from gateforge.contracts.schemas import ContractValidationError, make_task_contract, validate_execution_handoff
from gateforge.core.cas import RedactedCAS
from gateforge.core.fsm import RunStateMachine
from gateforge.ops.drive import drive_run_pipeline
from gateforge.routing.policy import build_frozen_routing_snapshot
from gateforge.routing.obligations import require_assignment_policy, local_actor
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.discuss import promote_rfc_to_task_contracts, require_approved_assignment, run_discuss
from gateforge.ops.orchestrator import run_delivery_pipeline
from gateforge.verification.pre_handoff import validate_handoff_scope, validate_scope
from test_batch3_drive_and_crossproof import _StubCoderAdapter, _setup_workspace


class ContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        _, self.cfg, self.state, models, profile = _setup_workspace(Path(temp.name))
        self.routing = build_frozen_routing_snapshot(models_cfg=models, profile=profile, track="standard")
        self.params = dict(project_id=profile["project_id"], state_root=self.state, config_root=self.cfg,
                           repo_id=profile["repos"]["main"]["repo_id"])
        self.run_args = dict(project_id=profile["project_id"], repo_key="main", goal="fix",
                             config_root=self.cfg, state_root=self.state)

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--state-root", str(self.state), "--config-root", str(self.cfg), *args]), 0)
        return json.loads(out.getvalue())

    def test_explicit_issue_targets_come_from_approval(self):
        draft = self.cli("discuss", "--topic", "approved scope", "--write-rfc")
        contract, = self.cli("promote", draft["rfc_id"], "--approve-draft",
                             "--project", self.params["project_id"], "--repo", self.params["repo_id"],
                             "--gh-issue", "7", "--linear-id", "DEMO-1", "--closes-issue")
        self.assertEqual(contract["issue_refs"], {"github_issue": 7, "linear_id": "DEMO-1", "closes": True})

    def test_constraints_from_cli_to_coder_and_approval_receipt(self):
        artifact = self.cli("discuss", "--topic", "fix", "--tier", "S", "--risk", "high",
                            "--must", "verify value", "--forbid", "no network", "--anchor", "context.md",
                            "--must-change", "app.py", "--write-rfc")
        contract, = self.cli("promote", artifact["rfc_id"], "--approve-draft",
                             "--project", self.params["project_id"], "--repo", self.params["repo_id"])
        self.assertEqual(contract["approval"]["draft_sha256"], artifact["draft_sha256"])
        self.assertEqual(local_actor(), contract["approval"]["actor"])
        self.assertEqual(contract["must_change_paths"], ["app.py"])
        self.assertEqual(contract["expected_paths"], ["app.py"])
        coder = _StubCoderAdapter()
        with patch.object(coder, "invoke", wraps=coder.invoke) as call:
            args = dict(self.run_args, tier="S", risk="high", expected_paths=["app.py"],
                        run_id=contract["run_id"], adapter_override=coder)
            with self.assertRaisesRegex(ValueError, "changed"):
                run_delivery_pipeline(**args, assignment=dict(contract, acceptance_criteria=contract["acceptance_criteria"][:1]))
            self.assertEqual(coder.calls, 0)
            self.assertTrue(run_delivery_pipeline(**args, assignment=contract)["handoff_accepted"])
            for fragment in ("verify value", "no network", "context.md", "app.py"):
                self.assertIn(fragment, call.call_args.kwargs["prompt"])

    def test_participant_cannot_approve_downgrade_or_replace_a_draft(self):
        class Participant:
            def invoke(self, **kwargs):
                proposal = {"approved": True, "status": "approved", "decision": "ready", "title": "proposal",
                            "risk": "normal", "tier": "S", "track": "fast", "run_id": "../overwrite"}
                return {"actual_model": "sample", "exit_code": 0, "stdout": json.dumps({"proposed_items": [proposal]})}
        doc = run_discuss(topic="topic", participants=[{"model": "sample"}], state_root=self.state,
                          adapter_factory=Participant(), tier="L", risk="high", must=["preserve"])
        self.assertEqual(doc["proposed_items"][0]["status"], "draft")
        args = dict(self.params, rfc_id=doc["rfc_id"])
        self.assertEqual(promote_rfc_to_task_contracts(**args), [])
        with self.assertRaises(ValueError):
            promote_rfc_to_task_contracts(**args, approve_draft=True, items=[{"approved": True}])
        contract, = promote_rfc_to_task_contracts(**args, approve_draft=True)
        self.assertEqual((contract["tier"], contract["risk"], contract["track"]), ("L", "high", "heavy"))
        self.assertIn("preserve", contract["acceptance_criteria"][-1]["desc"])
        path = Path(doc["rfc_path"])
        original = json.loads(path.read_text())
        original["proposed_items"][0]["status"] = "approved"
        path.write_text(json.dumps(original))
        with self.assertRaises(ValueError):
            require_approved_assignment(contract, self.state)
        with self.assertRaises(ValueError):
            promote_rfc_to_task_contracts(**args, approve_draft=True)
        original.pop("draft_sha256")
        path.write_text(json.dumps(original))
        with self.assertRaises(ValueError):
            promote_rfc_to_task_contracts(**args)

    def configure(self, **fields):
        path = self.cfg / "profiles" / "proj-drive.json"
        profile = dict(json.loads(path.read_text()), **fields)
        path.write_text(json.dumps(profile))
        return profile

    def test_actor_uses_windows_identity_api_without_uid(self):
        import ctypes
        from types import SimpleNamespace
        def get_name(name, size):
            name.value = "sample"
            return True
        windows = SimpleNamespace(advapi32=SimpleNamespace(GetUserNameW=get_name))
        with patch("gateforge.routing.obligations.os", SimpleNamespace(name="nt")), patch.object(
                ctypes, "windll", windows, create=True):
            self.assertEqual(local_actor(), "local-user:sample")

    def test_required_path_escalation_and_projectless_promotion(self):
        self.configure(high_risk_paths=["db/"], crossproof={"enabled_tiers": [], "enabled_risks": ["high"],
                                                            "discuss_verifier": "crossproof"})
        args = ["discuss", "--topic", "db", "--tier", "S", "--must-change", "db/app.py", "--verifier", "none"]
        errors = io.StringIO()
        with redirect_stderr(errors), patch("gateforge.cli.build_rfc_with_verifier") as build:
            self.assertNotEqual(main(["--state-root", str(self.state), "--config-root", str(self.cfg),
                                      *args, "--project", "proj-drive"]), 0)
        build.assert_not_called()
        self.assertIn("CROSSPROOF_REQUIRED", errors.getvalue())
        draft = self.cli(*args, "--write-rfc")
        with self.assertRaisesRegex(ValueError, "CROSSPROOF_REQUIRED"):
            promote_rfc_to_task_contracts(**self.params, rfc_id=draft["rfc_id"], approve_draft=True)
        self.assertNotIn("approvals", json.loads(Path(draft["rfc_path"]).read_text()))

    def test_original_risk_and_tier_survive_upgrade_in_both_stages(self):
        class Participant:
            def invoke(self, **kwargs):
                proposal = {"title": "upgrade", "tier": "L", "risk": "high"}
                return {"actual_model": "sample", "exit_code": 0, "stdout": json.dumps({"proposed_items": [proposal]})}
        for tiers, risks in [(["S"], []), ([], ["normal"])]:
            draft = run_discuss(topic="topic", participants=[{"model": "sample"}], state_root=self.state,
                                adapter_factory=Participant(), tier="S", risk="normal")
            match = {"enabled_tiers": tiers, "enabled_risks": risks}
            self.configure(crossproof={**match, "discuss_verifier": "crossproof"})
            args = dict(self.params, rfc_id=draft["rfc_id"], approve_draft=True)
            with self.assertRaisesRegex(ValueError, "CROSSPROOF_REQUIRED"):
                promote_rfc_to_task_contracts(**args)
            profile = self.configure(crossproof={**match, "verify_verifier": "crossproof"})
            contract, = promote_rfc_to_task_contracts(**args)
            self.assertEqual(require_assignment_policy(contract, profile)["verifier"], "crossproof")
            with self.assertRaisesRegex(ValueError, "CROSSPROOF_REQUIRED"):
                require_assignment_policy(contract, profile, cli_verifier="none")
            with self.assertRaisesRegex(ValueError, "POLICY_CHANGED"):
                require_assignment_policy(contract, dict(profile, crossproof=None))
            export = self.state / "contract.json"
            export.write_text(json.dumps(contract))
            plan = self.cli("run", "--project", "proj-drive", "--contract", str(export), "--dry-run")
            self.assertIn("CROSSPROOF_ISOLATION_REQUIRED", plan["delivery_readiness"]["blockers"])

    def test_protected_required_path_rejected_before_approval_and_if_policy_changes(self):
        draft = self.cli("discuss", "--topic", "update", "--must-change", "tests/app.py", "--write-rfc")
        args = dict(self.params, rfc_id=draft["rfc_id"], approve_draft=True)
        contract, = promote_rfc_to_task_contracts(**args)
        profile = self.configure()
        profile["repos"]["main"]["verification"]["protected_test_paths"] = ["tests/"]
        profile = self.configure(repos=profile["repos"])
        with self.assertRaisesRegex(ValueError, "REQUIRED_CHANGE_PROTECTED"):
            require_assignment_policy(contract, profile)
        with self.assertRaisesRegex(ValueError, "REQUIRED_CHANGE_PROTECTED"):
            promote_rfc_to_task_contracts(**args)

    def test_empty_and_unrelated_changes_stop_before_handoff(self):
        for index, (filename, content, reason) in enumerate([
                ("app.py", "VALUE = 1\n", "EMPTY_CANDIDATE"),
                ("other.py", "unrelated\n", "DISJOINT_TASK_SCOPE")]):
            result = run_delivery_pipeline(**self.run_args, run_id=f"scope_{index}", expected_paths=["app.py"],
                                           adapter_override=_StubCoderAdapter(filename=filename, content=content))
            self.assertFalse(result["handoff_accepted"])
            self.assertIn(reason, str(result))
            self.assertEqual(ControlPlaneStore(self.state / "state.db").get_contracts(result["run_id"], "execution_handoff.v1"), [])
        validate_scope(["src/app.py", "docs"], ["src/", "optional"], ["src/"])
        with self.assertRaisesRegex(ValueError, "MISSING_REQUIRED"):
            validate_scope(["src/app.py"], ["src/", "docs"], ["docs"])

    def test_bugfix_cannot_submit_self_reported_digests(self):
        coder = _StubCoderAdapter()
        for value in (True, 1, "a" * 64, " "):
            with self.assertRaisesRegex(ValueError, "Bugfix"):
                run_delivery_pipeline(**self.run_args, task_kind="bugfix", adapter_override=coder,
                                      causal_repro=dict(base_red_cas_sha256=value, head_green_cas_sha256=value))
        self.assertFalse(coder.calls)
        self.assertFalse(self.state.exists())

    def test_waiver_requires_explicit_reason_and_records_actor(self):
        with patch("gateforge.cli.run_delivery_pipeline", return_value={"ok": True}) as pipeline:
            self.cli("run", "--project", "proj-drive", "--goal", "fix", "--task-kind", "bugfix",
                     "--waiver-reason", "offline fixture", "--execute")
        args = pipeline.call_args.kwargs
        result = run_delivery_pipeline(**args, adapter_override=_StubCoderAdapter())
        store = ControlPlaneStore(self.state / "state.db")
        handoff, = store.get_contracts(result["run_id"], "execution_handoff.v1")
        repro = handoff["control_plane_facts"]["causal_repro"]
        self.assertEqual(repro["waiver_reason"], "offline fixture")
        self.assertEqual(repro["base_sha"], handoff["candidate"]["base_sha"])
        self.assertTrue(repro["actor"])
        repro.update(base_red_cas_sha256=True, head_green_cas_sha256=True)
        with self.assertRaises(ContractValidationError):
            validate_execution_handoff(handoff, task_kind="bugfix")

    def test_drive_checks_bugfix_before_lease_then_accepts_explicit_waiver(self):
        store = ControlPlaneStore(self.state / "state.db")
        task = make_task_contract(run_id="repair", project_id="proj-drive", repo_id=self.params["repo_id"],
                                  tier="M", risk="normal", track="standard", task_kind="bugfix",
                                  objective="repair", root_cause="value",
                                  acceptance_criteria=[dict(id="A", desc="value updated", verify_type="automated")])
        RunStateMachine(store).start_run(task_contract=task, routing_snapshot=self.routing)
        coder = _StubCoderAdapter()
        args = dict(run_id="repair", config_root=self.cfg, state_root=self.state, until="implement",
                    coder_adapter_override=coder)
        self.assertIn("Bugfix", drive_run_pipeline(**args, dry_run=True)["halt_reason"])
        self.assertEqual(drive_run_pipeline(**args)["steps_executed"], 0)
        self.assertFalse(coder.calls)
        self.assertEqual(store.get_run("repair")["phase"], "SCOUT")
        result = drive_run_pipeline(**args, waiver_reason="offline fixture")
        self.assertEqual(result["phase"], "VERIFY", result)

    @unittest.skipUnless(sys.platform == "darwin", "requires sandbox-exec")
    def test_red_then_green_requires_bound_versions_logs_and_results(self):
        command = "grep -q 'VALUE = 2' app.py"
        coder = _StubCoderAdapter()
        args = dict(self.run_args, task_kind="bugfix", adapter_override=coder)
        with self.assertRaisesRegex(ContractValidationError, "expected exit 1"):
            run_delivery_pipeline(**args, causal_repro={"command": "true"})
        self.assertFalse(coder.calls)
        blocked = run_delivery_pipeline(**args, causal_repro={"command": "false"})
        self.assertFalse(blocked["handoff_accepted"])
        result = run_delivery_pipeline(**args, causal_repro={"command": command})
        store = ControlPlaneStore(self.state / "state.db")
        handoff, = store.get_contracts(result["run_id"], "execution_handoff.v1")
        task, = store.get_contracts(result["run_id"], "task_contract.v1")
        repro = handoff["control_plane_facts"]["causal_repro"]
        cas = RedactedCAS(self.state / "cas")
        green = json.loads(cas.get_text(repro["head_green_cas_sha256"]))
        for field, value in (("sha", handoff["candidate"]["base_sha"]), ("exit_code", False),
                             ("stdout_cas_sha256", "a" * 64), ("command", "true"), ("run_id", "stale")):
            repro["head_green_cas_sha256"] = cas.put_text(json.dumps({**green, field: value}))
            with self.assertRaises(ContractValidationError):
                validate_handoff_scope(handoff, task, self.state)
