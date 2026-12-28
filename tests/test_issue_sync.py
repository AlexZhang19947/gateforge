"""Tests for GitHub issue anti-collision pre-check and WAL-backed auto-claim."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from gateforge.cli import compute_dry_run_plan
from gateforge.contracts.schemas import make_task_contract
from gateforge.core.fsm import RunStateMachine
from gateforge.core.store import ControlPlaneStore
from gateforge.ops.issue_sync import check_issue_claim_status, claim_github_issue


class FakeGitHubClient:
    def __init__(
        self,
        *,
        login: str = "dev-a",
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
    ) -> None:
        self.login = login
        self.assignees = list(assignees or [])
        self.labels = list(labels or [])
        self.added_assignees: list[list[str]] = []
        self.added_labels: list[list[str]] = []
        self.linkbacks: list[tuple[int, str, str]] = []

    def get_authenticated_login(self) -> str:
        return self.login

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict[str, Any]:
        return {
            "number": issue_number,
            "assignees": [{"login": a} for a in self.assignees],
            "labels": [{"name": lbl} for lbl in self.labels],
        }

    def add_assignees(
        self, owner: str, repo: str, issue_number: int, assignees: list[str]
    ) -> dict[str, Any]:
        self.added_assignees.append(list(assignees))
        for a in assignees:
            if a not in self.assignees:
                self.assignees.append(a)
        return {"assignees": [{"login": a} for a in self.assignees]}

    def add_labels(
        self, owner: str, repo: str, issue_number: int, labels: list[str]
    ) -> list[dict[str, str]]:
        self.added_labels.append(list(labels))
        for lbl in labels:
            if lbl not in self.labels:
                self.labels.append(lbl)
        return [{"name": lbl} for lbl in self.labels]

    def upsert_idempotent_issue_linkback(
        self, owner: str, repo: str, issue_number: int, run_id: str, body: str
    ) -> dict[str, Any]:
        self.linkbacks.append((issue_number, run_id, body))
        return {"id": 1, "body": body}


def _seed_run(store: ControlPlaneStore, run_id: str = "run_issue_1") -> dict[str, Any]:
    fsm = RunStateMachine(store)
    tc = make_task_contract(
        run_id=run_id,
        project_id="demo",
        repo_id="github:acme/app",
        tier="S",
        risk="normal",
        track="standard",
        task_kind="feature",
        objective="Deliver #42",
        root_cause="Deliver #42",
        acceptance_criteria=[{"id": "AC-1", "desc": "ok", "verify_type": "automated"}],
        expected_paths=[],
    )
    return fsm.start_run(task_contract=tc, routing_snapshot={"track": "standard"})


class TestIssueSync(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state_root = Path(folder.name)

    def test_check_issue_claim_status_warns_when_assigned_to_colleague(self) -> None:
        gh = FakeGitHubClient(login="dev-a", assignees=["colleague-b"])
        res = check_issue_claim_status(repo_id="github:acme/app", issue_number=42, client=gh, state_root=self.state_root)
        self.assertEqual(res["status"], "ISSUE_ALREADY_CLAIMED")
        self.assertIn("colleague-b", res["warning"])

    def test_check_issue_claim_status_claimable_when_unassigned(self) -> None:
        gh = FakeGitHubClient(login="dev-a", assignees=[])
        res = check_issue_claim_status(repo_id="github:acme/app", issue_number=42, client=gh, state_root=self.state_root)
        self.assertEqual(res["status"], "CLAIMABLE")

    def test_claim_github_issue_assigns_labels_linkbacks_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ControlPlaneStore(Path(tmp) / "state.db")
            run = _seed_run(store, "run_claim_1")
            gh = FakeGitHubClient(login="dev-a", assignees=[])
            profile = {
                "integrations": {
                    "github": {
                        "enabled": True,
                        "in_progress_label": "status:in-progress",
                    }
                }
            }
            first = claim_github_issue(
                store=store,
                run_id="run_claim_1",
                owner_epoch=int(run["owner_epoch"]),
                repo_id="github:acme/app",
                issue_number=42,
                branch_name="gateforge/run_claim_1",
                base_branch="develop",
                profile=profile,
                client=gh,
            )
            self.assertTrue(first["claimed"])
            self.assertEqual(first["assignee"], "dev-a")
            self.assertEqual(gh.added_assignees, [["dev-a"]])
            self.assertEqual(gh.added_labels, [["status:in-progress"]])
            self.assertEqual(len(gh.linkbacks), 1)
            self.assertIn("develop", gh.linkbacks[0][2])

            # WAL idempotency: second call with same run_id does not re-dispatch
            second = claim_github_issue(
                store=store,
                run_id="run_claim_1",
                owner_epoch=int(run["owner_epoch"]),
                repo_id="github:acme/app",
                issue_number=42,
                branch_name="gateforge/run_claim_1",
                base_branch="develop",
                profile=profile,
                client=gh,
            )
            self.assertTrue(second["claimed"])
            self.assertEqual(len(gh.linkbacks), 1)

    def test_claim_github_issue_refuses_to_steal_colleague_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ControlPlaneStore(Path(tmp) / "state.db")
            run = _seed_run(store, "run_steal_1")
            gh = FakeGitHubClient(login="dev-a", assignees=["colleague-b"])
            profile = {"integrations": {"github": {"enabled": True}}}
            res = claim_github_issue(
                store=store,
                run_id="run_steal_1",
                owner_epoch=int(run["owner_epoch"]),
                repo_id="github:acme/app",
                issue_number=42,
                branch_name="gateforge/run_steal_1",
                base_branch="develop",
                profile=profile,
                client=gh,
            )
            self.assertFalse(res["claimed"])
            self.assertEqual(res["status"], "ISSUE_ALREADY_CLAIMED")
            self.assertEqual(gh.added_assignees, [])
            self.assertEqual(gh.linkbacks, [])

    def test_dry_run_plan_includes_issue_claim_check_when_gh_issue_given(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg"
            (cfg / "profiles").mkdir(parents=True)
            (cfg / "models.json").write_text(
                '{"schema_version":"models.v1","pools":{"p":{"engine":"cli","provider":"openai","family":"openai","command":["codex","exec"],"allowed_data_tiers":["public"]}},"slots":{"slot:coordinator":{"pool":"p","model":"m","effort":"medium"},"slot:coder":{"pool":"p","model":"m","effort":"medium"},"slot:auditor":{"pool":"p","model":"m","effort":"high"}}}',
                encoding="utf-8",
            )
            (cfg / "profiles" / "demo.json").write_text(
                '{"schema_version":"profile.v1","project_id":"demo","data_tier":"public","allowed_providers":["openai"],"repos":{"main":{"repo_id":"github:acme/app","local_path":"/tmp","default_base_branch":"develop"}},"release_topology":{"mode":"two_stage_promotion","integration_branch":"develop","production_branch":"main","production_gate":"mandatory_human"},"integrations":{"github":{"enabled":true}}}',
                encoding="utf-8",
            )
            gh = FakeGitHubClient(login="dev-a", assignees=["colleague-b"])
            from unittest.mock import patch
            with patch("gateforge.adapters.codex_cli.codex_preflight", return_value=None):
                plan = compute_dry_run_plan(
                    project_id="demo",
                    goal="Fix #42",
                    gh_issue=42,
                    config_root=cfg,
                    github_client=gh, state_root=self.state_root, lookup_issue=True,
                )
            self.assertEqual(plan["target_base_branch"], "develop")
            self.assertEqual(plan["gh_issue"], 42)
            self.assertEqual(plan["issue_claim_check"]["status"], "ISSUE_ALREADY_CLAIMED")


if __name__ == "__main__":
    unittest.main()
